from __future__ import annotations

from collections import defaultdict
from collections.abc import AsyncIterator, Iterable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
import re
from typing import Final
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.core import (
    AppUser,
    Event,
    EventCapacityUnit,
    EventOccurrence,
    EventParticipationOption,
    EventParticipationOptionCapacityUnit,
    EventRegistration,
    EventRegistrationCapacityReservation,
    EventRegistrationOptionSelection,
)
from app.schemas.events import EventOccurrenceResponse, EventResponse
from app.schemas.registrations import (
    EventRegistrationResponse,
    RegisterEventRequest,
    RegistrationCapacityReservationResponse,
    RegistrationSelectedOptionResponse,
)
from app.services import events as events_service
from app.services import account_consent as account_consent_service
from app.services.events import (
    MEMBERS_ONLY_VISIBILITY,
    OCCURRENCE_VISIBLE_STATUS,
    PUBLISHED_STATUS,
    PUBLIC_VISIBILITY,
)

DUPLICATE_BLOCKING_REGISTRATION_STATUSES = (
    "pending",
    "confirmed",
    "waitlisted",
    "attended",
)
CAPACITY_REGISTRATION_STATUSES = ("confirmed", "pending", "attended", "no_show")
LEGACY_CAPACITY_STATUSES = ("confirmed", "pending", "waitlisted")
CANCELLABLE_REGISTRATION_STATUSES = ("pending", "confirmed", "waitlisted")
INTERNAL_REGISTRATION_MODES = ("internal_free", "internal_paid")
PAID_REGISTRATION_MODE = "internal_paid"
FREE_REGISTRATION_MODE = "internal_free"


@dataclass(frozen=True)
class _PreparedSelection:
    option: EventParticipationOption
    quantity: int
    seats_count: int
    #: The capacity units that the option reserved and the seats that
    #: every unit holds per quantity. An empty topology of a selection
    #: that reserves seats proves a legacy hold.
    capacity_topology: tuple[tuple[UUID, int], ...] = ()


@dataclass(frozen=True)
class _CapacityReservationDraft:
    capacity_unit: EventCapacityUnit
    option: EventParticipationOption
    quantity: int
    seats_per_quantity: int
    seats_count: int


@dataclass(frozen=True)
class RegistrationPreflight:
    event: Event
    occurrence: EventOccurrence | None
    seats_count: int


@dataclass(frozen=True)
class RegistrationWriteResult:
    """The canonical registration row together with its creation evidence."""

    registration: EventRegistration
    created: bool


@dataclass(frozen=True)
class RegistrationSelectionSnapshot:
    """One persisted participation option selection of a registration.

    The values are the exact integers that were stored with the
    registration, so a caller can derive a payable amount from trusted
    server state alone.
    """

    option_id: UUID | None
    quantity: int
    unit_price_amount: int
    total_amount: int
    currency: str
    is_donation: bool


@dataclass(frozen=True)
class RegistrationPriceSnapshot:
    """The server-owned price snapshot of a registration."""

    selections: tuple[RegistrationSelectionSnapshot, ...]
    amount_rubles: int
    currency: str | None


@dataclass(frozen=True)
class PreparedRegistration:
    """The canonical, validated result of a registration request.

    It carries the server-owned price snapshot of the selected options, so
    a caller can derive and validate a payable amount from trusted server
    state alone.
    """

    event: Event
    occurrence: EventOccurrence | None
    selections: tuple[RegistrationSelectionSnapshot, ...]
    seats_count: int


def _selection_snapshot(
    selection: _PreparedSelection,
) -> RegistrationSelectionSnapshot:
    """Return the server-owned price snapshot of one prepared selection."""
    return RegistrationSelectionSnapshot(
        option_id=selection.option.id,
        quantity=selection.quantity,
        unit_price_amount=selection.option.price_amount,
        total_amount=selection.option.price_amount * selection.quantity,
        currency=selection.option.price_currency,
        is_donation=selection.option.is_donation,
    )


async def prepare_registration(
    session: AsyncSession,
    *,
    event_id: UUID,
    payload: RegisterEventRequest,
    member_community_ids: Sequence[UUID] = (),
    required_registration_mode: str | None = None,
) -> PreparedRegistration:
    """Lock and validate a registration request without writing anything.

    It applies the canonical event and occurrence locks, the canonical
    registration window rules and the canonical participation option
    validation. The payment checkout uses it to validate a purchase before
    any row is written, so an amount that cannot be stored never reaches a
    registration.
    """
    event = await _lock_visible_event(session, event_id, member_community_ids)
    if (
        required_registration_mode is not None
        and event.registration_mode != required_registration_mode
    ):
        raise _state_conflict(
            "The registration mode of this event is not available for this flow",
            code="registration_mode_not_available",
        )
    if event.registration_mode not in INTERNAL_REGISTRATION_MODES:
        raise _validation_error(
            "Internal registration is not available for this event",
        )

    has_occurrences = await _event_has_occurrences(session, event.id)
    if _requires_occurrence(event, payload, has_occurrences=has_occurrences):
        raise _validation_error("occurrence_id is required for this event")
    occurrence = await _lock_occurrence(session, event, payload.occurrence_id)
    prepared, _drafts, seats_count, _legacy = await _prepare_options(
        session,
        event,
        payload,
    )
    return PreparedRegistration(
        event=event,
        occurrence=occurrence,
        selections=tuple(_selection_snapshot(item) for item in prepared),
        seats_count=seats_count,
    )


async def lock_purchase_registrations(
    session: AsyncSession,
    *,
    event_id: UUID,
    user_id: UUID,
    occurrence_id: UUID | None,
    include_inactive: bool = False,
) -> list[EventRegistration]:
    """Lock the registrations of one purchase for one user.

    The default covers the canonical duplicate status set. The payment
    checkout also asks for the registrations outside that set, because a
    registration that is no longer active can still carry an open payment
    operation that must not be bypassed.
    """
    conditions = [
        EventRegistration.event_id == event_id,
        EventRegistration.user_id == user_id,
        occurrence_match(EventRegistration.occurrence_id, occurrence_id),
    ]
    if not include_inactive:
        conditions.append(
            EventRegistration.status.in_(DUPLICATE_BLOCKING_REGISTRATION_STATUSES)
        )
    return list(
        await session.scalars(
            select(EventRegistration)
            .where(*conditions)
            .order_by(
                EventRegistration.registered_at,
                EventRegistration.created_at,
                EventRegistration.id,
            )
            .with_for_update(),
        ),
    )


@asynccontextmanager
async def _transaction_scope(session: AsyncSession) -> AsyncIterator[None]:
    if session.in_transaction():
        try:
            yield
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        return

    async with session.begin():
        yield


def _now() -> datetime:
    return datetime.now(UTC)


def _error(
    status_code: int,
    code: str,
    message: str,
    details: dict[str, str] | None = None,
) -> HTTPException:
    detail: dict[str, object] = {"code": code, "message": message}
    if details is not None:
        detail["details"] = details
    return HTTPException(
        status_code=status_code,
        detail=detail,
    )


def _not_found(message: str = "Registration not found") -> HTTPException:
    return _error(status.HTTP_404_NOT_FOUND, "not_found", message)


def _validation_error(
    message: str,
    *,
    code: str = "validation_error",
) -> HTTPException:
    return _error(status.HTTP_422_UNPROCESSABLE_ENTITY, code, message)


def _state_conflict(
    message: str,
    *,
    code: str = "state_conflict",
) -> HTTPException:
    return _error(status.HTTP_409_CONFLICT, code, message)


def _capacity_unavailable(message: str) -> HTTPException:
    return _error(
        status.HTTP_409_CONFLICT,
        "capacity_unavailable",
        message,
    )


def already_registered_error(registration_id: UUID) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail={
            "code": "already_registered",
            "message": "An existing registration has different participation details",
            "registration_id": str(registration_id),
        },
    )


def _visible_event_filter(member_community_ids: Sequence[UUID]):
    public_clause = and_(
        Event.status == PUBLISHED_STATUS,
        Event.visibility == PUBLIC_VISIBILITY,
    )
    if not member_community_ids:
        return public_clause

    return or_(
        public_clause,
        and_(
            Event.status == PUBLISHED_STATUS,
            Event.visibility == MEMBERS_ONLY_VISIBILITY,
            Event.community_id.in_(member_community_ids),
        ),
    )


def occurrence_match(column, occurrence_id: UUID | None):
    if occurrence_id is None:
        return column.is_(None)
    return column == occurrence_id


async def _lock_visible_event(
    session: AsyncSession,
    event_id: UUID,
    member_community_ids: Sequence[UUID],
) -> Event:
    event = await session.scalar(
        select(Event)
        .where(
            Event.id == event_id,
            _visible_event_filter(member_community_ids),
        )
        .with_for_update(),
    )
    if event is None:
        raise _not_found("Event not found")

    return event


async def _event_has_occurrences(session: AsyncSession, event_id: UUID) -> bool:
    occurrence_id = await session.scalar(
        select(EventOccurrence.id)
        .where(EventOccurrence.event_id == event_id)
        .limit(1),
    )
    return occurrence_id is not None


def _requires_occurrence(
    event: Event,
    payload: RegisterEventRequest,
    *,
    has_occurrences: bool,
) -> bool:
    if not has_occurrences or payload.occurrence_id is not None:
        return False
    if payload.option_selections or event.registration_mode == PAID_REGISTRATION_MODE:
        return True
    return event.event_kind != "single"


async def _lock_occurrence(
    session: AsyncSession,
    event: Event,
    occurrence_id: UUID | None,
    *,
    allow_closed_registration: bool = False,
) -> EventOccurrence | None:
    if occurrence_id is None:
        return None

    occurrence = await session.scalar(
        select(EventOccurrence)
        .where(
            EventOccurrence.id == occurrence_id,
            EventOccurrence.event_id == event.id,
        )
        .with_for_update(),
    )
    if occurrence is None or occurrence.status != OCCURRENCE_VISIBLE_STATUS:
        raise _not_found("Occurrence not found")

    now = _now()
    if (
        occurrence.registration_opens_at is not None
        and now < occurrence.registration_opens_at
    ):
        raise _state_conflict(
            "Registration is not open yet",
            code="registration_not_open",
        )
    if (
        occurrence.registration_closes_at is not None
        and now > occurrence.registration_closes_at
    ):
        if not allow_closed_registration:
            raise _state_conflict(
                "Registration is closed",
                code="registration_closed",
            )

    return occurrence


async def _lock_existing_active_registration(
    session: AsyncSession,
    *,
    event_id: UUID,
    user_id: UUID,
    occurrence_id: UUID | None,
) -> EventRegistration | None:
    conditions = [
        EventRegistration.event_id == event_id,
        EventRegistration.user_id == user_id,
        occurrence_match(EventRegistration.occurrence_id, occurrence_id),
        EventRegistration.status.in_(DUPLICATE_BLOCKING_REGISTRATION_STATUSES),
    ]

    return await session.scalar(
        select(EventRegistration)
        .where(*conditions)
        .order_by(
            EventRegistration.registered_at.desc(),
            EventRegistration.created_at.desc(),
            EventRegistration.id.desc(),
        )
        .limit(1)
        .with_for_update(),
    )


async def _same_free_participation(
    session: AsyncSession,
    *,
    registration: EventRegistration,
    submitted_selections: Sequence[_PreparedSelection],
    seats_count: int,
) -> bool:
    if registration.seats_count != seats_count:
        return False
    existing = list(
        await session.scalars(
            select(EventRegistrationOptionSelection).where(
                EventRegistrationOptionSelection.registration_id == registration.id,
            ),
        ),
    )
    existing_options = {(item.option_id, item.quantity) for item in existing}
    submitted_options = {(item.option.id, item.quantity) for item in submitted_selections}
    return (
        len(existing_options) == len(existing)
        and len(submitted_options) == len(submitted_selections)
        and existing_options == submitted_options
    )


async def _classify_free_duplicate(
    session: AsyncSession,
    *,
    event: Event,
    occurrence: EventOccurrence | None,
    user: AppUser,
    submitted_selections: Sequence[_PreparedSelection],
    seats_count: int,
) -> EventRegistration | None:
    if event.registration_mode != FREE_REGISTRATION_MODE:
        return None
    existing = await _lock_existing_active_registration(
        session,
        event_id=event.id,
        user_id=user.id,
        occurrence_id=occurrence.id if occurrence is not None else None,
    )
    if existing is None:
        return None
    if not await _same_free_participation(
        session,
        registration=existing,
        submitted_selections=submitted_selections,
        seats_count=seats_count,
    ):
        raise already_registered_error(existing.id)
    return existing


async def find_free_registration_duplicate(
    session: AsyncSession,
    *,
    user: AppUser,
    event_id: UUID,
    payload: RegisterEventRequest,
    member_community_ids: Sequence[UUID] = (),
) -> EventRegistration | None:
    """Classify a free duplicate without creating a registration."""
    event = await _lock_visible_event(session, event_id, member_community_ids)
    if event.registration_mode != FREE_REGISTRATION_MODE:
        return None
    has_occurrences = await _event_has_occurrences(session, event.id)
    if _requires_occurrence(event, payload, has_occurrences=has_occurrences):
        raise _validation_error("occurrence_id is required for this event")
    occurrence = await _lock_occurrence(session, event, payload.occurrence_id)
    prepared_selections, _, seats_count, _ = await _prepare_options(session, event, payload)
    return await _classify_free_duplicate(
        session,
        event=event,
        occurrence=occurrence,
        user=user,
        submitted_selections=prepared_selections,
        seats_count=seats_count,
    )


async def _load_option_capacity_mappings(
    session: AsyncSession,
    event_id: UUID,
    option_ids: Iterable[UUID],
) -> dict[UUID, list[tuple[EventCapacityUnit, int]]]:
    option_id_list = list(option_ids)
    if not option_id_list:
        return {}

    rows = await session.execute(
        select(EventParticipationOptionCapacityUnit, EventCapacityUnit)
        .join(
            EventCapacityUnit,
            and_(
                EventCapacityUnit.id
                == EventParticipationOptionCapacityUnit.capacity_unit_id,
                EventCapacityUnit.event_id
                == EventParticipationOptionCapacityUnit.event_id,
            ),
        )
        .where(
            EventParticipationOptionCapacityUnit.event_id == event_id,
            EventParticipationOptionCapacityUnit.option_id.in_(option_id_list),
        )
        .order_by(
            EventParticipationOptionCapacityUnit.option_id,
            EventCapacityUnit.id,
        )
        .with_for_update(),
    )

    mappings: dict[UUID, list[tuple[EventCapacityUnit, int]]] = defaultdict(list)
    for mapping, capacity_unit in rows.all():
        mappings[mapping.option_id].append(
            (capacity_unit, mapping.seats_per_quantity),
        )
    return mappings


async def _prepare_options(
    session: AsyncSession,
    event: Event,
    payload: RegisterEventRequest,
) -> tuple[list[_PreparedSelection], list[_CapacityReservationDraft], int, int]:
    requested = payload.option_selections
    if event.registration_mode == PAID_REGISTRATION_MODE and not requested:
        raise _validation_error(
            "Select at least one participation option",
            code="participation_option_required",
        )
    if not requested:
        return [], [], payload.seats_count, payload.seats_count

    option_ids = [selection.option_id for selection in requested]
    if len(set(option_ids)) != len(option_ids):
        raise _validation_error("Duplicate participation option selection")

    option_rows = list(
        await session.scalars(
            select(EventParticipationOption)
            .where(EventParticipationOption.id.in_(option_ids))
            .order_by(EventParticipationOption.id)
            .with_for_update(),
        ),
    )
    options_by_id = {option.id: option for option in option_rows}

    prepared: list[_PreparedSelection] = []
    capacity_option_ids: list[UUID] = []
    registration_seats_count = 0
    has_non_donation_selection = False
    selected_currencies: set[str] = set()

    for selection in requested:
        option = options_by_id.get(selection.option_id)
        if option is None or option.event_id != event.id:
            raise _validation_error("Participation option not found")
        if not option.is_active:
            raise _validation_error("Participation option is inactive")
        if not option.allow_quantity and selection.quantity != 1:
            raise _validation_error(
                "Quantity is not allowed for this participation option",
            )
        if (
            selection.quantity < option.min_quantity
            or selection.quantity > option.max_quantity
        ):
            raise _validation_error(
                "Quantity is outside the allowed range for this option",
            )
        if (
            event.registration_mode == FREE_REGISTRATION_MODE
            and not option.is_donation
            and option.price_amount > 0
        ):
            raise _validation_error(
                "Paid participation options require paid registration",
            )

        selected_currencies.add(option.price_currency)
        seats_count = (
            selection.quantity
            if option.counts_toward_capacity and not option.is_donation
            else 0
        )
        if option.seat_limit is not None and seats_count > option.seat_limit:
            raise _capacity_unavailable("Participation option seat limit exceeded")
        if not option.is_donation:
            has_non_donation_selection = True
        if seats_count > 0:
            capacity_option_ids.append(option.id)

        registration_seats_count += seats_count
        prepared.append(
            _PreparedSelection(
                option=option,
                quantity=selection.quantity,
                seats_count=seats_count,
            ),
        )

    if len(selected_currencies) > 1:
        raise _validation_error(
            "Selected participation options must use one currency",
        )

    if event.registration_mode == PAID_REGISTRATION_MODE:
        if not has_non_donation_selection:
            raise _validation_error(
                "Select at least one non-donation participation option",
                code="participation_option_required",
            )
        if registration_seats_count <= 0:
            raise _validation_error(
                "Select at least one option that reserves a seat",
                code="participation_option_required",
            )
    elif registration_seats_count <= 0:
        registration_seats_count = payload.seats_count

    mappings = await _load_option_capacity_mappings(
        session,
        event.id,
        capacity_option_ids,
    )
    reservation_drafts: list[_CapacityReservationDraft] = []
    legacy_seats_count = 0
    topologized: list[_PreparedSelection] = []
    for selection in prepared:
        if selection.seats_count <= 0:
            # A selection that reserves no seat has no capacity topology.
            topologized.append(replace(selection, capacity_topology=()))
            continue

        option_mappings = mappings.get(selection.option.id, [])
        if not option_mappings:
            # The option reserves seats but was never mapped to a
            # capacity unit. The empty topology is the durable proof of
            # that legacy hold.
            legacy_seats_count += selection.seats_count
            topologized.append(replace(selection, capacity_topology=()))
            continue

        topologized.append(
            replace(
                selection,
                capacity_topology=tuple(
                    (capacity_unit.id, seats_per_quantity)
                    for capacity_unit, seats_per_quantity in option_mappings
                ),
            ),
        )
        for capacity_unit, seats_per_quantity in option_mappings:
            reservation_drafts.append(
                _CapacityReservationDraft(
                    capacity_unit=capacity_unit,
                    option=selection.option,
                    quantity=selection.quantity,
                    seats_per_quantity=seats_per_quantity,
                    seats_count=selection.quantity * seats_per_quantity,
                ),
            )

    if not reservation_drafts and legacy_seats_count == 0:
        legacy_seats_count = payload.seats_count

    return (
        topologized,
        reservation_drafts,
        registration_seats_count,
        legacy_seats_count,
    )


async def preflight_registration(
    session: AsyncSession,
    event_id: UUID,
    payload: RegisterEventRequest,
    *,
    member_community_ids: Sequence[UUID] = (),
    free_only: bool = False,
) -> RegistrationPreflight:
    """Validate registration inputs without creating or reserving anything."""
    event = await _lock_visible_event(session, event_id, member_community_ids)
    if event.registration_mode not in INTERNAL_REGISTRATION_MODES:
        raise _state_conflict("Registration is not available")
    if free_only and event.registration_mode != FREE_REGISTRATION_MODE:
        raise _state_conflict("Registration is not available")

    has_occurrences = await _event_has_occurrences(session, event.id)
    if _requires_occurrence(event, payload, has_occurrences=has_occurrences):
        raise _validation_error("occurrence_id is required for this event")
    occurrence = await _lock_occurrence(session, event, payload.occurrence_id)
    prepared, _, seats_count, _ = await _prepare_options(session, event, payload)

    if free_only and any(
        selection.option.is_donation or selection.option.price_amount > 0
        for selection in prepared
    ):
        raise _validation_error("Participation option is not available")
    if payload.option_selections and payload.seats_count != seats_count:
        raise _validation_error("seats_count does not match selected options")

    return RegistrationPreflight(
        event=event,
        occurrence=occurrence,
        seats_count=seats_count,
    )


def _effective_capacity(
    event: Event,
    occurrence: EventOccurrence | None,
    capacity_unit: EventCapacityUnit | None = None,
) -> int | None:
    if capacity_unit is not None and capacity_unit.capacity is not None:
        return capacity_unit.capacity
    if occurrence is not None and occurrence.capacity is not None:
        return occurrence.capacity
    return event.capacity


async def _taken_capacity_unit_seats(
    session: AsyncSession,
    *,
    event_id: UUID,
    occurrence_id: UUID | None,
    capacity_unit_id: UUID,
    exclude_registration_id: UUID | None = None,
) -> int:
    conditions = [
        EventRegistrationCapacityReservation.event_id == event_id,
        EventRegistrationCapacityReservation.capacity_unit_id == capacity_unit_id,
        occurrence_match(
            EventRegistrationCapacityReservation.occurrence_id,
            occurrence_id,
        ),
        EventRegistration.status.in_(CAPACITY_REGISTRATION_STATUSES),
    ]
    if exclude_registration_id is not None:
        conditions.append(EventRegistration.id != exclude_registration_id)
    taken = await session.scalar(
        select(
            func.coalesce(
                func.sum(EventRegistrationCapacityReservation.seats_count),
                0,
            ),
        )
        .join(
            EventRegistration,
            EventRegistration.id
            == EventRegistrationCapacityReservation.registration_id,
        )
        .where(*conditions),
    )
    return int(taken or 0)


async def _taken_legacy_seats(
    session: AsyncSession,
    *,
    event_id: UUID,
    occurrence_id: UUID | None,
    exclude_registration_id: UUID | None = None,
) -> int:
    conditions = [
        EventRegistration.event_id == event_id,
        occurrence_match(EventRegistration.occurrence_id, occurrence_id),
        EventRegistration.status.in_(LEGACY_CAPACITY_STATUSES),
    ]
    if exclude_registration_id is not None:
        conditions.append(EventRegistration.id != exclude_registration_id)
    taken = await session.scalar(
        select(func.coalesce(func.sum(EventRegistration.seats_count), 0)).where(
            *conditions,
        ),
    )
    return int(taken or 0)


async def _enforce_capacity(
    session: AsyncSession,
    *,
    event: Event,
    occurrence: EventOccurrence | None,
    reservation_drafts: Sequence[_CapacityReservationDraft],
    legacy_seats_count: int,
) -> None:
    occurrence_id = occurrence.id if occurrence is not None else None
    requested_by_unit: dict[UUID, int] = defaultdict(int)
    unit_by_id: dict[UUID, EventCapacityUnit] = {}
    for draft in reservation_drafts:
        requested_by_unit[draft.capacity_unit.id] += draft.seats_count
        unit_by_id[draft.capacity_unit.id] = draft.capacity_unit

    for capacity_unit_id in sorted(requested_by_unit):
        capacity_unit = unit_by_id[capacity_unit_id]
        capacity = _effective_capacity(event, occurrence, capacity_unit)
        if capacity is None:
            continue

        taken = await _taken_capacity_unit_seats(
            session,
            event_id=event.id,
            occurrence_id=occurrence_id,
            capacity_unit_id=capacity_unit_id,
        )
        if taken + requested_by_unit[capacity_unit_id] > capacity:
            raise _capacity_unavailable("No seats available for this capacity unit")

    if legacy_seats_count <= 0:
        return

    capacity = _effective_capacity(event, occurrence)
    if capacity is None:
        return

    taken = await _taken_legacy_seats(
        session,
        event_id=event.id,
        occurrence_id=occurrence_id,
    )
    if taken + legacy_seats_count > capacity:
        raise _capacity_unavailable("No seats available for this event")


def _initial_payment_status(event: Event) -> str:
    if event.registration_mode == PAID_REGISTRATION_MODE:
        return "pending"
    return "not_required"


def confirm_registration(
    registration: EventRegistration,
    *,
    now: datetime | None = None,
) -> bool:
    """Confirm a pending registration once and report whether it changed."""
    if registration.status != "pending":
        return False

    registration.status = "confirmed"
    registration.confirmed_at = now if now is not None else _now()
    return True


def _capacity_topology_snapshot(
    selection: _PreparedSelection,
) -> list[dict[str, object]] | None:
    """Return the durable capacity topology of one prepared selection.

    The snapshot is the evidence of the capacity hold of the selection:
    the capacity units that the option reserved and the seats that every
    unit holds per quantity. An empty list proves a legacy hold, an
    option that reserves seats but was never mapped to a capacity unit.
    A selection that reserves no seat has no topology at all.

    Only a capacity counting, non-donation selection can own a topology,
    so a donation and a selection without a seat never carry one.
    """
    option = selection.option
    if selection.seats_count <= 0:
        return None
    if not option.counts_toward_capacity or option.is_donation:
        return None
    return [
        {
            "capacity_unit_id": str(capacity_unit_id),
            "seats_per_quantity": seats_per_quantity,
        }
        for capacity_unit_id, seats_per_quantity in selection.capacity_topology
    ]


async def _create_registration(
    session: AsyncSession,
    *,
    current_user: AppUser,
    source_channel: str = "mobile",
    event: Event,
    occurrence: EventOccurrence | None,
    payload: RegisterEventRequest,
    prepared_selections: Sequence[_PreparedSelection],
    reservation_drafts: Sequence[_CapacityReservationDraft],
    seats_count: int,
    confirm: bool = True,
) -> EventRegistration:
    now = _now()
    registration = EventRegistration(
        event_id=event.id,
        occurrence_id=occurrence.id if occurrence is not None else None,
        user_id=current_user.id,
        status="pending",
        source_channel=source_channel,
        seats_count=seats_count,
        guest_names=payload.guest_names,
        comment=payload.comment,
        registered_at=now,
        confirmed_at=None,
        cancelled_at=None,
        payment_status=_initial_payment_status(event),
        payment_id=None,
    )
    # The payment-required flow creates a pending registration and keeps
    # the confirmation for the separately approved confirmation contract.
    # The default keeps the canonical behaviour of this service.
    if confirm:
        confirm_registration(registration, now=now)
    session.add(registration)
    await session.flush()

    for selection in prepared_selections:
        option = selection.option
        session.add(
            EventRegistrationOptionSelection(
                registration_id=registration.id,
                option_id=option.id,
                title_snapshot=option.title,
                description_snapshot=option.description,
                option_type_snapshot=option.option_type,
                quantity=selection.quantity,
                unit_price_amount=option.price_amount,
                total_amount=option.price_amount * selection.quantity,
                currency=option.price_currency,
                counts_toward_capacity=(
                    False if option.is_donation else option.counts_toward_capacity
                ),
                seats_count=selection.seats_count,
                is_donation=option.is_donation,
                capacity_topology_snapshot=_capacity_topology_snapshot(selection),
            ),
        )

    for draft in reservation_drafts:
        session.add(
            EventRegistrationCapacityReservation(
                registration_id=registration.id,
                event_id=event.id,
                occurrence_id=occurrence.id if occurrence is not None else None,
                capacity_unit_id=draft.capacity_unit.id,
                option_id=draft.option.id,
                capacity_unit_key_snapshot=draft.capacity_unit.key,
                capacity_unit_title_snapshot=draft.capacity_unit.title,
                option_title_snapshot=draft.option.title,
                quantity=draft.quantity,
                seats_per_quantity=draft.seats_per_quantity,
                seats_count=draft.seats_count,
            ),
        )

    await session.flush()
    return registration


def _to_registration_response(
    registration: EventRegistration,
    event: Event,
    occurrence: EventOccurrence | None,
    selected_options: Sequence[EventRegistrationOptionSelection],
    capacity_reservations: Sequence[EventRegistrationCapacityReservation],
) -> EventRegistrationResponse:
    total_amount = (
        sum(option.total_amount for option in selected_options)
        if selected_options
        else None
    )
    total_currency = (
        selected_options[0].currency
        if selected_options
        else (event.price_currency if total_amount is not None else None)
    )

    return EventRegistrationResponse(
        id=registration.id,
        event_id=registration.event_id,
        occurrence_id=registration.occurrence_id,
        user_id=registration.user_id,
        status=registration.status,
        seats_count=registration.seats_count,
        guest_names=registration.guest_names,
        comment=registration.comment,
        registered_at=registration.registered_at,
        confirmed_at=registration.confirmed_at,
        cancelled_at=registration.cancelled_at,
        payment_status=registration.payment_status,
        payment_id=registration.payment_id,
        created_at=registration.created_at,
        updated_at=registration.updated_at,
        event=EventResponse.model_validate(event),
        occurrence=(
            EventOccurrenceResponse.model_validate(occurrence)
            if occurrence is not None
            else None
        ),
        selected_options=[
            RegistrationSelectedOptionResponse.model_validate(option)
            for option in selected_options
        ],
        capacity_reservations=[
            RegistrationCapacityReservationResponse.model_validate(reservation)
            for reservation in capacity_reservations
        ],
        total_amount=total_amount,
        total_currency=total_currency,
    )


async def _fetch_registration_responses(
    session: AsyncSession,
    *,
    user_id: UUID,
    member_community_ids: Sequence[UUID],
    registration_ids: Sequence[UUID] | None = None,
) -> list[EventRegistrationResponse]:
    query = (
        select(EventRegistration, Event, EventOccurrence)
        .join(Event, Event.id == EventRegistration.event_id)
        .outerjoin(EventOccurrence, EventOccurrence.id == EventRegistration.occurrence_id)
        .where(
            EventRegistration.user_id == user_id,
            _visible_event_filter(member_community_ids),
        )
        .order_by(
            EventRegistration.registered_at.desc(),
            EventRegistration.created_at.desc(),
            EventRegistration.id.desc(),
        )
    )
    if registration_ids is not None:
        query = query.where(EventRegistration.id.in_(list(registration_ids)))

    rows = (await session.execute(query)).all()
    if not rows:
        return []

    ordered_registration_ids = [registration.id for registration, _, _ in rows]
    selected_options = list(
        await session.scalars(
            select(EventRegistrationOptionSelection)
            .where(
                EventRegistrationOptionSelection.registration_id.in_(
                    ordered_registration_ids,
                ),
            )
            .order_by(
                EventRegistrationOptionSelection.created_at,
                EventRegistrationOptionSelection.id,
            ),
        ),
    )
    capacity_reservations = list(
        await session.scalars(
            select(EventRegistrationCapacityReservation)
            .where(
                EventRegistrationCapacityReservation.registration_id.in_(
                    ordered_registration_ids,
                ),
            )
            .order_by(
                EventRegistrationCapacityReservation.created_at,
                EventRegistrationCapacityReservation.id,
            ),
        ),
    )

    options_by_registration: dict[
        UUID,
        list[EventRegistrationOptionSelection],
    ] = defaultdict(list)
    for option in selected_options:
        options_by_registration[option.registration_id].append(option)

    reservations_by_registration: dict[
        UUID,
        list[EventRegistrationCapacityReservation],
    ] = defaultdict(list)
    for reservation in capacity_reservations:
        reservations_by_registration[reservation.registration_id].append(reservation)

    return [
        _to_registration_response(
            registration,
            event,
            occurrence,
            options_by_registration[registration.id],
            reservations_by_registration[registration.id],
        )
        for registration, event, occurrence in rows
    ]


async def _fetch_registration_response(
    session: AsyncSession,
    *,
    user_id: UUID,
    member_community_ids: Sequence[UUID],
    registration_id: UUID,
) -> EventRegistrationResponse:
    registrations = await _fetch_registration_responses(
        session,
        user_id=user_id,
        member_community_ids=member_community_ids,
        registration_ids=[registration_id],
    )
    if not registrations:
        raise _not_found()
    return registrations[0]


async def list_current_user_registrations(
    session: AsyncSession,
    current_user: AppUser,
) -> list[EventRegistrationResponse]:
    member_community_ids = await events_service.resolve_member_community_ids(
        session,
        current_user,
    )
    return await _fetch_registration_responses(
        session,
        user_id=current_user.id,
        member_community_ids=member_community_ids,
    )


async def register_current_user_for_event(
    session: AsyncSession,
    current_user: AppUser,
    event_id: UUID,
    payload: RegisterEventRequest,
) -> EventRegistrationResponse:
    member_community_ids = await events_service.resolve_member_community_ids(
        session,
        current_user,
    )

    async with _transaction_scope(session):
        if payload.guest_names:
            raise _error(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                "guest_personal_data_not_supported",
                "Guest personal data is not supported for account registration",
            )
        await account_consent_service.require_current_account_consent(
            session,
            current_user=current_user,
        )
        write_result = await register_user_for_event(
            session,
            user=current_user,
            event_id=event_id,
            payload=payload,
            source_channel="mobile",
            member_community_ids=member_community_ids,
        )
        return await _fetch_registration_response(
            session,
            user_id=current_user.id,
            member_community_ids=member_community_ids,
            registration_id=write_result.registration.id,
        )


async def register_user_for_event(
    session: AsyncSession,
    *,
    user: AppUser,
    event_id: UUID,
    payload: RegisterEventRequest,
    source_channel: str,
    member_community_ids: Sequence[UUID] = (),
    allow_closed_registration: bool = False,
    confirm_registration_immediately: bool = True,
) -> RegistrationWriteResult:
    """Create or return a registration inside the caller's transaction.

    The confirmation flag keeps the canonical behaviour: the registration is
    confirmed as part of its creation. The payment-required flow creates a
    pending registration instead and leaves the confirmation to the
    separately approved confirmation contract.
    """
    if source_channel not in {"mobile", "public_web", "admin"}:
        raise ValueError("unsupported registration source channel")

    event = await _lock_visible_event(session, event_id, member_community_ids)
    if event.registration_mode not in INTERNAL_REGISTRATION_MODES:
        raise _validation_error(
            "Internal registration is not available for this event",
        )

    has_occurrences = await _event_has_occurrences(session, event.id)
    if _requires_occurrence(event, payload, has_occurrences=has_occurrences):
        raise _validation_error("occurrence_id is required for this event")

    occurrence = await _lock_occurrence(
        session,
        event,
        payload.occurrence_id,
        allow_closed_registration=allow_closed_registration,
    )
    prepared_selections, reservation_drafts, seats_count, legacy_seats_count = (
        await _prepare_options(session, event, payload)
    )
    existing_registration = await _classify_free_duplicate(
        session,
        event=event,
        occurrence=occurrence,
        user=user,
        submitted_selections=prepared_selections,
        seats_count=seats_count,
    )
    if existing_registration is not None:
        return RegistrationWriteResult(registration=existing_registration, created=False)

    await _enforce_capacity(
        session,
        event=event,
        occurrence=occurrence,
        reservation_drafts=reservation_drafts,
        legacy_seats_count=legacy_seats_count,
    )

    registration = await _create_registration(
        session,
        current_user=user,
        source_channel=source_channel,
        event=event,
        occurrence=occurrence,
        payload=payload,
        prepared_selections=prepared_selections,
        reservation_drafts=reservation_drafts,
        seats_count=seats_count,
        confirm=confirm_registration_immediately,
    )
    return RegistrationWriteResult(registration=registration, created=True)


def _price_snapshot_of(
    selections: Sequence[RegistrationSelectionSnapshot],
) -> RegistrationPriceSnapshot:
    """Return the price snapshot of the given selection snapshots."""
    stored = tuple(selections)
    return RegistrationPriceSnapshot(
        selections=stored,
        amount_rubles=sum(selection.total_amount for selection in stored),
        currency=stored[0].currency if stored else None,
    )


async def load_registration_price_snapshot(
    session: AsyncSession,
    registration: EventRegistration,
) -> RegistrationPriceSnapshot:
    """Load the persisted price snapshot of a registration.

    The snapshot is the trusted source of a payable amount: it holds the
    price that was stored with the registration, never a price that a
    client supplied. The amounts are exact integer rubles, so a caller can
    convert them to integer kopecks without floating point arithmetic.
    """
    rows = list(
        await session.scalars(
            select(EventRegistrationOptionSelection)
            .where(EventRegistrationOptionSelection.registration_id == registration.id)
            .order_by(EventRegistrationOptionSelection.id),
        ),
    )
    return _price_snapshot_of(
        tuple(
            RegistrationSelectionSnapshot(
                option_id=row.option_id,
                quantity=row.quantity,
                unit_price_amount=row.unit_price_amount,
                total_amount=row.total_amount,
                currency=row.currency,
                is_donation=row.is_donation,
            )
            for row in rows
        )
    )


class RegistrationScopeError(RuntimeError):
    """A registration scope could not be locked.

    The error never carries a database statement, a database parameter or
    personal information. It is raised when the event, the occurrence or
    the registration of a scope does not exist anymore.
    """


@dataclass(frozen=True)
class RegistrationScope:
    """The locked event, participant, occurrence and registration.

    The scope carries the canonical lock order of the registration writers:
    the event, then the participant, then the occurrence, then the
    registration.
    """

    event: Event
    participant: AppUser
    occurrence: EventOccurrence | None
    registration: EventRegistration


@dataclass(frozen=True)
class RegistrationCapacityReservationEvidence:
    """The durable evidence of one capacity reservation row."""

    event_id: UUID
    occurrence_id: UUID | None
    capacity_unit_id: UUID
    option_id: UUID | None
    quantity: int
    seats_per_quantity: int
    seats_count: int


@dataclass(frozen=True)
class RegistrationCapacityTopologyEntry:
    """One capacity unit of the durable hold topology of a selection.

    The entry names the capacity unit that the option reserved and the
    seats that the unit holds per quantity. It is the durable evidence
    of a mapped hold, because it was stored with the selection at the
    moment the hold was written.
    """

    capacity_unit_id: UUID
    seats_per_quantity: int


@dataclass(frozen=True)
class RegistrationCapacityEvidence:
    """The durable capacity evidence of one registration.

    Not every registration owns an explicit capacity reservation row: the
    canonical legacy fallback counts the seats of the registration itself.
    The evidence therefore carries the reservation rows and the seat count
    of the registration.
    """

    reservations: tuple[RegistrationCapacityReservationEvidence, ...]
    seats_count: int


@dataclass(frozen=True)
class RegistrationSelectionEvidence:
    """The durable evidence of one participation option selection.

    The evidence carries the persisted price of the selection and the
    durable hold topology of the selection. The topology is the only
    proof of the capacity hold of the selection: the current capacity
    mappings of an option are mutable and therefore never prove what a
    hold looked like when it was written.
    """

    option_id: UUID | None
    quantity: int
    seats_count: int
    is_donation: bool
    counts_toward_capacity: bool
    unit_price_amount: int
    total_amount: int
    currency: str
    #: The durable hold topology of the selection. A missing topology is
    #: an unknown topology, an empty topology is a proven legacy hold and
    #: a non-empty topology is a proven mapped hold.
    capacity_topology: tuple[RegistrationCapacityTopologyEntry, ...] | None


class RegistrationCapacityTopologyError(RuntimeError):
    """The stored hold topology of a selection is malformed.

    The error never carries the stored value, a database statement, a
    database parameter or personal information. A malformed topology is
    never repaired and never reconstructed from the current capacity
    mappings: the hold that it describes cannot be proven.
    """


#: The canonical identifier format of a capacity unit.
_CANONICAL_CAPACITY_UNIT_ID_PATTERN: Final = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)


def parse_capacity_topology_snapshot(
    value: object,
) -> tuple[RegistrationCapacityTopologyEntry, ...] | None:
    """Return the parsed hold topology of one selection.

    The topology is the durable evidence of the capacity hold of the
    selection. Its three states are:

    * a missing topology - the selection owns no topology. The selection
      reserves no seat, so no capacity unit applies to it, or the row was
      written before the topology existed and therefore never proves a
      hold.
    * an empty topology - the selection reserves seats, but its option was
      never mapped to a capacity unit. This is a proven legacy hold.
    * a non-empty topology - the capacity units that the option reserved
      and the seats that every unit holds per quantity.

    A malformed topology is refused: a value that is not an array, an
    entry that is not an object, an unexpected key, a missing key, an
    identifier that is not a canonical UUID, a seat count that is not a
    positive integer and a capacity unit that is stored twice are all
    refused. The topology is never reconstructed from the current
    capacity mappings.
    """
    if value is None:
        return None
    if not isinstance(value, list):
        raise RegistrationCapacityTopologyError(
            "the hold topology of a selection is not an array"
        )

    entries: list[RegistrationCapacityTopologyEntry] = []
    seen_unit_ids: set[UUID] = set()
    for item in value:
        if not isinstance(item, dict):
            raise RegistrationCapacityTopologyError(
                "the hold topology of a selection is not an array of objects"
            )
        if set(item) != {"capacity_unit_id", "seats_per_quantity"}:
            raise RegistrationCapacityTopologyError(
                "the hold topology of a selection has an unexpected shape"
            )
        unit_id = item["capacity_unit_id"]
        if not isinstance(unit_id, str) or not _CANONICAL_CAPACITY_UNIT_ID_PATTERN.fullmatch(
            unit_id
        ):
            raise RegistrationCapacityTopologyError(
                "the capacity unit of the hold topology is not a canonical identifier"
            )
        seats_per_quantity = item["seats_per_quantity"]
        if (
            isinstance(seats_per_quantity, bool)
            or not isinstance(seats_per_quantity, int)
            or seats_per_quantity < 1
        ):
            raise RegistrationCapacityTopologyError(
                "the seats of the hold topology are not a positive integer"
            )
        capacity_unit_id = UUID(unit_id)
        if capacity_unit_id in seen_unit_ids:
            raise RegistrationCapacityTopologyError(
                "the capacity unit of the hold topology is stored twice"
            )
        seen_unit_ids.add(capacity_unit_id)
        entries.append(
            RegistrationCapacityTopologyEntry(
                capacity_unit_id=capacity_unit_id,
                seats_per_quantity=seats_per_quantity,
            )
        )
    return tuple(entries)


def registration_price_snapshot(
    selections: Sequence[RegistrationSelectionEvidence],
) -> RegistrationPriceSnapshot:
    """Return the price snapshot of locked selection evidence.

    The snapshot is derived from the locked evidence of the selections, so
    the payable amount of a registration and the capacity hold of the
    same registration are proven by the same read.
    """
    snapshot_selections = tuple(
        RegistrationSelectionSnapshot(
            option_id=selection.option_id,
            quantity=selection.quantity,
            unit_price_amount=selection.unit_price_amount,
            total_amount=selection.total_amount,
            currency=selection.currency,
            is_donation=selection.is_donation,
        )
        for selection in selections
    )
    return _price_snapshot_of(snapshot_selections)


async def lock_registration_scope(
    session: AsyncSession,
    *,
    registration_id: UUID,
) -> RegistrationScope:
    """Lock the event, the participant, the occurrence and the registration.

    The lock order is the canonical order of the registration writers: the
    event, then the participant, then the occurrence, then the
    registration. The participant is locked before the registration,
    because the privacy erasure locks the participant before the
    registrations of that participant, so the two flows serialize instead
    of contradicting each other.

    The registration is read without a lock first to discover the scope of
    the registration, and every row is re-read under its own lock, so the
    authoritative values are the validated ones. The scope is revalidated
    after the registration is locked: a registration whose scope changed
    while it was locked is never confirmed.
    """
    discovered = await session.scalar(
        select(EventRegistration).where(EventRegistration.id == registration_id),
    )
    if discovered is None:
        raise RegistrationScopeError("the registration does not exist")

    event = await session.scalar(
        select(Event)
        .where(Event.id == discovered.event_id)
        .with_for_update()
        .execution_options(populate_existing=True),
    )
    if event is None:
        raise RegistrationScopeError("the event of the registration does not exist")

    participant = await session.scalar(
        select(AppUser)
        .where(AppUser.id == discovered.user_id)
        .with_for_update()
        .execution_options(populate_existing=True),
    )
    if participant is None:
        raise RegistrationScopeError(
            "the participant of the registration does not exist"
        )

    occurrence: EventOccurrence | None = None
    if discovered.occurrence_id is not None:
        occurrence = await session.scalar(
            select(EventOccurrence)
            .where(
                EventOccurrence.id == discovered.occurrence_id,
                EventOccurrence.event_id == event.id,
            )
            .with_for_update()
            .execution_options(populate_existing=True),
        )
        if occurrence is None:
            raise RegistrationScopeError(
                "the occurrence of the registration does not exist"
            )

    registration = await session.scalar(
        select(EventRegistration)
        .where(EventRegistration.id == registration_id)
        .with_for_update()
        .execution_options(populate_existing=True),
    )
    if registration is None:
        raise RegistrationScopeError("the registration does not exist")

    if (
        registration.event_id != event.id
        or registration.user_id != participant.id
        or registration.occurrence_id
        != (occurrence.id if occurrence is not None else None)
    ):
        raise RegistrationScopeError(
            "the scope of the registration changed while it was locked"
        )

    return RegistrationScope(
        event=event,
        participant=participant,
        occurrence=occurrence,
        registration=registration,
    )


async def load_registration_capacity_evidence(
    session: AsyncSession,
    *,
    registration: EventRegistration,
) -> RegistrationCapacityEvidence:
    """Load and lock the durable capacity evidence of one registration.

    The reservation rows are locked, so a concurrent release of a hold
    cannot pass the validation of a reader of the same hold.
    """
    rows = list(
        await session.scalars(
            select(EventRegistrationCapacityReservation)
            .where(
                EventRegistrationCapacityReservation.registration_id == registration.id,
            )
            .order_by(EventRegistrationCapacityReservation.id)
            .with_for_update()
            .execution_options(populate_existing=True),
        ),
    )
    return RegistrationCapacityEvidence(
        reservations=tuple(
            RegistrationCapacityReservationEvidence(
                event_id=row.event_id,
                occurrence_id=row.occurrence_id,
                capacity_unit_id=row.capacity_unit_id,
                option_id=row.option_id,
                quantity=row.quantity,
                seats_per_quantity=row.seats_per_quantity,
                seats_count=row.seats_count,
            )
            for row in rows
        ),
        seats_count=registration.seats_count,
    )


async def load_registration_selection_evidence(
    session: AsyncSession,
    *,
    registration: EventRegistration,
) -> tuple[RegistrationSelectionEvidence, ...]:
    """Load and lock the durable participation option selections.

    The selections are the original participation of a registration. They
    are the trusted comparison for the capacity reservations of the same
    registration.

    The selections are locked and read again under their own lock, so the
    price snapshot and the hold topology of the same registration are
    proven by one consistent read. A concurrent release of a hold cannot
    pass the validation of a reader of the same hold.

    The stored hold topology of a selection is parsed strictly. A
    malformed topology raises a topology error, because a hold that
    cannot be read cannot be proven.
    """
    rows = list(
        await session.scalars(
            select(EventRegistrationOptionSelection)
            .where(
                EventRegistrationOptionSelection.registration_id == registration.id,
            )
            .order_by(EventRegistrationOptionSelection.id)
            .with_for_update()
            .execution_options(populate_existing=True),
        ),
    )
    return tuple(
        RegistrationSelectionEvidence(
            option_id=row.option_id,
            quantity=row.quantity,
            seats_count=row.seats_count,
            is_donation=row.is_donation,
            counts_toward_capacity=row.counts_toward_capacity,
            unit_price_amount=row.unit_price_amount,
            total_amount=row.total_amount,
            currency=row.currency,
            capacity_topology=parse_capacity_topology_snapshot(
                row.capacity_topology_snapshot,
            ),
        )
        for row in rows
    )


async def count_taken_capacity_unit_seats(
    session: AsyncSession,
    *,
    event_id: UUID,
    occurrence_id: UUID | None,
    capacity_unit_id: UUID,
    exclude_registration_id: UUID | None = None,
) -> int:
    """Return the seats the canonical capacity system counts for one unit.

    The optional exclusion removes one registration from the count, so a
    caller can prove that a hold is counted exactly once.
    """
    return await _taken_capacity_unit_seats(
        session,
        event_id=event_id,
        occurrence_id=occurrence_id,
        capacity_unit_id=capacity_unit_id,
        exclude_registration_id=exclude_registration_id,
    )


async def count_taken_legacy_seats(
    session: AsyncSession,
    *,
    event_id: UUID,
    occurrence_id: UUID | None,
    exclude_registration_id: UUID | None = None,
) -> int:
    """Return the seats the canonical legacy capacity fallback counts."""
    return await _taken_legacy_seats(
        session,
        event_id=event_id,
        occurrence_id=occurrence_id,
        exclude_registration_id=exclude_registration_id,
    )


def effective_capacity(
    event: Event,
    occurrence: EventOccurrence | None,
    capacity_unit: EventCapacityUnit | None = None,
) -> int | None:
    """Return the canonical capacity limit of an event, occurrence or unit."""
    return _effective_capacity(event, occurrence, capacity_unit)


async def cancel_future_free_registrations_for_erasure(
    session: AsyncSession,
    *,
    user_id: UUID,
    now: datetime,
) -> int:
    """Cancel cancellable future free registrations in the caller transaction."""
    registrations = list(
        await session.scalars(
            select(EventRegistration)
            .join(Event, Event.id == EventRegistration.event_id)
            .outerjoin(
                EventOccurrence,
                EventOccurrence.id == EventRegistration.occurrence_id,
            )
            .where(
                EventRegistration.user_id == user_id,
                EventRegistration.status.in_(CANCELLABLE_REGISTRATION_STATUSES),
                Event.registration_mode == FREE_REGISTRATION_MODE,
                func.coalesce(EventOccurrence.starts_at, Event.starts_at) > now,
            )
            .order_by(EventRegistration.id)
            .with_for_update(of=EventRegistration),
        ),
    )
    for registration in registrations:
        registration.status = "cancelled"
        registration.cancelled_at = now
        registration.updated_at = now
    await session.flush()
    return len(registrations)


async def cancel_current_user_registration(
    session: AsyncSession,
    current_user: AppUser,
    registration_id: UUID,
) -> EventRegistrationResponse:
    member_community_ids = await events_service.resolve_member_community_ids(
        session,
        current_user,
    )

    async with _transaction_scope(session):
        registration = await session.scalar(
            select(EventRegistration).where(
                EventRegistration.id == registration_id,
                EventRegistration.user_id == current_user.id,
            ),
        )
        if registration is None:
            raise _not_found()

        await _lock_visible_event(session, registration.event_id, member_community_ids)

        registration = await session.scalar(
            select(EventRegistration)
            .where(
                EventRegistration.id == registration_id,
                EventRegistration.user_id == current_user.id,
            )
            .with_for_update(),
        )
        if registration is None:
            raise _not_found()

        if registration.status == "cancelled":
            return await _fetch_registration_response(
                session,
                user_id=current_user.id,
                member_community_ids=member_community_ids,
                registration_id=registration.id,
            )
        if registration.status not in CANCELLABLE_REGISTRATION_STATUSES:
            raise _state_conflict("Registration cannot be cancelled")

        now = _now()
        registration.status = "cancelled"
        registration.cancelled_at = now
        registration.updated_at = now
        await session.flush()

        return await _fetch_registration_response(
            session,
            user_id=current_user.id,
            member_community_ids=member_community_ids,
            registration_id=registration.id,
        )
