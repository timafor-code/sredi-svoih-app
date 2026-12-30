"""Isolated payment checkout orchestration for the payment-required flow.

This module is the server-side orchestration of one hosted payment for one
event registration. It is deliberately standalone: it is not imported by the
FastAPI application, it has no routes, no environment configuration, no
webhook and no worker, and it is not reachable from any existing runtime
flow. It exists so that the checkout contract can be proved against the
canonical registration service, the payment attempt ledger and the provider
adapter before the runtime integration is approved.

What this slice does
--------------------
* Validates a checkout request with the canonical registration service: the
  same event and occurrence locks, the same participation option validation,
  the same registration window rules and the same capacity enforcement.
* Creates a *pending* registration with the canonical capacity reservations.
  The registration is never confirmed here: the confirmation contract belongs
  to a later slice.
* Calculates the payable amount from the server-owned price snapshot of the
  registration and converts it to integer kopecks without floating point
  arithmetic.
* Persists a payment attempt in the financial ledger before the provider is
  contacted, and submits the payment outside of any database transaction or
  row lock.
* Records the minimal validated provider response in a second short
  transaction.

What this slice does not do
---------------------------
* It does not confirm a registration, does not mark a customer-facing
  payment as successful, does not send a confirmation email, does not
  release a capacity hold, does not cancel or replace a payment, does not
  retry a provider request and does not reconcile a payment. Those
  contracts are separate and are not approved yet.

The fail-closed contract
------------------------
Checkout is disabled by default. A disabled service refuses a request
before it opens a database session and before it calls the provider, so a
disabled deployment cannot mutate the database or reach the provider at
all.

Every provider failure is ambiguous. A timeout, a transport error, an
unexpected response, a documented refusal and an interrupted submission all
leave the payment state unknown: the attempt keeps its operation identity,
its idempotency key and its capacity hold, and it is recorded as
``unknown``. A failure is never read as a cancellation, and a replacement
idempotency key is never generated while the outcome is unknown.

The idempotency window
----------------------
The provider deduplicates a repeated creation request for 24 hours after
the first request that carried the idempotency key, and only when the
payload is unchanged. The attempt therefore stores the moment of the first
submission and the deadline of that window, and the deadline is treated as
exclusive: a creation request is never sent at or after the deadline. This
slice never repeats a creation request at all, so the deadline only guards
the recovery path.

The identity of a checkout
--------------------------
A checkout is identified by the registration it pays for. The registration
is found through the canonical duplicate lookup, so a repeated checkout of
the same purchase reuses the same registration, the same capacity hold and
the same payment attempt instead of creating a second payment. A
registration that exists without any payment attempt was created by a
gatewayless flow and is never sent to the provider.

Activation blockers
-------------------
The runtime integration of this service is blocked until the owner has
approved and verified the hold lifetime and the cancellation policy, the
handling of late payments and expired holds, every capacity release path,
the financial retention and erasure contracts, a least-privilege ledger
write role, the provider reconciliation and confirmation email contract and
the payment related security release gates. This module selects none of
those policies.
"""

from __future__ import annotations

import hashlib
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final, Protocol
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.core import AppUser, EventRegistration
from app.db.models.payments import (
    CANCELED_PAYMENT_STATE,
    LEDGER_CURRENCY,
    MAX_LEDGER_AMOUNT_KOPECKS,
    RETURN_TARGET_KINDS,
    RETURN_TARGET_VERSION,
    PaymentAttempt,
)
from app.schemas.registrations import RegisterEventRequest
from app.services import events as events_service
from app.services import registrations as registrations_service
from app.services.yookassa import (
    YooKassaError,
    YooKassaPayment,
    YooKassaPaymentStatus,
    operation_id_for_idempotency_key,
)

logger = logging.getLogger(__name__)

__all__ = [
    "CheckoutAmountError",
    "CheckoutDisabledError",
    "CheckoutNotPayableError",
    "CheckoutProviderError",
    "CheckoutStateError",
    "IDEMPOTENCY_WINDOW",
    "OUTCOME_PAYMENT_CREATED",
    "OUTCOME_PAYMENT_EXISTING",
    "PaymentCheckoutError",
    "PaymentCheckoutResult",
    "PaymentCheckoutService",
    "payable_kopecks_from_snapshot",
    "ProviderPaymentRequest",
    "RETURN_TARGET_KIND",
    "RETURN_TARGET_PATH",
]

#: The provider identity that is stored with a payment attempt.
PROVIDER_NAME: Final = "yookassa"

#: The server-owned kind of the canonical return target.
RETURN_TARGET_KIND: Final = "event_registration_payment_return"

#: The server-owned canonical return path of an event registration payment.
#:
#: The path is a versioned contract of this service. It never contains a
#: destination that a customer chose, and it satisfies the canonical return
#: path rules of the ledger: one leading slash, no empty segment, no
#: trailing slash and only unreserved path characters.
RETURN_TARGET_PATH: Final = "/web/registration/payment-return"

#: The window of the provider idempotency guarantee, counted from the first
#: submission that carried the idempotency key.
IDEMPOTENCY_WINDOW: Final = timedelta(hours=24)

#: The number of kopecks in one ruble. The conversion is an integer
#: multiplication, so no floating point arithmetic can round an amount.
KOPECKS_PER_RUBLE: Final = 100

#: The outcome of a checkout that created a payment.
OUTCOME_PAYMENT_CREATED: Final = "payment_created"

#: The outcome of a checkout that reused an existing payment attempt.
OUTCOME_PAYMENT_EXISTING: Final = "existing_payment"

#: The state of an attempt whose submission was started but whose outcome
#: was never confirmed.
SUBMITTING_STATE: Final = "submitting"

#: The state of an attempt whose outcome is unknown.
UNKNOWN_STATE: Final = "unknown"

#: The states of an attempt that carries a confirmed provider payment.
_CONFIRMED_STATES: Final = ("pending", "waiting_for_capture", "succeeded")

_PROVIDER_PAYMENT_ID_PATTERN: Final = re.compile(r"^[A-Za-z0-9-]{1,64}$")
_HOST_LABEL_PATTERN: Final = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")


class PaymentCheckoutError(Exception):
    """Base class of every checkout failure.

    A checkout failure never carries a credential, an authorization header,
    a provider payload, a confirmation URL or personal information.
    """


class CheckoutDisabledError(PaymentCheckoutError):
    """Checkout is disabled.

    The service is disabled by default. A disabled service refuses every
    request before it opens a database session and before it calls the
    provider.
    """


class CheckoutNotPayableError(PaymentCheckoutError):
    """The request is not payable through the provider.

    A free registration, a zero due registration and a registration that
    was created by a gatewayless flow are never sent to the provider.
    """


class CheckoutAmountError(PaymentCheckoutError):
    """The payable amount is not usable.

    A negative, malformed, unsupported-currency or oversized amount is
    refused before a provider request is prepared.
    """


class CheckoutStateError(PaymentCheckoutError):
    """The stored state of the attempt does not allow the requested step.

    The attempt keeps its operation identity, its idempotency key and its
    capacity hold. The service never repairs the state on its own.
    """


class CheckoutProviderError(PaymentCheckoutError):
    """The provider request did not produce a trustworthy payment.

    The outcome of the payment is unknown. The attempt is recorded as
    ``unknown`` and the capacity hold is preserved.
    """


class ProviderPaymentProvider(Protocol):
    """The provider contract this service depends on.

    The canonical implementation is
    :class:`app.services.yookassa.YooKassaClient`. The contract is kept
    narrow on purpose: the service never repeats a request and never
    reconciles a payment by itself.
    """

    async def create_payment(
        self,
        *,
        amount_kopecks: int,
        idempotency_key: str,
        return_url: str,
    ) -> YooKassaPayment: ...


@dataclass(frozen=True)
class ProviderPaymentRequest:
    """The immutable request that is sent to the provider.

    Every field is rebuilt from the committed attempt row, so a request can
    only be sent when the stored row reproduces it exactly.
    """

    amount_kopecks: int
    idempotency_key: str
    return_url: str
    operation_id: UUID


@dataclass(frozen=True)
class PaymentCheckoutResult:
    """The outcome of one checkout.

    The confirmation URL is returned to the caller and never stored: the
    ledger holds no redirect capability. A returned confirmation URL never
    means that the registration is confirmed or that the customer-facing
    payment is successful.
    """

    outcome: str
    registration_id: UUID
    attempt_id: UUID
    operation_id: UUID
    idempotency_key: str
    amount_kopecks: int
    currency: str
    attempt_state: str
    provider_payment_id: str | None
    confirmation_url: str | None
    requires_reconciliation: bool


def _is_plain_dns_host(host: str) -> bool:
    if not host or len(host) > 253:
        return False
    labels = host.split(".")
    return all(_HOST_LABEL_PATTERN.fullmatch(label) for label in labels)


def _normalize_trusted_origin(value: object) -> str:
    """Validate the trusted return origin and return its canonical form.

    The origin is the only part of the return URL that is not stored. It
    therefore has to be an absolute HTTPS origin without a path, a query, a
    fragment or user information, and its host has to be an unambiguous
    plain DNS name.
    """
    if not isinstance(value, str):
        raise ValueError("the trusted return origin must be a string")
    candidate = value.strip()
    if not candidate or candidate != value:
        raise ValueError("the trusted return origin must not be padded")
    if any(character.isspace() or ord(character) < 0x20 for character in candidate):
        raise ValueError("the trusted return origin must not contain whitespace")
    try:
        parsed = urlsplit(candidate)
    except ValueError:
        raise ValueError("the trusted return origin is not a valid URL") from None
    if parsed.scheme.lower() != "https":
        raise ValueError("the trusted return origin must use https")
    if parsed.path or parsed.query or parsed.fragment:
        raise ValueError(
            "the trusted return origin must not contain a path, a query or a fragment"
        )
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("the trusted return origin must not contain user information")
    host = parsed.hostname
    if not host or not _is_plain_dns_host(host):
        raise ValueError("the trusted return origin must use a plain DNS host")
    try:
        port = parsed.port
    except ValueError:
        raise ValueError("the trusted return origin has a malformed port") from None
    netloc = host.lower()
    if port is not None:
        netloc = f"{netloc}:{port}"
    return f"https://{netloc}"


def _origin_of(url: str) -> str | None:
    """Return the canonical origin of an absolute HTTPS URL."""
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    if parsed.scheme.lower() != "https":
        return None
    host = parsed.hostname
    if not host:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    netloc = host.lower()
    if port is not None:
        netloc = f"{netloc}:{port}"
    return f"https://{netloc}"


def _validate_merchant_id(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("the merchant identity must be a non-empty string")
    if value != value.strip():
        raise ValueError("the merchant identity must not be padded")
    return value


def _validate_test_mode(value: object) -> bool:
    # An explicit boolean is required: a mistyped value must never select
    # the live mode of the provider.
    if not isinstance(value, bool):
        raise ValueError("the expected test mode must be a boolean")
    return value


def _idempotency_key(registration_id: UUID, ordinal: int) -> str:
    """Build the server-owned idempotency key of a payment attempt.

    The key is derived from the registration the attempt pays for, so it is
    stable across restarts and it is never chosen by a client. The ordinal
    separates the attempts of one registration, so a released attempt can
    never collide with the key of its predecessor.
    """
    return f"chk-{registration_id.hex}-{ordinal}"


def payable_kopecks_from_snapshot(
    snapshot: registrations_service.RegistrationPriceSnapshot,
) -> int:
    """Derive the payable amount from the server-owned price snapshot.

    The snapshot holds the exact integer rubles that were stored with
    the registration. The conversion to kopecks is an integer
    multiplication, so no floating point arithmetic can round an
    amount.

    A negative, malformed, unsupported-currency or oversized amount is
    refused. A registration that carries no amount at all is not
    payable, so it is never sent to the provider.
    """
    if not snapshot.selections:
        raise CheckoutNotPayableError("the registration has no participation option")
    if snapshot.currency is None:
        raise CheckoutNotPayableError("the registration has no priced currency")
    if snapshot.currency != LEDGER_CURRENCY:
        raise CheckoutAmountError("the payable currency is not supported")
    amount_rubles = snapshot.amount_rubles
    if isinstance(amount_rubles, bool) or not isinstance(amount_rubles, int):
        raise CheckoutAmountError("the payable amount is malformed")
    if amount_rubles < 0:
        raise CheckoutAmountError("the payable amount is negative")
    amount_kopecks = amount_rubles * KOPECKS_PER_RUBLE
    if amount_kopecks <= 0:
        raise CheckoutNotPayableError("the payable amount is zero")
    if amount_kopecks > MAX_LEDGER_AMOUNT_KOPECKS:
        raise CheckoutAmountError("the payable amount exceeds the supported maximum")
    return amount_kopecks


def _state_for_status(status: YooKassaPaymentStatus) -> str:
    if status is YooKassaPaymentStatus.PENDING:
        return "pending"
    if status is YooKassaPaymentStatus.WAITING_FOR_CAPTURE:
        return "waiting_for_capture"
    if status is YooKassaPaymentStatus.SUCCEEDED:
        return "succeeded"
    if status is YooKassaPaymentStatus.CANCELED:
        return CANCELED_PAYMENT_STATE
    raise CheckoutProviderError("the provider reported an unsupported payment status")


class PaymentCheckoutService:
    """Orchestrates one hosted payment for one event registration.

    The service owns no global state: every dependency is injected, and the
    service is inert until it is explicitly enabled.
    """

    def __init__(
        self,
        *,
        session_factory: Callable[[], AsyncSession],
        provider: ProviderPaymentProvider,
        merchant_id: str,
        expected_test_mode: bool,
        return_origin: str,
        clock: Callable[[], datetime],
        enabled: bool = False,
    ) -> None:
        if not callable(session_factory):
            raise ValueError("the session factory must be callable")
        if not callable(clock):
            raise ValueError("the clock must be callable")
        if not isinstance(enabled, bool):
            raise ValueError("the checkout enablement must be a boolean")
        self._session_factory = session_factory
        self._provider = provider
        self._merchant_id = _validate_merchant_id(merchant_id)
        self._expected_test_mode = _validate_test_mode(expected_test_mode)
        self._return_origin = _normalize_trusted_origin(return_origin)
        self._clock = clock
        self._enabled = enabled

    @property
    def enabled(self) -> bool:
        """Whether this service may create a payment at all."""
        return self._enabled

    async def start_checkout(
        self,
        *,
        user: AppUser,
        event_id: UUID,
        payload: RegisterEventRequest,
        source_channel: str,
    ) -> PaymentCheckoutResult:
        """Start one checkout for one registration of one user.

        The caller owns the authenticated identity: the registration is
        always created for ``user`` and a client can never choose another
        owner.
        """
        if not self._enabled:
            raise CheckoutDisabledError("payment checkout is disabled")

        now = self._now()
        attempt_id, registration_id, created = await self._commit_attempt(
            user=user,
            event_id=event_id,
            payload=payload,
            source_channel=source_channel,
            now=now,
        )
        if not created:
            return await self._existing_result(attempt_id)

        request = await self._rebuild_request(attempt_id)
        return await self._submit_and_record(
            request,
            attempt_id,
            registration_id=registration_id,
            now=now,
        )

    def _now(self) -> datetime:
        value = self._clock()
        if not isinstance(value, datetime):
            raise CheckoutStateError("the clock must return a datetime")
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)

    async def _commit_attempt(
        self,
        *,
        user: AppUser,
        event_id: UUID,
        payload: RegisterEventRequest,
        source_channel: str,
        now: datetime,
    ) -> tuple[UUID, UUID, bool]:
        """Commit the registration, the capacity hold and the attempt.

        The whole write happens in one short transaction. The transaction
        ends before the provider is contacted, so no database lock is held
        during the external request.
        """
        async with self._session_factory() as session:
            async with session.begin():
                member_community_ids = await events_service.resolve_member_community_ids(
                    session,
                    user,
                )
                write_result = await registrations_service.register_user_for_event(
                    session,
                    user=user,
                    event_id=event_id,
                    payload=payload,
                    source_channel=source_channel,
                    member_community_ids=member_community_ids,
                    confirm_registration_immediately=False,
                    reuse_matching_registration=True,
                )
                registration = write_result.registration
                snapshot = await registrations_service.load_registration_price_snapshot(
                    session,
                    registration,
                )
                amount_kopecks = payable_kopecks_from_snapshot(snapshot)

                attempts = await self._load_attempts(session, registration.id)
                active = next(
                    (attempt for attempt in attempts if attempt.state != CANCELED_PAYMENT_STATE),
                    None,
                )
                if active is not None:
                    return active.id, registration.id, False

                if not write_result.created and not attempts:
                    # The registration exists without any payment attempt: it
                    # was created by a gatewayless flow. It is never sent to
                    # the provider.
                    raise CheckoutNotPayableError(
                        "the existing registration is not payable through the provider"
                    )

                attempt = await self._create_attempt(
                    session,
                    registration=registration,
                    amount_kopecks=amount_kopecks,
                    ordinal=len(attempts),
                    now=now,
                )
                return attempt.id, registration.id, True

    async def _load_attempts(
        self,
        session: AsyncSession,
        registration_id: UUID,
    ) -> list[PaymentAttempt]:
        return list(
            await session.scalars(
                select(PaymentAttempt)
                .where(PaymentAttempt.registration_id == registration_id)
                .order_by(PaymentAttempt.created_at, PaymentAttempt.id)
                .with_for_update(),
            ),
        )

    async def _create_attempt(
        self,
        session: AsyncSession,
        *,
        registration: EventRegistration,
        amount_kopecks: int,
        ordinal: int,
        now: datetime,
    ) -> PaymentAttempt:
        """Persist the attempt and arm the submission timestamp.

        The attempt is committed with the submission timestamp and the
        conservative deadline of the idempotency window before the provider
        is contacted, so an interrupted submission is always recognizable
        as an unknown outcome.
        """
        idempotency_key = _idempotency_key(registration.id, ordinal)
        operation_id = UUID(operation_id_for_idempotency_key(idempotency_key))
        return_url = f"{self._return_origin}{RETURN_TARGET_PATH}"
        attempt = PaymentAttempt(
            id=uuid4(),
            registration_id=registration.id,
            provider=PROVIDER_NAME,
            merchant_id=self._merchant_id,
            is_test_mode=self._expected_test_mode,
            operation_id=operation_id,
            idempotency_key=idempotency_key,
            provider_payment_id=None,
            amount_kopecks=amount_kopecks,
            currency=LEDGER_CURRENCY,
            state="created",
            first_submitted_at=None,
            idempotency_deadline_at=None,
            return_target_version=RETURN_TARGET_VERSION,
            return_target_kind=RETURN_TARGET_KIND,
            return_target_path=RETURN_TARGET_PATH,
            return_url_sha256=hashlib.sha256(
                return_url.encode("utf-8")
            ).hexdigest(),
            created_at=now,
            updated_at=now,
        )
        session.add(attempt)
        await session.flush()
        attempt.state = SUBMITTING_STATE
        attempt.first_submitted_at = now
        attempt.idempotency_deadline_at = now + IDEMPOTENCY_WINDOW
        attempt.updated_at = now
        await session.flush()
        return attempt

    async def _rebuild_request(
        self,
        attempt_id: UUID,
    ) -> ProviderPaymentRequest:
        """Rebuild the provider request from the committed attempt row.

        The service fails closed when the stored row does not reproduce the
        request exactly: a wrong identity, a wrong amount, a wrong
        currency, a wrong merchant, a wrong mode, an unexpected return
        target or a return URL whose digest does not match the stored
        digest all stop the request before it is sent.
        """
        async with self._session_factory() as session:
            attempt = await session.scalar(
                select(PaymentAttempt).where(PaymentAttempt.id == attempt_id),
            )
            if attempt is None:
                raise CheckoutStateError("the payment attempt does not exist")
            return self._verify_attempt(attempt)

    def _verify_attempt(
        self,
        attempt: PaymentAttempt,
        *,
        check_deadline: bool = True,
    ) -> ProviderPaymentRequest:
        if attempt.merchant_id != self._merchant_id:
            raise CheckoutStateError(
                "the merchant identity of the attempt does not match the configured merchant"
            )
        if attempt.is_test_mode != self._expected_test_mode:
            raise CheckoutStateError(
                "the provider mode of the attempt does not match the configured mode"
            )
        if attempt.currency != LEDGER_CURRENCY:
            raise CheckoutStateError("the currency of the attempt is not supported")
        amount_kopecks = attempt.amount_kopecks
        if isinstance(amount_kopecks, bool) or not isinstance(amount_kopecks, int):
            raise CheckoutStateError("the amount of the attempt is malformed")
        if amount_kopecks <= 0 or amount_kopecks > MAX_LEDGER_AMOUNT_KOPECKS:
            raise CheckoutStateError("the amount of the attempt is out of range")
        if attempt.return_target_version != RETURN_TARGET_VERSION:
            raise CheckoutStateError("the return target version of the attempt is unknown")
        if attempt.return_target_kind not in RETURN_TARGET_KINDS:
            raise CheckoutStateError("the return target kind of the attempt is unknown")
        if attempt.return_target_path != RETURN_TARGET_PATH:
            raise CheckoutStateError("the return target path of the attempt is unknown")

        expected_operation_id = UUID(
            operation_id_for_idempotency_key(attempt.idempotency_key)
        )
        if attempt.operation_id != expected_operation_id:
            raise CheckoutStateError(
                "the operation identity of the attempt does not match its idempotency key"
            )

        return_url = f"{self._return_origin}{attempt.return_target_path}"
        if _origin_of(return_url) != self._return_origin:
            raise CheckoutStateError("the return URL does not use the trusted origin")
        digest = hashlib.sha256(return_url.encode("utf-8")).hexdigest()
        if digest != attempt.return_url_sha256:
            raise CheckoutStateError(
                "the return URL does not match the stored return URL digest"
            )

        deadline = attempt.idempotency_deadline_at
        if deadline is None:
            raise CheckoutStateError("the attempt has no idempotency deadline")
        if check_deadline and self._now() >= deadline:
            # The provider stops deduplicating the key at the deadline, so a
            # repeated request could create a second payment.
            raise CheckoutStateError("the idempotency window of the attempt has expired")

        return ProviderPaymentRequest(
            amount_kopecks=amount_kopecks,
            idempotency_key=attempt.idempotency_key,
            return_url=return_url,
            operation_id=expected_operation_id,
        )

    async def _submit_and_record(
        self,
        request: ProviderPaymentRequest,
        attempt_id: UUID,
        *,
        registration_id: UUID,
        now: datetime,
    ) -> PaymentCheckoutResult:
        """Submit the payment and record the validated provider response.

        The provider request runs without an open database transaction and
        without a held row lock. A failure is recorded as an unknown
        outcome: the operation identity, the idempotency key and the
        capacity hold are preserved.
        """
        try:
            payment = await self._provider.create_payment(
                amount_kopecks=request.amount_kopecks,
                idempotency_key=request.idempotency_key,
                return_url=request.return_url,
            )
            self._verify_payment(payment, request)
        except YooKassaError:
            logger.warning("the payment attempt %s has an unknown outcome", attempt_id)
            await self._record_unknown(attempt_id, now=now)
            raise CheckoutProviderError(
                "the outcome of the payment is unknown"
            ) from None
        except CheckoutProviderError:
            logger.warning("the payment attempt %s has an unknown outcome", attempt_id)
            await self._record_unknown(attempt_id, now=now)
            raise

        state = _state_for_status(payment.status)
        await self._record_payment(attempt_id, payment, state=state, now=now)
        return PaymentCheckoutResult(
            outcome=OUTCOME_PAYMENT_CREATED,
            registration_id=registration_id,
            attempt_id=attempt_id,
            operation_id=request.operation_id,
            idempotency_key=request.idempotency_key,
            amount_kopecks=request.amount_kopecks,
            currency=LEDGER_CURRENCY,
            attempt_state=state,
            provider_payment_id=payment.payment_id,
            confirmation_url=payment.confirmation_url,
            requires_reconciliation=state not in _CONFIRMED_STATES,
        )

    def _verify_payment(
        self,
        payment: YooKassaPayment,
        request: ProviderPaymentRequest,
    ) -> None:
        """Refuse a provider response that does not match the request."""
        if not isinstance(payment, YooKassaPayment):
            raise CheckoutProviderError("the provider returned an unexpected payment")
        if not isinstance(payment.payment_id, str) or not _PROVIDER_PAYMENT_ID_PATTERN.fullmatch(
            payment.payment_id
        ):
            raise CheckoutProviderError("the provider returned an invalid payment id")
        if payment.amount_kopecks != request.amount_kopecks:
            raise CheckoutProviderError("the provider returned an unexpected amount")
        if payment.currency != LEDGER_CURRENCY:
            raise CheckoutProviderError("the provider returned an unexpected currency")
        if payment.test_mode != self._expected_test_mode:
            raise CheckoutProviderError("the provider returned an unexpected mode")
        if payment.operation_id != str(request.operation_id):
            raise CheckoutProviderError("the provider returned an unexpected operation id")
        if not isinstance(payment.status, YooKassaPaymentStatus):
            raise CheckoutProviderError("the provider returned an invalid payment status")

    async def _record_payment(
        self,
        attempt_id: UUID,
        payment: YooKassaPayment,
        *,
        state: str,
        now: datetime,
    ) -> None:
        """Persist the minimal validated provider response."""
        async with self._session_factory() as session:
            async with session.begin():
                attempt = await session.scalar(
                    select(PaymentAttempt)
                    .where(PaymentAttempt.id == attempt_id)
                    .with_for_update(),
                )
                if attempt is None:
                    raise CheckoutStateError("the payment attempt does not exist")
                if attempt.state != SUBMITTING_STATE:
                    raise CheckoutStateError(
                        "the payment attempt is not in a submittable state"
                    )
                attempt.provider_payment_id = payment.payment_id
                attempt.state = state
                attempt.updated_at = now

    async def _record_unknown(self, attempt_id: UUID, *, now: datetime) -> None:
        """Record an ambiguous submission outcome.

        The attempt keeps its operation identity, its idempotency key and
        its capacity hold. It is never canceled here: only the separately
        approved cancellation contract may release the hold.
        """
        async with self._session_factory() as session:
            async with session.begin():
                attempt = await session.scalar(
                    select(PaymentAttempt)
                    .where(PaymentAttempt.id == attempt_id)
                    .with_for_update(),
                )
                if attempt is None:
                    return
                if attempt.state != SUBMITTING_STATE:
                    return
                attempt.state = UNKNOWN_STATE
                attempt.updated_at = now

    async def _existing_result(self, attempt_id: UUID) -> PaymentCheckoutResult:
        """Return the safe state of an existing payment attempt.

        A repeated checkout never creates a second payment and never
        repeats the provider request. The confirmation URL of the earlier
        attempt is not stored, so it is not returned either: a missing
        confirmation URL is never repaired with a new payment.
        """
        now = self._now()
        async with self._session_factory() as session:
            attempt = await session.scalar(
                select(PaymentAttempt).where(PaymentAttempt.id == attempt_id),
            )
            if attempt is None:
                raise CheckoutStateError("the payment attempt does not exist")
            # The stored row is rebuilt and verified before its state is
            # returned, so a row that no longer reproduces its own request
            # never yields a usable state.
            request = self._verify_attempt(attempt, check_deadline=False)
            deadline = attempt.idempotency_deadline_at
            expired = deadline is not None and now >= deadline
            requires_reconciliation = (
                attempt.state in (SUBMITTING_STATE, UNKNOWN_STATE) or expired
            )
            return PaymentCheckoutResult(
                outcome=OUTCOME_PAYMENT_EXISTING,
                registration_id=attempt.registration_id,
                attempt_id=attempt.id,
                operation_id=request.operation_id,
                idempotency_key=request.idempotency_key,
                amount_kopecks=request.amount_kopecks,
                currency=attempt.currency,
                attempt_state=attempt.state,
                provider_payment_id=attempt.provider_payment_id,
                confirmation_url=None,
                requires_reconciliation=requires_reconciliation,
            )
