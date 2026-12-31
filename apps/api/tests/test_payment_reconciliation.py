"""Tests for the isolated payment notification verification and reconciliation.

The reconciliation service is a backend-only slice: it is not reachable from
any runtime flow. The tests therefore exercise it directly against the
disposable test database and against a mocked provider. No real provider
endpoint is contacted, no real credential is used and no customer-facing
state is changed.

Every test proves one part of the fail-closed contract: a disabled service
never touches the database or the provider, a notification is never a proof
of a payment, a provider request never runs inside a database transaction,
the durable state of an attempt is never regressed, and no test ever
confirms a registration, releases a capacity hold or sends an email.
"""

from __future__ import annotations

import asyncio
import hashlib
import unittest
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
from sqlalchemy import delete, func, select, text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from app.db.models.core import (
    AppUser,
    Community,
    Event,
    EventCapacityUnit,
    EventCategory,
    EventRegistration,
    EventRegistrationCapacityReservation,
)
from app.db.models.payments import (
    LEDGER_CURRENCY,
    RETURN_TARGET_KINDS,
    RETURN_TARGET_VERSION,
    PaymentAttempt,
)
from app.db.session import AsyncSessionLocal, engine
from app.services.payment_reconciliation import (
    DISPOSITION_ALREADY_SUCCEEDED,
    DISPOSITION_CONFLICT,
    DISPOSITION_NO_CHANGE,
    DISPOSITION_PROVIDER_UNAVAILABLE,
    DISPOSITION_REJECTED,
    DISPOSITION_STATE_RECORDED,
    DISPOSITION_UNSOLICITED,
    DISPOSITION_VERIFIED_SUCCESS,
    MAX_RECONCILIATION_BATCH_SIZE,
    NOTIFICATION_EVENT_PAYMENT_CANCELED,
    NOTIFICATION_EVENT_PAYMENT_SUCCEEDED,
    NOTIFICATION_EVENT_PAYMENT_WAITING_FOR_CAPTURE,
    NOTIFICATION_TYPE,
    REASON_DUPLICATE,
    REASON_FOREIGN_SCOPE,
    REASON_IDENTITY_CONFLICT,
    REASON_PERSISTENCE_FAILED,
    REASON_PROVIDER_UNAVAILABLE,
    REASON_STALE_STATE,
    REASON_TERMINAL_CONFLICT,
    REASON_UNSOLICITED,
    REASON_UNSUBMITTED_OPERATION,
    REASON_VERIFICATION_FAILED,
    SUPPORTED_NOTIFICATION_EVENTS,
    NotificationParseError,
    PaymentNotification,
    PaymentReconciliationService,
    ReconciliationConfigurationError,
    ReconciliationConflictError,
    ReconciliationDisabledError,
    ReconciliationPersistenceError,
    ReconciliationStateError,
    parse_payment_notification,
)
from app.services.yookassa import (
    YOOKASSA_PROVIDER_NAME,
    YooKassaClient,
    YooKassaPayment,
    YooKassaPaymentStatus,
    YooKassaProtocolError,
    YooKassaTransportError,
    operation_id_for_idempotency_key,
)

_MERCHANT_ID = "shop-123456"
_OTHER_MERCHANT_ID = "shop-654321"
_PROVIDER_PAYMENT_ID = "pay-abc-123"
_OTHER_PROVIDER_PAYMENT_ID = "pay-zzz-999"
_AMOUNT_KOPECKS = 100000
_AMOUNT_VALUE = "1000.00"
_RETURN_TARGET_PATH = "/web/registration/payment-return"
_RETURN_URL_DIGEST = hashlib.sha256(
    b"https://app.example.invalid/web/registration/payment-return"
).hexdigest()

#: A marker that only ever exists inside a database failure. A sanitized
#: reconciliation error must not retain it.
_DB_FAILURE_MARKER = "PAYMENT-LEDGER-PARAMETER-MARKER"

#: A marker that only ever exists inside a provider payload. No outcome and
#: no error of the service may carry it.
_PROVIDER_BODY_MARKER = "PROVIDER-BODY-MARKER"

_SECRET = "test-secret"

#: A marker for an argument that was not supplied at all.
_UNSET = object()


class _FakeClock:
    """A clock that the tests control."""

    def __init__(self, now: datetime) -> None:
        self._now = now

    def __call__(self) -> datetime:
        return self._now

    def move_to(self, value: datetime) -> None:
        self._now = value


class _StubProvider:
    """A provider double that records every request it receives.

    The double implements the non-secret identity contract and the
    verification contract of the canonical adapter, so a test binds the
    service configuration to it exactly like the real adapter does.
    """

    def __init__(
        self,
        *,
        payment_id: str = _PROVIDER_PAYMENT_ID,
        status: YooKassaPaymentStatus = YooKassaPaymentStatus.SUCCEEDED,
        amount_kopecks: int = _AMOUNT_KOPECKS,
        operation_id: str | None = None,
        currency: str = LEDGER_CURRENCY,
        error: Exception | None = None,
        before_return: Any = None,
        provider_name: str = YOOKASSA_PROVIDER_NAME,
        merchant_identity: str = _MERCHANT_ID,
        expected_test_mode: bool = True,
    ) -> None:
        self._payment_id = payment_id
        self._status = status
        self._amount_kopecks = amount_kopecks
        self._operation_id = operation_id
        self._currency = currency
        self._error = error
        self._before_return = before_return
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

    async def get_payment(
        self,
        payment_id: str,
        *,
        expected_amount_kopecks: int | None = None,
        expected_operation_id: str | None = None,
    ) -> YooKassaPayment:
        self.calls.append(
            {
                "payment_id": payment_id,
                "expected_amount_kopecks": expected_amount_kopecks,
                "expected_operation_id": expected_operation_id,
            }
        )
        if self._before_return is not None:
            await self._before_return()
        if self._error is not None:
            raise self._error
        # The canonical adapter refuses a response that does not match the
        # expected amount or the expected operation identity.
        if (
            expected_amount_kopecks is not None
            and self._amount_kopecks != expected_amount_kopecks
        ):
            raise YooKassaProtocolError(
                "YooKassa response contained an unexpected amount"
            )
        if (
            expected_operation_id is not None
            and self._operation_id != expected_operation_id
        ):
            raise YooKassaProtocolError(
                "YooKassa response contained an unexpected operation id"
            )
        return YooKassaPayment(
            payment_id=self._payment_id,
            status=self._status,
            amount_kopecks=self._amount_kopecks,
            currency=self._currency,
            operation_id=self._operation_id,
            confirmation_url=None,
            test_mode=self._expected_test_mode,
        )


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
    """Counts the sessions that are currently open."""

    def __init__(self) -> None:
        self.open_sessions = 0


class _TrackedSessionFactory:
    """A session factory that reports the open sessions."""

    def __init__(self, factory: Any) -> None:
        self._factory = factory
        self.tracker = _SessionTracker()

    def __call__(self) -> _TrackedSession:
        return _TrackedSession(self._factory(), self.tracker)

    @property
    def open_sessions(self) -> int:
        return self.tracker.open_sessions


class _FailingSession:
    """A session whose transaction cannot be started.

    The wrapper only fails the transaction scope. The session itself stays
    usable, so the test can still read the committed rows of the ledger.
    """

    def __init__(self, inner: Any, *, fail: bool) -> None:
        self._inner = inner
        self._fail = fail

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    async def __aenter__(self) -> "_FailingSession":
        await self._inner.__aenter__()
        return self

    async def __aexit__(self, *args: Any) -> Any:
        return await self._inner.__aexit__(*args)

    def begin(self) -> Any:
        if self._fail:
            raise SQLAlchemyError(
                "the local state could not be written: "
                "UPDATE payment_attempts SET state = :state "
                f"parameters {{'state': '{_DB_FAILURE_MARKER}'}}"
            )
        return self._inner.begin()


class _FailingSessionFactory:
    """A session factory whose transactions always fail."""

    def __init__(self, factory: Any, *, fail: bool = True) -> None:
        self._factory = factory
        self._fail = fail

    def __call__(self) -> _FailingSession:
        return _FailingSession(self._factory(), fail=self._fail)


class _FailingReadSession:
    """A session whose reads fail.

    The failure carries a statement and a parameter marker, so a sanitized
    reconciliation error must retain neither of them.
    """

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    async def __aenter__(self) -> "_FailingReadSession":
        await self._inner.__aenter__()
        return self

    async def __aexit__(self, *args: Any) -> Any:
        return await self._inner.__aexit__(*args)

    def scalar(self, *args: Any, **kwargs: Any) -> Any:
        raise SQLAlchemyError(
            "the payment attempt could not be read: "
            "SELECT payment_attempts.id FROM payment_attempts "
            "WHERE payment_attempts.id = :id "
            f"parameters {{'id': '{_DB_FAILURE_MARKER}'}}"
        )

    def scalars(self, *args: Any, **kwargs: Any) -> Any:
        raise SQLAlchemyError(
            "the payment attempts could not be read: "
            "SELECT payment_attempts.id FROM payment_attempts "
            f"parameters {{'id': '{_DB_FAILURE_MARKER}'}}"
        )


class _FailingReadSessionFactory:
    """A session factory whose reads always fail."""

    def __init__(self, factory: Any) -> None:
        self._factory = factory

    def __call__(self) -> _FailingReadSession:
        return _FailingReadSession(self._factory())


class _NullTransaction:
    """A transaction scope that does nothing."""

    async def __aenter__(self) -> "_NullTransaction":
        return self

    async def __aexit__(self, *args: Any) -> bool:
        return False


class _FakeLedgerSession:
    """A session that returns one synthetic attempt row.

    The session records every write, so a test can prove that a refused
    transition changed nothing.
    """

    def __init__(self, row: PaymentAttempt) -> None:
        self._row = row
        self.writes: list[Any] = []

    async def __aenter__(self) -> "_FakeLedgerSession":
        return self

    async def __aexit__(self, *args: Any) -> bool:
        return False

    def begin(self) -> _NullTransaction:
        return _NullTransaction()

    async def scalar(self, *args: Any, **kwargs: Any) -> PaymentAttempt:
        return self._row

    def add(self, item: Any) -> None:
        self.writes.append(item)


class _DoctoredLedgerFactory:
    """A session factory whose locked read loses the submission evidence.

    The database itself makes the first submission timestamp immutable, so
    the evidence of a stored attempt cannot be removed from its row. The
    factory therefore returns the real session for the first read and a
    synthetic row without the evidence for the locked read.
    """

    def __init__(self, factory: Any, row: PaymentAttempt) -> None:
        self._factory = factory
        self._row = row
        self._sessions = 0
        self.fake_sessions: list[_FakeLedgerSession] = []

    def __call__(self) -> Any:
        self._sessions += 1
        if self._sessions == 1:
            return self._factory()
        fake = _FakeLedgerSession(self._row)
        self.fake_sessions.append(fake)
        return fake


class _CoordinatedProvider:
    """A provider double whose two status requests are coordinated.

    Both requests are in flight at the same time: they meet at a barrier.
    The first request returns its status right away, the second one waits
    until the first reconciliation has finished, so the second request
    always returns after the first reconciliation persisted its result. The
    test therefore reproduces a stale response deterministically, without a
    timing dependent sleep.
    """

    def __init__(
        self,
        *,
        first_status: YooKassaPaymentStatus,
        second_status: YooKassaPaymentStatus,
        operation_id: str,
        payment_id: str = _PROVIDER_PAYMENT_ID,
        amount_kopecks: int = _AMOUNT_KOPECKS,
    ) -> None:
        self._first_status = first_status
        self._second_status = second_status
        self._operation_id = operation_id
        self._payment_id = payment_id
        self._amount_kopecks = amount_kopecks
        self._barrier = asyncio.Barrier(2)
        self.first_call_started = asyncio.Event()
        self.first_reconciliation_finished = asyncio.Event()
        self.calls: list[dict[str, Any]] = []

    @property
    def provider_name(self) -> str:
        return YOOKASSA_PROVIDER_NAME

    @property
    def merchant_identity(self) -> str:
        return _MERCHANT_ID

    @property
    def expected_test_mode(self) -> bool:
        return True

    async def get_payment(
        self,
        payment_id: str,
        *,
        expected_amount_kopecks: int | None = None,
        expected_operation_id: str | None = None,
    ) -> YooKassaPayment:
        index = len(self.calls)
        self.calls.append({"payment_id": payment_id})
        if index == 0:
            self.first_call_started.set()
        await asyncio.wait_for(self._barrier.wait(), timeout=15)
        if index == 0:
            status = self._first_status
        else:
            await asyncio.wait_for(
                self.first_reconciliation_finished.wait(), timeout=15
            )
            status = self._second_status
        if (
            expected_amount_kopecks is not None
            and self._amount_kopecks != expected_amount_kopecks
        ):
            raise YooKassaProtocolError(
                "YooKassa response contained an unexpected amount"
            )
        if (
            expected_operation_id is not None
            and self._operation_id != expected_operation_id
        ):
            raise YooKassaProtocolError(
                "YooKassa response contained an unexpected operation id"
            )
        return YooKassaPayment(
            payment_id=self._payment_id,
            status=status,
            amount_kopecks=self._amount_kopecks,
            currency=LEDGER_CURRENCY,
            operation_id=self._operation_id,
            confirmation_url=None,
            test_mode=True,
        )


def _exception_chain(error: BaseException) -> list[BaseException]:
    """Return the exception chain of an error through cause and context."""
    chain: list[BaseException] = []
    current: BaseException | None = error
    while current is not None:
        chain.append(current)
        current = current.__cause__ or current.__context__
    return chain


class PaymentReconciliationTests(unittest.IsolatedAsyncioTestCase):
    """The verification contract of the notification reconciliation."""

    async def asyncSetUp(self) -> None:
        self.community_id = uuid4()
        self.user_id = uuid4()
        self.event_id = uuid4()
        self.registration_id = uuid4()
        self.extra_registration_ids: list[UUID] = []
        self.capacity_unit_id = uuid4()
        self.now = datetime.now(UTC).replace(microsecond=0)
        self.clock = _FakeClock(self.now)

        async with AsyncSessionLocal() as session:
            async with session.begin():
                session.add_all(
                    [
                        Community(
                            id=self.community_id,
                            name="Payment reconciliation tests",
                            city="Moscow",
                            slug=f"reconcile-{self.community_id.hex[:20]}",
                        ),
                        AppUser(
                            id=self.user_id,
                            email=f"reconcile-{self.user_id.hex}@example.invalid",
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
                        title="Payment reconciliation event",
                        starts_at=self.now + timedelta(days=1),
                        category="community",
                        registration_mode="internal_paid",
                    ),
                )
                await session.flush()
                session.add(
                    EventCapacityUnit(
                        id=self.capacity_unit_id,
                        event_id=self.event_id,
                        key="seats",
                        title="Seats",
                    ),
                )
                await session.flush()
                session.add(
                    EventRegistration(
                        id=self.registration_id,
                        event_id=self.event_id,
                        user_id=self.user_id,
                        source_channel="mobile",
                        status="pending",
                        payment_status="pending",
                    ),
                )
                await session.flush()
                session.add(
                    EventRegistrationCapacityReservation(
                        registration_id=self.registration_id,
                        event_id=self.event_id,
                        capacity_unit_id=self.capacity_unit_id,
                        capacity_unit_key_snapshot="seats",
                        capacity_unit_title_snapshot="Seats",
                        quantity=1,
                        seats_per_quantity=1,
                        seats_count=1,
                    ),
                )

    async def asyncTearDown(self) -> None:
        try:
            async with AsyncSessionLocal() as session:
                async with session.begin():
                    await session.execute(delete(PaymentAttempt))
                    await session.execute(
                        delete(EventRegistrationCapacityReservation).where(
                            EventRegistrationCapacityReservation.event_id
                            == self.event_id
                        ),
                    )
                    await session.execute(
                        delete(EventRegistration).where(
                            EventRegistration.id.in_(
                                [self.registration_id, *self.extra_registration_ids],
                            ),
                        ),
                    )
                    await session.execute(
                        delete(EventCapacityUnit).where(
                            EventCapacityUnit.event_id == self.event_id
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
        provider: Any,
        *,
        enabled: bool = True,
        merchant_id: str = _MERCHANT_ID,
        expected_test_mode: bool = True,
        session_factory: Any = None,
        clock: Any = None,
    ) -> PaymentReconciliationService:
        return PaymentReconciliationService(
            session_factory=session_factory or AsyncSessionLocal,
            provider=provider,
            merchant_id=merchant_id,
            expected_test_mode=expected_test_mode,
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
            secret=_SECRET,
            expected_test_mode=expected_test_mode,
            transport=httpx.MockTransport(handler),
        )

    def _provider_body(
        self,
        *,
        payment_id: str = _PROVIDER_PAYMENT_ID,
        status: str = "succeeded",
        amount_value: str = _AMOUNT_VALUE,
        currency: str = LEDGER_CURRENCY,
        operation_id: str | None = None,
        merchant_id: str = _MERCHANT_ID,
        test_mode: bool = True,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "id": payment_id,
            "status": status,
            "amount": {"value": amount_value, "currency": currency},
            "recipient": {"account_id": merchant_id},
            "test": test_mode,
            "metadata": {},
        }
        if operation_id is not None:
            body["metadata"] = {"operation_id": operation_id}
        return body

    def _notification(
        self,
        *,
        event: str = NOTIFICATION_EVENT_PAYMENT_SUCCEEDED,
        payment_id: str = _PROVIDER_PAYMENT_ID,
        operation_id: UUID | None = None,
        status: str = "succeeded",
        amount_value: str = _AMOUNT_VALUE,
        currency: str = LEDGER_CURRENCY,
        recipient_id: str = _MERCHANT_ID,
        test_mode: bool = True,
    ) -> dict[str, Any]:
        return {
            "type": NOTIFICATION_TYPE,
            "event": event,
            "object": {
                "id": payment_id,
                "status": status,
                "paid": True,
                "amount": {"value": amount_value, "currency": currency},
                "recipient": {"account_id": recipient_id},
                "test": test_mode,
                "confirmation": {
                    "type": "redirect",
                    "confirmation_url": "https://yookassa.example.invalid/checkout/abc123",
                    "return_url": f"https://app.example.invalid{_RETURN_TARGET_PATH}",
                },
                "metadata": (
                    {"operation_id": str(operation_id)} if operation_id else {}
                ),
            },
        }

    async def _new_registration(self) -> UUID:
        registration_id = uuid4()
        self.extra_registration_ids.append(registration_id)
        async with AsyncSessionLocal() as session:
            async with session.begin():
                session.add(
                    EventRegistration(
                        id=registration_id,
                        event_id=self.event_id,
                        user_id=self.user_id,
                        source_channel="mobile",
                        status="pending",
                        payment_status="pending",
                    ),
                )
        return registration_id

    async def _insert_attempt(self, **overrides: Any) -> PaymentAttempt:
        key = overrides.pop("key", None) or f"reconcile-{uuid4().hex[:16]}"
        state = overrides.pop("state", "unknown")
        registration_id = overrides.pop("registration_id", None)
        if registration_id is None:
            registration_id = await self._new_registration()
        operation_id = overrides.pop("operation_id", None)
        if operation_id is None:
            operation_id = UUID(operation_id_for_idempotency_key(key))
        provider_payment_id = overrides.pop("provider_payment_id", _UNSET)
        if provider_payment_id is _UNSET:
            # A state that carries a provider confirmation always needs the
            # provider identifier of that operation.
            provider_payment_id = (
                f"pay-{uuid4().hex[:16]}"
                if state in ("pending", "waiting_for_capture", "succeeded")
                else None
            )
        submitted_at = overrides.pop("first_submitted_at", _UNSET)
        if submitted_at is _UNSET:
            submitted_at = None if state == "created" else self.now
        deadline = overrides.pop("idempotency_deadline_at", _UNSET)
        if deadline is _UNSET:
            deadline = (
                None if submitted_at is None else submitted_at + timedelta(hours=24)
            )
        values: dict[str, Any] = {
            "registration_id": registration_id,
            "provider": YOOKASSA_PROVIDER_NAME,
            "merchant_id": _MERCHANT_ID,
            "is_test_mode": True,
            "operation_id": operation_id,
            "idempotency_key": key,
            "provider_payment_id": provider_payment_id,
            "amount_kopecks": _AMOUNT_KOPECKS,
            "currency": LEDGER_CURRENCY,
            "state": state,
            "first_submitted_at": submitted_at,
            "idempotency_deadline_at": deadline,
            "return_target_version": RETURN_TARGET_VERSION,
            "return_target_kind": RETURN_TARGET_KINDS[0],
            "return_target_path": _RETURN_TARGET_PATH,
            "return_url_sha256": _RETURN_URL_DIGEST,
        }
        values.update(overrides)
        attempt = PaymentAttempt(**values)
        async with AsyncSessionLocal() as session:
            async with session.begin():
                session.add(attempt)
        return attempt

    async def _attempt(self, attempt_id: UUID) -> PaymentAttempt:
        async with AsyncSessionLocal() as session:
            attempt = await session.get(PaymentAttempt, attempt_id)
        assert attempt is not None
        return attempt

    async def _registration(self) -> EventRegistration:
        async with AsyncSessionLocal() as session:
            registration = await session.get(EventRegistration, self.registration_id)
        assert registration is not None
        return registration

    async def _reservation_count(self) -> int:
        async with AsyncSessionLocal() as session:
            return int(
                await session.scalar(
                    select(func.count())
                    .select_from(EventRegistrationCapacityReservation)
                    .where(
                        EventRegistrationCapacityReservation.registration_id
                        == self.registration_id
                    ),
                )
            )

    async def _attempt_count(self) -> int:
        async with AsyncSessionLocal() as session:
            return int(
                await session.scalar(select(func.count()).select_from(PaymentAttempt))
            )

    # ------------------------------------------------------------------
    # 1. Notification parsing
    # ------------------------------------------------------------------

    def test_notification_parsing_accepts_the_documented_events(self) -> None:
        for event in SUPPORTED_NOTIFICATION_EVENTS:
            with self.subTest(event=event):
                notification = parse_payment_notification(
                    self._notification(event=event)
                )
                self.assertEqual(notification.event, event)
                self.assertEqual(
                    notification.provider_payment_id, _PROVIDER_PAYMENT_ID
                )
                self.assertIsNone(notification.operation_id)

    def test_notification_parsing_keeps_the_opaque_operation_identity(self) -> None:
        operation_id = UUID(operation_id_for_idempotency_key("reconcile-example"))
        notification = parse_payment_notification(
            self._notification(operation_id=operation_id)
        )
        self.assertEqual(notification.operation_id, operation_id)

    def test_notification_parsing_rejects_malformed_notifications(self) -> None:
        malformed: list[Any] = [
            None,
            "notification",
            [],
            {},
            {"event": NOTIFICATION_EVENT_PAYMENT_SUCCEEDED, "object": {"id": "pay-1"}},
            {
                "type": "payment",
                "event": NOTIFICATION_EVENT_PAYMENT_SUCCEEDED,
                "object": {"id": _PROVIDER_PAYMENT_ID},
            },
            {"type": NOTIFICATION_TYPE, "object": {"id": _PROVIDER_PAYMENT_ID}},
            {
                "type": NOTIFICATION_TYPE,
                "event": NOTIFICATION_EVENT_PAYMENT_SUCCEEDED,
            },
            {
                "type": NOTIFICATION_TYPE,
                "event": NOTIFICATION_EVENT_PAYMENT_SUCCEEDED,
                "object": "payment",
            },
            {
                "type": NOTIFICATION_TYPE,
                "event": NOTIFICATION_EVENT_PAYMENT_SUCCEEDED,
                "object": {"id": ""},
            },
            {
                "type": NOTIFICATION_TYPE,
                "event": NOTIFICATION_EVENT_PAYMENT_SUCCEEDED,
                "object": {"id": "pay 123"},
            },
            {
                "type": NOTIFICATION_TYPE,
                "event": NOTIFICATION_EVENT_PAYMENT_SUCCEEDED,
                "object": {"id": 12345},
            },
            {
                "type": NOTIFICATION_TYPE,
                "event": NOTIFICATION_EVENT_PAYMENT_SUCCEEDED,
                "object": {"id": _PROVIDER_PAYMENT_ID, "metadata": "operation"},
            },
            {
                "type": NOTIFICATION_TYPE,
                "event": NOTIFICATION_EVENT_PAYMENT_SUCCEEDED,
                "object": {"id": _PROVIDER_PAYMENT_ID, "metadata": {"operation_id": 7}},
            },
            {
                "type": NOTIFICATION_TYPE,
                "event": NOTIFICATION_EVENT_PAYMENT_SUCCEEDED,
                "object": {
                    "id": _PROVIDER_PAYMENT_ID,
                    "metadata": {"operation_id": "not-a-uuid"},
                },
            },
            {
                "type": NOTIFICATION_TYPE,
                "event": NOTIFICATION_EVENT_PAYMENT_SUCCEEDED,
                "object": {
                    "id": _PROVIDER_PAYMENT_ID,
                    "metadata": {"operation_id": str(uuid4())},
                },
            },
            {
                "type": NOTIFICATION_TYPE,
                "event": NOTIFICATION_EVENT_PAYMENT_SUCCEEDED,
                "object": {
                    "id": _PROVIDER_PAYMENT_ID,
                    "metadata": {
                        "operation_id": str(uuid4()).upper(),
                    },
                },
            },
        ]
        for payload in malformed:
            with self.subTest(payload=repr(payload)[:80]):
                with self.assertRaises(NotificationParseError):
                    parse_payment_notification(payload)

    def test_notification_parsing_rejects_unsupported_events(self) -> None:
        for event in (
            "refund.succeeded",
            "payout.succeeded",
            "payment_method.active",
            "payment.refunded",
            "",
        ):
            with self.subTest(event=event):
                with self.assertRaises(NotificationParseError):
                    parse_payment_notification(self._notification(event=event))

    def test_parse_error_does_not_carry_the_notification_body(self) -> None:
        payload = self._notification()
        payload["object"]["description"] = f"secret {_PROVIDER_BODY_MARKER}"
        with self.assertRaises(NotificationParseError) as caught:
            parse_payment_notification({**payload, "type": "wrong"})
        self.assertNotIn(_PROVIDER_BODY_MARKER, str(caught.exception))
        for error in _exception_chain(caught.exception):
            self.assertNotIn(_PROVIDER_BODY_MARKER, str(error))

    # ------------------------------------------------------------------
    # 2. The fail-closed configuration
    # ------------------------------------------------------------------

    async def test_disabled_service_refuses_before_any_side_effect(self) -> None:
        provider = _StubProvider()
        service = self._service(provider, enabled=False)
        with self.assertRaises(ReconciliationDisabledError):
            await service.reconcile_notification(self._notification())
        with self.assertRaises(ReconciliationDisabledError):
            await service.reconcile_batch(limit=10)
        self.assertEqual(provider.calls, [])
        self.assertEqual(await self._attempt_count(), 0)

    async def test_configuration_mismatch_is_refused_before_the_provider_call(
        self,
    ) -> None:
        provider = _StubProvider(merchant_identity=_OTHER_MERCHANT_ID)
        service = self._service(provider)
        with self.assertRaises(ReconciliationConfigurationError):
            await service.reconcile_notification(self._notification())
        self.assertEqual(provider.calls, [])

    async def test_configuration_mismatch_of_the_provider_mode_is_refused(self) -> None:
        provider = _StubProvider(expected_test_mode=False)
        service = self._service(provider)
        with self.assertRaises(ReconciliationConfigurationError):
            await service.reconcile_notification(self._notification())
        self.assertEqual(provider.calls, [])

    async def test_a_malformed_notification_never_reaches_the_database(
        self,
    ) -> None:
        provider = _StubProvider()
        service = self._service(provider)
        with self.assertRaises(NotificationParseError):
            await service.reconcile_notification({"type": NOTIFICATION_TYPE})
        self.assertEqual(provider.calls, [])
        self.assertEqual(await self._attempt_count(), 0)

    # ------------------------------------------------------------------
    # 3. The notification is never a proof of a payment
    # ------------------------------------------------------------------

    async def test_spoofed_success_notification_is_contradicted_by_the_status_request(
        self,
    ) -> None:
        attempt = await self._insert_attempt(
            state="unknown",
            provider_payment_id=_PROVIDER_PAYMENT_ID,
        )
        provider = _StubProvider(
            status=YooKassaPaymentStatus.PENDING,
            operation_id=str(attempt.operation_id),
        )
        service = self._service(provider)
        outcome = await service.reconcile_notification(
            self._notification(event=NOTIFICATION_EVENT_PAYMENT_SUCCEEDED)
        )
        self.assertEqual(outcome.disposition, DISPOSITION_STATE_RECORDED)
        self.assertEqual(outcome.attempt_state, "pending")
        self.assertFalse(outcome.requires_registration_finalization)
        refreshed = await self._attempt(attempt.id)
        self.assertEqual(refreshed.state, "pending")
        self.assertNotEqual(refreshed.state, "succeeded")

    async def test_verified_success_is_recorded_and_needs_registration_finalization(
        self,
    ) -> None:
        attempt = await self._insert_attempt(
            state="unknown",
            provider_payment_id=_PROVIDER_PAYMENT_ID,
        )
        provider = _StubProvider(operation_id=str(attempt.operation_id))
        service = self._service(provider)
        outcome = await service.reconcile_notification(self._notification())
        self.assertEqual(outcome.disposition, DISPOSITION_VERIFIED_SUCCESS)
        self.assertEqual(outcome.attempt_state, "succeeded")
        self.assertTrue(outcome.requires_registration_finalization)
        refreshed = await self._attempt(attempt.id)
        self.assertEqual(refreshed.state, "succeeded")

    async def test_notification_never_creates_or_submits_a_payment(self) -> None:
        provider = _StubProvider()
        service = self._service(provider)
        outcome = await service.reconcile_notification(self._notification())
        self.assertEqual(outcome.disposition, DISPOSITION_UNSOLICITED)
        self.assertEqual(provider.calls, [])
        self.assertEqual(await self._attempt_count(), 0)

    # ------------------------------------------------------------------
    # 4. The verification of the provider response
    # ------------------------------------------------------------------

    async def test_wrong_amount_is_refused(self) -> None:
        attempt = await self._insert_attempt(
            state="unknown",
            provider_payment_id=_PROVIDER_PAYMENT_ID,
        )

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json=self._provider_body(
                    status="succeeded",
                    amount_value="999.00",
                    operation_id=str(attempt.operation_id),
                ),
            )

        service = self._service(self._adapter(handler))
        outcome = await service.reconcile_notification(self._notification())
        self.assertEqual(outcome.disposition, DISPOSITION_REJECTED)
        self.assertEqual(outcome.reason, REASON_VERIFICATION_FAILED)
        refreshed = await self._attempt(attempt.id)
        self.assertEqual(refreshed.state, "unknown")

    async def test_wrong_currency_is_refused(self) -> None:
        attempt = await self._insert_attempt(
            state="unknown",
            provider_payment_id=_PROVIDER_PAYMENT_ID,
        )

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json=self._provider_body(
                    status="succeeded",
                    currency="USD",
                    operation_id=str(attempt.operation_id),
                ),
            )

        service = self._service(self._adapter(handler))
        outcome = await service.reconcile_notification(self._notification())
        self.assertEqual(outcome.disposition, DISPOSITION_REJECTED)
        refreshed = await self._attempt(attempt.id)
        self.assertEqual(refreshed.state, "unknown")

    async def test_wrong_merchant_is_refused(self) -> None:
        attempt = await self._insert_attempt(
            state="unknown",
            provider_payment_id=_PROVIDER_PAYMENT_ID,
        )

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json=self._provider_body(
                    status="succeeded",
                    merchant_id=_OTHER_MERCHANT_ID,
                    operation_id=str(attempt.operation_id),
                ),
            )

        service = self._service(self._adapter(handler))
        outcome = await service.reconcile_notification(self._notification())
        self.assertEqual(outcome.disposition, DISPOSITION_REJECTED)
        refreshed = await self._attempt(attempt.id)
        self.assertEqual(refreshed.state, "unknown")

    async def test_wrong_provider_mode_is_refused(self) -> None:
        attempt = await self._insert_attempt(
            state="unknown",
            provider_payment_id=_PROVIDER_PAYMENT_ID,
        )

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json=self._provider_body(
                    status="succeeded",
                    test_mode=False,
                    operation_id=str(attempt.operation_id),
                ),
            )

        service = self._service(self._adapter(handler))
        outcome = await service.reconcile_notification(self._notification())
        self.assertEqual(outcome.disposition, DISPOSITION_REJECTED)
        refreshed = await self._attempt(attempt.id)
        self.assertEqual(refreshed.state, "unknown")

    async def test_wrong_operation_identity_is_refused(self) -> None:
        attempt = await self._insert_attempt(
            state="unknown",
            provider_payment_id=_PROVIDER_PAYMENT_ID,
        )

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json=self._provider_body(
                    status="succeeded",
                    operation_id=str(uuid4()),
                ),
            )

        service = self._service(self._adapter(handler))
        outcome = await service.reconcile_notification(self._notification())
        self.assertEqual(outcome.disposition, DISPOSITION_REJECTED)
        refreshed = await self._attempt(attempt.id)
        self.assertEqual(refreshed.state, "unknown")

    async def test_wrong_provider_payment_id_is_refused(self) -> None:
        attempt = await self._insert_attempt(
            state="unknown",
            provider_payment_id=_PROVIDER_PAYMENT_ID,
        )

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json=self._provider_body(
                    payment_id=_OTHER_PROVIDER_PAYMENT_ID,
                    status="succeeded",
                    operation_id=str(attempt.operation_id),
                ),
            )

        service = self._service(self._adapter(handler))
        outcome = await service.reconcile_notification(self._notification())
        self.assertEqual(outcome.disposition, DISPOSITION_REJECTED)
        refreshed = await self._attempt(attempt.id)
        self.assertEqual(refreshed.state, "unknown")

    async def test_an_attempt_of_another_merchant_is_refused(self) -> None:
        attempt = await self._insert_attempt(
            state="unknown",
            provider_payment_id=_PROVIDER_PAYMENT_ID,
            merchant_id=_OTHER_MERCHANT_ID,
        )
        provider = _StubProvider(operation_id=str(attempt.operation_id))
        service = self._service(provider)
        outcome = await service.reconcile_notification(
            self._notification(operation_id=attempt.operation_id)
        )
        self.assertEqual(outcome.disposition, DISPOSITION_REJECTED)
        self.assertEqual(outcome.reason, REASON_FOREIGN_SCOPE)
        self.assertEqual(provider.calls, [])
        refreshed = await self._attempt(attempt.id)
        self.assertEqual(refreshed.state, "unknown")

    async def test_an_attempt_of_another_provider_mode_is_refused(self) -> None:
        attempt = await self._insert_attempt(
            state="unknown",
            provider_payment_id=_PROVIDER_PAYMENT_ID,
            is_test_mode=False,
        )
        provider = _StubProvider(operation_id=str(attempt.operation_id))
        service = self._service(provider)
        outcome = await service.reconcile_notification(
            self._notification(operation_id=attempt.operation_id)
        )
        self.assertEqual(outcome.disposition, DISPOSITION_REJECTED)
        self.assertEqual(outcome.reason, REASON_FOREIGN_SCOPE)
        self.assertEqual(provider.calls, [])
        refreshed = await self._attempt(attempt.id)
        self.assertEqual(refreshed.state, "unknown")

    async def test_an_operation_identity_that_does_not_match_its_key_is_refused(
        self,
    ) -> None:
        key = f"reconcile-{uuid4().hex[:16]}"
        attempt = await self._insert_attempt(
            state="unknown",
            provider_payment_id=_PROVIDER_PAYMENT_ID,
            key=key,
            operation_id=UUID(operation_id_for_idempotency_key("another-operation")),
        )
        provider = _StubProvider(operation_id=str(attempt.operation_id))
        service = self._service(provider)
        with self.assertRaises(ReconciliationStateError) as caught:
            await service.reconcile_notification(self._notification())
        self.assertEqual(caught.exception.reason, REASON_IDENTITY_CONFLICT)
        self.assertEqual(provider.calls, [])
        refreshed = await self._attempt(attempt.id)
        self.assertEqual(refreshed.state, "unknown")

    # ------------------------------------------------------------------
    # 5. The resolution of the local attempt
    # ------------------------------------------------------------------

    async def test_unsolicited_payment_is_not_processed(self) -> None:
        provider = _StubProvider()
        service = self._service(provider)
        outcome = await service.reconcile_notification(
            self._notification(
                operation_id=UUID(
                    operation_id_for_idempotency_key("unrelated-operation")
                )
            )
        )
        self.assertEqual(outcome.disposition, DISPOSITION_UNSOLICITED)
        self.assertEqual(outcome.reason, REASON_UNSOLICITED)
        self.assertEqual(provider.calls, [])
        self.assertEqual(await self._attempt_count(), 0)

    async def test_an_unknown_provider_payment_is_recovered_through_a_notification(
        self,
    ) -> None:
        attempt = await self._insert_attempt(state="unknown")
        self.assertIsNone(attempt.provider_payment_id)
        provider = _StubProvider(operation_id=str(attempt.operation_id))
        service = self._service(provider)
        outcome = await service.reconcile_notification(
            self._notification(operation_id=attempt.operation_id)
        )
        self.assertEqual(outcome.disposition, DISPOSITION_VERIFIED_SUCCESS)
        refreshed = await self._attempt(attempt.id)
        self.assertEqual(refreshed.state, "succeeded")
        self.assertEqual(refreshed.provider_payment_id, _PROVIDER_PAYMENT_ID)
        self.assertEqual(len(provider.calls), 1)
        self.assertEqual(provider.calls[0]["payment_id"], _PROVIDER_PAYMENT_ID)

    async def test_an_unsubmitted_operation_is_never_bound_to_a_payment(self) -> None:
        key = f"reconcile-{uuid4().hex[:16]}"
        operation_id = UUID(operation_id_for_idempotency_key(key))
        attempt = await self._insert_attempt(
            state="created",
            key=key,
            operation_id=operation_id,
            provider_payment_id=None,
            first_submitted_at=None,
            idempotency_deadline_at=None,
        )
        provider = _StubProvider(operation_id=str(operation_id))
        service = self._service(provider)
        outcome = await service.reconcile_notification(
            self._notification(operation_id=operation_id)
        )
        self.assertEqual(outcome.disposition, DISPOSITION_REJECTED)
        self.assertEqual(outcome.reason, REASON_UNSUBMITTED_OPERATION)
        self.assertEqual(provider.calls, [])
        refreshed = await self._attempt(attempt.id)
        self.assertIsNone(refreshed.provider_payment_id)
        self.assertEqual(refreshed.state, "created")

    async def test_a_conflicting_operation_identity_is_refused(self) -> None:
        attempt = await self._insert_attempt(
            state="unknown",
            provider_payment_id=_PROVIDER_PAYMENT_ID,
        )
        other = await self._insert_attempt(state="unknown")
        provider = _StubProvider(operation_id=str(attempt.operation_id))
        service = self._service(provider)
        with self.assertRaises(ReconciliationConflictError):
            await service.reconcile_notification(
                self._notification(operation_id=other.operation_id)
            )
        self.assertEqual(provider.calls, [])
        refreshed = await self._attempt(attempt.id)
        self.assertEqual(refreshed.state, "unknown")

    async def test_a_conflicting_provider_payment_is_refused(self) -> None:
        bound = await self._insert_attempt(
            state="unknown",
            provider_payment_id=_PROVIDER_PAYMENT_ID,
        )
        provider = _StubProvider(operation_id=str(bound.operation_id))
        service = self._service(provider)
        with self.assertRaises(ReconciliationConflictError):
            await service.reconcile_notification(
                self._notification(
                    payment_id=_OTHER_PROVIDER_PAYMENT_ID,
                    operation_id=bound.operation_id,
                )
            )
        self.assertEqual(provider.calls, [])
        refreshed = await self._attempt(bound.id)
        self.assertEqual(refreshed.provider_payment_id, _PROVIDER_PAYMENT_ID)
        self.assertEqual(refreshed.state, "unknown")

    # ------------------------------------------------------------------
    # 6. The monotonic transitions
    # ------------------------------------------------------------------

    async def test_a_duplicate_notification_is_idempotent(self) -> None:
        attempt = await self._insert_attempt(
            state="unknown",
            provider_payment_id=_PROVIDER_PAYMENT_ID,
        )
        provider = _StubProvider(operation_id=str(attempt.operation_id))
        service = self._service(provider)
        first = await service.reconcile_notification(self._notification())
        second = await service.reconcile_notification(self._notification())
        self.assertEqual(first.disposition, DISPOSITION_VERIFIED_SUCCESS)
        self.assertEqual(second.disposition, DISPOSITION_ALREADY_SUCCEEDED)
        self.assertEqual(second.reason, REASON_DUPLICATE)
        self.assertTrue(second.requires_registration_finalization)
        refreshed = await self._attempt(attempt.id)
        self.assertEqual(refreshed.state, "succeeded")

    async def test_an_out_of_order_notification_never_regresses_the_state(self) -> None:
        attempt = await self._insert_attempt(
            state="waiting_for_capture",
            provider_payment_id=_PROVIDER_PAYMENT_ID,
        )
        provider = _StubProvider(
            status=YooKassaPaymentStatus.PENDING,
            operation_id=str(attempt.operation_id),
        )
        service = self._service(provider)
        outcome = await service.reconcile_notification(
            self._notification(event=NOTIFICATION_EVENT_PAYMENT_SUCCEEDED)
        )
        self.assertEqual(outcome.disposition, DISPOSITION_NO_CHANGE)
        self.assertEqual(outcome.reason, REASON_STALE_STATE)
        refreshed = await self._attempt(attempt.id)
        self.assertEqual(refreshed.state, "waiting_for_capture")

    async def test_a_terminal_success_is_preserved(self) -> None:
        attempt = await self._insert_attempt(
            state="succeeded",
            provider_payment_id=_PROVIDER_PAYMENT_ID,
        )
        provider = _StubProvider(operation_id=str(attempt.operation_id))
        service = self._service(provider)
        outcome = await service.reconcile_notification(self._notification())
        self.assertEqual(outcome.disposition, DISPOSITION_ALREADY_SUCCEEDED)
        self.assertTrue(outcome.requires_registration_finalization)
        refreshed = await self._attempt(attempt.id)
        self.assertEqual(refreshed.state, "succeeded")

    async def test_a_terminal_cancel_is_preserved(self) -> None:
        attempt = await self._insert_attempt(
            state="canceled",
            provider_payment_id=_PROVIDER_PAYMENT_ID,
        )
        provider = _StubProvider(
            status=YooKassaPaymentStatus.CANCELED,
            operation_id=str(attempt.operation_id),
        )
        service = self._service(provider)
        outcome = await service.reconcile_notification(
            self._notification(event=NOTIFICATION_EVENT_PAYMENT_CANCELED)
        )
        self.assertEqual(outcome.disposition, DISPOSITION_NO_CHANGE)
        refreshed = await self._attempt(attempt.id)
        self.assertEqual(refreshed.state, "canceled")

    async def test_a_conflicting_terminal_result_is_a_reconciliation_exception(
        self,
    ) -> None:
        attempt = await self._insert_attempt(
            state="succeeded",
            provider_payment_id=_PROVIDER_PAYMENT_ID,
        )
        provider = _StubProvider(
            status=YooKassaPaymentStatus.CANCELED,
            operation_id=str(attempt.operation_id),
        )
        service = self._service(provider)
        with self.assertRaises(ReconciliationConflictError) as caught:
            await service.reconcile_notification(
                self._notification(event=NOTIFICATION_EVENT_PAYMENT_CANCELED)
            )
        self.assertEqual(caught.exception.reason, REASON_TERMINAL_CONFLICT)
        refreshed = await self._attempt(attempt.id)
        self.assertEqual(refreshed.state, "succeeded")

    async def test_a_canceled_attempt_is_never_resurrected(self) -> None:
        attempt = await self._insert_attempt(
            state="canceled",
            provider_payment_id=_PROVIDER_PAYMENT_ID,
        )
        provider = _StubProvider(operation_id=str(attempt.operation_id))
        service = self._service(provider)
        with self.assertRaises(ReconciliationConflictError):
            await service.reconcile_notification(self._notification())
        refreshed = await self._attempt(attempt.id)
        self.assertEqual(refreshed.state, "canceled")

    async def test_waiting_for_capture_never_triggers_a_capture(self) -> None:
        attempt = await self._insert_attempt(
            state="pending",
            provider_payment_id=_PROVIDER_PAYMENT_ID,
        )
        provider = _StubProvider(
            status=YooKassaPaymentStatus.WAITING_FOR_CAPTURE,
            operation_id=str(attempt.operation_id),
        )
        service = self._service(provider)
        outcome = await service.reconcile_notification(
            self._notification(event=NOTIFICATION_EVENT_PAYMENT_WAITING_FOR_CAPTURE)
        )
        self.assertEqual(outcome.disposition, DISPOSITION_STATE_RECORDED)
        self.assertEqual(outcome.attempt_state, "waiting_for_capture")
        self.assertFalse(outcome.requires_registration_finalization)
        self.assertEqual(len(provider.calls), 1)
        refreshed = await self._attempt(attempt.id)
        self.assertEqual(refreshed.state, "waiting_for_capture")

    async def test_concurrent_reconciliation_is_monotonic(self) -> None:
        attempt = await self._insert_attempt(
            state="unknown",
            provider_payment_id=_PROVIDER_PAYMENT_ID,
        )
        provider = _StubProvider(operation_id=str(attempt.operation_id))
        service = self._service(provider)
        outcomes = await asyncio.gather(
            service.reconcile_notification(self._notification()),
            service.reconcile_notification(self._notification()),
        )
        dispositions = sorted(outcome.disposition for outcome in outcomes)
        self.assertEqual(
            dispositions,
            sorted([DISPOSITION_ALREADY_SUCCEEDED, DISPOSITION_VERIFIED_SUCCESS]),
        )
        refreshed = await self._attempt(attempt.id)
        self.assertEqual(refreshed.state, "succeeded")

    async def test_the_original_request_is_preserved(self) -> None:
        attempt = await self._insert_attempt(
            state="unknown",
            provider_payment_id=_PROVIDER_PAYMENT_ID,
        )
        provider = _StubProvider(operation_id=str(attempt.operation_id))
        service = self._service(provider)
        await service.reconcile_notification(self._notification())
        refreshed = await self._attempt(attempt.id)
        self.assertEqual(refreshed.operation_id, attempt.operation_id)
        self.assertEqual(refreshed.idempotency_key, attempt.idempotency_key)
        self.assertEqual(refreshed.amount_kopecks, attempt.amount_kopecks)
        self.assertEqual(refreshed.currency, attempt.currency)
        self.assertEqual(refreshed.first_submitted_at, attempt.first_submitted_at)
        self.assertEqual(
            refreshed.idempotency_deadline_at, attempt.idempotency_deadline_at
        )
        self.assertEqual(refreshed.return_target_path, attempt.return_target_path)
        self.assertEqual(refreshed.return_url_sha256, attempt.return_url_sha256)

    # ------------------------------------------------------------------
    # 7. The provider failures
    # ------------------------------------------------------------------

    async def test_a_provider_timeout_leaves_the_state_unchanged(self) -> None:
        attempt = await self._insert_attempt(
            state="unknown",
            provider_payment_id=_PROVIDER_PAYMENT_ID,
        )
        provider = _StubProvider(
            error=YooKassaTransportError("the request did not complete"),
            operation_id=str(attempt.operation_id),
        )
        service = self._service(provider)
        outcome = await service.reconcile_notification(self._notification())
        self.assertEqual(outcome.disposition, DISPOSITION_PROVIDER_UNAVAILABLE)
        self.assertEqual(outcome.reason, REASON_PROVIDER_UNAVAILABLE)
        self.assertTrue(outcome.retryable)
        refreshed = await self._attempt(attempt.id)
        self.assertEqual(refreshed.state, "unknown")

    async def test_a_provider_server_error_leaves_the_state_unchanged(self) -> None:
        attempt = await self._insert_attempt(
            state="unknown",
            provider_payment_id=_PROVIDER_PAYMENT_ID,
        )

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(500, json={"code": "internal_server_error"})

        service = self._service(self._adapter(handler))
        outcome = await service.reconcile_notification(self._notification())
        self.assertEqual(outcome.disposition, DISPOSITION_PROVIDER_UNAVAILABLE)
        self.assertTrue(outcome.retryable)
        refreshed = await self._attempt(attempt.id)
        self.assertEqual(refreshed.state, "unknown")

    async def test_a_persistence_failure_is_sanitized(self) -> None:
        attempt = await self._insert_attempt(
            state="unknown",
            provider_payment_id=_PROVIDER_PAYMENT_ID,
        )
        provider = _StubProvider(operation_id=str(attempt.operation_id))
        service = self._service(
            provider,
            session_factory=_FailingSessionFactory(AsyncSessionLocal),
        )
        with self.assertRaises(ReconciliationPersistenceError) as caught:
            await service.reconcile_notification(self._notification())
        self.assertNotIn(_DB_FAILURE_MARKER, str(caught.exception))
        for error in _exception_chain(caught.exception):
            self.assertNotIn(_DB_FAILURE_MARKER, str(error))
            self.assertNotIsInstance(error, SQLAlchemyError)
        refreshed = await self._attempt(attempt.id)
        self.assertEqual(refreshed.state, "unknown")

    async def test_a_provider_failure_never_leaks_the_provider_body(self) -> None:
        attempt = await self._insert_attempt(
            state="unknown",
            provider_payment_id=_PROVIDER_PAYMENT_ID,
        )

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                400,
                json={
                    "code": "invalid_request",
                    "description": f"the body carries {_PROVIDER_BODY_MARKER}",
                },
            )

        service = self._service(self._adapter(handler))
        outcome = await service.reconcile_notification(self._notification())
        self.assertNotIn(_PROVIDER_BODY_MARKER, str(outcome))
        self.assertNotIn(_SECRET, str(outcome))
        refreshed = await self._attempt(attempt.id)
        self.assertEqual(refreshed.state, "unknown")

    # ------------------------------------------------------------------
    # 8. The bounded one-shot reconciliation
    # ------------------------------------------------------------------

    async def test_the_reconciliation_works_after_the_idempotency_deadline(
        self,
    ) -> None:
        past = self.now - timedelta(hours=48)
        attempt = await self._insert_attempt(
            state="unknown",
            provider_payment_id=_PROVIDER_PAYMENT_ID,
            first_submitted_at=past,
            idempotency_deadline_at=past + timedelta(hours=24),
        )
        provider = _StubProvider(operation_id=str(attempt.operation_id))
        service = self._service(provider)
        outcome = await service.reconcile_notification(self._notification())
        self.assertEqual(outcome.disposition, DISPOSITION_VERIFIED_SUCCESS)
        refreshed = await self._attempt(attempt.id)
        self.assertEqual(refreshed.state, "succeeded")

    async def test_the_batch_limit_is_validated(self) -> None:
        provider = _StubProvider()
        service = self._service(provider)
        for limit in (0, -1, MAX_RECONCILIATION_BATCH_SIZE + 1, "10", True, None):
            with self.subTest(limit=repr(limit)):
                with self.assertRaises(ValueError):
                    await service.reconcile_batch(limit=limit)
        self.assertEqual(provider.calls, [])

    async def test_the_batch_excludes_unsubmitted_and_terminal_operations(self) -> None:
        reconcilable = await self._insert_attempt(
            state="unknown",
            provider_payment_id=_PROVIDER_PAYMENT_ID,
        )
        unsubmitted = await self._insert_attempt(
            state="created",
            provider_payment_id=None,
            first_submitted_at=None,
            idempotency_deadline_at=None,
        )
        terminal = await self._insert_attempt(
            state="succeeded",
            provider_payment_id=f"pay-{uuid4().hex[:16]}",
        )
        provider = _StubProvider(operation_id=str(reconcilable.operation_id))
        service = self._service(provider)
        result = await service.reconcile_batch(limit=10)
        self.assertEqual(result.processed, 1)
        self.assertEqual(result.outcomes[0].attempt_id, reconcilable.id)
        self.assertNotIn(unsubmitted.id, [item.attempt_id for item in result.outcomes])
        self.assertNotIn(terminal.id, [item.attempt_id for item in result.outcomes])

    async def test_the_batch_is_paginated_deterministically(self) -> None:
        attempts = []
        for _ in range(3):
            attempts.append(
                await self._insert_attempt(
                    state="unknown",
                    provider_payment_id=f"pay-{uuid4().hex[:16]}",
                )
            )
        expected_ids = sorted(attempt.id for attempt in attempts)
        provider = _StubProvider(operation_id=str(attempts[0].operation_id))
        service = self._service(provider)

        first = await service.reconcile_batch(limit=2)
        self.assertEqual(
            [outcome.attempt_id for outcome in first.outcomes],
            expected_ids[:2],
        )
        self.assertTrue(first.has_more)
        self.assertEqual(first.next_cursor, expected_ids[1])

        second = await service.reconcile_batch(limit=2, cursor=first.next_cursor)
        self.assertEqual(
            [outcome.attempt_id for outcome in second.outcomes],
            expected_ids[2:],
        )
        self.assertFalse(second.has_more)

    async def test_a_persistence_failure_does_not_fail_the_batch(self) -> None:
        attempt = await self._insert_attempt(
            state="unknown",
            provider_payment_id=_PROVIDER_PAYMENT_ID,
        )
        provider = _StubProvider(operation_id=str(attempt.operation_id))
        service = self._service(
            provider,
            session_factory=_FailingSessionFactory(AsyncSessionLocal),
        )
        result = await service.reconcile_batch(limit=10)
        self.assertEqual(result.processed, 1)
        self.assertEqual(result.outcomes[0].reason, REASON_PERSISTENCE_FAILED)
        self.assertTrue(result.outcomes[0].retryable)
        refreshed = await self._attempt(attempt.id)
        self.assertEqual(refreshed.state, "unknown")

    async def test_the_batch_advances_past_a_failing_record(self) -> None:
        failing = await self._insert_attempt(
            state="unknown",
            provider_payment_id=_PROVIDER_PAYMENT_ID,
        )
        following = await self._insert_attempt(
            state="unknown",
            provider_payment_id=f"pay-{uuid4().hex[:16]}",
        )
        provider = _StubProvider(
            error=YooKassaTransportError("the request did not complete")
        )
        service = self._service(provider)
        result = await service.reconcile_batch(limit=10)
        self.assertEqual(result.processed, 2)
        self.assertEqual(result.failed, 2)
        self.assertEqual(result.next_cursor, max(failing.id, following.id))
        for attempt in (failing, following):
            refreshed = await self._attempt(attempt.id)
            self.assertEqual(refreshed.state, "unknown")

    # ------------------------------------------------------------------
    # 9. The database boundary
    # ------------------------------------------------------------------

    async def test_no_database_transaction_is_open_during_the_provider_request(
        self,
    ) -> None:
        attempt = await self._insert_attempt(
            state="unknown",
            provider_payment_id=_PROVIDER_PAYMENT_ID,
        )
        factory = _TrackedSessionFactory(AsyncSessionLocal)

        async def probe() -> None:
            # The attempt row must not be locked while the provider is
            # contacted, and no session of the service may be open.
            self.assertEqual(factory.open_sessions, 0)
            async with AsyncSessionLocal() as probe_session:
                async with probe_session.begin():
                    await probe_session.execute(
                        text(
                            "SELECT id FROM payment_attempts "
                            "WHERE id = :id FOR UPDATE NOWAIT"
                        ),
                        {"id": attempt.id},
                    )

        provider = _StubProvider(
            operation_id=str(attempt.operation_id),
            before_return=probe,
        )
        service = self._service(provider, session_factory=factory)
        outcome = await service.reconcile_notification(self._notification())
        self.assertEqual(outcome.disposition, DISPOSITION_VERIFIED_SUCCESS)
        self.assertEqual(factory.open_sessions, 0)

    async def test_the_reconciliation_never_confirms_a_registration_or_a_hold(
        self,
    ) -> None:
        attempt = await self._insert_attempt(
            state="unknown",
            provider_payment_id=_PROVIDER_PAYMENT_ID,
            registration_id=self.registration_id,
        )
        provider = _StubProvider(operation_id=str(attempt.operation_id))
        service = self._service(provider)
        await service.reconcile_notification(self._notification())

        refreshed = await self._attempt(attempt.id)
        self.assertEqual(refreshed.state, "succeeded")

        registration = await self._registration()
        self.assertEqual(registration.status, "pending")
        self.assertEqual(registration.payment_status, "pending")
        self.assertIsNone(registration.confirmed_at)
        self.assertEqual(await self._reservation_count(), 1)

    async def test_a_failed_verification_never_cancels_a_hold(self) -> None:
        attempt = await self._insert_attempt(
            state="unknown",
            provider_payment_id=_PROVIDER_PAYMENT_ID,
            registration_id=self.registration_id,
        )
        provider = _StubProvider(
            error=YooKassaTransportError("the request did not complete"),
            operation_id=str(attempt.operation_id),
        )
        service = self._service(provider)
        outcome = await service.reconcile_notification(self._notification())
        self.assertEqual(outcome.disposition, DISPOSITION_PROVIDER_UNAVAILABLE)
        refreshed = await self._attempt(attempt.id)
        self.assertEqual(refreshed.state, "unknown")
        registration = await self._registration()
        self.assertEqual(registration.status, "pending")
        self.assertEqual(await self._reservation_count(), 1)

    # ------------------------------------------------------------------
    # 10. The submission evidence
    # ------------------------------------------------------------------

    async def test_a_created_attempt_is_never_reconciled(self) -> None:
        attempt = await self._insert_attempt(
            state="created",
            provider_payment_id=_PROVIDER_PAYMENT_ID,
            first_submitted_at=None,
            idempotency_deadline_at=None,
        )
        provider = _StubProvider(operation_id=str(attempt.operation_id))
        service = self._service(provider)
        outcome = await service.reconcile_notification(self._notification())
        self.assertEqual(outcome.disposition, DISPOSITION_REJECTED)
        self.assertEqual(outcome.reason, REASON_UNSUBMITTED_OPERATION)
        self.assertEqual(provider.calls, [])
        refreshed = await self._attempt(attempt.id)
        self.assertEqual(refreshed.state, "created")
        self.assertEqual(refreshed.provider_payment_id, _PROVIDER_PAYMENT_ID)

    async def test_an_unsubmitted_canceled_attempt_is_never_reconciled(self) -> None:
        attempt = await self._insert_attempt(
            state="canceled",
            provider_payment_id=_PROVIDER_PAYMENT_ID,
            first_submitted_at=None,
            idempotency_deadline_at=None,
        )
        provider = _StubProvider(operation_id=str(attempt.operation_id))
        service = self._service(provider)
        outcome = await service.reconcile_notification(self._notification())
        self.assertEqual(outcome.disposition, DISPOSITION_REJECTED)
        self.assertEqual(outcome.reason, REASON_UNSUBMITTED_OPERATION)
        self.assertEqual(provider.calls, [])
        refreshed = await self._attempt(attempt.id)
        self.assertEqual(refreshed.state, "canceled")

    async def test_an_explicit_reconciliation_refuses_an_unsubmitted_attempt(
        self,
    ) -> None:
        attempt = await self._insert_attempt(
            state="created",
            provider_payment_id=_PROVIDER_PAYMENT_ID,
            first_submitted_at=None,
            idempotency_deadline_at=None,
        )
        provider = _StubProvider(operation_id=str(attempt.operation_id))
        service = self._service(provider)
        with self.assertRaises(ReconciliationStateError) as caught:
            await service.reconcile_attempt(attempt.id)
        self.assertEqual(caught.exception.reason, REASON_UNSUBMITTED_OPERATION)
        self.assertEqual(provider.calls, [])
        refreshed = await self._attempt(attempt.id)
        self.assertEqual(refreshed.state, "created")

    async def test_the_batch_excludes_attempts_without_submission_evidence(
        self,
    ) -> None:
        attempt = await self._insert_attempt(
            state="canceled",
            provider_payment_id=_PROVIDER_PAYMENT_ID,
            first_submitted_at=None,
            idempotency_deadline_at=None,
        )
        provider = _StubProvider(operation_id=str(attempt.operation_id))
        service = self._service(provider)
        result = await service.reconcile_batch(limit=10)
        self.assertEqual(result.processed, 0)
        self.assertEqual(provider.calls, [])
        refreshed = await self._attempt(attempt.id)
        self.assertEqual(refreshed.state, "canceled")

    async def test_the_locked_transition_refuses_a_missing_submission_evidence(
        self,
    ) -> None:
        attempt = await self._insert_attempt(
            state="canceled",
            provider_payment_id=_PROVIDER_PAYMENT_ID,
        )
        async with AsyncSessionLocal() as session:
            stored = await session.get(PaymentAttempt, attempt.id)
        assert stored is not None
        doctored = PaymentAttempt(
            id=stored.id,
            registration_id=stored.registration_id,
            provider=stored.provider,
            merchant_id=stored.merchant_id,
            is_test_mode=stored.is_test_mode,
            operation_id=stored.operation_id,
            idempotency_key=stored.idempotency_key,
            provider_payment_id=stored.provider_payment_id,
            amount_kopecks=stored.amount_kopecks,
            currency=stored.currency,
            state=stored.state,
            first_submitted_at=None,
            idempotency_deadline_at=None,
            return_target_version=stored.return_target_version,
            return_target_kind=stored.return_target_kind,
            return_target_path=stored.return_target_path,
            return_url_sha256=stored.return_url_sha256,
        )
        factory = _DoctoredLedgerFactory(AsyncSessionLocal, doctored)
        provider = _StubProvider(
            status=YooKassaPaymentStatus.CANCELED,
            operation_id=str(attempt.operation_id),
        )
        service = self._service(provider, session_factory=factory)
        with self.assertRaises(ReconciliationStateError) as caught:
            await service.reconcile_attempt(attempt.id)
        self.assertEqual(caught.exception.reason, REASON_UNSUBMITTED_OPERATION)
        self.assertEqual(len(provider.calls), 1)
        for fake in factory.fake_sessions:
            self.assertEqual(fake.writes, [])
        refreshed = await self._attempt(attempt.id)
        self.assertEqual(refreshed.state, "canceled")
        self.assertEqual(refreshed.first_submitted_at, attempt.first_submitted_at)

    async def test_the_database_makes_the_submission_evidence_immutable(
        self,
    ) -> None:
        attempt = await self._insert_attempt(
            state="unknown",
            provider_payment_id=_PROVIDER_PAYMENT_ID,
        )
        with self.assertRaises(IntegrityError):
            async with AsyncSessionLocal() as session:
                async with session.begin():
                    row = await session.get(PaymentAttempt, attempt.id)
                    assert row is not None
                    row.first_submitted_at = None
        refreshed = await self._attempt(attempt.id)
        self.assertEqual(refreshed.first_submitted_at, attempt.first_submitted_at)

    # ------------------------------------------------------------------
    # 11. The stale result and the contradiction
    # ------------------------------------------------------------------

    async def test_a_concurrent_stale_result_preserves_the_terminal_state(
        self,
    ) -> None:
        attempt = await self._insert_attempt(
            state="unknown",
            provider_payment_id=_PROVIDER_PAYMENT_ID,
        )
        provider = _CoordinatedProvider(
            first_status=YooKassaPaymentStatus.SUCCEEDED,
            second_status=YooKassaPaymentStatus.PENDING,
            operation_id=str(attempt.operation_id),
        )
        service = self._service(provider)
        payload = self._notification()

        async def run_first() -> Any:
            outcome = await service.reconcile_notification(payload)
            provider.first_reconciliation_finished.set()
            return outcome

        async def run_second() -> Any:
            return await service.reconcile_notification(payload)

        first = asyncio.create_task(run_first())
        await asyncio.wait_for(provider.first_call_started.wait(), timeout=15)
        second = asyncio.create_task(run_second())
        first_outcome, second_outcome = await asyncio.wait_for(
            asyncio.gather(first, second), timeout=30
        )

        self.assertEqual(first_outcome.disposition, DISPOSITION_VERIFIED_SUCCESS)
        self.assertEqual(second_outcome.disposition, DISPOSITION_NO_CHANGE)
        self.assertEqual(second_outcome.reason, REASON_STALE_STATE)
        self.assertEqual(second_outcome.attempt_state, "succeeded")
        refreshed = await self._attempt(attempt.id)
        self.assertEqual(refreshed.state, "succeeded")

    async def test_a_concurrent_contradictory_terminal_result_is_a_conflict(
        self,
    ) -> None:
        attempt = await self._insert_attempt(
            state="unknown",
            provider_payment_id=_PROVIDER_PAYMENT_ID,
        )
        provider = _CoordinatedProvider(
            first_status=YooKassaPaymentStatus.SUCCEEDED,
            second_status=YooKassaPaymentStatus.CANCELED,
            operation_id=str(attempt.operation_id),
        )
        service = self._service(provider)
        payload = self._notification()

        async def run_first() -> Any:
            outcome = await service.reconcile_notification(payload)
            provider.first_reconciliation_finished.set()
            return outcome

        async def run_second() -> Any:
            return await service.reconcile_notification(payload)

        first = asyncio.create_task(run_first())
        await asyncio.wait_for(provider.first_call_started.wait(), timeout=15)
        second = asyncio.create_task(run_second())
        results = await asyncio.wait_for(
            asyncio.gather(first, second, return_exceptions=True), timeout=30
        )

        self.assertEqual(results[0].disposition, DISPOSITION_VERIFIED_SUCCESS)
        self.assertIsInstance(results[1], ReconciliationConflictError)
        self.assertEqual(results[1].reason, REASON_TERMINAL_CONFLICT)
        refreshed = await self._attempt(attempt.id)
        self.assertEqual(refreshed.state, "succeeded")

    async def test_a_fresh_request_after_a_terminal_state_does_not_hide_it(
        self,
    ) -> None:
        attempt = await self._insert_attempt(
            state="succeeded",
            provider_payment_id=_PROVIDER_PAYMENT_ID,
        )
        provider = _StubProvider(
            status=YooKassaPaymentStatus.PENDING,
            operation_id=str(attempt.operation_id),
        )
        service = self._service(provider)
        with self.assertRaises(ReconciliationConflictError) as caught:
            await service.reconcile_notification(self._notification())
        self.assertEqual(caught.exception.reason, REASON_TERMINAL_CONFLICT)
        refreshed = await self._attempt(attempt.id)
        self.assertEqual(refreshed.state, "succeeded")

    # ------------------------------------------------------------------
    # 12. The sanitized database failures
    # ------------------------------------------------------------------

    async def test_a_database_read_failure_is_sanitized(self) -> None:
        provider = _StubProvider()
        service = self._service(
            provider,
            session_factory=_FailingReadSessionFactory(AsyncSessionLocal),
        )
        with self.assertRaises(ReconciliationPersistenceError) as caught:
            await service.reconcile_notification(self._notification())
        error = caught.exception
        self.assertIsNone(error.__cause__)
        self.assertIsNone(error.__context__)
        self.assertNotIn(_DB_FAILURE_MARKER, str(error))
        for chained in _exception_chain(error):
            self.assertNotIn(_DB_FAILURE_MARKER, str(chained))
            self.assertNotIsInstance(chained, SQLAlchemyError)
        self.assertEqual(provider.calls, [])

    async def test_a_database_read_failure_of_the_batch_is_sanitized(self) -> None:
        provider = _StubProvider()
        service = self._service(
            provider,
            session_factory=_FailingReadSessionFactory(AsyncSessionLocal),
        )
        with self.assertRaises(ReconciliationPersistenceError) as caught:
            await service.reconcile_batch(limit=10)
        error = caught.exception
        self.assertIsNone(error.__cause__)
        self.assertIsNone(error.__context__)
        self.assertNotIn(_DB_FAILURE_MARKER, str(error))
        self.assertEqual(provider.calls, [])

    async def test_a_database_read_failure_of_an_explicit_request_is_sanitized(
        self,
    ) -> None:
        provider = _StubProvider()
        service = self._service(
            provider,
            session_factory=_FailingReadSessionFactory(AsyncSessionLocal),
        )
        with self.assertRaises(ReconciliationPersistenceError) as caught:
            await service.reconcile_attempt(uuid4())
        error = caught.exception
        self.assertIsNone(error.__cause__)
        self.assertIsNone(error.__context__)
        self.assertNotIn(_DB_FAILURE_MARKER, str(error))
        self.assertEqual(provider.calls, [])

    def test_a_malformed_operation_identity_is_sanitized(self) -> None:
        for value in (
            "not-a-uuid",
            "x" * 4096,
            str(uuid4()),
            "urn:uuid:" + str(uuid4()),
            str(uuid4()).upper(),
            # The length of the value is canonical, so it reaches the
            # parser of the UUID library and fails inside it.
            "x" * 36,
        ):
            with self.subTest(value=value[:24]):
                payload = self._notification()
                payload["object"]["metadata"] = {"operation_id": value}
                with self.assertRaises(NotificationParseError) as caught:
                    parse_payment_notification(payload)
                self.assertIsNone(caught.exception.__cause__)
                self.assertIsNone(caught.exception.__context__)

    # ------------------------------------------------------------------
    # 13. The parsed notification validation
    # ------------------------------------------------------------------

    async def test_a_directly_constructed_notification_is_validated(self) -> None:
        factory = _TrackedSessionFactory(AsyncSessionLocal)
        provider = _StubProvider()
        service = self._service(provider, session_factory=factory)
        invalid = [
            PaymentNotification(
                event="refund.succeeded",
                provider_payment_id=_PROVIDER_PAYMENT_ID,
                operation_id=None,
            ),
            PaymentNotification(
                event=NOTIFICATION_EVENT_PAYMENT_SUCCEEDED,
                provider_payment_id="not a provider payment id",
                operation_id=None,
            ),
            PaymentNotification(
                event=NOTIFICATION_EVENT_PAYMENT_SUCCEEDED,
                provider_payment_id=_PROVIDER_PAYMENT_ID,
                operation_id=uuid4(),
            ),
            PaymentNotification(
                event=NOTIFICATION_EVENT_PAYMENT_SUCCEEDED,
                provider_payment_id=_PROVIDER_PAYMENT_ID,
                operation_id="not-a-uuid",
            ),
        ]
        for notification in invalid:
            with self.subTest(notification=notification):
                with self.assertRaises(NotificationParseError):
                    await service.reconcile_parsed_notification(notification)
        self.assertEqual(provider.calls, [])
        self.assertEqual(factory.open_sessions, 0)
        self.assertEqual(await self._attempt_count(), 0)

    # ------------------------------------------------------------------
    # 14. The explicit reconciliation of a succeeded payment
    # ------------------------------------------------------------------

    async def test_an_explicit_reconciliation_verifies_a_succeeded_payment(
        self,
    ) -> None:
        attempt = await self._insert_attempt(
            state="succeeded",
            provider_payment_id=_PROVIDER_PAYMENT_ID,
            registration_id=self.registration_id,
        )
        provider = _StubProvider(operation_id=str(attempt.operation_id))
        service = self._service(provider)
        outcome = await service.reconcile_attempt(attempt.id)
        self.assertEqual(outcome.disposition, DISPOSITION_ALREADY_SUCCEEDED)
        self.assertEqual(outcome.attempt_state, "succeeded")
        self.assertTrue(outcome.requires_registration_finalization)
        self.assertEqual(len(provider.calls), 1)
        refreshed = await self._attempt(attempt.id)
        self.assertEqual(refreshed.state, "succeeded")
        registration = await self._registration()
        self.assertEqual(registration.status, "pending")
        self.assertEqual(registration.payment_status, "pending")

    async def test_the_batch_does_not_verify_a_succeeded_payment(self) -> None:
        attempt = await self._insert_attempt(
            state="succeeded",
            provider_payment_id=_PROVIDER_PAYMENT_ID,
        )
        provider = _StubProvider(operation_id=str(attempt.operation_id))
        service = self._service(provider)
        result = await service.reconcile_batch(limit=10)
        self.assertEqual(result.processed, 0)
        self.assertEqual(provider.calls, [])
        refreshed = await self._attempt(attempt.id)
        self.assertEqual(refreshed.state, "succeeded")
