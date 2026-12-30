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
  arithmetic. The amount is validated before any row is written.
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
all. The merchant identity and the provider mode of the injected adapter are
verified against the configuration of the service before the same point, so
an adapter that authenticates as another merchant can never record a
payment attempt.

Every provider failure is ambiguous. A timeout, a transport error, an
unexpected response and a documented refusal all leave the payment state
unknown: the attempt keeps its operation identity, its idempotency key and
its capacity hold. The service records that ambiguity as ``unknown`` when it
can, and it never reads a failure as a cancellation. An interrupted
submission is a different state: the attempt stays ``submitting``, because
the request may or may not have reached the provider, and it requires the
reconciliation contract. Not every interrupted request can durably record
an ``unknown`` state: when the database itself is unavailable, the durable
``submitting`` state is the only state that survives.

The states of an ambiguous attempt
----------------------------------
* ``unknown`` is a durably recorded ambiguity. The attempt was submitted
  and the provider did not confirm the outcome.
* ``submitting`` is an interrupted or unrecorded submission. The attempt was
  committed before the provider was contacted, so the outcome was never
  confirmed and never recorded. Both states require reconciliation, and
  neither of them authorizes a second payment.

The sanitized failures
----------------------
A checkout failure never carries a credential, an authorization header, a
provider payload, a database statement, a database parameter or personal
information. A database failure is never propagated: the sanitized error
is raised outside of the database exception handler, so the database
exception is not retained through the cause or the context of the raised
error.

The provider payment identity of a persistence failure is backend-only. It
is never returned to a caller and it is never written to the ledger, so it
is not durable recovery evidence: when the local state could not be written,
the local state does not know about the provider payment. An automatic
recovery is therefore not guaranteed and the operation stays blocked until
it is reconciled. No reconciliation mechanism is part of this slice.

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
A checkout is identified by the purchase it pays for: the authenticated
user, the event and the occurrence. Every registration of that purchase is
accounted for, not only the most recent one, and every payment attempt of
those registrations is read, regardless of the status of the registration
and regardless of its participation selection.

Financial history is never bypassed. When a payment attempt exists, the
purchase is never created again: a uniquely matching operation is reused
and everything else fails closed. A repeated checkout of the same purchase
reuses the original registration, the original capacity hold, the original
operation identity and the original idempotency key. An operation of
another participation, several operations of the same purchase and a
canceled operation all fail closed instead of creating a second purchase.

A payment attempt is never replaced. A canceled attempt keeps its
operation identity, its idempotency key and its financial history, and it
never authorizes a replacement payment, because the release of a hold and
the policy for a second purchase are not approved yet.

An active registration that was created by a gatewayless flow blocks a
second purchase as well. The purchase policy for a second registration of
the same event is not approved yet, so the checkout refuses instead of
creating one.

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

import asyncio
import hashlib
import logging
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final, Protocol
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.core import AppUser, Event, EventRegistration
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
    YOOKASSA_PROVIDER_NAME,
    YooKassaError,
    YooKassaPayment,
    YooKassaPaymentStatus,
    operation_id_for_idempotency_key,
)

logger = logging.getLogger(__name__)

__all__ = [
    "CheckoutAmountError",
    "CheckoutConfigurationError",
    "CheckoutConflictError",
    "CheckoutDisabledError",
    "CheckoutNotPayableError",
    "CheckoutPersistenceError",
    "CheckoutProviderError",
    "CheckoutStateError",
    "IDEMPOTENCY_WINDOW",
    "MAX_SELECTION_AMOUNT",
    "OUTCOME_PAYMENT_CREATED",
    "OUTCOME_PAYMENT_EXISTING",
    "PaymentCheckoutError",
    "PaymentCheckoutResult",
    "PaymentCheckoutService",
    "payable_kopecks_from_selections",
    "payable_kopecks_from_snapshot",
    "ProviderPaymentRequest",
    "RETURN_TARGET_KIND",
    "RETURN_TARGET_PATH",
]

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

#: The upper bound of one selection total of a registration snapshot.
#:
#: The selection snapshot stores the unit price and the total of a
#: participation option in a 32 bit integer column, so a selection whose
#: total does not fit can never be persisted. The checkout validates the
#: limit before a registration is written.
MAX_SELECTION_AMOUNT: Final = 2**31 - 1

#: The outcome of a checkout that created a payment.
OUTCOME_PAYMENT_CREATED: Final = "payment_created"

#: The outcome of a checkout that reused an existing payment attempt.
OUTCOME_PAYMENT_EXISTING: Final = "existing_payment"

#: The state of an attempt whose submission was started but whose outcome
#: was never confirmed.
SUBMITTING_STATE: Final = "submitting"

#: The state of an attempt whose outcome was recorded as unknown.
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


class CheckoutConfigurationError(PaymentCheckoutError):
    """The injected adapter does not match the checkout configuration.

    The provider identity, the merchant identity and the provider mode of
    the adapter are verified before any database mutation and before any
    provider request, so an adapter that authenticates as another merchant
    can never record a payment attempt.
    """


class CheckoutConflictError(PaymentCheckoutError):
    """The request conflicts with an existing financial operation.

    An existing payment operation of another participation, several
    payment operations of the same purchase and a canceled payment
    attempt all fail closed instead of creating a second purchase.
    """


class CheckoutNotPayableError(PaymentCheckoutError):
    """The request is not payable through the provider.

    A free registration, a zero due registration and a registration that
    was created by a gatewayless flow are never sent to the provider. An
    active gatewayless registration also blocks a second purchase, because
    the purchase policy for a second registration is not approved yet.
    """


class CheckoutAmountError(PaymentCheckoutError):
    """The payable amount is not usable.

    A negative, malformed, mixed-currency, inconsistent or oversized
    amount is refused before a provider request is prepared and before a
    registration is written.
    """


class CheckoutStateError(PaymentCheckoutError):
    """The stored state of the attempt does not allow the requested step.

    The attempt keeps its operation identity, its idempotency key and its
    capacity hold. The service never repairs the state on its own.
    """


class CheckoutProviderError(PaymentCheckoutError):
    """The provider request did not produce a trustworthy payment.

    The outcome of the payment is unknown. The capacity hold is preserved
    and the attempt requires reconciliation.
    """


class CheckoutPersistenceError(PaymentCheckoutError):
    """An accepted provider response could not be persisted.

    The attempt keeps its durable ``submitting`` state, so the payment
    operation stays blocked and no second payment can be created for it.

    The provider payment identity is carried by the error for the
    reconciliation path only. It is backend-only: it is never returned
    to a caller and it is never written to the ledger. It is not durable
    recovery evidence, because the local state does not know about the
    provider payment when the row could not be written. Automatic recovery
    is therefore not guaranteed and the operation stays blocked until it
    is reconciled.
    """

    def __init__(
        self,
        message: str,
        *,
        provider_payment_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.provider_payment_id = provider_payment_id


class ProviderPaymentProvider(Protocol):
    """The provider contract this service depends on.

    The canonical implementation is
    :class:`app.services.yookassa.YooKassaClient`. The contract is kept
    narrow on purpose: the service never repeats a request and never
    reconciles a payment by itself.

    The identity properties are non-secret. They bind the checkout
    configuration to the adapter that actually performs the request, so the
    ledger can never record a merchant that the provider did not
    authenticate as.
    """

    @property
    def provider_name(self) -> str:
        """The provider identity of the adapter."""

    @property
    def merchant_identity(self) -> str:
        """The merchant identity the adapter authenticates as."""

    @property
    def expected_test_mode(self) -> bool:
        """The provider mode the adapter expects the provider to report."""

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


def _validate_provider_name(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("the provider identity must be a non-empty string")
    if value != value.strip():
        raise ValueError("the provider identity must not be padded")
    return value


def _idempotency_key(registration_id: UUID, ordinal: int) -> str:
    """Build the server-owned idempotency key of a payment attempt.

    The key is derived from the registration the attempt pays for, so it is
    stable across restarts and it is never chosen by a client. The ordinal
    separates the attempts of one registration, so a released attempt can
    never collide with the key of its predecessor.
    """
    return f"chk-{registration_id.hex}-{ordinal}"


def _same_participation(
    existing: Sequence[registrations_service.RegistrationSelectionSnapshot],
    requested: Sequence[registrations_service.RegistrationSelectionSnapshot],
) -> bool:
    """Return whether two participation selections describe one purchase."""
    if len(existing) != len(requested):
        return False
    existing_pairs = {(item.option_id, item.quantity) for item in existing}
    requested_pairs = {(item.option_id, item.quantity) for item in requested}
    if len(existing_pairs) != len(existing):
        return False
    return existing_pairs == requested_pairs


def _validated_payable_kopecks(
    *,
    selections: Sequence[registrations_service.RegistrationSelectionSnapshot],
    amount_rubles: int,
    currency: str | None,
) -> int:
    """Validate a price snapshot and return the payable amount.

    Every selection is validated on its own: the quantity and the unit
    price are positive integers, the total matches the unit price and the
    quantity, the total fits the storage of the registration snapshot and
    every selection uses one currency. The aggregate has to match the sum
    of the validated selection totals. Only integer arithmetic is used.

    A single selection can never reach the amount limit of the ledger,
    because the price of a participation option is stored in a 32 bit
    integer column, but several valid selections can exceed that limit
    together. The aggregate is therefore validated as well.
    """
    if not selections:
        raise CheckoutNotPayableError("the registration has no participation option")
    if currency is None:
        raise CheckoutNotPayableError("the registration has no priced currency")
    if not isinstance(currency, str) or not currency:
        raise CheckoutAmountError("the payable currency is malformed")

    total_rubles = 0
    for selection in selections:
        quantity = selection.quantity
        if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity < 1:
            raise CheckoutAmountError("a selection quantity is not a positive integer")
        unit_price = selection.unit_price_amount
        if isinstance(unit_price, bool) or not isinstance(unit_price, int) or unit_price < 0:
            raise CheckoutAmountError("a selection unit price is not a valid integer")
        total = selection.total_amount
        if isinstance(total, bool) or not isinstance(total, int) or total < 0:
            raise CheckoutAmountError("a selection total is not a valid integer")
        if total != unit_price * quantity:
            raise CheckoutAmountError(
                "a selection total does not match its unit price and quantity"
            )
        if total > MAX_SELECTION_AMOUNT:
            raise CheckoutAmountError(
                "a selection total exceeds the storage limit of the registration snapshot"
            )
        if not isinstance(selection.currency, str) or not selection.currency:
            raise CheckoutAmountError("a selection currency is malformed")
        if selection.currency != currency:
            raise CheckoutAmountError(
                "the selected participation options must use one currency"
            )
        total_rubles += total

    if total_rubles != amount_rubles:
        raise CheckoutAmountError(
            "the aggregate amount does not match the sum of the selection totals"
        )
    if currency != LEDGER_CURRENCY:
        raise CheckoutAmountError("the payable currency is not supported")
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


def payable_kopecks_from_snapshot(
    snapshot: registrations_service.RegistrationPriceSnapshot,
) -> int:
    """Derive the payable amount from the persisted price snapshot.

    The snapshot holds the exact integer rubles that were stored with the
    registration, so the amount never comes from a client. The conversion
    to kopecks is an integer multiplication, so no floating point
    arithmetic can round an amount.
    """
    return _validated_payable_kopecks(
        selections=snapshot.selections,
        amount_rubles=snapshot.amount_rubles,
        currency=snapshot.currency,
    )


def payable_kopecks_from_selections(
    selections: Sequence[registrations_service.RegistrationSelectionSnapshot],
) -> int:
    """Derive the payable amount of a validated registration request.

    The checkout uses it before any row is written, so an amount that
    cannot be stored never reaches a registration.
    """
    amount_rubles = sum(item.total_amount for item in selections)
    currency = selections[0].currency if selections else None
    return _validated_payable_kopecks(
        selections=selections,
        amount_rubles=amount_rubles,
        currency=currency,
    )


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
        provider_name: str = YOOKASSA_PROVIDER_NAME,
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
        self._provider_name = _validate_provider_name(provider_name)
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
        self._verify_provider_identity()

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

    def _verify_provider_identity(self) -> None:
        """Bind the configuration of the service to the injected adapter.

        The check runs before the first database statement and before the
        provider is contacted. The adapter has to authenticate as the
        configured merchant and has to expect the configured provider mode,
        otherwise the ledger could record a payment of another merchant.
        """
        try:
            provider_name = self._provider.provider_name
            merchant_identity = self._provider.merchant_identity
            expected_test_mode = self._provider.expected_test_mode
        except AttributeError:
            raise CheckoutConfigurationError(
                "the provider adapter does not expose the provider identity contract"
            ) from None
        if not isinstance(provider_name, str) or not provider_name:
            raise CheckoutConfigurationError(
                "the provider adapter does not expose a provider identity"
            )
        if provider_name != self._provider_name:
            raise CheckoutConfigurationError("the provider adapter serves another provider")
        if not isinstance(merchant_identity, str) or not merchant_identity:
            raise CheckoutConfigurationError(
                "the provider adapter does not expose a merchant identity"
            )
        if merchant_identity != self._merchant_id:
            raise CheckoutConfigurationError(
                "the provider adapter authenticates as another merchant"
            )
        if not isinstance(expected_test_mode, bool):
            raise CheckoutConfigurationError(
                "the provider adapter does not expose its provider mode"
            )
        if expected_test_mode != self._expected_test_mode:
            raise CheckoutConfigurationError(
                "the provider adapter expects another provider mode"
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
                prepared = await registrations_service.prepare_registration(
                    session,
                    event_id=event_id,
                    payload=payload,
                    member_community_ids=member_community_ids,
                    required_registration_mode=registrations_service.PAID_REGISTRATION_MODE,
                )
                # The amount is validated before any row is written, so an
                # amount that cannot be stored never reaches a registration.
                payable_kopecks_from_selections(prepared.selections)

                occurrence_id = (
                    prepared.occurrence.id if prepared.occurrence is not None else None
                )
                purchase = await self._resolve_purchase(
                    session,
                    user_id=user.id,
                    event_id=event_id,
                    occurrence_id=occurrence_id,
                    requested=prepared.selections,
                )
                if purchase is not None:
                    registration, attempt = purchase
                    if attempt is not None:
                        return attempt.id, registration.id, False
                    raise CheckoutNotPayableError(
                        "the existing registration is not payable through the provider"
                    )

                write_result = await registrations_service.register_user_for_event(
                    session,
                    user=user,
                    event_id=event_id,
                    payload=payload,
                    source_channel=source_channel,
                    member_community_ids=member_community_ids,
                    confirm_registration_immediately=False,
                )
                registration = write_result.registration
                snapshot = await registrations_service.load_registration_price_snapshot(
                    session,
                    registration,
                )
                amount_kopecks = payable_kopecks_from_snapshot(snapshot)
                attempt = await self._create_attempt(
                    session,
                    registration=registration,
                    amount_kopecks=amount_kopecks,
                    ordinal=0,
                    now=now,
                )
                return attempt.id, registration.id, True

    async def _resolve_purchase(
        self,
        session: AsyncSession,
        *,
        user_id: UUID,
        event_id: UUID,
        occurrence_id: UUID | None,
        requested: Sequence[registrations_service.RegistrationSelectionSnapshot],
    ) -> tuple[EventRegistration, PaymentAttempt | None] | None:
        """Resolve the existing purchase of this user, if there is one.

        Every registration of the purchase is accounted for, not only the
        most recent one, and every payment attempt of those registrations
        is read, regardless of the status of the registration and
        regardless of its participation selection.

        Financial history is never bypassed. When an attempt exists, the
        purchase is never created again: a uniquely matching operation is
        reused and everything else fails closed. A canceled attempt is a
        financial attempt like any other one, so it is never replaced, it
        is never reused as the payment of this purchase and a changed
        selection never bypasses it.

        When no attempt exists, an active registration of the event still
        blocks a new purchase: the purchase policy for a second
        registration is not approved yet, so the service refuses instead
        of creating one.
        """
        registrations = await registrations_service.lock_purchase_registrations(
            session,
            event_id=event_id,
            user_id=user_id,
            occurrence_id=occurrence_id,
            include_inactive=True,
        )
        operations: list[tuple[EventRegistration, PaymentAttempt, bool]] = []
        has_active_registration = False

        for registration in registrations:
            attempts = await self._load_attempts(session, registration.id)
            if attempts:
                snapshot = await registrations_service.load_registration_price_snapshot(
                    session,
                    registration,
                )
                same = _same_participation(snapshot.selections, requested)
                for attempt in attempts:
                    operations.append((registration, attempt, same))
                continue
            if (
                registration.status
                in registrations_service.DUPLICATE_BLOCKING_REGISTRATION_STATUSES
            ):
                # An active registration without a payment operation was
                # created by a gatewayless flow.
                has_active_registration = True

        if len(operations) > 1:
            raise CheckoutConflictError(
                "several payment operations of this purchase already exist"
            )
        if operations:
            registration, attempt, same = operations[0]
            if attempt.state == CANCELED_PAYMENT_STATE:
                # The provider canceled the payment. The attempt keeps its
                # operation identity, its idempotency key and its financial
                # history, and it never authorizes a replacement payment.
                raise CheckoutConflictError(
                    "the payment attempt of this purchase was canceled; "
                    "a replacement payment is not authorized"
                )
            if not same:
                # The financial operation belongs to another selection, so
                # it is never reused for this request.
                raise CheckoutConflictError(
                    "the payment attempt of this purchase does not match "
                    "the requested participation"
                )
            return registration, attempt
        if has_active_registration:
            # An active registration of this event already exists and it is
            # not payable through the provider. The purchase policy for a
            # second registration is not approved, so no new purchase is
            # authorized.
            raise CheckoutNotPayableError(
                "an active registration of this event already exists; "
                "a second purchase is not authorized"
            )
        return None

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
        as an operation whose outcome was never confirmed.
        """
        idempotency_key = _idempotency_key(registration.id, ordinal)
        operation_id = UUID(operation_id_for_idempotency_key(idempotency_key))
        return_url = f"{self._return_origin}{RETURN_TARGET_PATH}"
        attempt = PaymentAttempt(
            id=uuid4(),
            registration_id=registration.id,
            provider=self._provider_name,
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
        if attempt.provider != self._provider_name:
            raise CheckoutStateError(
                "the provider of the attempt does not match the configured provider"
            )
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
        payment: YooKassaPayment | None = None
        state: str | None = None
        try:
            payment = await self._provider.create_payment(
                amount_kopecks=request.amount_kopecks,
                idempotency_key=request.idempotency_key,
                return_url=request.return_url,
            )
            self._verify_payment(payment, request)
            state = _state_for_status(payment.status)
        except asyncio.CancelledError:
            # A cancelled request is not an outcome this service may record.
            # The durable submitting state stays and the operation keeps its
            # identity, its idempotency key and its capacity hold.
            raise
        except (YooKassaError, CheckoutProviderError):
            state = None

        if state is None or payment is None:
            recorded = await self._record_unknown(attempt_id, now=now)
            if recorded == "recorded":
                message = "the outcome of the payment is unknown and is recorded as unknown"
            elif recorded == "preserved":
                message = (
                    "the outcome of the payment is unknown and the recorded state "
                    "of the attempt was preserved"
                )
            else:
                message = (
                    "the outcome of the payment is unknown and could not be recorded; "
                    "the attempt remains in its submitted state"
                )
            raise CheckoutProviderError(message) from None

        persistence_failed = False
        try:
            await self._record_payment(attempt_id, payment, state=state, now=now)
        except CheckoutStateError:
            raise
        except SQLAlchemyError:
            # The provider accepted the payment but the local state could
            # not be written. The attempt keeps its durable submitting state,
            # so the operation stays blocked and no second payment can be
            # be created for it.
            #
            # The database exception is not bound to a name and the
            # sanitized error is raised outside of this handler, so the
            # database exception, its statement and its parameters are not
            # retained through the cause or the context of the raised error.
            logger.warning(
                "the accepted payment response of a payment attempt could not be persisted"
            )
            persistence_failed = True

        if persistence_failed:
            raise CheckoutPersistenceError(
                "the accepted provider response could not be persisted; "
                "the attempt requires reconciliation",
                provider_payment_id=payment.payment_id,
            )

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
        if (
            not isinstance(payment.payment_id, str)
            or not _PROVIDER_PAYMENT_ID_PATTERN.fullmatch(payment.payment_id)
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

    async def _record_unknown(self, attempt_id: UUID, *, now: datetime) -> str:
        """Record an ambiguous submission outcome.

        The attempt keeps its operation identity, its idempotency key and
        its capacity hold. It is never canceled here: only the separately
        approved cancellation contract may release the hold.

        The result reports what happened to the durable state: ``recorded``
        when the ambiguity was persisted, ``preserved`` when the attempt
        already carried a state that must not be overwritten, and
        ``unavailable`` when the database could not be written. In the last
        case the attempt keeps its durable ``submitting`` state.
        """
        try:
            async with self._session_factory() as session:
                async with session.begin():
                    attempt = await session.scalar(
                        select(PaymentAttempt)
                        .where(PaymentAttempt.id == attempt_id)
                        .with_for_update(),
                    )
                    if attempt is None:
                        return "preserved"
                    if attempt.state != SUBMITTING_STATE:
                        # A confirmed or terminal state is never overwritten
                        # by an ambiguous failure.
                        return "preserved"
                    attempt.state = UNKNOWN_STATE
                    attempt.updated_at = now
            return "recorded"
        except SQLAlchemyError:
            logger.warning(
                "the ambiguous outcome of a payment attempt could not be recorded"
            )
            return "unavailable"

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
