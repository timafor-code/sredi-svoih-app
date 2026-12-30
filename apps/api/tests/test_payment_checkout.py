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
from app.services import registrations as registrations_service
from app.services.payment_checkout import (
    OUTCOME_PAYMENT_CREATED,
    OUTCOME_PAYMENT_EXISTING,
    RETURN_TARGET_PATH,
    CheckoutAmountError,
    CheckoutDisabledError,
    CheckoutNotPayableError,
    CheckoutProviderError,
    CheckoutStateError,
    PaymentCheckoutService,
    payable_kopecks_from_snapshot,
)
from app.services.yookassa import (
    YooKassaClient,
    YooKassaPayment,
    YooKassaPaymentStatus,
    operation_id_for_idempotency_key,
)

_RETURN_ORIGIN = "https://payments.example.invalid"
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
    """A provider double that records every request it receives."""

    def __init__(
        self,
        *,
        payment: YooKassaPayment | None = None,
        error: Exception | None = None,
        before_return: Any = None,
    ) -> None:
        self._payment = payment
        self._error = error
        self._before_return = before_return
        self.calls: list[dict[str, Any]] = []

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
            status=YooKassaPaymentStatus.PENDING,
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
            async with AsyncSessionLocal() as session:
                async with session.begin():
                    await session.execute(delete(PaymentAttempt))
                    await session.execute(delete(EventRegistrationCapacityReservation))
                    await session.execute(delete(EventRegistrationOptionSelection))
                    await session.execute(
                        delete(EventRegistration).where(
                            EventRegistration.event_id == self.event_id
                        )
                    )
                    await session.execute(
                        delete(EventParticipationOptionCapacityUnit).where(
                            EventParticipationOptionCapacityUnit.event_id
                            == self.event_id
                        )
                    )
                    await session.execute(
                        delete(EventParticipationOption).where(
                            EventParticipationOption.event_id == self.event_id
                        )
                    )
                    await session.execute(
                        delete(EventCapacityUnit).where(
                            EventCapacityUnit.event_id == self.event_id
                        )
                    )
                    await session.execute(
                        delete(EventOccurrence).where(
                            EventOccurrence.event_id == self.event_id
                        )
                    )
                    await session.execute(
                        delete(Event).where(
                            Event.id.in_([self.event_id, *self.foreign_event_ids])
                        )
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
    ) -> PaymentCheckoutService:
        return PaymentCheckoutService(
            session_factory=AsyncSessionLocal,
            provider=provider,
            merchant_id=merchant_id,
            expected_test_mode=True,
            return_origin=origin,
            clock=clock if clock is not None else self.clock,
            enabled=enabled,
        )

    def _adapter(self, handler: Any) -> YooKassaClient:
        return YooKassaClient(
            shop_id=_MERCHANT_ID,
            secret="test-secret",
            expected_test_mode=True,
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
            amount_rubles: object = 10,
            currency: str | None = "RUB",
        ) -> Any:
            return registrations_service.RegistrationPriceSnapshot(
                selections=(
                    registrations_service.RegistrationSelectionSnapshot(
                        option_id=self.option_id,
                        quantity=1,
                        unit_price_amount=10,
                        total_amount=10,
                        currency=currency or "RUB",
                        is_donation=False,
                    ),
                ),
                amount_rubles=amount_rubles,
                currency=currency,
            )

        self.assertEqual(payable_kopecks_from_snapshot(_snapshot()), 1000)

        with self.assertRaises(CheckoutAmountError):
            payable_kopecks_from_snapshot(_snapshot(amount_rubles=-1))
        with self.assertRaises(CheckoutAmountError):
            payable_kopecks_from_snapshot(_snapshot(amount_rubles="10"))
        # The option price column is a 32 bit integer, so the ledger
        # bound cannot be reached through the schema. The check stays as
        # a guard for a wider price type.
        with self.assertRaises(CheckoutAmountError):
            payable_kopecks_from_snapshot(_snapshot(amount_rubles=10**11))
        with self.assertRaises(CheckoutAmountError):
            payable_kopecks_from_snapshot(_snapshot(currency="USD"))
        with self.assertRaises(CheckoutNotPayableError):
            payable_kopecks_from_snapshot(_snapshot(amount_rubles=0))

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
        await self._insert_submitting_attempt(registration, digest=tampered_digest)

        with self.assertRaises(CheckoutStateError):
            await self._checkout(service)

        self.assertEqual(provider.calls, [])
        attempts = await self._attempts()
        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0].state, "submitting")

    async def test_foreign_trusted_origin_stops_the_request(self):
        provider = _StubProvider()
        registration = await self._create_pending_registration()
        await self._insert_submitting_attempt(registration)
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
        await self._insert_submitting_attempt(registration)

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

    async def _insert_submitting_attempt(
        self,
        registration: EventRegistration,
        *,
        digest: str | None = None,
        origin: str = _RETURN_ORIGIN,
    ) -> None:
        idempotency_key = f"chk-{registration.id.hex}-0"
        return_digest = digest or hashlib.sha256(
            f"{origin}{RETURN_TARGET_PATH}".encode("utf-8")
        ).hexdigest()
        async with AsyncSessionLocal() as session:
            async with session.begin():
                attempt = PaymentAttempt(
                    id=uuid4(),
                    registration_id=registration.id,
                    provider="yookassa",
                    merchant_id=_MERCHANT_ID,
                    is_test_mode=True,
                    operation_id=UUID(operation_id_for_idempotency_key(idempotency_key)),
                    idempotency_key=idempotency_key,
                    amount_kopecks=150000,
                    currency="RUB",
                    state="created",
                    first_submitted_at=None,
                    idempotency_deadline_at=None,
                    return_target_version=1,
                    return_target_kind="event_registration_payment_return",
                    return_target_path=RETURN_TARGET_PATH,
                    return_url_sha256=return_digest,
                )
                session.add(attempt)
                await session.flush()
                attempt.state = "submitting"
                attempt.first_submitted_at = self.now
                attempt.idempotency_deadline_at = self.now + timedelta(hours=24)
