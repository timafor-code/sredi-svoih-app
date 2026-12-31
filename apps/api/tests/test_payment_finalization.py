"""Tests for the isolated registration finalization.

The finalization service is a backend-only slice: it is not reachable from
any runtime flow. The tests therefore exercise it directly against the
disposable test database. No real provider endpoint is contacted, no real
credential is used, no email is sent and no customer-facing state is
changed outside the disposable test database.

Every test proves one part of the fail-closed contract: a disabled service
never touches the database, a successful payment alone never confirms a
registration, a broken capacity hold never confirms a registration, an
exceptional payment never repairs a registration, a repeated finalization
never changes a confirmation and a bounded recovery never starves the
records behind a blocked one.
"""

from __future__ import annotations

import ast
import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import SQLAlchemyError

from app.db.models.core import (
    AppUser,
    Community,
    Event,
    EventCapacityUnit,
    EventCategory,
    EventOccurrence,
    EventParticipationOption,
    EventParticipationOptionCapacityUnit,
    EventRegistration,
    EventRegistrationCapacityReservation,
    EventRegistrationOptionSelection,
)
from app.db.models.payments import (
    LEDGER_CURRENCY,
    RETURN_TARGET_KINDS,
    RETURN_TARGET_VERSION,
    PaymentAttempt,
    PaymentRefundOperation,
)
from app.db.session import AsyncSessionLocal, engine
from app.services import payment_finalization as finalization_module
from app.services.payment_finalization import (
    DISPOSITION_ALREADY_FINALIZED,
    DISPOSITION_CONFLICT,
    DISPOSITION_FINALIZED,
    DISPOSITION_REJECTED,
    DISPOSITION_UNSAFE,
    REASON_AMOUNT_MISMATCH,
    REASON_CONFLICTING_OPERATION,
    REASON_DUPLICATE,
    REASON_FOREIGN_SCOPE,
    REASON_HOLD_INCONSISTENT,
    REASON_IDENTITY_CONFLICT,
    REASON_LEGACY_PAYMENT_STATE,
    REASON_PAYMENT_MISSING,
    REASON_PERSISTENCE_FAILED,
    REASON_UNSAFE_REGISTRATION,
    REASON_UNSUBMITTED_OPERATION,
    REASON_UNSUPPORTED_STATE,
    FinalizationConflictError,
    FinalizationDisabledError,
    FinalizationPersistenceError,
    FinalizationStateError,
    PaymentFinalizationService,
)
from app.services.yookassa import (
    YOOKASSA_PROVIDER_NAME,
    operation_id_for_idempotency_key,
)

import unittest

_MERCHANT_ID = "shop-123456"
_OTHER_MERCHANT_ID = "shop-654321"
_OTHER_PROVIDER = "other"
_PROVIDER_PAYMENT_ID = "pay-abc-123"
_PRICE_RUBLES = 500
_AMOUNT_KOPECKS = _PRICE_RUBLES * 100
_RETURN_TARGET_PATH = "/web/registration/payment-return"
_RETURN_URL_DIGEST = "a" * 64
#: A marker that only ever exists inside a database failure. A sanitized
#: finalization error must not retain it.
_DB_FAILURE_MARKER = "PAYMENT-FINALIZATION-PARAMETER-MARKER"

#: The marker of an argument that the test did not pass.
_UNSET = object()


class _FakeClock:
    """A clock that the tests control."""

    def __init__(self, now: datetime) -> None:
        self._now = now

    def __call__(self) -> datetime:
        return self._now


class _ExplodingSessionFactory:
    """A session factory that fails when it is used.

    The factory proves that a disabled service never opens a database
    session.
    """

    def __init__(self) -> None:
        self.calls = 0

    def __call__(self) -> Any:
        self.calls += 1
        raise AssertionError("the database must not be touched")


class _TrackedSession:
    """A session that reports whether it is currently open."""

    def __init__(self, inner: Any, tracker: "_SessionTracker") -> None:
        self._inner = inner
        self._tracker = tracker

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    async def __aenter__(self) -> "_TrackedSession":
        await self._inner.__aenter__()
        self._tracker.open_sessions += 1
        return self

    async def __aexit__(self, *args: Any) -> Any:
        self._tracker.open_sessions -= 1
        return await self._inner.__aexit__(*args)


class _SessionTracker:
    """Counts the sessions that were created and that are open."""

    def __init__(self) -> None:
        self.created_sessions = 0
        self.open_sessions = 0


class _TrackedSessionFactory:
    """A session factory that reports the created sessions."""

    def __init__(self, factory: Any) -> None:
        self._factory = factory
        self.tracker = _SessionTracker()

    def __call__(self) -> _TrackedSession:
        self.tracker.created_sessions += 1
        return _TrackedSession(self._factory(), self.tracker)

    @property
    def created_sessions(self) -> int:
        return self.tracker.created_sessions


class _FailingFlushSession:
    """A session whose flush fails.

    The failure carries a statement and a parameter marker, so a sanitized
    finalization error must retain neither of them.
    """

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    async def __aenter__(self) -> "_FailingFlushSession":
        await self._inner.__aenter__()
        return self

    async def __aexit__(self, *args: Any) -> Any:
        return await self._inner.__aexit__(*args)

    def begin(self) -> Any:
        return self._inner.begin()

    async def flush(self, *args: Any, **kwargs: Any) -> None:
        raise SQLAlchemyError(
            "the local state could not be written: "
            "UPDATE event_registrations SET status = :status "
            f"parameters {{'status': '{_DB_FAILURE_MARKER}'}}"
        )


class _FailingFlushSessionFactory:
    """A session factory whose flush always fails."""

    def __init__(self, factory: Any) -> None:
        self._factory = factory

    def __call__(self) -> _FailingFlushSession:
        return _FailingFlushSession(self._factory())


class _DoctoredAttemptSession:
    """A session whose locked attempt read loses the submission evidence.

    The database makes the first submission timestamp immutable, so the
    evidence of a stored attempt cannot be removed from its row. The
    wrapper therefore returns the real session for the first read of the
    attempt and a synthetic row without the evidence for the locked read.
    """

    def __init__(self, inner: Any, *, attempt: PaymentAttempt) -> None:
        self._inner = inner
        self._attempt = attempt
        self.attempt_reads = 0

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    async def __aenter__(self) -> "_DoctoredAttemptSession":
        await self._inner.__aenter__()
        return self

    async def __aexit__(self, *args: Any) -> Any:
        return await self._inner.__aexit__(*args)

    def begin(self) -> Any:
        return self._inner.begin()

    async def scalar(self, statement: Any, *args: Any, **kwargs: Any) -> Any:
        entity = None
        descriptions = getattr(statement, "column_descriptions", None)
        if descriptions:
            entity = descriptions[0].get("entity")
        if entity is PaymentAttempt:
            self.attempt_reads += 1
            if self.attempt_reads >= 2:
                return self._attempt
        return await self._inner.scalar(statement, *args, **kwargs)


class _DoctoredAttemptFactory:
    """A session factory whose locked attempt read loses the evidence."""

    def __init__(self, factory: Any, attempt: PaymentAttempt) -> None:
        self._factory = factory
        self._attempt = attempt

    def __call__(self) -> _DoctoredAttemptSession:
        return _DoctoredAttemptSession(self._factory(), attempt=self._attempt)


def _exception_chain(error: BaseException) -> list[BaseException]:
    """Return the exception chain of an error through cause and context."""
    chain: list[BaseException] = []
    current: BaseException | None = error
    while current is not None:
        chain.append(current)
        current = current.__cause__ or current.__context__
    return chain


class PaymentFinalizationTests(unittest.IsolatedAsyncioTestCase):
    """The verification contract of the registration finalization."""

    async def asyncSetUp(self) -> None:
        self.community_id = uuid4()
        self.user_id = uuid4()
        self.event_id = uuid4()
        self.occurrence_id = uuid4()
        self.capacity_unit_id = uuid4()
        self.option_id = uuid4()
        self.registration_id = uuid4()
        self.extra_registration_ids: list[UUID] = []
        self.now = datetime.now(UTC).replace(microsecond=0)
        self.clock = _FakeClock(self.now)

        async with AsyncSessionLocal() as session:
            async with session.begin():
                session.add_all(
                    [
                        Community(
                            id=self.community_id,
                            name="Payment finalization tests",
                            city="Moscow",
                            slug=f"finalize-{self.community_id.hex[:20]}",
                        ),
                        AppUser(
                            id=self.user_id,
                            email=f"finalize-{self.user_id.hex}@example.invalid",
                            password_hash="test-hash",
                            account_origin="password_signup",
                            claim_state="claimed",
                            claimed_at=self.now,
                            status="active",
                        ),
                    ],
                )
                await session.flush()
                session.add(
                    EventCategory(
                        community_id=self.community_id,
                        slug="community",
                        title="Community",
                        color="#123456",
                        icon="*",
                    ),
                )
                await session.flush()
                session.add(
                    Event(
                        id=self.event_id,
                        community_id=self.community_id,
                        title="Payment finalization event",
                        starts_at=self.now + timedelta(days=1),
                        category="community",
                        registration_mode="internal_paid",
                        status="published",
                    ),
                )
                await session.flush()
                session.add_all(
                    [
                        EventOccurrence(
                            id=self.occurrence_id,
                            event_id=self.event_id,
                            starts_at=self.now + timedelta(days=1),
                            ends_at=self.now + timedelta(days=1, hours=3),
                            status="active",
                        ),
                        EventCapacityUnit(
                            id=self.capacity_unit_id,
                            event_id=self.event_id,
                            key="seats",
                            title="Seats",
                        ),
                        EventParticipationOption(
                            id=self.option_id,
                            event_id=self.event_id,
                            title="Participation",
                            price_amount=_PRICE_RUBLES,
                            price_currency=LEDGER_CURRENCY,
                            counts_toward_capacity=True,
                        ),
                    ],
                )
                await session.flush()
                session.add(
                    EventParticipationOptionCapacityUnit(
                        event_id=self.event_id,
                        option_id=self.option_id,
                        capacity_unit_id=self.capacity_unit_id,
                        seats_per_quantity=1,
                    ),
                )
                await session.flush()
                session.add(
                    EventRegistration(
                        id=self.registration_id,
                        event_id=self.event_id,
                        occurrence_id=self.occurrence_id,
                        user_id=self.user_id,
                        source_channel="mobile",
                        status="pending",
                        payment_status="pending",
                        seats_count=1,
                    ),
                )
                await session.flush()
                session.add_all(
                    [
                        EventRegistrationOptionSelection(
                            registration_id=self.registration_id,
                            option_id=self.option_id,
                            title_snapshot="Participation",
                            option_type_snapshot="participation",
                            quantity=1,
                            unit_price_amount=_PRICE_RUBLES,
                            total_amount=_PRICE_RUBLES,
                            currency=LEDGER_CURRENCY,
                            counts_toward_capacity=True,
                            seats_count=1,
                            is_donation=False,
                        ),
                        EventRegistrationCapacityReservation(
                            registration_id=self.registration_id,
                            event_id=self.event_id,
                            occurrence_id=self.occurrence_id,
                            capacity_unit_id=self.capacity_unit_id,
                            option_id=self.option_id,
                            capacity_unit_key_snapshot="seats",
                            capacity_unit_title_snapshot="Seats",
                            option_title_snapshot="Participation",
                            quantity=1,
                            seats_per_quantity=1,
                            seats_count=1,
                        ),
                    ],
                )

    async def asyncTearDown(self) -> None:
        try:
            async with AsyncSessionLocal() as session:
                async with session.begin():
                    await session.execute(delete(PaymentRefundOperation))
                    await session.execute(delete(PaymentAttempt))
                    await session.execute(
                        delete(EventRegistrationCapacityReservation).where(
                            EventRegistrationCapacityReservation.event_id
                            == self.event_id
                        ),
                    )
                    await session.execute(
                        delete(EventRegistrationOptionSelection).where(
                            EventRegistrationOptionSelection.registration_id
                            == self.registration_id
                        ),
                    )
                    await session.execute(
                        delete(EventRegistration).where(
                            EventRegistration.id.in_(
                                [self.registration_id, *self.extra_registration_ids],
                            )
                        ),
                    )
                    await session.execute(
                        delete(EventParticipationOptionCapacityUnit).where(
                            EventParticipationOptionCapacityUnit.event_id
                            == self.event_id
                        ),
                    )
                    await session.execute(
                        delete(EventParticipationOption).where(
                            EventParticipationOption.event_id == self.event_id
                        ),
                    )
                    await session.execute(
                        delete(EventCapacityUnit).where(
                            EventCapacityUnit.event_id == self.event_id
                        ),
                    )
                    await session.execute(
                        delete(EventOccurrence).where(
                            EventOccurrence.event_id == self.event_id
                        ),
                    )
                    await session.execute(
                        delete(Event).where(Event.id == self.event_id),
                    )
                    await session.execute(
                        delete(AppUser).where(AppUser.id == self.user_id),
                    )
                    await session.execute(
                        delete(Community).where(Community.id == self.community_id),
                    )
        finally:
            await engine.dispose()

    # ------------------------------------------------------------------
    # helpers
    # ------------------------------------------------------------------

    def _service(
        self,
        *,
        enabled: bool = True,
        merchant_id: str = _MERCHANT_ID,
        expected_test_mode: bool = True,
        provider_name: str = YOOKASSA_PROVIDER_NAME,
        session_factory: Any = None,
        clock: Any = None,
    ) -> PaymentFinalizationService:
        return PaymentFinalizationService(
            session_factory=session_factory or AsyncSessionLocal,
            merchant_id=merchant_id,
            expected_test_mode=expected_test_mode,
            provider_name=provider_name,
            clock=clock if clock is not None else self.clock,
            enabled=enabled,
        )

    async def _new_registration(
        self,
        *,
        status: str = "pending",
        payment_status: str = "pending",
        seats_count: int = 1,
        with_selection: bool = True,
        with_reservation: bool = True,
    ) -> UUID:
        registration_id = uuid4()
        self.extra_registration_ids.append(registration_id)
        async with AsyncSessionLocal() as session:
            async with session.begin():
                session.add(
                    EventRegistration(
                        id=registration_id,
                        event_id=self.event_id,
                        occurrence_id=self.occurrence_id,
                        user_id=self.user_id,
                        source_channel="mobile",
                        status=status,
                        payment_status=payment_status,
                        seats_count=seats_count,
                    ),
                )
                await session.flush()
                if with_selection:
                    session.add(
                        EventRegistrationOptionSelection(
                            registration_id=registration_id,
                            option_id=self.option_id,
                            title_snapshot="Participation",
                            option_type_snapshot="participation",
                            quantity=1,
                            unit_price_amount=_PRICE_RUBLES,
                            total_amount=_PRICE_RUBLES,
                            currency=LEDGER_CURRENCY,
                            counts_toward_capacity=True,
                            seats_count=1,
                            is_donation=False,
                        ),
                    )
                if with_reservation:
                    session.add(
                        EventRegistrationCapacityReservation(
                            registration_id=registration_id,
                            event_id=self.event_id,
                            occurrence_id=self.occurrence_id,
                            capacity_unit_id=self.capacity_unit_id,
                            option_id=self.option_id,
                            capacity_unit_key_snapshot="seats",
                            capacity_unit_title_snapshot="Seats",
                            option_title_snapshot="Participation",
                            quantity=1,
                            seats_per_quantity=1,
                            seats_count=1,
                        ),
                    )
        return registration_id

    async def _insert_attempt(
        self,
        *,
        registration_id: UUID | None = None,
        state: str = "succeeded",
        provider: str = YOOKASSA_PROVIDER_NAME,
        merchant_id: str = _MERCHANT_ID,
        is_test_mode: bool = True,
        provider_payment_id: Any = _UNSET,
        amount_kopecks: int = _AMOUNT_KOPECKS,
        key: str | None = None,
        operation_id: UUID | None = None,
        first_submitted_at: datetime | None = None,
    ) -> PaymentAttempt:
        if registration_id is None:
            registration_id = self.registration_id
        if key is None:
            key = f"chk-{registration_id.hex}-0"
        if operation_id is None:
            operation_id = UUID(operation_id_for_idempotency_key(key))
        if first_submitted_at is None and state != "created":
            first_submitted_at = self.now
        if provider_payment_id is _UNSET:
            # The ledger binds one provider payment identifier to one
            # provider, merchant and mode, so every attempt of a test owns
            # its own identifier. Only a state that carries a provider
            # confirmation owns one.
            provider_payment_id = (
                f"pay-{uuid4().hex[:16]}"
                if state in ("pending", "waiting_for_capture", "succeeded")
                else None
            )
        attempt = PaymentAttempt(
            registration_id=registration_id,
            provider=provider,
            merchant_id=merchant_id,
            is_test_mode=is_test_mode,
            operation_id=operation_id,
            idempotency_key=key,
            provider_payment_id=provider_payment_id,
            amount_kopecks=amount_kopecks,
            currency=LEDGER_CURRENCY,
            state=state,
            first_submitted_at=first_submitted_at,
            idempotency_deadline_at=(
                None
                if first_submitted_at is None
                else first_submitted_at + timedelta(hours=24)
            ),
            return_target_version=RETURN_TARGET_VERSION,
            return_target_kind=RETURN_TARGET_KINDS[0],
            return_target_path=_RETURN_TARGET_PATH,
            return_url_sha256=_RETURN_URL_DIGEST,
        )
        async with AsyncSessionLocal() as session:
            async with session.begin():
                session.add(attempt)
        return attempt

    def _doctored_attempt(
        self,
        attempt: PaymentAttempt,
        **overrides: Any,
    ) -> PaymentAttempt:
        """Return a detached copy of an attempt with doctored values.

        The database makes the identity of an attempt immutable, so the
        evidence of a stored attempt cannot be removed from its row. The
        copy lets a test prove that a broken attempt is refused.
        """
        values: dict[str, Any] = {
            "id": attempt.id,
            "registration_id": attempt.registration_id,
            "provider": attempt.provider,
            "merchant_id": attempt.merchant_id,
            "is_test_mode": attempt.is_test_mode,
            "operation_id": attempt.operation_id,
            "idempotency_key": attempt.idempotency_key,
            "provider_payment_id": attempt.provider_payment_id,
            "amount_kopecks": attempt.amount_kopecks,
            "currency": attempt.currency,
            "state": attempt.state,
            "first_submitted_at": attempt.first_submitted_at,
            "idempotency_deadline_at": attempt.idempotency_deadline_at,
            "return_target_version": attempt.return_target_version,
            "return_target_kind": attempt.return_target_kind,
            "return_target_path": attempt.return_target_path,
            "return_url_sha256": attempt.return_url_sha256,
        }
        values.update(overrides)
        return PaymentAttempt(**values)

    async def _registration(self, registration_id: UUID | None = None) -> EventRegistration:
        async with AsyncSessionLocal() as session:
            registration = await session.get(
                EventRegistration,
                registration_id or self.registration_id,
            )
        assert registration is not None
        return registration

    async def _attempt(self, attempt_id: UUID) -> PaymentAttempt:
        async with AsyncSessionLocal() as session:
            attempt = await session.get(PaymentAttempt, attempt_id)
        assert attempt is not None
        return attempt

    async def _taken_seats(self) -> int:
        async with AsyncSessionLocal() as session:
            return int(
                await session.scalar(
                    select(
                        func.coalesce(
                            func.sum(
                                EventRegistrationCapacityReservation.seats_count,
                            ),
                            0,
                        ),
                    ).join(
                        EventRegistration,
                        EventRegistration.id
                        == EventRegistrationCapacityReservation.registration_id,
                    ),
                ),
            )

    async def _reservation_count(self, registration_id: UUID | None = None) -> int:
        async with AsyncSessionLocal() as session:
            return int(
                await session.scalar(
                    select(func.count())
                    .select_from(EventRegistrationCapacityReservation)
                    .where(
                        EventRegistrationCapacityReservation.registration_id
                        == (registration_id or self.registration_id)
                    ),
                )
            )

    async def _set_registration(
        self,
        *,
        status: str | None = None,
        payment_status: str | None = None,
    ) -> None:
        async with AsyncSessionLocal() as session:
            async with session.begin():
                registration = await session.get(
                    EventRegistration,
                    self.registration_id,
                )
                assert registration is not None
                if status is not None:
                    registration.status = status
                if payment_status is not None:
                    registration.payment_status = payment_status

    async def _set_event(self, **values: Any) -> None:
        async with AsyncSessionLocal() as session:
            async with session.begin():
                event = await session.get(Event, self.event_id)
                assert event is not None
                for name, value in values.items():
                    setattr(event, name, value)

    async def _set_occurrence(self, **values: Any) -> None:
        async with AsyncSessionLocal() as session:
            async with session.begin():
                occurrence = await session.get(EventOccurrence, self.occurrence_id)
                assert occurrence is not None
                for name, value in values.items():
                    setattr(occurrence, name, value)

    async def _set_user(self, **values: Any) -> None:
        async with AsyncSessionLocal() as session:
            async with session.begin():
                user = await session.get(AppUser, self.user_id)
                assert user is not None
                for name, value in values.items():
                    setattr(user, name, value)

    async def _clear_ledger(self) -> None:
        """Remove the payment attempts of the disposable database.

        The bounded recovery of the service reads every durable attempt of
        the provider scope, so the ledger of a test starts empty.
        """
        async with AsyncSessionLocal() as session:
            async with session.begin():
                await session.execute(delete(PaymentAttempt))

    async def _break_hold(self, registration_id: UUID) -> None:
        """Break the capacity hold of a registration."""
        async with AsyncSessionLocal() as session:
            async with session.begin():
                await session.execute(
                    update(EventRegistrationCapacityReservation)
                    .where(
                        EventRegistrationCapacityReservation.registration_id
                        == registration_id
                    )
                    .values(quantity=2, seats_count=2),
                )

    async def _delete_reservation(self, registration_id: UUID | None = None) -> None:
        async with AsyncSessionLocal() as session:
            async with session.begin():
                await session.execute(
                    delete(EventRegistrationCapacityReservation).where(
                        EventRegistrationCapacityReservation.registration_id
                        == (registration_id or self.registration_id)
                    ),
                )

    async def _delete_selection(self, registration_id: UUID | None = None) -> None:
        async with AsyncSessionLocal() as session:
            async with session.begin():
                await session.execute(
                    delete(EventRegistrationOptionSelection).where(
                        EventRegistrationOptionSelection.registration_id
                        == (registration_id or self.registration_id)
                    ),
                )

    async def _insert_refund(self, attempt: PaymentAttempt) -> None:
        key = f"ref-{uuid4().hex[:16]}"
        async with AsyncSessionLocal() as session:
            async with session.begin():
                session.add(
                    PaymentRefundOperation(
                        payment_attempt_id=attempt.id,
                        provider=attempt.provider,
                        merchant_id=attempt.merchant_id,
                        is_test_mode=attempt.is_test_mode,
                        operation_id=UUID(operation_id_for_idempotency_key(key)),
                        idempotency_key=key,
                        provider_refund_id=None,
                        amount_kopecks=attempt.amount_kopecks,
                        currency=attempt.currency,
                        state="created",
                        first_submitted_at=None,
                        idempotency_deadline_at=None,
                    ),
                )

    # ------------------------------------------------------------------
    # 1. The disabled service
    # ------------------------------------------------------------------

    async def test_a_disabled_service_refuses_before_any_database_operation(
        self,
    ) -> None:
        factory = _ExplodingSessionFactory()
        service = self._service(enabled=False, session_factory=factory)
        with self.assertRaises(FinalizationDisabledError):
            await service.finalize_registration(attempt_id=uuid4())
        with self.assertRaises(FinalizationDisabledError):
            await service.finalize_pending_registrations(limit=10)
        self.assertEqual(factory.calls, 0)

    async def test_the_service_is_disabled_by_default(self) -> None:
        service = PaymentFinalizationService(
            session_factory=AsyncSessionLocal,
            merchant_id=_MERCHANT_ID,
            expected_test_mode=True,
            clock=self.clock,
        )
        self.assertFalse(service.enabled)

    async def test_a_disabled_service_never_opens_a_session(self) -> None:
        factory = _TrackedSessionFactory(AsyncSessionLocal)
        service = self._service(enabled=False, session_factory=factory)
        with self.assertRaises(FinalizationDisabledError):
            await service.finalize_registration(attempt_id=uuid4())
        self.assertEqual(factory.created_sessions, 0)
        self.assertEqual(factory.tracker.open_sessions, 0)

    # ------------------------------------------------------------------
    # 2. The successful finalization
    # ------------------------------------------------------------------

    async def test_a_successful_payment_confirms_its_registration(self) -> None:
        attempt = await self._insert_attempt()
        outcome = await self._service().finalize_registration(attempt_id=attempt.id)

        self.assertEqual(outcome.disposition, DISPOSITION_FINALIZED)
        self.assertEqual(outcome.registration_id, self.registration_id)
        registration = await self._registration()
        self.assertEqual(registration.status, "confirmed")
        self.assertEqual(registration.payment_status, "succeeded")
        self.assertEqual(registration.confirmed_at, self.now)
        self.assertEqual(registration.updated_at, self.now)

    async def test_the_finalization_never_copies_the_provider_payment_id(
        self,
    ) -> None:
        attempt = await self._insert_attempt(
            provider_payment_id=_PROVIDER_PAYMENT_ID,
        )
        await self._service().finalize_registration(attempt_id=attempt.id)
        registration = await self._registration()
        self.assertIsNone(registration.payment_id)
        self.assertNotEqual(registration.payment_id, _PROVIDER_PAYMENT_ID)
        stored = await self._attempt(attempt.id)
        self.assertEqual(stored.provider_payment_id, _PROVIDER_PAYMENT_ID)

    async def test_the_finalization_never_modifies_the_successful_attempt(
        self,
    ) -> None:
        attempt = await self._insert_attempt()
        before = await self._attempt(attempt.id)
        await self._service().finalize_registration(attempt_id=attempt.id)
        after = await self._attempt(attempt.id)
        self.assertEqual(after.state, before.state)
        self.assertEqual(after.provider_payment_id, before.provider_payment_id)
        self.assertEqual(after.updated_at, before.updated_at)
        self.assertEqual(after.amount_kopecks, before.amount_kopecks)

    async def test_the_finalization_never_changes_the_occupied_capacity(
        self,
    ) -> None:
        attempt = await self._insert_attempt()
        taken_before = await self._taken_seats()
        reservations_before = await self._reservation_count()
        await self._service().finalize_registration(attempt_id=attempt.id)
        self.assertEqual(await self._taken_seats(), taken_before)
        self.assertEqual(await self._reservation_count(), reservations_before)

    async def test_the_last_seat_is_safe(self) -> None:
        await self._set_event(capacity=1)
        attempt = await self._insert_attempt()
        outcome = await self._service().finalize_registration(attempt_id=attempt.id)
        self.assertEqual(outcome.disposition, DISPOSITION_FINALIZED)
        registration = await self._registration()
        self.assertEqual(registration.status, "confirmed")
        self.assertEqual(await self._taken_seats(), 1)

    # ------------------------------------------------------------------
    # 3. The payment attempt
    # ------------------------------------------------------------------

    async def test_a_missing_payment_attempt_is_refused(self) -> None:
        with self.assertRaises(FinalizationStateError) as caught:
            await self._service().finalize_registration(attempt_id=uuid4())
        self.assertEqual(caught.exception.reason, REASON_PAYMENT_MISSING)

    async def test_a_nonterminal_payment_attempt_is_refused(self) -> None:
        for state in (
            "created",
            "submitting",
            "unknown",
            "pending",
            "waiting_for_capture",
        ):
            with self.subTest(state=state):
                registration_id = await self._new_registration()
                attempt = await self._insert_attempt(
                    registration_id=registration_id,
                    state=state,
                )
                with self.assertRaises(FinalizationStateError) as caught:
                    await self._service().finalize_registration(attempt_id=attempt.id)
                self.assertEqual(
                    caught.exception.reason,
                    REASON_UNSUPPORTED_STATE,
                )
                registration = await self._registration(registration_id)
                self.assertEqual(registration.status, "pending")
                self.assertEqual(registration.payment_status, "pending")

    async def test_a_canceled_payment_attempt_is_refused(self) -> None:
        registration_id = await self._new_registration()
        attempt = await self._insert_attempt(
            registration_id=registration_id,
            state="canceled",
        )
        with self.assertRaises(FinalizationStateError) as caught:
            await self._service().finalize_registration(attempt_id=attempt.id)
        self.assertEqual(caught.exception.reason, REASON_UNSUPPORTED_STATE)
        registration = await self._registration(registration_id)
        self.assertEqual(registration.status, "pending")

    async def test_an_attempt_without_a_provider_payment_id_is_refused(self) -> None:
        attempt = await self._insert_attempt()
        doctored = self._doctored_attempt(attempt, provider_payment_id=None)
        service = self._service(
            session_factory=_DoctoredAttemptFactory(AsyncSessionLocal, doctored),
        )
        with self.assertRaises(FinalizationStateError) as caught:
            await service.finalize_registration(attempt_id=attempt.id)
        self.assertEqual(caught.exception.reason, REASON_IDENTITY_CONFLICT)
        registration = await self._registration()
        self.assertEqual(registration.status, "pending")

    async def test_a_foreign_provider_is_refused(self) -> None:
        registration_id = await self._new_registration()
        attempt = await self._insert_attempt(
            registration_id=registration_id,
            provider=_OTHER_PROVIDER,
        )
        with self.assertRaises(FinalizationStateError) as caught:
            await self._service().finalize_registration(attempt_id=attempt.id)
        self.assertEqual(caught.exception.reason, REASON_FOREIGN_SCOPE)

    async def test_a_foreign_merchant_is_refused(self) -> None:
        registration_id = await self._new_registration()
        attempt = await self._insert_attempt(
            registration_id=registration_id,
            merchant_id=_OTHER_MERCHANT_ID,
        )
        with self.assertRaises(FinalizationStateError) as caught:
            await self._service().finalize_registration(attempt_id=attempt.id)
        self.assertEqual(caught.exception.reason, REASON_FOREIGN_SCOPE)

    async def test_a_foreign_provider_mode_is_refused(self) -> None:
        registration_id = await self._new_registration()
        attempt = await self._insert_attempt(
            registration_id=registration_id,
            is_test_mode=False,
        )
        with self.assertRaises(FinalizationStateError) as caught:
            await self._service().finalize_registration(attempt_id=attempt.id)
        self.assertEqual(caught.exception.reason, REASON_FOREIGN_SCOPE)

    async def test_a_foreign_operation_identity_is_refused(self) -> None:
        registration_id = await self._new_registration()
        attempt = await self._insert_attempt(
            registration_id=registration_id,
            key=f"chk-{registration_id.hex}-0",
            operation_id=UUID(operation_id_for_idempotency_key("another-key")),
        )
        with self.assertRaises(FinalizationStateError) as caught:
            await self._service().finalize_registration(attempt_id=attempt.id)
        self.assertEqual(caught.exception.reason, REASON_IDENTITY_CONFLICT)

    async def test_an_amount_mismatch_is_refused(self) -> None:
        registration_id = await self._new_registration()
        attempt = await self._insert_attempt(
            registration_id=registration_id,
            amount_kopecks=_AMOUNT_KOPECKS - 1,
        )
        with self.assertRaises(FinalizationStateError) as caught:
            await self._service().finalize_registration(attempt_id=attempt.id)
        self.assertEqual(caught.exception.reason, REASON_AMOUNT_MISMATCH)

    async def test_a_currency_mismatch_is_refused(self) -> None:
        registration_id = await self._new_registration()
        async with AsyncSessionLocal() as session:
            async with session.begin():
                await session.execute(
                    delete(EventRegistrationOptionSelection).where(
                        EventRegistrationOptionSelection.registration_id
                        == registration_id
                    ),
                )
                session.add(
                    EventRegistrationOptionSelection(
                        registration_id=registration_id,
                        option_id=self.option_id,
                        title_snapshot="Participation",
                        option_type_snapshot="participation",
                        quantity=1,
                        unit_price_amount=_PRICE_RUBLES,
                        total_amount=_PRICE_RUBLES,
                        currency="USD",
                        counts_toward_capacity=True,
                        seats_count=1,
                        is_donation=False,
                    ),
                )
        attempt = await self._insert_attempt(registration_id=registration_id)
        with self.assertRaises(FinalizationStateError) as caught:
            await self._service().finalize_registration(attempt_id=attempt.id)
        self.assertEqual(caught.exception.reason, REASON_AMOUNT_MISMATCH)

    async def test_a_missing_submission_evidence_is_refused(self) -> None:
        attempt = await self._insert_attempt()
        doctored = self._doctored_attempt(
            attempt,
            first_submitted_at=None,
            idempotency_deadline_at=None,
        )
        service = self._service(
            session_factory=_DoctoredAttemptFactory(AsyncSessionLocal, doctored),
        )
        with self.assertRaises(FinalizationStateError) as caught:
            await service.finalize_registration(attempt_id=attempt.id)
        self.assertEqual(
            caught.exception.reason,
            REASON_UNSUBMITTED_OPERATION,
        )
        registration = await self._registration()
        self.assertEqual(registration.status, "pending")

    async def test_a_conflicting_refund_operation_is_refused(self) -> None:
        attempt = await self._insert_attempt()
        await self._insert_refund(attempt)
        with self.assertRaises(FinalizationConflictError) as caught:
            await self._service().finalize_registration(attempt_id=attempt.id)
        self.assertEqual(caught.exception.reason, REASON_CONFLICTING_OPERATION)
        registration = await self._registration()
        self.assertEqual(registration.status, "pending")
        stored = await self._attempt(attempt.id)
        self.assertEqual(stored.state, "succeeded")

    # ------------------------------------------------------------------
    # 4. The registration
    # ------------------------------------------------------------------

    async def test_a_canceled_registration_is_refused(self) -> None:
        await self._set_registration(status="cancelled")
        attempt = await self._insert_attempt()
        with self.assertRaises(FinalizationStateError) as caught:
            await self._service().finalize_registration(attempt_id=attempt.id)
        self.assertEqual(caught.exception.reason, REASON_UNSAFE_REGISTRATION)
        registration = await self._registration()
        self.assertEqual(registration.status, "cancelled")
        self.assertEqual(registration.payment_status, "pending")

    async def test_a_rejected_registration_is_refused(self) -> None:
        await self._set_registration(status="rejected")
        attempt = await self._insert_attempt()
        with self.assertRaises(FinalizationStateError) as caught:
            await self._service().finalize_registration(attempt_id=attempt.id)
        self.assertEqual(caught.exception.reason, REASON_UNSAFE_REGISTRATION)

    async def test_a_legacy_gatewayless_payment_is_never_overwritten(self) -> None:
        await self._set_registration(payment_status="paid")
        attempt = await self._insert_attempt()
        with self.assertRaises(FinalizationStateError) as caught:
            await self._service().finalize_registration(attempt_id=attempt.id)
        self.assertEqual(caught.exception.reason, REASON_LEGACY_PAYMENT_STATE)
        registration = await self._registration()
        self.assertEqual(registration.payment_status, "paid")
        self.assertEqual(registration.status, "pending")

    async def test_a_free_registration_is_never_finalized(self) -> None:
        await self._set_registration(payment_status="not_required")
        attempt = await self._insert_attempt()
        with self.assertRaises(FinalizationStateError) as caught:
            await self._service().finalize_registration(attempt_id=attempt.id)
        self.assertEqual(caught.exception.reason, REASON_UNSAFE_REGISTRATION)
        registration = await self._registration()
        self.assertEqual(registration.payment_status, "not_required")

    async def test_an_inconsistent_status_combination_is_refused(self) -> None:
        await self._set_registration(status="confirmed", payment_status="pending")
        attempt = await self._insert_attempt()
        with self.assertRaises(FinalizationStateError) as caught:
            await self._service().finalize_registration(attempt_id=attempt.id)
        self.assertEqual(caught.exception.reason, REASON_UNSAFE_REGISTRATION)
        registration = await self._registration()
        self.assertEqual(registration.status, "confirmed")
        self.assertEqual(registration.payment_status, "pending")

    # ------------------------------------------------------------------
    # 5. The participant
    # ------------------------------------------------------------------

    async def test_an_erased_participant_is_refused(self) -> None:
        await self._set_user(erased_at=self.now)
        attempt = await self._insert_attempt()
        with self.assertRaises(FinalizationStateError) as caught:
            await self._service().finalize_registration(attempt_id=attempt.id)
        self.assertEqual(caught.exception.reason, REASON_UNSAFE_REGISTRATION)
        registration = await self._registration()
        self.assertEqual(registration.status, "pending")

    async def test_a_deletion_blocked_participant_is_refused(self) -> None:
        await self._set_user(deletion_requested_at=self.now, status="deletion_pending")
        attempt = await self._insert_attempt()
        with self.assertRaises(FinalizationStateError) as caught:
            await self._service().finalize_registration(attempt_id=attempt.id)
        self.assertEqual(caught.exception.reason, REASON_UNSAFE_REGISTRATION)

    # ------------------------------------------------------------------
    # 6. The eligibility and the capacity
    # ------------------------------------------------------------------

    async def test_a_changed_event_eligibility_is_refused(self) -> None:
        await self._set_event(status="cancelled")
        attempt = await self._insert_attempt()
        with self.assertRaises(FinalizationStateError) as caught:
            await self._service().finalize_registration(attempt_id=attempt.id)
        self.assertEqual(caught.exception.reason, REASON_UNSAFE_REGISTRATION)

    async def test_a_changed_occurrence_eligibility_is_refused(self) -> None:
        await self._set_occurrence(status="archived")
        attempt = await self._insert_attempt()
        with self.assertRaises(FinalizationStateError) as caught:
            await self._service().finalize_registration(attempt_id=attempt.id)
        self.assertEqual(caught.exception.reason, REASON_UNSAFE_REGISTRATION)

    async def test_a_capacity_conflict_is_refused(self) -> None:
        await self._set_event(capacity=1)
        await self._new_registration(status="confirmed", payment_status="paid")
        attempt = await self._insert_attempt()
        with self.assertRaises(FinalizationStateError) as caught:
            await self._service().finalize_registration(attempt_id=attempt.id)
        self.assertEqual(caught.exception.reason, "capacity_conflict")
        registration = await self._registration()
        self.assertEqual(registration.status, "pending")

    async def test_an_inconsistent_capacity_hold_is_refused(self) -> None:
        async with AsyncSessionLocal() as session:
            async with session.begin():
                await session.execute(
                    delete(EventRegistrationCapacityReservation).where(
                        EventRegistrationCapacityReservation.registration_id
                        == self.registration_id
                    ),
                )
                session.add(
                    EventRegistrationCapacityReservation(
                        registration_id=self.registration_id,
                        event_id=self.event_id,
                        occurrence_id=self.occurrence_id,
                        capacity_unit_id=self.capacity_unit_id,
                        option_id=self.option_id,
                        capacity_unit_key_snapshot="seats",
                        capacity_unit_title_snapshot="Seats",
                        option_title_snapshot="Participation",
                        quantity=2,
                        seats_per_quantity=1,
                        seats_count=2,
                    ),
                )
        attempt = await self._insert_attempt()
        with self.assertRaises(FinalizationStateError) as caught:
            await self._service().finalize_registration(attempt_id=attempt.id)
        self.assertEqual(caught.exception.reason, REASON_HOLD_INCONSISTENT)
        registration = await self._registration()
        self.assertEqual(registration.status, "pending")

    async def test_a_reservation_without_an_option_mapping_is_refused(self) -> None:
        async with AsyncSessionLocal() as session:
            async with session.begin():
                await session.execute(
                    delete(EventRegistrationCapacityReservation).where(
                        EventRegistrationCapacityReservation.registration_id
                        == self.registration_id
                    ),
                )
                session.add(
                    EventRegistrationCapacityReservation(
                        registration_id=self.registration_id,
                        event_id=self.event_id,
                        occurrence_id=self.occurrence_id,
                        capacity_unit_id=self.capacity_unit_id,
                        option_id=None,
                        capacity_unit_key_snapshot="seats",
                        capacity_unit_title_snapshot="Seats",
                        option_title_snapshot=None,
                        quantity=1,
                        seats_per_quantity=1,
                        seats_count=1,
                    ),
                )
        attempt = await self._insert_attempt()
        with self.assertRaises(FinalizationStateError) as caught:
            await self._service().finalize_registration(attempt_id=attempt.id)
        self.assertEqual(caught.exception.reason, REASON_HOLD_INCONSISTENT)

    async def test_a_legacy_registration_without_a_reservation_is_finalized(
        self,
    ) -> None:
        await self._delete_reservation()
        attempt = await self._insert_attempt()
        outcome = await self._service().finalize_registration(attempt_id=attempt.id)
        self.assertEqual(outcome.disposition, DISPOSITION_FINALIZED)
        registration = await self._registration()
        self.assertEqual(registration.status, "confirmed")

    async def test_a_registration_without_a_capacity_selection_is_refused(
        self,
    ) -> None:
        await self._delete_reservation()
        async with AsyncSessionLocal() as session:
            async with session.begin():
                await session.execute(
                    update(EventRegistrationOptionSelection)
                    .where(
                        EventRegistrationOptionSelection.registration_id
                        == self.registration_id
                    )
                    .values(seats_count=0),
                )
        attempt = await self._insert_attempt()
        with self.assertRaises(FinalizationStateError) as caught:
            await self._service().finalize_registration(attempt_id=attempt.id)
        self.assertEqual(caught.exception.reason, REASON_HOLD_INCONSISTENT)
        registration = await self._registration()
        self.assertEqual(registration.status, "pending")

    # ------------------------------------------------------------------
    # 7. The idempotency and the concurrency
    # ------------------------------------------------------------------

    async def test_a_repeated_finalization_keeps_the_confirmation(self) -> None:
        attempt = await self._insert_attempt()
        service = self._service()
        first = await service.finalize_registration(attempt_id=attempt.id)
        registration_after_first = await self._registration()
        second = await service.finalize_registration(attempt_id=attempt.id)
        registration_after_second = await self._registration()

        self.assertEqual(first.disposition, DISPOSITION_FINALIZED)
        self.assertEqual(second.disposition, DISPOSITION_ALREADY_FINALIZED)
        self.assertEqual(second.reason, REASON_DUPLICATE)
        self.assertEqual(
            registration_after_second.confirmed_at,
            registration_after_first.confirmed_at,
        )
        self.assertEqual(
            registration_after_second.confirmed_at,
            self.now,
        )
        self.assertEqual(
            registration_after_second.updated_at,
            registration_after_first.updated_at,
        )

    async def test_concurrent_finalizations_produce_one_transition(self) -> None:
        attempt = await self._insert_attempt()
        service = self._service()
        outcomes = await asyncio.gather(
            service.finalize_registration(attempt_id=attempt.id),
            service.finalize_registration(attempt_id=attempt.id),
        )
        dispositions = sorted(outcome.disposition for outcome in outcomes)
        self.assertEqual(
            dispositions,
            [DISPOSITION_ALREADY_FINALIZED, DISPOSITION_FINALIZED],
        )
        registration = await self._registration()
        self.assertEqual(registration.status, "confirmed")
        self.assertEqual(registration.confirmed_at, self.now)

    # ------------------------------------------------------------------
    # 8. The atomicity
    # ------------------------------------------------------------------

    async def test_a_persistence_failure_is_sanitized(self) -> None:
        attempt = await self._insert_attempt()
        service = self._service(
            session_factory=_FailingFlushSessionFactory(AsyncSessionLocal),
        )
        with self.assertRaises(FinalizationPersistenceError) as caught:
            await service.finalize_registration(attempt_id=attempt.id)
        self.assertNotIn(_DB_FAILURE_MARKER, str(caught.exception))
        for error in _exception_chain(caught.exception):
            self.assertNotIn(_DB_FAILURE_MARKER, str(error))
            self.assertNotIn("event_registrations", str(error))

    async def test_an_interrupted_transaction_leaves_the_registration_eligible(
        self,
    ) -> None:
        attempt = await self._insert_attempt()
        failing = self._service(
            session_factory=_FailingFlushSessionFactory(AsyncSessionLocal),
        )
        with self.assertRaises(FinalizationPersistenceError):
            await failing.finalize_registration(attempt_id=attempt.id)

        registration = await self._registration()
        self.assertEqual(registration.status, "pending")
        self.assertEqual(registration.payment_status, "pending")
        self.assertIsNone(registration.confirmed_at)

        outcome = await self._service().finalize_registration(attempt_id=attempt.id)
        self.assertEqual(outcome.disposition, DISPOSITION_FINALIZED)
        registration = await self._registration()
        self.assertEqual(registration.status, "confirmed")

    # ------------------------------------------------------------------
    # 9. The bounded recovery
    # ------------------------------------------------------------------

    async def test_the_recovery_finalizes_a_payment_without_a_notification(
        self,
    ) -> None:
        await self._clear_ledger()
        attempt = await self._insert_attempt()
        batch = await self._service().finalize_pending_registrations(limit=10)
        self.assertEqual(batch.processed, 1)
        self.assertEqual(batch.outcomes[0].disposition, DISPOSITION_FINALIZED)
        self.assertEqual(batch.outcomes[0].attempt_id, attempt.id)
        registration = await self._registration()
        self.assertEqual(registration.status, "confirmed")

    async def test_the_recovery_is_bounded_and_paginated(self) -> None:
        await self._clear_ledger()
        attempts = []
        for _ in range(3):
            registration_id = await self._new_registration()
            attempts.append(await self._insert_attempt(registration_id=registration_id))
        expected = sorted(attempt.id for attempt in attempts)

        service = self._service()
        first = await service.finalize_pending_registrations(limit=1)
        self.assertEqual(first.processed, 1)
        self.assertTrue(first.has_more)
        self.assertEqual(first.next_cursor, expected[0])

        second = await service.finalize_pending_registrations(
            limit=1,
            cursor=first.next_cursor,
        )
        self.assertEqual(second.processed, 1)
        self.assertEqual(second.next_cursor, expected[1])

        third = await service.finalize_pending_registrations(
            limit=10,
            cursor=second.next_cursor,
        )
        self.assertEqual(third.processed, 1)
        self.assertFalse(third.has_more)
        self.assertEqual(third.next_cursor, expected[2])

    async def test_a_blocked_record_does_not_starve_the_other_records(self) -> None:
        await self._clear_ledger()
        blocked_registration = await self._new_registration()
        await self._break_hold(blocked_registration)
        blocked = await self._insert_attempt(registration_id=blocked_registration)
        healthy_registration = await self._new_registration()
        healthy = await self._insert_attempt(registration_id=healthy_registration)
        expected_dispositions = {
            blocked.id: DISPOSITION_UNSAFE,
            healthy.id: DISPOSITION_FINALIZED,
        }

        service = self._service()
        first = await service.finalize_pending_registrations(limit=1)
        self.assertEqual(first.processed, 1)
        self.assertTrue(first.has_more)
        first_outcome = first.outcomes[0]
        self.assertEqual(
            first_outcome.disposition,
            expected_dispositions[first_outcome.attempt_id],
        )
        if first_outcome.attempt_id == blocked.id:
            self.assertTrue(first_outcome.requires_operator_reconciliation)

        second = await service.finalize_pending_registrations(
            limit=1,
            cursor=first.next_cursor,
        )
        self.assertEqual(second.processed, 1)
        self.assertFalse(second.has_more)
        second_outcome = second.outcomes[0]
        self.assertEqual(
            second_outcome.disposition,
            expected_dispositions[second_outcome.attempt_id],
        )
        self.assertNotEqual(first_outcome.attempt_id, second_outcome.attempt_id)

        healthy_registration_row = await self._registration(healthy_registration)
        self.assertEqual(healthy_registration_row.status, "confirmed")
        blocked_registration_row = await self._registration(blocked_registration)
        self.assertEqual(blocked_registration_row.status, "pending")

    async def test_the_recovery_validates_its_page_size(self) -> None:
        service = self._service()
        for limit in (0, -1, 101, True, "10"):
            with self.subTest(limit=limit):
                with self.assertRaises(ValueError):
                    await service.finalize_pending_registrations(limit=limit)

    async def test_the_recovery_validates_its_cursor(self) -> None:
        service = self._service()
        with self.assertRaises(ValueError):
            await service.finalize_pending_registrations(limit=10, cursor="nope")

    async def test_the_recovery_isolates_a_persistence_failure(self) -> None:
        await self._clear_ledger()
        attempt = await self._insert_attempt()
        service = self._service(
            session_factory=_FailingFlushSessionFactory(AsyncSessionLocal),
        )
        batch = await service.finalize_pending_registrations(limit=10)
        self.assertEqual(batch.processed, 1)
        self.assertEqual(batch.outcomes[0].disposition, DISPOSITION_REJECTED)
        self.assertEqual(batch.outcomes[0].reason, REASON_PERSISTENCE_FAILED)
        self.assertTrue(batch.outcomes[0].retryable)
        self.assertEqual((await self._registration()).status, "pending")

    # ------------------------------------------------------------------
    # 10. The isolation of the service
    # ------------------------------------------------------------------

    def test_the_service_never_imports_a_provider_or_an_email_path(self) -> None:
        source = Path(finalization_module.__file__).read_text(encoding="utf-8")
        tree = ast.parse(source)
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                imported.add(node.module or "")
        joined = " ".join(sorted(imported))
        for forbidden in (
            "httpx",
            "email_delivery",
            "email_service",
            "email_templates",
            "expo_push",
        ):
            self.assertNotIn(forbidden, joined)
        self.assertNotIn("create_payment(", source)
        self.assertNotIn("get_payment(", source)
        self.assertNotIn("send_email", source)

    def test_the_service_never_declares_a_provider_client(self) -> None:
        service = self._service()
        self.assertFalse(hasattr(service, "_provider"))
        self.assertFalse(hasattr(service, "provider"))
