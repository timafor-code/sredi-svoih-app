"""Tests for the isolated payment checkout orchestration.

The checkout service is a backend-only slice: it is not reachable from any
runtime flow. The tests therefore exercise it directly against the
disposable test database and against a mocked provider. No real provider
endpoint is contacted, no real credential is used and no customer-facing
state is changed.

Every test proves one part of the fail-closed contract: a disabled service
never touches the database or the provider, a canonical validation error
never creates a registration or an attempt, an ambiguous provider outcome
keeps the operation identity, the idempotency key and the capacity hold,
and no test ever confirms a registration or releases a hold.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import unittest
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import delete, func, select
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
from app.db.models.payments import PaymentAttempt
from app.db.session import AsyncSessionLocal, engine
from app.schemas.registrations import RegisterEventRequest
from app.services import payment_checkout as checkout_module
from app.services import registrations as registrations_service
from app.services.payment_checkout import (
    MAX_SELECTION_AMOUNT,
    OUTCOME_PAYMENT_CREATED,
    OUTCOME_PAYMENT_EXISTING,
    RETURN_TARGET_PATH,
    CheckoutAmountError,
    CheckoutConfigurationError,
    CheckoutConflictError,
    CheckoutDisabledError,
    CheckoutNotPayableError,
    CheckoutPersistenceError,
    CheckoutProviderError,
    CheckoutStateError,
    PaymentCheckoutService,
    payable_kopecks_from_snapshot,
    payable_kopecks_from_selections,
)
from app.services.yookassa import (
    YOOKASSA_PROVIDER_NAME,
    YooKassaClient,
    YooKassaError,
    YooKassaPayment,
    YooKassaPaymentStatus,
    YooKassaTransportError,
    operation_id_for_idempotency_key,
)

_RETURN_ORIGIN = "https://payments.example.invalid"
#: A marker that only ever exists inside a database failure. A sanitized
#: checkout error must not retain it.
_DB_FAILURE_MARKER = "PAYMENT-LEDGER-PARAMETER-MARKER"
_MERCHANT_ID = "shop-123456"
_CONFIRMATION_URL = "https://yookassa.example.invalid/checkout/abc123"
_PROVIDER_PAYMENT_ID = "pay-abc-123"


class _FakeClock:
    """A clock that the tests control."""

    def __init__(self, now: datetime) -> None:
        self._now = now
        self._jumps: list[datetime] = []

    def __call__(self) -> datetime:
        if self._jumps:
            return self._jumps.pop(0)
        return self._now

    def jump_to(self, value: datetime, *, after: int = 0) -> None:
        """Return ``value`` after ``after`` further readings."""
        self._jumps.extend([self._now] * after)
        self._jumps.append(value)

    def move_to(self, value: datetime) -> None:
        """Move the clock permanently."""
        self._now = value


class _StubProvider:
    """A provider double that records every request it receives.

    The double implements the non-secret identity contract of the real
    adapter, so a test can bind the checkout configuration to it exactly
    like the canonical adapter does.
    """

    def __init__(
        self,
        *,
        payment: YooKassaPayment | None = None,
        error: Exception | None = None,
        before_return: Any = None,
        status: YooKassaPaymentStatus = YooKassaPaymentStatus.PENDING,
        provider_name: str = YOOKASSA_PROVIDER_NAME,
        merchant_identity: str = _MERCHANT_ID,
        expected_test_mode: bool = True,
    ) -> None:
        self._payment = payment
        self._error = error
        self._before_return = before_return
        self._status = status
        self._provider_name = provider_name
        self._merchant_identity = merchant_identity
        self._expected_test_mode = expected_test_mode
        self.calls: list[dict[str, Any]] = []

    @property
    def provider_name(self) -> str:
        return self._provider_name

    @property
    def merchant_identity(self) -> str:
        return self._merchant_identity

    @property
    def expected_test_mode(self) -> bool:
        return self._expected_test_mode

    async def create_payment(
        self,
        *,
        amount_kopecks: int,
        idempotency_key: str,
        return_url: str,
    ) -> YooKassaPayment:
        self.calls.append(
            {
                "amount_kopecks": amount_kopecks,
                "idempotency_key": idempotency_key,
                "return_url": return_url,
            }
        )
        if self._before_return is not None:
            await self._before_return()
        if self._error is not None:
            raise self._error
        if self._payment is not None:
            return self._payment
        return YooKassaPayment(
            payment_id=_PROVIDER_PAYMENT_ID,
            status=self._status,
            amount_kopecks=amount_kopecks,
            currency="RUB",
            operation_id=operation_id_for_idempotency_key(idempotency_key),
            confirmation_url=_CONFIRMATION_URL,
            test_mode=True,
        )


def _provider_body(
    *,
    amount_value: str,
    operation_id: str,
    payment_id: str = _PROVIDER_PAYMENT_ID,
) -> dict[str, Any]:
    return {
        "id": payment_id,
        "status": "pending",
        "amount": {"value": amount_value, "currency": "RUB"},
        "recipient": {"account_id": _MERCHANT_ID},
        "test": True,
        "confirmation": {
            "type": "redirect",
            "confirmation_url": _CONFIRMATION_URL,
            "return_url": f"{_RETURN_ORIGIN}{RETURN_TARGET_PATH}",
        },
        "metadata": {"operation_id": operation_id},
    }


def _exception_chain(error: BaseException) -> list[BaseException]:
    """Return the exception chain of an error through cause and context."""
    chain: list[BaseException] = []
    current: BaseException | None = error
    while current is not None:
        chain.append(current)
        current = current.__cause__ or current.__context__
    return chain


def _traceback_frames(error: BaseException) -> list[Any]:
    """Return the frames of the traceback of an error."""
    frames: list[Any] = []
    traceback = error.__traceback__
    while traceback is not None:
        frames.append(traceback.tb_frame)
        traceback = traceback.tb_next
    return frames


class _FailingSession:
    """A session whose transaction cannot be started.

    The wrapper only fails the transaction scope. The session itself stays
    usable, so the test can still read the committed rows of the ledger.
    """

    def __init__(
        self,
        inner: AsyncSession,
        *,
        fail: bool,
        error: BaseException | None = None,
    ) -> None:
        self._inner = inner
        self._fail = fail
        self._error = error

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    async def __aenter__(self) -> "_FailingSession":
        await self._inner.__aenter__()
        return self

    async def __aexit__(self, *args: Any) -> Any:
        return await self._inner.__aexit__(*args)

    def begin(self) -> Any:
        if self._fail:
            if self._error is not None:
                raise self._error
            raise SQLAlchemyError(
                "the local state could not be written: "
                "UPDATE payment_attempts SET state = :state "
                f"parameters {{'state': '{_DB_FAILURE_MARKER}'}}"
            )
        return self._inner.begin()


class _FailingSessionFactory:
    """A session factory that fails on one chosen session."""

    def __init__(
        self,
        inner: Any,
        *,
        fail_on_call: int,
        error: BaseException | None = None,
    ) -> None:
        self._inner = inner
        self._fail_on_call = fail_on_call
        self._error = error
        self.calls = 0

    def __call__(self) -> Any:
        self.calls += 1
        return _FailingSession(
            self._inner(),
            fail=self.calls == self._fail_on_call,
            error=self._error,
        )


class PaymentCheckoutTests(unittest.IsolatedAsyncioTestCase):
    """The checkout contract has to hold on its own."""

    async def asyncSetUp(self) -> None:
        self.now = datetime.now(UTC).replace(microsecond=0)
        self.community_id = uuid4()
        self.other_community_id = uuid4()
        self.category_id = uuid4()
        self.foreign_category_id = uuid4()
        self.user_id = uuid4()
        self.other_user_id = uuid4()
        self.event_id = uuid4()
        self.occurrence_id = uuid4()
        self.capacity_unit_id = uuid4()
        self.option_id = uuid4()
        self.price_amount = 1500
        self.foreign_event_ids: list[UUID] = []
        self.extra_event_ids: list[UUID] = []
        self.clock = _FakeClock(self.now)

        async with AsyncSessionLocal() as session:
            async with session.begin():
                session.add_all(
                    [
                        Community(
                            id=self.community_id,
                            name="Checkout tests",
                            city="Moscow",
                            slug=f"checkout-{self.community_id.hex[:16]}",
                        ),
                        Community(
                            id=self.other_community_id,
                            name="Foreign community",
                            city="Moscow",
                            slug=f"foreign-{self.other_community_id.hex[:16]}",
                        ),
                        AppUser(
                            id=self.user_id,
                            email=f"checkout-{self.user_id.hex}@example.invalid",
                            password_hash="test-hash",
                            account_origin="password_signup",
                            claim_state="claimed",
                            claimed_at=self.now,
                            status="active",
                        ),
                        AppUser(
                            id=self.other_user_id,
                            email=f"checkout-{self.other_user_id.hex}@example.invalid",
                            password_hash="test-hash",
                            account_origin="password_signup",
                            claim_state="claimed",
                            claimed_at=self.now,
                            status="active",
                        ),
                    ]
                )
                await session.flush()
                session.add_all(
                    [
                        EventCategory(
                            id=self.category_id,
                            community_id=self.community_id,
                            slug="community",
                            title="Community",
                            color="#123456",
                            icon="*",
                        ),
                        EventCategory(
                            id=self.foreign_category_id,
                            community_id=self.other_community_id,
                            slug="community",
                            title="Foreign community",
                            color="#654321",
                            icon="*",
                        ),
                    ]
                )
                await session.flush()
                session.add(
                    Event(
                        id=self.event_id,
                        community_id=self.community_id,
                        title="Checkout event",
                        starts_at=self.now + timedelta(days=1),
                        category="community",
                        registration_mode="internal_paid",
                        visibility="public",
                        status="published",
                    )
                )
                await session.flush()
                session.add(
                    EventOccurrence(
                        id=self.occurrence_id,
                        event_id=self.event_id,
                        title="Checkout occurrence",
                        starts_at=self.now + timedelta(days=1),
                    )
                )
                await session.flush()
                session.add(
                    EventCapacityUnit(
                        id=self.capacity_unit_id,
                        event_id=self.event_id,
                        key="main",
                        title="Main hall",
                        capacity=10,
                    )
                )
                await session.flush()
                session.add(
                    EventParticipationOption(
                        id=self.option_id,
                        event_id=self.event_id,
                        title="Participation",
                        price_amount=self.price_amount,
                        price_currency="RUB",
                        option_type="participation",
                        allow_quantity=True,
                        min_quantity=1,
                        max_quantity=5,
                        counts_toward_capacity=True,
                        is_active=True,
                    )
                )
                await session.flush()
                session.add(
                    EventParticipationOptionCapacityUnit(
                        id=uuid4(),
                        event_id=self.event_id,
                        option_id=self.option_id,
                        capacity_unit_id=self.capacity_unit_id,
                        seats_per_quantity=1,
                    )
                )

    async def asyncTearDown(self) -> None:
        try:
            # The cleanup is scoped to the rows of this test. The ledger,
            # the reservations and the option selections are shared with
            # the other tests of the disposable database, so an
            # unrestricted delete would destroy their data.
            event_ids = [
                self.event_id,
                *self.foreign_event_ids,
                *self.extra_event_ids,
            ]
            registration_ids = select(EventRegistration.id).where(
                EventRegistration.event_id.in_(event_ids)
            )
            async with AsyncSessionLocal() as session:
                async with session.begin():
                    await session.execute(
                        delete(PaymentAttempt).where(
                            PaymentAttempt.registration_id.in_(registration_ids)
                        )
                    )
                    await session.execute(
                        delete(EventRegistrationCapacityReservation).where(
                            EventRegistrationCapacityReservation.registration_id.in_(
                                registration_ids
                            )
                        )
                    )
                    await session.execute(
                        delete(EventRegistrationOptionSelection).where(
                            EventRegistrationOptionSelection.registration_id.in_(
                                registration_ids
                            )
                        )
                    )
                    await session.execute(
                        delete(EventRegistration).where(
                            EventRegistration.event_id.in_(event_ids)
                        )
                    )
                    await session.execute(
                        delete(EventParticipationOptionCapacityUnit).where(
                            EventParticipationOptionCapacityUnit.event_id.in_(
                                event_ids
                            )
                        )
                    )
                    await session.execute(
                        delete(EventParticipationOption).where(
                            EventParticipationOption.event_id.in_(event_ids)
                        )
                    )
                    await session.execute(
                        delete(EventCapacityUnit).where(
                            EventCapacityUnit.event_id.in_(event_ids)
                        )
                    )
                    await session.execute(
                        delete(EventOccurrence).where(
                            EventOccurrence.event_id.in_(event_ids)
                        )
                    )
                    await session.execute(
                        delete(Event).where(Event.id.in_(event_ids))
                    )
                    await session.execute(
                        delete(EventCategory).where(
                            EventCategory.id.in_(
                                [self.category_id, self.foreign_category_id]
                            )
                        )
                    )
                    await session.execute(
                        delete(AppUser).where(
                            AppUser.id.in_([self.user_id, self.other_user_id])
                        )
                    )
                    await session.execute(
                        delete(Community).where(
                            Community.id.in_(
                                [self.community_id, self.other_community_id]
                            )
                        )
                    )
        finally:
            # The application engine keeps pooled connections that belong
            # to one event loop, so it is disposed after every test.
            await engine.dispose()

    # helpers -----------------------------------------------------------

    def _service(
        self,
        provider: Any,
        *,
        enabled: bool = True,
        clock: Any = None,
        origin: str = _RETURN_ORIGIN,
        merchant_id: str = _MERCHANT_ID,
        expected_test_mode: bool = True,
        session_factory: Any = None,
    ) -> PaymentCheckoutService:
        return PaymentCheckoutService(
            session_factory=session_factory or AsyncSessionLocal,
            provider=provider,
            merchant_id=merchant_id,
            expected_test_mode=expected_test_mode,
            return_origin=origin,
            clock=clock if clock is not None else self.clock,
            enabled=enabled,
        )

    def _adapter(
        self,
        handler: Any,
        *,
        shop_id: str = _MERCHANT_ID,
        expected_test_mode: bool = True,
    ) -> YooKassaClient:
        return YooKassaClient(
            shop_id=shop_id,
            secret="test-secret",
            expected_test_mode=expected_test_mode,
            allowed_return_url_hosts=frozenset({"payments.example.invalid"}),
            transport=httpx.MockTransport(handler),
        )

    def _payload(
        self,
        *,
        option_id: UUID | None = None,
        quantity: int = 1,
        with_occurrence: bool = True,
        seats_count: int = 1,
    ) -> RegisterEventRequest:
        return RegisterEventRequest(
            occurrence_id=self.occurrence_id if with_occurrence else None,
            seats_count=seats_count,
            option_selections=[
                {
                    "option_id": option_id or self.option_id,
                    "quantity": quantity,
                }
            ],
        )

    def _payload_for_option(
        self,
        option_id: UUID,
        *,
        quantity: int = 1,
    ) -> RegisterEventRequest:
        return RegisterEventRequest(
            occurrence_id=None,
            seats_count=1,
            option_selections=[
                {"option_id": option_id, "quantity": quantity}
            ],
        )

    async def _user(self, user_id: UUID | None = None) -> AppUser:
        async with AsyncSessionLocal() as session:
            user = await session.scalar(
                select(AppUser).where(AppUser.id == (user_id or self.user_id))
            )
        assert user is not None
        return user

    async def _checkout(
        self,
        service: PaymentCheckoutService,
        *,
        user_id: UUID | None = None,
        payload: RegisterEventRequest | None = None,
        event_id: UUID | None = None,
    ) -> Any:
        return await service.start_checkout(
            user=await self._user(user_id),
            event_id=event_id or self.event_id,
            payload=payload if payload is not None else self._payload(),
            source_channel="mobile",
        )

    async def _registrations(self) -> list[EventRegistration]:
        async with AsyncSessionLocal() as session:
            return list(
                await session.scalars(
                    select(EventRegistration).where(
                        EventRegistration.event_id == self.event_id
                    )
                )
            )

    async def _attempts(self) -> list[PaymentAttempt]:
        async with AsyncSessionLocal() as session:
            return list(
                await session.scalars(
                    select(PaymentAttempt)
                    .join(
                        EventRegistration,
                        EventRegistration.id == PaymentAttempt.registration_id,
                    )
                    .where(EventRegistration.event_id == self.event_id)
                    .order_by(PaymentAttempt.created_at, PaymentAttempt.id)
                )
            )

    async def _reservations(self) -> list[EventRegistrationCapacityReservation]:
        async with AsyncSessionLocal() as session:
            return list(
                await session.scalars(
                    select(EventRegistrationCapacityReservation)
                    .join(
                        EventRegistration,
                        EventRegistration.id
                        == EventRegistrationCapacityReservation.registration_id,
                    )
                    .where(EventRegistration.event_id == self.event_id)
                )
            )

    async def _selections(self) -> list[EventRegistrationOptionSelection]:
        async with AsyncSessionLocal() as session:
            return list(
                await session.scalars(
                    select(EventRegistrationOptionSelection).join(
                        EventRegistration,
                        EventRegistration.id
                        == EventRegistrationOptionSelection.registration_id,
                    ).where(EventRegistration.event_id == self.event_id)
                )
            )

    async def _set_capacity(self, capacity: int | None) -> None:
        async with AsyncSessionLocal() as session:
            async with session.begin():
                unit = await session.scalar(
                    select(EventCapacityUnit).where(
                        EventCapacityUnit.id == self.capacity_unit_id
                    )
                )
                assert unit is not None
                unit.capacity = capacity

    async def _set_option_price(self, amount: int) -> None:
        async with AsyncSessionLocal() as session:
            async with session.begin():
                option = await session.scalar(
                    select(EventParticipationOption).where(
                        EventParticipationOption.id == self.option_id
                    )
                )
                assert option is not None
                option.price_amount = amount

    async def _set_option_currency(self, currency: str) -> None:
        async with AsyncSessionLocal() as session:
            async with session.begin():
                option = await session.scalar(
                    select(EventParticipationOption).where(
                        EventParticipationOption.id == self.option_id
                    )
                )
                assert option is not None
                option.price_currency = currency

    async def _set_option_active(self, is_active: bool) -> None:
        async with AsyncSessionLocal() as session:
            async with session.begin():
                option = await session.scalar(
                    select(EventParticipationOption).where(
                        EventParticipationOption.id == self.option_id
                    )
                )
                assert option is not None
                option.is_active = is_active

    async def _set_registration_window(
        self,
        *,
        opens_at: datetime | None = None,
        closes_at: datetime | None = None,
    ) -> None:
        async with AsyncSessionLocal() as session:
            async with session.begin():
                occurrence = await session.scalar(
                    select(EventOccurrence).where(
                        EventOccurrence.id == self.occurrence_id
                    )
                )
                assert occurrence is not None
                occurrence.registration_opens_at = opens_at
                occurrence.registration_closes_at = closes_at

    async def _set_registration_mode(self, mode: str) -> None:
        async with AsyncSessionLocal() as session:
            async with session.begin():
                event = await session.scalar(
                    select(Event).where(Event.id == self.event_id)
                )
                assert event is not None
                event.registration_mode = mode

    async def _set_registration_status(
        self,
        registration_id: UUID,
        status: str,
    ) -> None:
        """Change the status of a registration without touching its rows."""
        async with AsyncSessionLocal() as session:
            async with session.begin():
                stored = await session.scalar(
                    select(EventRegistration).where(
                        EventRegistration.id == registration_id
                    )
                )
                assert stored is not None
                stored.status = status
                stored.cancelled_at = self.now
                stored.updated_at = self.now

    async def _create_option(
        self,
        *,
        price_amount: int,
        price_currency: str = "RUB",
        option_type: str = "participation",
        is_donation: bool = False,
        counts_toward_capacity: bool = True,
    ) -> UUID:
        """Add another participation option to the event of this test."""
        option_id = uuid4()
        async with AsyncSessionLocal() as session:
            async with session.begin():
                session.add(
                    EventParticipationOption(
                        id=option_id,
                        event_id=self.event_id,
                        title=f"Option {option_id.hex[:8]}",
                        price_amount=price_amount,
                        price_currency=price_currency,
                        option_type=option_type,
                        allow_quantity=False,
                        min_quantity=1,
                        max_quantity=1,
                        counts_toward_capacity=counts_toward_capacity,
                        is_donation=is_donation,
                        is_active=True,
                    )
                )
                await session.flush()
                if counts_toward_capacity and not is_donation:
                    session.add(
                        EventParticipationOptionCapacityUnit(
                            id=uuid4(),
                            event_id=self.event_id,
                            option_id=option_id,
                            capacity_unit_id=self.capacity_unit_id,
                            seats_per_quantity=1,
                        )
                    )
        return option_id

    async def _create_capacity_unit(self, *, key: str) -> UUID:
        """Add another capacity unit to the event of this test."""
        unit_id = uuid4()
        async with AsyncSessionLocal() as session:
            async with session.begin():
                session.add(
                    EventCapacityUnit(
                        id=unit_id,
                        event_id=self.event_id,
                        key=key,
                        title=f"Unit {key}",
                        capacity=10,
                    )
                )
        return unit_id

    async def _map_option_to_capacity_unit(
        self,
        option_id: UUID,
        capacity_unit_id: UUID,
        seats_per_quantity: int,
    ) -> None:
        """Map a participation option to one more capacity unit."""
        async with AsyncSessionLocal() as session:
            async with session.begin():
                session.add(
                    EventParticipationOptionCapacityUnit(
                        id=uuid4(),
                        event_id=self.event_id,
                        option_id=option_id,
                        capacity_unit_id=capacity_unit_id,
                        seats_per_quantity=seats_per_quantity,
                    )
                )

    async def _create_event_with_mode(
        self,
        *,
        mode: str,
        option_price: int = 1500,
        option_type: str = "participation",
        is_donation: bool = False,
    ) -> tuple[UUID, UUID]:
        """Add an extra event with its own option and return both ids."""
        event_id = uuid4()
        option_id = uuid4()
        async with AsyncSessionLocal() as session:
            async with session.begin():
                session.add(
                    Event(
                        id=event_id,
                        community_id=self.community_id,
                        title="Extra event",
                        starts_at=self.now + timedelta(days=1),
                        category="community",
                        registration_mode=mode,
                        visibility="public",
                        status="published",
                    )
                )
                await session.flush()
                session.add(
                    EventParticipationOption(
                        id=option_id,
                        event_id=event_id,
                        title="Extra option",
                        price_amount=option_price,
                        price_currency="RUB",
                        option_type=option_type,
                        allow_quantity=False,
                        min_quantity=1,
                        max_quantity=1,
                        counts_toward_capacity=not is_donation,
                        is_donation=is_donation,
                        is_active=True,
                    )
                )
        self.extra_event_ids.append(event_id)
        return event_id, option_id

    async def _create_registration_with_option(
        self,
        option_id: UUID,
    ) -> EventRegistration:
        """Create a registration of the event with another selection."""
        user = await self._user()
        async with AsyncSessionLocal() as session:
            async with session.begin():
                result = await registrations_service.register_user_for_event(
                    session,
                    user=user,
                    event_id=self.event_id,
                    payload=self._payload(option_id=option_id),
                    source_channel="mobile",
                )
                registration = result.registration
        return registration

    async def _create_foreign_event(self) -> UUID:
        event_id = uuid4()
        async with AsyncSessionLocal() as session:
            async with session.begin():
                session.add(
                    Event(
                        id=event_id,
                        community_id=self.other_community_id,
                        title="Foreign event",
                        starts_at=self.now + timedelta(days=1),
                        category="community",
                        registration_mode="internal_paid",
                        visibility="members_only",
                        status="published",
                    )
                )
        self.foreign_event_ids.append(event_id)
        return event_id

    async def _create_legacy_registration(self) -> EventRegistration:
        """Create a confirmed registration with the canonical service."""
        user = await self._user()
        async with AsyncSessionLocal() as session:
            async with session.begin():
                result = await registrations_service.register_user_for_event(
                    session,
                    user=user,
                    event_id=self.event_id,
                    payload=self._payload(),
                    source_channel="mobile",
                )
                registration = result.registration
        return registration

    # tests -------------------------------------------------------------

    async def test_disabled_checkout_mutates_nothing_and_calls_no_provider(self):
        provider = _StubProvider()
        service = self._service(provider, enabled=False)

        with self.assertRaises(CheckoutDisabledError):
            await self._checkout(service)

        self.assertEqual(provider.calls, [])
        self.assertEqual(await self._registrations(), [])
        self.assertEqual(await self._attempts(), [])
        self.assertEqual(await self._reservations(), [])

    async def test_checkout_registers_the_authenticated_owner_only(self):
        provider = _StubProvider()
        service = self._service(provider)

        result = await self._checkout(service, user_id=self.user_id)

        registrations = await self._registrations()
        self.assertEqual(len(registrations), 1)
        self.assertEqual(registrations[0].user_id, self.user_id)
        self.assertEqual(result.registration_id, registrations[0].id)

    async def test_cross_community_event_is_rejected(self):
        event_id = await self._create_foreign_event()
        provider = _StubProvider()
        service = self._service(provider)

        with self.assertRaises(HTTPException) as context:
            await self._checkout(service, event_id=event_id)

        self.assertEqual(context.exception.status_code, 404)
        self.assertEqual(provider.calls, [])
        self.assertEqual(await self._attempts(), [])

    async def test_closed_registration_window_is_rejected(self):
        await self._set_registration_window(
            opens_at=self.now - timedelta(days=2),
            closes_at=self.now - timedelta(hours=1),
        )
        provider = _StubProvider()
        service = self._service(provider)

        with self.assertRaises(HTTPException) as context:
            await self._checkout(service)

        self.assertEqual(context.exception.status_code, 409)
        self.assertEqual(context.exception.detail["code"], "registration_closed")
        self.assertEqual(provider.calls, [])
        self.assertEqual(await self._registrations(), [])
        self.assertEqual(await self._attempts(), [])

    async def test_not_yet_open_registration_window_is_rejected(self):
        await self._set_registration_window(opens_at=self.now + timedelta(hours=1))
        provider = _StubProvider()
        service = self._service(provider)

        with self.assertRaises(HTTPException) as context:
            await self._checkout(service)

        self.assertEqual(context.exception.status_code, 409)
        self.assertEqual(
            context.exception.detail["code"],
            "registration_not_open",
        )
        self.assertEqual(provider.calls, [])
        self.assertEqual(await self._attempts(), [])

    async def test_inactive_participation_option_is_rejected(self):
        await self._set_option_active(False)
        provider = _StubProvider()
        service = self._service(provider)

        with self.assertRaises(HTTPException) as context:
            await self._checkout(service)

        self.assertEqual(context.exception.status_code, 422)
        self.assertEqual(provider.calls, [])
        self.assertEqual(await self._registrations(), [])
        self.assertEqual(await self._attempts(), [])

    async def test_missing_participation_option_is_rejected(self):
        provider = _StubProvider()
        service = self._service(provider)
        payload = RegisterEventRequest(
            occurrence_id=self.occurrence_id,
            seats_count=1,
        )

        with self.assertRaises(HTTPException) as context:
            await self._checkout(service, payload=payload)

        self.assertEqual(context.exception.status_code, 422)
        self.assertEqual(
            context.exception.detail["code"],
            "participation_option_required",
        )
        self.assertEqual(provider.calls, [])
        self.assertEqual(await self._attempts(), [])

    async def test_occurrence_is_required_for_a_paid_event(self):
        provider = _StubProvider()
        service = self._service(provider)

        with self.assertRaises(HTTPException) as context:
            await self._checkout(
                service,
                payload=self._payload(with_occurrence=False),
            )

        self.assertEqual(context.exception.status_code, 422)
        self.assertEqual(provider.calls, [])
        self.assertEqual(await self._attempts(), [])

    async def test_amount_is_calculated_from_the_server_price_snapshot(self):
        provider = _StubProvider()
        service = self._service(provider)

        result = await self._checkout(
            service,
            payload=self._payload(quantity=2),
        )

        self.assertEqual(result.amount_kopecks, 300000)
        self.assertEqual(result.currency, "RUB")
        self.assertEqual(provider.calls[0]["amount_kopecks"], 300000)
        attempts = await self._attempts()
        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0].amount_kopecks, 300000)
        self.assertEqual(attempts[0].currency, "RUB")
        selections = await self._selections()
        self.assertEqual(len(selections), 1)
        self.assertEqual(selections[0].unit_price_amount, 1500)
        self.assertEqual(selections[0].total_amount, 3000)

    async def test_a_client_supplied_amount_is_refused_by_the_schema(self):
        with self.assertRaises(ValidationError):
            RegisterEventRequest(
                occurrence_id=self.occurrence_id,
                seats_count=1,
                option_selections=[
                    {"option_id": self.option_id, "quantity": 1}
                ],
                amount_kopecks=1,
            )

    async def test_provider_request_carries_the_exact_amount_and_operation_id(self):
        observed: dict[str, Any] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            payload = json.loads(request.content)
            observed["body"] = payload
            observed["idempotency_key"] = request.headers["Idempotence-Key"]
            return httpx.Response(
                200,
                json=_provider_body(
                    amount_value=payload["amount"]["value"],
                    operation_id=payload["metadata"]["operation_id"],
                ),
            )

        service = self._service(self._adapter(handler))

        result = await self._checkout(service, payload=self._payload(quantity=2))

        self.assertEqual(result.outcome, OUTCOME_PAYMENT_CREATED)
        self.assertEqual(observed["body"]["amount"]["value"], "3000.00")
        self.assertEqual(observed["body"]["amount"]["currency"], "RUB")
        self.assertEqual(observed["body"]["capture"], True)
        self.assertEqual(
            observed["body"]["confirmation"]["return_url"],
            f"{_RETURN_ORIGIN}{RETURN_TARGET_PATH}",
        )
        attempts = await self._attempts()
        self.assertEqual(len(attempts), 1)
        self.assertEqual(
            observed["idempotency_key"],
            attempts[0].idempotency_key,
        )
        self.assertEqual(
            observed["body"]["metadata"]["operation_id"],
            str(attempts[0].operation_id),
        )

    async def test_unsupported_currency_is_refused(self):
        await self._set_option_currency("USD")
        provider = _StubProvider()
        service = self._service(provider)

        with self.assertRaises(CheckoutAmountError):
            await self._checkout(service)

        self.assertEqual(provider.calls, [])
        self.assertEqual(await self._attempts(), [])


    def test_amount_validation_rejects_invalid_snapshots(self):
        def _snapshot(
            *,
            quantity: int = 1,
            unit_price_amount: int = 10,
            total_amount: int | None = None,
            amount_rubles: object = None,
            currency: str | None = "RUB",
            selection_currency: str = "RUB",
        ) -> Any:
            if total_amount is None:
                total_amount = unit_price_amount * quantity
            if amount_rubles is None:
                amount_rubles = total_amount
            return registrations_service.RegistrationPriceSnapshot(
                selections=(
                    registrations_service.RegistrationSelectionSnapshot(
                        option_id=self.option_id,
                        quantity=quantity,
                        unit_price_amount=unit_price_amount,
                        total_amount=total_amount,
                        currency=selection_currency,
                        is_donation=False,
                    ),
                ),
                amount_rubles=amount_rubles,
                currency=currency,
            )

        # A valid snapshot is converted with integer arithmetic only.
        payable = payable_kopecks_from_snapshot(_snapshot())
        self.assertEqual(payable, 1000)
        self.assertIsInstance(payable, int)

        # A total that does not match its unit price and its quantity.
        with self.assertRaises(CheckoutAmountError):
            payable_kopecks_from_snapshot(_snapshot(total_amount=11))
        # An aggregate that does not match the sum of the selection totals.
        with self.assertRaises(CheckoutAmountError):
            payable_kopecks_from_snapshot(_snapshot(amount_rubles=9))
        # A negative or a malformed aggregate.
        with self.assertRaises(CheckoutAmountError):
            payable_kopecks_from_snapshot(_snapshot(amount_rubles=-1))
        with self.assertRaises(CheckoutAmountError):
            payable_kopecks_from_snapshot(_snapshot(amount_rubles="10"))
        # A quantity that is not a positive integer.
        with self.assertRaises(CheckoutAmountError):
            payable_kopecks_from_snapshot(_snapshot(quantity=0))
        # A unit price that is not a valid integer.
        with self.assertRaises(CheckoutAmountError):
            payable_kopecks_from_snapshot(_snapshot(unit_price_amount=-10))
        # A selection total that does not fit the storage of the snapshot.
        with self.assertRaises(CheckoutAmountError):
            payable_kopecks_from_snapshot(
                _snapshot(unit_price_amount=MAX_SELECTION_AMOUNT, quantity=2)
            )
        # Selections of different currencies.
        with self.assertRaises(CheckoutAmountError):
            payable_kopecks_from_snapshot(
                _snapshot(currency="RUB", selection_currency="USD")
            )
        # A currency that the ledger does not support.
        with self.assertRaises(CheckoutAmountError):
            payable_kopecks_from_snapshot(
                _snapshot(currency="USD", selection_currency="USD")
            )
        # A registration without a priced currency.
        with self.assertRaises(CheckoutNotPayableError):
            payable_kopecks_from_snapshot(_snapshot(currency=None))
        # A zero due registration is never payable.
        with self.assertRaises(CheckoutNotPayableError):
            payable_kopecks_from_snapshot(
                _snapshot(unit_price_amount=0, amount_rubles=0)
            )

    def test_several_valid_selections_can_exceed_the_ledger_limit(self):
        def _selection(total: int) -> Any:
            return registrations_service.RegistrationSelectionSnapshot(
                option_id=uuid4(),
                quantity=1,
                unit_price_amount=total,
                total_amount=total,
                currency="RUB",
                is_donation=False,
            )

        # A single selection stays below the limit of the ledger, because
        # the price of a participation option is a 32 bit integer.
        single = registrations_service.RegistrationPriceSnapshot(
            selections=(_selection(2_100_000_000),),
            amount_rubles=2_100_000_000,
            currency="RUB",
        )
        self.assertEqual(payable_kopecks_from_snapshot(single), 210_000_000_000)

        # Several individually valid selections exceed the limit of the
        # ledger together, so the aggregate has to be validated as well.
        aggregate = registrations_service.RegistrationPriceSnapshot(
            selections=tuple(_selection(2_100_000_000) for _ in range(5)),
            amount_rubles=10_500_000_000,
            currency="RUB",
        )
        with self.assertRaises(CheckoutAmountError):
            payable_kopecks_from_snapshot(aggregate)

    async def test_zero_due_registration_is_never_sent_to_the_provider(self):
        await self._set_option_price(0)
        provider = _StubProvider()
        service = self._service(provider)

        with self.assertRaises(CheckoutNotPayableError):
            await self._checkout(service)

        self.assertEqual(provider.calls, [])
        self.assertEqual(await self._registrations(), [])
        self.assertEqual(await self._attempts(), [])
        self.assertEqual(await self._reservations(), [])

    async def test_legacy_gatewayless_registration_is_never_sent_to_the_provider(self):
        registration = await self._create_legacy_registration()
        self.assertEqual(registration.status, "confirmed")
        provider = _StubProvider()
        service = self._service(provider)

        with self.assertRaises(CheckoutNotPayableError):
            await self._checkout(service)

        self.assertEqual(provider.calls, [])
        self.assertEqual(await self._attempts(), [])
        registrations = await self._registrations()
        self.assertEqual(len(registrations), 1)
        self.assertEqual(registrations[0].status, "confirmed")

    async def test_pending_registration_and_capacity_reservation_are_created(self):
        provider = _StubProvider()
        service = self._service(provider)

        await self._checkout(service)

        registrations = await self._registrations()
        self.assertEqual(len(registrations), 1)
        registration = registrations[0]
        self.assertEqual(registration.status, "pending")
        self.assertIsNone(registration.confirmed_at)
        self.assertEqual(registration.payment_status, "pending")
        self.assertEqual(registration.seats_count, 1)

        reservations = await self._reservations()
        self.assertEqual(len(reservations), 1)
        self.assertEqual(reservations[0].capacity_unit_id, self.capacity_unit_id)
        self.assertEqual(reservations[0].seats_count, 1)
        self.assertEqual(reservations[0].registration_id, registration.id)

    async def test_last_seat_allows_only_one_registration(self):
        await self._set_capacity(1)
        provider = _StubProvider()
        service = self._service(provider)

        results = await asyncio.gather(
            self._checkout(service, user_id=self.user_id),
            self._checkout(service, user_id=self.other_user_id),
            return_exceptions=True,
        )

        successes = [item for item in results if not isinstance(item, Exception)]
        failures = [item for item in results if isinstance(item, Exception)]
        self.assertEqual(len(successes), 1)
        self.assertEqual(len(failures), 1)
        self.assertIsInstance(failures[0], HTTPException)
        self.assertEqual(failures[0].status_code, 409)
        self.assertEqual(
            failures[0].detail["code"],
            "capacity_unavailable",
        )
        self.assertEqual(len(await self._registrations()), 1)
        self.assertEqual(len(await self._attempts()), 1)

    async def test_concurrent_checkout_creates_one_attempt_and_one_request(self):
        provider = _StubProvider()
        service = self._service(provider)

        results = await asyncio.gather(
            self._checkout(service),
            self._checkout(service),
            return_exceptions=True,
        )

        for item in results:
            self.assertNotIsInstance(item, Exception)
        outcomes = sorted(item.outcome for item in results)
        self.assertEqual(
            outcomes,
            [OUTCOME_PAYMENT_EXISTING, OUTCOME_PAYMENT_CREATED],
        )
        self.assertEqual(len(provider.calls), 1)
        self.assertEqual(len(await self._attempts()), 1)
        self.assertEqual(len(await self._registrations()), 1)
        self.assertEqual(len(await self._reservations()), 1)

    async def test_operation_identity_and_idempotency_key_are_stable(self):
        provider = _StubProvider()
        service = self._service(provider)

        await self._checkout(service)

        attempts = await self._attempts()
        self.assertEqual(len(attempts), 1)
        attempt = attempts[0]
        self.assertEqual(
            attempt.operation_id,
            UUID(operation_id_for_idempotency_key(attempt.idempotency_key)),
        )
        self.assertLessEqual(len(attempt.idempotency_key), 64)
        self.assertRegex(attempt.idempotency_key, r"^[0-9a-zA-Z+._-]{1,64}$")
        self.assertNotIn(str(self.user_id), attempt.idempotency_key)
        self.assertEqual(provider.calls[0]["idempotency_key"], attempt.idempotency_key)
        self.assertEqual(attempt.return_target_version, 1)
        self.assertEqual(
            attempt.return_target_kind,
            "event_registration_payment_return",
        )
        self.assertEqual(attempt.return_target_path, RETURN_TARGET_PATH)
        expected_digest = hashlib.sha256(
            f"{_RETURN_ORIGIN}{RETURN_TARGET_PATH}".encode("utf-8")
        ).hexdigest()
        self.assertEqual(attempt.return_url_sha256, expected_digest)
        self.assertEqual(attempt.merchant_id, _MERCHANT_ID)
        self.assertTrue(attempt.is_test_mode)

    async def test_committed_ledger_is_visible_before_the_provider_call(self):
        observed: dict[str, Any] = {}

        async def before_return() -> None:
            async with AsyncSessionLocal() as session:
                attempt = await session.scalar(
                    select(PaymentAttempt)
                    .join(
                        EventRegistration,
                        EventRegistration.id == PaymentAttempt.registration_id,
                    )
                    .where(EventRegistration.event_id == self.event_id)
                )
                observed["attempt"] = attempt

        provider = _StubProvider(before_return=before_return)
        service = self._service(provider)

        await self._checkout(service)

        attempt = observed["attempt"]
        self.assertIsNotNone(attempt)
        self.assertEqual(attempt.state, "submitting")
        self.assertIsNotNone(attempt.first_submitted_at)
        self.assertIsNotNone(attempt.idempotency_deadline_at)

    async def test_no_database_lock_is_held_during_the_provider_request(self):
        async def before_return() -> None:
            async with AsyncSessionLocal() as session:
                async with session.begin():
                    await asyncio.wait_for(
                        session.scalar(
                            select(Event)
                            .where(Event.id == self.event_id)
                            .with_for_update()
                        ),
                        timeout=15,
                    )

        provider = _StubProvider(before_return=before_return)
        service = self._service(provider)

        result = await self._checkout(service)

        self.assertEqual(result.outcome, OUTCOME_PAYMENT_CREATED)

    async def test_provider_amount_mismatch_is_refused(self):
        provider = _StubProvider(
            payment=YooKassaPayment(
                payment_id=_PROVIDER_PAYMENT_ID,
                status=YooKassaPaymentStatus.PENDING,
                amount_kopecks=1,
                currency="RUB",
                operation_id=operation_id_for_idempotency_key("chk-other"),
                confirmation_url=_CONFIRMATION_URL,
                test_mode=True,
            )
        )
        service = self._service(provider)

        with self.assertRaises(CheckoutProviderError):
            await self._checkout(service)

        attempts = await self._attempts()
        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0].state, "unknown")
        self.assertIsNone(attempts[0].provider_payment_id)

    async def test_provider_currency_mismatch_is_refused(self):
        provider = _StubProvider(
            payment=YooKassaPayment(
                payment_id=_PROVIDER_PAYMENT_ID,
                status=YooKassaPaymentStatus.PENDING,
                amount_kopecks=150000,
                currency="USD",
                operation_id=operation_id_for_idempotency_key("chk-other"),
                confirmation_url=_CONFIRMATION_URL,
                test_mode=True,
            )
        )
        service = self._service(provider)

        with self.assertRaises(CheckoutProviderError):
            await self._checkout(service)

        attempts = await self._attempts()
        self.assertEqual(attempts[0].state, "unknown")

    async def test_provider_mode_mismatch_is_refused(self):
        provider = _StubProvider(
            payment=YooKassaPayment(
                payment_id=_PROVIDER_PAYMENT_ID,
                status=YooKassaPaymentStatus.PENDING,
                amount_kopecks=150000,
                currency="RUB",
                operation_id=operation_id_for_idempotency_key("chk-other"),
                confirmation_url=_CONFIRMATION_URL,
                test_mode=False,
            )
        )
        service = self._service(provider)

        with self.assertRaises(CheckoutProviderError):
            await self._checkout(service)

        attempts = await self._attempts()
        self.assertEqual(attempts[0].state, "unknown")

    async def test_provider_operation_identity_mismatch_is_refused(self):
        provider = _StubProvider(
            payment=YooKassaPayment(
                payment_id=_PROVIDER_PAYMENT_ID,
                status=YooKassaPaymentStatus.PENDING,
                amount_kopecks=150000,
                currency="RUB",
                operation_id=operation_id_for_idempotency_key("chk-other"),
                confirmation_url=_CONFIRMATION_URL,
                test_mode=True,
            )
        )
        service = self._service(provider)

        with self.assertRaises(CheckoutProviderError):
            await self._checkout(service)

        attempts = await self._attempts()
        self.assertEqual(attempts[0].state, "unknown")

    async def test_return_url_digest_mismatch_stops_the_request(self):
        provider = _StubProvider()
        service = self._service(provider)
        registration = await self._create_pending_registration()
        tampered_digest = hashlib.sha256(b"https://evil.example.invalid").hexdigest()
        await self._insert_attempt(registration, digest=tampered_digest)

        with self.assertRaises(CheckoutStateError):
            await self._checkout(service)

        self.assertEqual(provider.calls, [])
        attempts = await self._attempts()
        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0].state, "submitting")

    async def test_foreign_trusted_origin_stops_the_request(self):
        provider = _StubProvider()
        registration = await self._create_pending_registration()
        await self._insert_attempt(registration)
        service = self._service(
            provider,
            origin="https://other.example.invalid",
        )

        with self.assertRaises(CheckoutStateError):
            await self._checkout(service)

        self.assertEqual(provider.calls, [])
        attempts = await self._attempts()
        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0].state, "submitting")

    async def test_timeout_is_recorded_as_an_unknown_outcome(self):
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("timeout", request=request)

        service = self._service(self._adapter(handler))

        with self.assertRaises(CheckoutProviderError):
            await self._checkout(service)

        attempts = await self._attempts()
        self.assertEqual(len(attempts), 1)
        attempt = attempts[0]
        self.assertEqual(attempt.state, "unknown")
        self.assertIsNone(attempt.provider_payment_id)
        self.assertEqual(
            attempt.operation_id,
            UUID(operation_id_for_idempotency_key(attempt.idempotency_key)),
        )
        self.assertIsNotNone(attempt.first_submitted_at)
        registrations = await self._registrations()
        self.assertEqual(registrations[0].status, "pending")
        self.assertEqual(len(await self._reservations()), 1)

    async def test_ambiguous_provider_response_is_recorded_as_unknown(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(500, json={"code": "internal_server_error"})

        service = self._service(self._adapter(handler))

        with self.assertRaises(CheckoutProviderError):
            await self._checkout(service)

        attempts = await self._attempts()
        self.assertEqual(attempts[0].state, "unknown")
        self.assertEqual(len(await self._reservations()), 1)

    async def test_interrupted_submission_is_recovered_without_a_second_payment(
        self,
    ):
        provider = _StubProvider()
        service = self._service(provider)

        registration = await self._create_pending_registration()
        await self._insert_attempt(registration)

        result = await self._checkout(service)

        self.assertEqual(result.outcome, OUTCOME_PAYMENT_EXISTING)
        self.assertEqual(result.attempt_state, "submitting")
        self.assertTrue(result.requires_reconciliation)
        self.assertEqual(provider.calls, [])
        self.assertEqual(len(await self._attempts()), 1)
        self.assertEqual(len(await self._registrations()), 1)

    async def test_no_duplicate_attempt_after_a_restart(self):
        provider = _StubProvider()
        service = self._service(provider)

        first = await self._checkout(service)

        restarted = self._service(provider, clock=_FakeClock(self.now))
        second = await self._checkout(restarted)

        self.assertEqual(first.outcome, OUTCOME_PAYMENT_CREATED)
        self.assertEqual(second.outcome, OUTCOME_PAYMENT_EXISTING)
        self.assertEqual(second.attempt_id, first.attempt_id)
        self.assertEqual(second.idempotency_key, first.idempotency_key)
        self.assertEqual(second.operation_id, first.operation_id)
        self.assertIsNone(second.confirmation_url)
        self.assertEqual(len(provider.calls), 1)
        self.assertEqual(len(await self._attempts()), 1)

    async def test_expired_idempotency_window_is_never_resubmitted(self):
        clock = _FakeClock(self.now)
        provider = _StubProvider()
        service = self._service(provider, clock=clock)

        await self._checkout(service)

        clock.move_to(self.now + timedelta(hours=25))
        result = await self._checkout(service)

        self.assertEqual(result.outcome, OUTCOME_PAYMENT_EXISTING)
        self.assertTrue(result.requires_reconciliation)
        self.assertEqual(len(provider.calls), 1)
        self.assertEqual(len(await self._attempts()), 1)

    async def test_request_after_the_deadline_is_refused(self):
        clock = _FakeClock(self.now)
        provider = _StubProvider()
        service = self._service(provider, clock=clock)
        clock.jump_to(self.now + timedelta(hours=25), after=1)

        with self.assertRaises(CheckoutStateError):
            await self._checkout(service)

        self.assertEqual(provider.calls, [])
        attempts = await self._attempts()
        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0].state, "submitting")

    async def test_hold_is_not_released_and_registration_is_not_confirmed(self):
        provider = _StubProvider()
        service = self._service(provider)

        result = await self._checkout(service)

        registrations = await self._registrations()
        self.assertEqual(registrations[0].status, "pending")
        self.assertIsNone(registrations[0].confirmed_at)
        self.assertEqual(registrations[0].payment_status, "pending")
        self.assertEqual(len(await self._reservations()), 1)
        attempts = await self._attempts()
        self.assertEqual(attempts[0].state, "pending")
        self.assertEqual(attempts[0].provider_payment_id, _PROVIDER_PAYMENT_ID)
        self.assertEqual(result.confirmation_url, _CONFIRMATION_URL)
        self.assertNotEqual(result.attempt_state, "succeeded")

        await self._set_capacity(1)
        with self.assertRaises(HTTPException) as context:
            await self._checkout(service, user_id=self.other_user_id)
        self.assertEqual(context.exception.status_code, 409)
        self.assertEqual(
            context.exception.detail["code"],
            "capacity_unavailable",
        )

    async def test_free_registration_still_confirms_immediately(self):
        free_event_id = uuid4()
        free_option_id = uuid4()
        async with AsyncSessionLocal() as session:
            async with session.begin():
                session.add(
                    Event(
                        id=free_event_id,
                        community_id=self.community_id,
                        title="Free event",
                        starts_at=self.now + timedelta(days=1),
                        category="community",
                        registration_mode="internal_free",
                        visibility="public",
                        status="published",
                    )
                )
                await session.flush()
                session.add(
                    EventParticipationOption(
                        id=free_option_id,
                        event_id=free_event_id,
                        title="Free participation",
                        price_amount=0,
                        price_currency="RUB",
                        option_type="participation",
                        counts_toward_capacity=True,
                        is_active=True,
                    )
                )
        try:
            user = await self._user()
            payload = RegisterEventRequest(
                occurrence_id=None,
                seats_count=1,
                option_selections=[
                    {"option_id": free_option_id, "quantity": 1}
                ],
            )
            async with AsyncSessionLocal() as session:
                async with session.begin():
                    result = await registrations_service.register_user_for_event(
                        session,
                        user=user,
                        event_id=free_event_id,
                        payload=payload,
                        source_channel="mobile",
                    )
                    self.assertTrue(result.created)
                    self.assertEqual(result.registration.status, "confirmed")
                    self.assertIsNotNone(result.registration.confirmed_at)
                    self.assertEqual(result.registration.payment_status, "not_required")
        finally:
            async with AsyncSessionLocal() as session:
                async with session.begin():
                    await session.execute(
                        delete(EventRegistrationOptionSelection).where(
                            EventRegistrationOptionSelection.registration_id.in_(
                                select(EventRegistration.id).where(
                                    EventRegistration.event_id == free_event_id
                                )
                            )
                        )
                    )
                    await session.execute(
                        delete(EventRegistration).where(
                            EventRegistration.event_id == free_event_id
                        )
                    )
                    await session.execute(
                        delete(EventParticipationOption).where(
                            EventParticipationOption.event_id == free_event_id
                        )
                    )
                    await session.execute(
                        delete(Event).where(Event.id == free_event_id)
                    )

    async def test_legacy_paid_registration_still_confirms_immediately(self):
        registration = await self._create_legacy_registration()

        self.assertEqual(registration.status, "confirmed")
        self.assertIsNotNone(registration.confirmed_at)
        self.assertEqual(registration.payment_status, "pending")

    # a canceled attempt is never replaced ---------------------------

    async def test_an_authoritative_cancellation_does_not_authorize_a_replacement(
        self,
    ):
        provider = _StubProvider(status=YooKassaPaymentStatus.CANCELED)
        service = self._service(provider)

        first = await self._checkout(service)

        self.assertEqual(first.attempt_state, "canceled")
        self.assertEqual(len(provider.calls), 1)

        with self.assertRaises(CheckoutConflictError):
            await self._checkout(service)

        # The canceled attempt keeps its identity and its financial
        # history, the registration and its capacity hold survive and the
        # provider is never contacted a second time.
        attempts = await self._attempts()
        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0].id, first.attempt_id)
        self.assertEqual(attempts[0].state, "canceled")
        self.assertEqual(attempts[0].operation_id, first.operation_id)
        self.assertEqual(attempts[0].idempotency_key, first.idempotency_key)
        self.assertEqual(len(provider.calls), 1)
        self.assertEqual(len(await self._registrations()), 1)
        self.assertEqual(len(await self._reservations()), 1)

    async def test_a_cancellation_after_the_deadline_does_not_authorize_a_replacement(
        self,
    ):
        clock = _FakeClock(self.now)
        provider = _StubProvider(status=YooKassaPaymentStatus.CANCELED)
        service = self._service(provider, clock=clock)

        await self._checkout(service)

        clock.move_to(self.now + timedelta(hours=25))

        with self.assertRaises(CheckoutConflictError):
            await self._checkout(service)

        self.assertEqual(len(provider.calls), 1)
        self.assertEqual(len(await self._attempts()), 1)
        self.assertEqual(len(await self._registrations()), 1)
        self.assertEqual(len(await self._reservations()), 1)

    # the payment required mode is enforced ----------------------------

    async def test_the_checkout_records_the_capacity_topology_of_the_selection(
        self,
    ) -> None:
        """The selection stores the capacity units that reserved its seats."""
        provider = _StubProvider()
        service = self._service(provider)

        await self._checkout(service)

        selections = await self._selections()
        self.assertEqual(len(selections), 1)
        self.assertEqual(
            selections[0].capacity_topology_snapshot,
            [
                {
                    "capacity_unit_id": str(self.capacity_unit_id),
                    "seats_per_quantity": 1,
                }
            ],
        )
        self.assertEqual(len(await self._reservations()), 1)

    async def test_the_stored_topology_survives_a_changed_mapping(self) -> None:
        """The snapshot is written once and never follows the mapping."""
        option_id = await self._create_option(price_amount=1500)
        provider = _StubProvider()
        service = self._service(provider)
        payload = RegisterEventRequest(
            occurrence_id=self.occurrence_id,
            seats_count=1,
            option_selections=[{"option_id": option_id, "quantity": 1}],
        )

        await self._checkout(service, payload=payload)

        async with AsyncSessionLocal() as session:
            async with session.begin():
                await session.execute(
                    delete(EventParticipationOptionCapacityUnit).where(
                        EventParticipationOptionCapacityUnit.option_id == option_id
                    )
                )

        selections = await self._selections()
        self.assertEqual(len(selections), 1)
        self.assertEqual(
            selections[0].capacity_topology_snapshot,
            [
                {
                    "capacity_unit_id": str(self.capacity_unit_id),
                    "seats_per_quantity": 1,
                }
            ],
        )

    async def test_a_donation_selection_has_no_capacity_topology(self) -> None:
        """A selection that reserves no seat has no capacity topology."""
        donation_id = await self._create_option(
            price_amount=100,
            option_type="donation",
            is_donation=True,
        )
        provider = _StubProvider()
        service = self._service(provider)
        payload = RegisterEventRequest(
            occurrence_id=self.occurrence_id,
            seats_count=1,
            option_selections=[
                {"option_id": self.option_id, "quantity": 1},
                {"option_id": donation_id, "quantity": 1},
            ],
        )

        await self._checkout(service, payload=payload)

        selections = await self._selections()
        self.assertEqual(len(selections), 2)
        topology_by_option = {
            selection.option_id: selection.capacity_topology_snapshot
            for selection in selections
        }
        self.assertEqual(
            topology_by_option[self.option_id],
            [
                {
                    "capacity_unit_id": str(self.capacity_unit_id),
                    "seats_per_quantity": 1,
                }
            ],
        )
        self.assertIsNone(topology_by_option[donation_id])

    async def test_a_selection_without_a_capacity_counting_option_has_no_topology(
        self,
    ) -> None:
        """An option that reserves no seat stores a null topology."""
        option_id = await self._create_option(
            price_amount=100,
            option_type="other",
            counts_toward_capacity=False,
        )
        provider = _StubProvider()
        service = self._service(provider)
        payload = RegisterEventRequest(
            occurrence_id=self.occurrence_id,
            seats_count=1,
            option_selections=[
                {"option_id": self.option_id, "quantity": 1},
                {"option_id": option_id, "quantity": 1},
            ],
        )

        await self._checkout(service, payload=payload)

        selections = await self._selections()
        self.assertEqual(len(selections), 2)
        topology_by_option = {
            selection.option_id: selection.capacity_topology_snapshot
            for selection in selections
        }
        self.assertIsNone(topology_by_option[option_id])
        self.assertEqual(
            topology_by_option[self.option_id],
            [
                {
                    "capacity_unit_id": str(self.capacity_unit_id),
                    "seats_per_quantity": 1,
                }
            ],
        )

    async def test_the_checkout_stores_a_mapped_unit_exactly_once(self) -> None:
        """The stored topology names every mapped capacity unit once."""
        provider = _StubProvider()
        service = self._service(provider)

        await self._checkout(service)

        selections = await self._selections()
        self.assertEqual(len(selections), 1)
        topology = selections[0].capacity_topology_snapshot
        assert topology is not None
        self.assertEqual(len(topology), 1)
        self.assertEqual(
            [entry["capacity_unit_id"] for entry in topology],
            [str(self.capacity_unit_id)],
        )
        self.assertEqual(
            [entry["seats_per_quantity"] for entry in topology],
            [1],
        )
        reservations = await self._reservations()
        self.assertEqual(len(reservations), 1)

    async def test_the_checkout_stores_the_complete_multi_unit_topology(
        self,
    ) -> None:
        """An option that is mapped to two units stores both of them."""
        second_unit_id = await self._create_capacity_unit(key="second")
        await self._map_option_to_capacity_unit(
            self.option_id,
            second_unit_id,
            2,
        )
        provider = _StubProvider()
        service = self._service(provider)

        await self._checkout(service)

        selections = await self._selections()
        self.assertEqual(len(selections), 1)
        topology = selections[0].capacity_topology_snapshot
        assert topology is not None
        self.assertEqual(len(topology), 2)
        self.assertEqual(
            {
                entry["capacity_unit_id"]: entry["seats_per_quantity"]
                for entry in topology
            },
            {
                str(self.capacity_unit_id): 1,
                str(second_unit_id): 2,
            },
        )
        reservations = await self._reservations()
        self.assertEqual(len(reservations), 2)

    async def test_a_free_event_is_refused_before_a_payment_is_created(self):
        await self._set_registration_mode("internal_free")
        provider = _StubProvider()
        service = self._service(provider)

        with self.assertRaises(HTTPException) as context:
            await self._checkout(service)

        self.assertEqual(context.exception.status_code, 409)
        self.assertEqual(
            context.exception.detail["code"],
            "registration_mode_not_available",
        )
        self.assertEqual(provider.calls, [])
        self.assertEqual(await self._registrations(), [])
        self.assertEqual(await self._attempts(), [])
        self.assertEqual(await self._reservations(), [])

    async def test_a_free_event_with_a_priced_donation_is_refused(self):
        event_id, option_id = await self._create_event_with_mode(
            mode="internal_free",
            option_price=1000,
            option_type="donation",
            is_donation=True,
        )
        provider = _StubProvider()
        service = self._service(provider)

        with self.assertRaises(HTTPException) as context:
            await self._checkout(
                service,
                event_id=event_id,
                payload=self._payload_for_option(option_id),
            )

        self.assertEqual(context.exception.status_code, 409)
        self.assertEqual(
            context.exception.detail["code"],
            "registration_mode_not_available",
        )
        self.assertEqual(provider.calls, [])
        self.assertEqual(await self._attempts(), [])

    async def test_an_external_event_is_refused(self):
        event_id, option_id = await self._create_event_with_mode(
            mode="external_link",
        )
        provider = _StubProvider()
        service = self._service(provider)

        with self.assertRaises(HTTPException) as context:
            await self._checkout(
                service,
                event_id=event_id,
                payload=self._payload_for_option(option_id),
            )

        self.assertEqual(context.exception.status_code, 409)
        self.assertEqual(
            context.exception.detail["code"],
            "registration_mode_not_available",
        )
        self.assertEqual(provider.calls, [])
        self.assertEqual(await self._attempts(), [])

    async def test_a_disabled_event_is_refused(self):
        event_id, option_id = await self._create_event_with_mode(mode="none")
        provider = _StubProvider()
        service = self._service(provider)

        with self.assertRaises(HTTPException) as context:
            await self._checkout(
                service,
                event_id=event_id,
                payload=self._payload_for_option(option_id),
            )

        self.assertEqual(context.exception.status_code, 409)
        self.assertEqual(
            context.exception.detail["code"],
            "registration_mode_not_available",
        )
        self.assertEqual(provider.calls, [])
        self.assertEqual(await self._attempts(), [])

    # every registration of the purchase is accounted for --------------

    async def test_a_changed_selection_conflicts_with_the_open_operation(self):
        other_option_id = await self._create_option(price_amount=2500)
        provider = _StubProvider()
        service = self._service(provider)

        first = await self._checkout(service)

        with self.assertRaises(CheckoutConflictError):
            await self._checkout(
                service,
                payload=self._payload(option_id=other_option_id),
            )

        # The original operation is reused and never replaced.
        repeated = await self._checkout(service)
        self.assertEqual(repeated.outcome, OUTCOME_PAYMENT_EXISTING)
        self.assertEqual(repeated.attempt_id, first.attempt_id)
        self.assertEqual(repeated.idempotency_key, first.idempotency_key)
        self.assertEqual(len(provider.calls), 1)
        self.assertEqual(len(await self._attempts()), 1)
        self.assertEqual(len(await self._registrations()), 1)
        self.assertEqual(len(await self._reservations()), 1)

    async def test_concurrent_checkouts_with_different_selections_pay_once(self):
        other_option_id = await self._create_option(price_amount=2500)
        provider = _StubProvider()
        service = self._service(provider)

        results = await asyncio.gather(
            self._checkout(service),
            self._checkout(
                service,
                payload=self._payload(option_id=other_option_id),
            ),
            return_exceptions=True,
        )

        successes = [item for item in results if not isinstance(item, Exception)]
        failures = [item for item in results if isinstance(item, Exception)]
        self.assertEqual(len(successes), 1)
        self.assertEqual(len(failures), 1)
        self.assertIsInstance(failures[0], CheckoutConflictError)
        self.assertEqual(len(provider.calls), 1)
        self.assertEqual(len(await self._attempts()), 1)
        self.assertEqual(len(await self._registrations()), 1)
        self.assertEqual(len(await self._reservations()), 1)

    async def test_an_older_matching_payment_is_reused_despite_a_newer_registration(
        self,
    ):
        other_option_id = await self._create_option(price_amount=2500)
        provider = _StubProvider()
        service = self._service(provider)

        first = await self._checkout(service)
        original = (await self._registrations())[0]

        # Another flow creates a newer registration of the same event with
        # a different selection. The matching registration is the older
        # one, so it is only found when every registration is accounted for.
        await self._create_registration_with_option(other_option_id)
        reservations_before = await self._reservations()

        repeated = await self._checkout(service)

        self.assertEqual(repeated.outcome, OUTCOME_PAYMENT_EXISTING)
        self.assertEqual(repeated.attempt_id, first.attempt_id)
        self.assertEqual(repeated.registration_id, original.id)
        self.assertEqual(repeated.idempotency_key, first.idempotency_key)
        # The older payment is reused: no second provider request, no
        # second attempt and no additional capacity reservation.
        self.assertEqual(len(provider.calls), 1)
        self.assertEqual(len(await self._attempts()), 1)
        self.assertEqual(
            len(await self._reservations()),
            len(reservations_before),
        )
        # The original registration is not duplicated and the newer one is
        # never converted into a paid registration.
        self.assertEqual(len(await self._registrations()), 2)

    async def test_an_unresolved_attempt_survives_a_changed_registration_status(
        self,
    ):
        provider = _StubProvider()
        service = self._service(provider)

        registration = await self._create_pending_registration()
        attempt = await self._insert_attempt(registration, state="unknown")

        # The registration is canceled while its payment operation stays
        # unresolved.
        await self._set_registration_status(registration.id, "cancelled")

        result = await self._checkout(service)

        self.assertEqual(result.outcome, OUTCOME_PAYMENT_EXISTING)
        self.assertEqual(result.attempt_id, attempt.id)
        self.assertEqual(result.attempt_state, "unknown")
        self.assertTrue(result.requires_reconciliation)
        self.assertEqual(provider.calls, [])
        self.assertEqual(len(await self._attempts()), 1)
        self.assertEqual(len(await self._registrations()), 1)
        self.assertEqual(len(await self._reservations()), 1)

    # the merchant identity is bound to the adapter --------------------

    async def test_a_mismatched_merchant_identity_is_refused_before_any_mutation(
        self,
    ):
        def handler(request: httpx.Request) -> httpx.Response:
            raise AssertionError("the provider must not be contacted")

        service = self._service(self._adapter(handler, shop_id="shop-999999"))

        with self.assertRaises(CheckoutConfigurationError):
            await self._checkout(service)

        self.assertEqual(await self._registrations(), [])
        self.assertEqual(await self._attempts(), [])
        self.assertEqual(await self._reservations(), [])

    async def test_a_mismatched_provider_mode_is_refused_before_any_mutation(self):
        def handler(request: httpx.Request) -> httpx.Response:
            raise AssertionError("the provider must not be contacted")

        service = self._service(
            self._adapter(handler, expected_test_mode=False),
            expected_test_mode=True,
        )

        with self.assertRaises(CheckoutConfigurationError):
            await self._checkout(service)

        self.assertEqual(await self._registrations(), [])
        self.assertEqual(await self._attempts(), [])
        self.assertEqual(await self._reservations(), [])

    async def test_a_matching_adapter_configuration_is_accepted(self):
        observed: dict[str, Any] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            payload = json.loads(request.content)
            observed["body"] = payload
            return httpx.Response(
                200,
                json=_provider_body(
                    amount_value=payload["amount"]["value"],
                    operation_id=payload["metadata"]["operation_id"],
                ),
            )

        service = self._service(self._adapter(handler))

        result = await self._checkout(service)

        self.assertEqual(result.outcome, OUTCOME_PAYMENT_CREATED)
        attempts = await self._attempts()
        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0].provider, YOOKASSA_PROVIDER_NAME)
        self.assertEqual(attempts[0].merchant_id, _MERCHANT_ID)
        self.assertTrue(attempts[0].is_test_mode)
        self.assertEqual(observed["body"]["amount"]["value"], "1500.00")

    async def test_a_foreign_merchant_in_the_provider_response_is_refused(self):
        def handler(request: httpx.Request) -> httpx.Response:
            payload = json.loads(request.content)
            body = _provider_body(
                amount_value=payload["amount"]["value"],
                operation_id=payload["metadata"]["operation_id"],
            )
            body["recipient"] = {"account_id": "shop-999999"}
            return httpx.Response(200, json=body)

        service = self._service(self._adapter(handler))

        with self.assertRaises(CheckoutProviderError):
            await self._checkout(service)

        attempts = await self._attempts()
        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0].state, "unknown")

    # an ambiguous outcome stays recoverable ----------------------------

    async def test_an_interrupted_submission_keeps_the_durable_submitting_state(
        self,
    ):
        async def interrupt() -> None:
            raise asyncio.CancelledError()

        provider = _StubProvider(before_return=interrupt)
        service = self._service(provider)

        with self.assertRaises(asyncio.CancelledError):
            await self._checkout(service)

        attempts = await self._attempts()
        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0].state, "submitting")
        self.assertIsNotNone(attempts[0].first_submitted_at)
        self.assertEqual(len(provider.calls), 1)

        # A later checkout never creates a second payment.
        result = await self._checkout(service)
        self.assertEqual(result.outcome, OUTCOME_PAYMENT_EXISTING)
        self.assertEqual(result.attempt_state, "submitting")
        self.assertTrue(result.requires_reconciliation)
        self.assertEqual(len(provider.calls), 1)
        self.assertEqual(len(await self._attempts()), 1)

    async def test_an_accepted_payment_that_cannot_be_persisted_stays_submitting(
        self,
    ):
        provider = _StubProvider()
        factory = _FailingSessionFactory(AsyncSessionLocal, fail_on_call=3)
        service = self._service(provider, session_factory=factory)

        with self.assertRaises(CheckoutPersistenceError) as context:
            await self._checkout(service)

        self.assertEqual(context.exception.provider_payment_id, _PROVIDER_PAYMENT_ID)
        attempts = await self._attempts()
        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0].state, "submitting")
        self.assertIsNone(attempts[0].provider_payment_id)
        self.assertEqual(len(provider.calls), 1)

        # The operation stays recoverable and no second payment is created.
        repeated = await self._checkout(service)
        self.assertEqual(repeated.outcome, OUTCOME_PAYMENT_EXISTING)
        self.assertEqual(repeated.attempt_state, "submitting")
        self.assertEqual(len(provider.calls), 1)
        self.assertEqual(len(await self._attempts()), 1)

    async def test_an_ambiguous_failure_never_overwrites_a_terminal_state(self):
        async def settle() -> None:
            # A concurrent reconciliation confirms the payment while the
            # provider request of this checkout is still in flight.
            async with AsyncSessionLocal() as session:
                async with session.begin():
                    attempt = await session.scalar(
                        select(PaymentAttempt)
                        .join(
                            EventRegistration,
                            EventRegistration.id == PaymentAttempt.registration_id,
                        )
                        .where(EventRegistration.event_id == self.event_id)
                    )
                    assert attempt is not None
                    attempt.state = "succeeded"
                    attempt.provider_payment_id = _PROVIDER_PAYMENT_ID

        provider = _StubProvider(
            error=YooKassaTransportError("the request did not complete"),
            before_return=settle,
        )
        service = self._service(provider)

        with self.assertRaises(CheckoutProviderError) as context:
            await self._checkout(service)

        attempts = await self._attempts()
        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0].state, "succeeded")
        self.assertIn("preserved", str(context.exception))

    def test_the_documentation_separates_an_unknown_outcome_from_an_interruption(
        self,
    ):
        documentation = checkout_module.__doc__ or ""
        self.assertIn("unknown", documentation)
        self.assertIn("submitting", documentation)
        self.assertIn(
            "Not every interrupted request can durably record",
            documentation,
        )

    # the price snapshot is validated completely ------------------------

    async def test_a_selection_total_above_the_storage_limit_is_refused(self):
        await self._set_option_price(2_000_000_000)
        provider = _StubProvider()
        service = self._service(provider)

        with self.assertRaises(CheckoutAmountError):
            await self._checkout(service, payload=self._payload(quantity=2))

        self.assertEqual(provider.calls, [])
        self.assertEqual(await self._registrations(), [])
        self.assertEqual(await self._attempts(), [])
        self.assertEqual(await self._reservations(), [])

    async def test_selections_that_exceed_the_ledger_limit_together_are_refused(
        self,
    ):
        option_ids = [
            await self._create_option(price_amount=2_100_000_000)
            for _ in range(5)
        ]
        provider = _StubProvider()
        service = self._service(provider)

        payload = RegisterEventRequest(
            occurrence_id=self.occurrence_id,
            seats_count=5,
            option_selections=[
                {"option_id": option_id, "quantity": 1}
                for option_id in option_ids
            ],
        )

        with self.assertRaises(CheckoutAmountError):
            await self._checkout(service, payload=payload)

        self.assertEqual(provider.calls, [])
        self.assertEqual(await self._registrations(), [])
        self.assertEqual(await self._attempts(), [])
        self.assertEqual(await self._reservations(), [])

    async def test_options_with_different_currencies_are_refused(self):
        other_option_id = await self._create_option(
            price_amount=2500,
            price_currency="USD",
        )
        provider = _StubProvider()
        service = self._service(provider)

        payload = RegisterEventRequest(
            occurrence_id=self.occurrence_id,
            seats_count=2,
            option_selections=[
                {"option_id": self.option_id, "quantity": 1},
                {"option_id": other_option_id, "quantity": 1},
            ],
        )

        with self.assertRaises(HTTPException) as context:
            await self._checkout(service, payload=payload)

        self.assertEqual(context.exception.status_code, 422)
        self.assertEqual(provider.calls, [])
        self.assertEqual(await self._attempts(), [])

    # a canceled payment is never bypassed --------------------------

    async def test_a_canceled_payment_of_another_selection_is_never_bypassed(
        self,
    ):
        other_option_id = await self._create_option(price_amount=2500)
        provider = _StubProvider(status=YooKassaPaymentStatus.CANCELED)
        service = self._service(provider)

        first = await self._checkout(service)
        self.assertEqual(first.attempt_state, "canceled")

        with self.assertRaises(CheckoutConflictError):
            await self._checkout(
                service,
                payload=self._payload(option_id=other_option_id),
            )

        # The canceled attempt is never replaced and a changed selection
        # never bypasses it: no second provider request, no second attempt
        # and no additional capacity reservation.
        attempts = await self._attempts()
        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0].id, first.attempt_id)
        self.assertEqual(attempts[0].state, "canceled")
        self.assertEqual(attempts[0].operation_id, first.operation_id)
        self.assertEqual(attempts[0].idempotency_key, first.idempotency_key)
        self.assertEqual(len(provider.calls), 1)
        self.assertEqual(len(await self._registrations()), 1)
        self.assertEqual(len(await self._reservations()), 1)

    async def test_a_canceled_payment_survives_the_cancellation_of_its_registration(
        self,
    ):
        provider = _StubProvider(status=YooKassaPaymentStatus.CANCELED)
        service = self._service(provider)

        first = await self._checkout(service)

        await self._set_registration_status(first.registration_id, "cancelled")

        with self.assertRaises(CheckoutConflictError):
            await self._checkout(service)

        # The canceled attempt is inspected regardless of the status of
        # its registration.
        attempts = await self._attempts()
        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0].state, "canceled")
        self.assertEqual(len(provider.calls), 1)
        self.assertEqual(len(await self._registrations()), 1)
        self.assertEqual(len(await self._reservations()), 1)

    async def test_a_canceled_payment_of_another_selection_is_never_bypassed_after_the_deadline(
        self,
    ):
        clock = _FakeClock(self.now)
        other_option_id = await self._create_option(price_amount=2500)
        provider = _StubProvider(status=YooKassaPaymentStatus.CANCELED)
        service = self._service(provider, clock=clock)

        await self._checkout(service)

        clock.move_to(self.now + timedelta(hours=25))

        with self.assertRaises(CheckoutConflictError):
            await self._checkout(
                service,
                payload=self._payload(option_id=other_option_id),
            )

        # The closed idempotency window never authorizes a new payment.
        self.assertEqual(len(provider.calls), 1)
        self.assertEqual(len(await self._attempts()), 1)
        self.assertEqual(len(await self._registrations()), 1)
        self.assertEqual(len(await self._reservations()), 1)

    async def test_a_canceled_payment_is_never_bypassed_after_the_deadline_and_a_canceled_registration(
        self,
    ):
        clock = _FakeClock(self.now)
        provider = _StubProvider(status=YooKassaPaymentStatus.CANCELED)
        service = self._service(provider, clock=clock)

        first = await self._checkout(service)
        await self._set_registration_status(first.registration_id, "rejected")

        clock.move_to(self.now + timedelta(hours=25))

        with self.assertRaises(CheckoutConflictError):
            await self._checkout(service)

        self.assertEqual(len(provider.calls), 1)
        self.assertEqual(len(await self._attempts()), 1)
        self.assertEqual(len(await self._registrations()), 1)
        self.assertEqual(len(await self._reservations()), 1)

    # an active gatewayless registration blocks a second purchase -------

    async def test_an_active_gatewayless_registration_blocks_a_second_purchase(
        self,
    ):
        other_option_id = await self._create_option(price_amount=2500)
        registration = await self._create_registration_with_option(other_option_id)
        self.assertEqual(registration.status, "confirmed")

        provider = _StubProvider()
        service = self._service(provider)
        reservations_before = await self._reservations()
        self.assertEqual(len(reservations_before), 1)

        with self.assertRaises(CheckoutNotPayableError):
            await self._checkout(service)

        # The purchase policy for a second registration is not approved,
        # so no provider request, no payment attempt and no additional
        # capacity reservation are created.
        self.assertEqual(provider.calls, [])
        self.assertEqual(await self._attempts(), [])
        self.assertEqual(
            len(await self._reservations()),
            len(reservations_before),
        )
        self.assertEqual(len(await self._registrations()), 1)

    # a failure never retains the original exception --------------------

    async def test_a_persistence_failure_does_not_retain_the_database_error(
        self,
    ):
        provider = _StubProvider()
        factory = _FailingSessionFactory(AsyncSessionLocal, fail_on_call=3)
        service = self._service(provider, session_factory=factory)

        with self.assertRaises(CheckoutPersistenceError) as context:
            await self._checkout(service)

        error = context.exception
        # The database exception is not retained through the cause or the
        # context of the sanitized error, and its statement and its
        # parameters are not reachable through the traceback either.
        self.assertIsNone(error.__cause__)
        self.assertIsNone(error.__context__)
        self.assertEqual(len(_exception_chain(error)), 1)
        self.assertNotIn(_DB_FAILURE_MARKER, str(error))
        for frame in _traceback_frames(error):
            for value in frame.f_locals.values():
                self.assertNotIsInstance(value, SQLAlchemyError)
                self.assertNotIn(_DB_FAILURE_MARKER, repr(value))

        # The provider payment identity is backend-only. It was not
        # persisted, so it is not durable recovery evidence.
        self.assertEqual(error.provider_payment_id, _PROVIDER_PAYMENT_ID)
        attempts = await self._attempts()
        self.assertEqual(len(attempts), 1)
        self.assertIsNone(attempts[0].provider_payment_id)

    async def test_a_cancelled_persistence_keeps_its_cancellation_semantics(
        self,
    ):
        provider = _StubProvider()
        factory = _FailingSessionFactory(
            AsyncSessionLocal,
            fail_on_call=3,
            error=asyncio.CancelledError(),
        )
        service = self._service(provider, session_factory=factory)

        with self.assertRaises(asyncio.CancelledError):
            await self._checkout(service)

        # A cancellation is never converted into a persistence failure and
        # the attempt keeps its durable submitted state.
        attempts = await self._attempts()
        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0].state, "submitting")
        self.assertEqual(len(provider.calls), 1)

    async def test_a_provider_failure_does_not_retain_the_provider_error(self):
        async def fail() -> None:
            raise YooKassaTransportError("the request did not complete")

        provider = _StubProvider(before_return=fail)
        service = self._service(provider)

        with self.assertRaises(CheckoutProviderError) as context:
            await self._checkout(service)

        error = context.exception
        self.assertIsNone(error.__cause__)
        self.assertIsNone(error.__context__)
        self.assertEqual(len(_exception_chain(error)), 1)
        self.assertNotIn("the request did not complete", str(error))
        for frame in _traceback_frames(error):
            for value in frame.f_locals.values():
                self.assertNotIsInstance(value, YooKassaError)

    def test_the_provider_identity_of_a_persistence_failure_is_backend_only(self):
        documentation = " ".join((CheckoutPersistenceError.__doc__ or "").split())
        self.assertIn("backend-only", documentation)
        self.assertIn("not durable recovery evidence", documentation)
        self.assertIn(
            "Automatic recovery is therefore not guaranteed",
            documentation,
        )
        self.assertIn("stays blocked", documentation)

        module_documentation = " ".join((checkout_module.__doc__ or "").split())
        self.assertIn("not durable recovery evidence", module_documentation)
        self.assertIn(
            "raised outside of the database exception handler",
            module_documentation,
        )
    # pending helpers ---------------------------------------------------

    async def _create_pending_registration(self) -> EventRegistration:
        user = await self._user()
        async with AsyncSessionLocal() as session:
            async with session.begin():
                result = await registrations_service.register_user_for_event(
                    session,
                    user=user,
                    event_id=self.event_id,
                    payload=self._payload(),
                    source_channel="mobile",
                    confirm_registration_immediately=False,
                )
                registration = result.registration
        return registration

    async def _insert_attempt(
        self,
        registration: EventRegistration,
        *,
        state: str = "submitting",
        digest: str | None = None,
        origin: str = _RETURN_ORIGIN,
    ) -> PaymentAttempt:
        """Store an attempt of the registration in the requested state."""
        idempotency_key = f"chk-{registration.id.hex}-0"
        return_digest = digest or hashlib.sha256(
            f"{origin}{RETURN_TARGET_PATH}".encode("utf-8")
        ).hexdigest()
        provider_payment_id = (
            _PROVIDER_PAYMENT_ID
            if state in ("pending", "waiting_for_capture", "succeeded")
            else None
        )
        attempt = PaymentAttempt(
            id=uuid4(),
            registration_id=registration.id,
            provider=YOOKASSA_PROVIDER_NAME,
            merchant_id=_MERCHANT_ID,
            is_test_mode=True,
            operation_id=UUID(operation_id_for_idempotency_key(idempotency_key)),
            idempotency_key=idempotency_key,
            provider_payment_id=provider_payment_id,
            amount_kopecks=150000,
            currency="RUB",
            state=state,
            first_submitted_at=self.now,
            idempotency_deadline_at=self.now + timedelta(hours=24),
            return_target_version=1,
            return_target_kind="event_registration_payment_return",
            return_target_path=RETURN_TARGET_PATH,
            return_url_sha256=return_digest,
        )
        async with AsyncSessionLocal() as session:
            async with session.begin():
                session.add(attempt)
                await session.flush()
        return attempt
