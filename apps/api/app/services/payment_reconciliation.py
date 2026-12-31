"""Isolated payment notification verification and payment reconciliation.

This module is the reconciliation slice of the payment work. It is
deliberately standalone: it is not imported by the FastAPI application, it
has no routes, no environment configuration, no webhook endpoint, no worker
and no scheduler, and it is not reachable from any existing runtime flow. It
exists so that the verification contract can be proved against the canonical
provider adapter and the canonical financial ledger before the runtime
integration is approved.

What this slice does
--------------------

* Parses a YooKassa payment notification into a bounded, independently
  testable value. The parser is a pure function: it never touches the
  database, never contacts the provider and never persists or logs the raw
  notification.
* Resolves the existing local payment attempt of a notification inside the
  configured provider, merchant and provider mode scope. A notification
  never creates a payment attempt and never submits a payment.
* Verifies the payment state through the authenticated status request of the
  canonical provider adapter. The status response is the only source of
  truth: the notification body is never proof of a payment.
* Applies the monotonic ledger transitions of the existing state machine of
  app/db/models/payments.py inside a new short transaction that locks the
  attempt row.
* Reconciles existing attempts with a known provider payment identifier
  through a bounded, paginated, one-shot callable.

What this slice does not do
---------------------------

* It does not confirm a registration, does not set the customer facing
  payment status to succeeded, does not release or recreate a capacity
  reservation, does not confirm a participation and does not send a
  confirmation email. A verified successful payment only returns a minimal
  internal disposition that names the future canonical registration
  finalization flow. The atomic registration confirmation and the durable
  email transition stay mandatory follow-up scope.
* It does not finalize a registration. An explicitly requested
  reconciliation may verify a payment that was already recorded as
  successful, so that an operation whose registration is still pending can
  be checked again. The finalization itself belongs to the canonical
  registration finalization flow, and that flow has to discover the durable
  succeeded payments independently of the webhook delivery: a notification
  is not a reliable discovery mechanism for a payment that was already
  recorded as successful.
* It does not capture a payment, does not refund, does not cancel a hold,
  does not submit a payment and does not repeat a provider request.
* It does not assume that the expiry of the 24 hour idempotency window means
  a cancellation: the window only guards a repeated creation request, and a
  reconciliation is a read, never a repeat.

The trust model
---------------

Every field of a notification is untrusted. The notification type, the
supported event, the provider payment identifier and the optional opaque
operation identity are validated, and nothing else of the notification body
is used. The status, the amount, the currency, the recipient, the test mode
and the confirmation target of a notification are never read as a proof of a
payment.

The opaque operation identity of a notification is a lookup hint only. It may
never bind a provider payment to an attempt; it may only point at an
existing submitted attempt whose provider payment identifier is not bound
yet. The identity of every attempt is derived from its stored idempotency
key with the canonical UUIDv5 derivation of the provider adapter, and an
attempt whose stored identity does not match that derivation is refused.

The verified state is monotonic
-------------------------------

The authenticated status request is the authoritative source of the current
payment state. A delayed notification may describe an older status, so a
payment is never regressed on the strength of a notification body, and a
verification result is never applied on top of a newer durable state. The
terminal states of the ledger are preserved: a successful payment is never
rewritten as canceled and a canceled payment is never resurrected. Two
conflicting terminal provider results are a reconciliation exception, not a
transition.

The submission evidence
-----------------------

An attempt is only reconciled when it carries the evidence that it was
actually submitted to the provider: a first submission and the deadline of
its idempotency window. An attempt that was never submitted has no provider
payment to verify, so it is never reconciled, not even when it already
carries a provider payment identifier. The evidence is required on every
reconciliation path: in the resolution of a notification, in an explicitly
requested reconciliation, in the bounded batch and again under the lock of
the transition.

A stale result and a contradiction
-----------------------------------

The snapshot of an attempt is taken before the provider request, and it
decides how a result is classified. A status request that started while the
attempt was still nonterminal and that returns a nonterminal status after
another reconciliation has already persisted a terminal state is stale: the
terminal state is preserved. A genuinely contradictory terminal result, a
success against a cancellation, always remains a reconciliation exception.
A status request that started after a terminal state was already known and
that returns an inconsistent state does not hide the inconsistency: it is a
reconciliation exception as well.

The provider request is never inside a database transaction
-----------------------------------------------------------

The resolution of the attempt, the provider request and the ledger
transition are three separate steps. The provider request runs without an
open database session, without an open transaction and without a held row
lock. The transition then starts a new short transaction that locks the
attempt row and revalidates the identity and the state of that row under the
lock.

The sanitized failures
----------------------

A reconciliation failure never carries a credential, an authorization
header, a raw provider body, a redirect URL, a database statement, a
database parameter or personal information. A database failure is never
propagated: the sanitized error is raised outside of the database exception
handler, so the database exception is not retained through the cause or the
context of the raised error. Every ledger read is sanitized in the same
way, so a failing read of the payment attempts never exposes a statement, a
parameter or a connection detail either. The locals of the failing frames
are not sanitized: no caller may dump a traceback of a reconciliation
failure. A provider failure is reported as a sanitized retry disposition,
and the durable state of the attempt is left unchanged.

The activation blockers
-----------------------

This module must not be enabled before the owner has approved and verified
the following:

* the registration finalization flow, the capacity hold lifetime, the
  cancellation policy and every capacity release path;
* the financial retention and erasure contracts and a least privilege ledger
  write role;
* the payment related security release gates: security log redaction,
  trusted proxy resolution, provider IP allowlisting and body and rate
  limits. There is no public ingress before those gates are implemented and
  verified.

Two further rules belong to the future webhook route and are recorded here
so that they are not invented later:

* An HTTP 200 acknowledgment of a notification may only be sent after the
  notification was processed durably, or after an approved durable retry
  mechanism has taken ownership of it. An acknowledgment must never be sent
  for a notification that was only parsed.
* No signature verification protocol is implemented here. YooKassa does not
  document a signed notification, so an invented HMAC verification would be
  a fiction. The authenticity of a notification is proved by the
  authenticated status request of the provider instead.
"""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final, Protocol, TypeVar
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.payments import (
    LEDGER_CURRENCY,
    MAX_LEDGER_AMOUNT_KOPECKS,
    OPERATION_ID_UUID_VERSION,
    PAYMENT_ATTEMPT_STATE_TRANSITIONS,
    TERMINAL_PAYMENT_STATES,
    PaymentAttempt,
)
from app.services.yookassa import (
    YOOKASSA_PROVIDER_NAME,
    YooKassaError,
    YooKassaPayment,
    YooKassaPaymentStatus,
    YooKassaProtocolError,
    YooKassaRateLimitError,
    YooKassaRejectedError,
    YooKassaTransportError,
    operation_id_for_idempotency_key,
)

logger = logging.getLogger(__name__)

_T = TypeVar("_T")

__all__ = [
    "DISPOSITION_ALREADY_SUCCEEDED",
    "DISPOSITION_CONFLICT",
    "DISPOSITION_NO_CHANGE",
    "DISPOSITION_PROVIDER_UNAVAILABLE",
    "DISPOSITION_REJECTED",
    "DISPOSITION_STATE_RECORDED",
    "DISPOSITION_UNSOLICITED",
    "DISPOSITION_VERIFIED_SUCCESS",
    "MAX_RECONCILIATION_BATCH_SIZE",
    "NOTIFICATION_EVENT_PAYMENT_CANCELED",
    "NOTIFICATION_EVENT_PAYMENT_SUCCEEDED",
    "NOTIFICATION_EVENT_PAYMENT_WAITING_FOR_CAPTURE",
    "NOTIFICATION_TYPE",
    "REASON_APPLIED",
    "REASON_DUPLICATE",
    "REASON_FOREIGN_SCOPE",
    "REASON_IDENTITY_CONFLICT",
    "REASON_PERSISTENCE_FAILED",
    "REASON_PROVIDER_UNAVAILABLE",
    "REASON_STALE_STATE",
    "REASON_TERMINAL_CONFLICT",
    "REASON_UNSOLICITED",
    "REASON_UNSUPPORTED_STATE",
    "REASON_UNSUBMITTED_OPERATION",
    "REASON_VERIFICATION_FAILED",
    "SUPPORTED_NOTIFICATION_EVENTS",
    "NotificationParseError",
    "PaymentNotification",
    "PaymentReconciliationError",
    "PaymentReconciliationService",
    "ProviderPaymentReader",
    "ReconciliationBatchResult",
    "ReconciliationConfigurationError",
    "ReconciliationConflictError",
    "ReconciliationDisabledError",
    "ReconciliationOutcome",
    "ReconciliationPersistenceError",
    "ReconciliationStateError",
    "parse_payment_notification",
    "validate_payment_notification",
]

#: The fixed object type of a provider notification.
NOTIFICATION_TYPE: Final = "notification"

#: The documented payment notification events of this slice.
NOTIFICATION_EVENT_PAYMENT_WAITING_FOR_CAPTURE: Final = "payment.waiting_for_capture"
NOTIFICATION_EVENT_PAYMENT_SUCCEEDED: Final = "payment.succeeded"
NOTIFICATION_EVENT_PAYMENT_CANCELED: Final = "payment.canceled"

#: Every notification event this service accepts.
SUPPORTED_NOTIFICATION_EVENTS: Final = (
    NOTIFICATION_EVENT_PAYMENT_WAITING_FOR_CAPTURE,
    NOTIFICATION_EVENT_PAYMENT_SUCCEEDED,
    NOTIFICATION_EVENT_PAYMENT_CANCELED,
)

#: The disposition of a payment that was verified as successful and whose
#: durable state now says so. The registration finalization is still open.
DISPOSITION_VERIFIED_SUCCESS: Final = "verified_success"

#: The disposition of a payment that was already recorded as successful and
#: that the provider still reports as successful. The registration
#: finalization is still open.
DISPOSITION_ALREADY_SUCCEEDED: Final = "already_succeeded"

#: The disposition of a payment whose provider state was recorded, but that
#: is not a successful payment.
DISPOSITION_STATE_RECORDED: Final = "state_recorded"

#: The disposition of a duplicate or stale notification that changed
#: nothing.
DISPOSITION_NO_CHANGE: Final = "no_change"

#: The disposition of a provider payment that does not belong to any local
#: operation. It was not processed and no provider request was made.
DISPOSITION_UNSOLICITED: Final = "unsolicited_payment"

#: The disposition of a notification or a provider response that failed the
#: verification. The durable state was left unchanged.
DISPOSITION_REJECTED: Final = "rejected"

#: The disposition of a conflicting identity or a conflicting terminal
#: provider result. It requires an operator.
DISPOSITION_CONFLICT: Final = "conflict"

#: The disposition of a provider request that did not produce a
#: trustworthy answer. The durable state was left unchanged and the
#: operation may be reconciled again later.
DISPOSITION_PROVIDER_UNAVAILABLE: Final = "provider_unavailable"

#: The verified state was applied to the durable state of the attempt.
REASON_APPLIED: Final = "applied"

#: The notification repeats an already applied verification.
REASON_DUPLICATE: Final = "duplicate"

#: The notification describes a payment of another local operation.
REASON_UNSOLICITED: Final = "unsolicited_payment"

#: The attempt belongs to another provider, merchant or provider mode.
REASON_FOREIGN_SCOPE: Final = "foreign_scope"

#: The attempt was never submitted to the provider.
REASON_UNSUBMITTED_OPERATION: Final = "unsubmitted_operation"

#: The state of the attempt is not a state that may be reconciled.
REASON_UNSUPPORTED_STATE: Final = "unsupported_state"

#: The provider payment identity and the local operation identity do not
#: describe the same operation.
REASON_IDENTITY_CONFLICT: Final = "identity_conflict"

#: The provider reported a terminal result that contradicts the durable
#: terminal state of the attempt.
REASON_TERMINAL_CONFLICT: Final = "terminal_conflict"

#: The verification result is older than the durable state of the attempt.
REASON_STALE_STATE: Final = "stale_state"

#: The provider response could not be trusted.
REASON_VERIFICATION_FAILED: Final = "verification_failed"

#: The provider request did not complete.
REASON_PROVIDER_UNAVAILABLE: Final = "provider_unavailable"

#: The verified state could not be written to the ledger.
REASON_PERSISTENCE_FAILED: Final = "persistence_failed"

#: The upper bound of one reconciliation batch.
MAX_RECONCILIATION_BATCH_SIZE: Final = 100

#: The length of the canonical text form of a UUID. The length is checked
#: before a value is parsed, so a hostile notification cannot make the
#: parser work on an unbounded input.
_CANONICAL_UUID_LENGTH: Final = 36

#: The states of a payment attempt that an ordinary reconciliation may
#: verify. An attempt that was never submitted has no provider payment to
#: verify, and a terminal attempt is already final, so it is left to an
#: explicitly requested reconciliation.
_RECONCILABLE_STATES: Final = (
    "submitting",
    "unknown",
    "pending",
    "waiting_for_capture",
)

#: The states that an explicitly requested reconciliation may verify. An
#: attempt that was never submitted is excluded, and a terminal attempt may
#: be reconciled explicitly, so that a payment that was already recorded as
#: successful can be verified again.
_EXPLICITLY_RECONCILABLE_STATES: Final = (
    "submitting",
    "unknown",
    "pending",
    "waiting_for_capture",
    "succeeded",
    "canceled",
)

#: The progress of the nonterminal confirmed states. A state with a lower
#: progress is older and may never replace a state with a higher progress.
_STATE_PROGRESS: Final[dict[str, int]] = {
    "pending": 0,
    "waiting_for_capture": 1,
    "succeeded": 2,
}

_PROVIDER_PAYMENT_ID_PATTERN: Final = re.compile(r"^[A-Za-z0-9-]{1,64}$")


class PaymentReconciliationError(Exception):
    """Base class of every reconciliation failure.

    A reconciliation failure never carries a credential, an authorization
    header, a raw provider body, a confirmation URL, a database statement or
    personal information.
    """


class NotificationParseError(PaymentReconciliationError):
    """The notification is malformed or its event is not supported.

    The notification is refused before the database is touched and before
    the provider is contacted.
    """


class ReconciliationDisabledError(PaymentReconciliationError):
    """Reconciliation is disabled.

    The service is disabled by default. A disabled service refuses every
    request before it opens a database session and before it calls the
    provider.
    """


class ReconciliationConfigurationError(PaymentReconciliationError):
    """The injected adapter does not match the service configuration.

    The provider identity, the merchant identity and the provider mode of
    the adapter are verified before any database mutation and before any
    provider request, so an adapter that authenticates as another merchant
    can never record a reconciled payment.
    """


class ReconciliationStateError(PaymentReconciliationError):
    """The stored state of the attempt does not allow the requested step.

    The attempt keeps its operation identity, its idempotency key, its
    request and its capacity hold. The service never repairs the state on
    its own.
    """

    def __init__(self, message: str, *, reason: str = REASON_UNSUPPORTED_STATE) -> None:
        super().__init__(message)
        self.reason = reason


class ReconciliationConflictError(PaymentReconciliationError):
    """Two identities or two terminal results contradict each other.

    A conflict is never resolved automatically. It is a reconciliation
    exception that requires an operator.
    """

    def __init__(self, message: str, *, reason: str = REASON_IDENTITY_CONFLICT) -> None:
        super().__init__(message)
        self.reason = reason


class ReconciliationPersistenceError(PaymentReconciliationError):
    """The verified state could not be persisted.

    The durable state of the attempt is left unchanged, so the operation
    stays blocked until it is reconciled again.
    """


class ProviderPaymentReader(Protocol):
    """The provider contract this service depends on.

    The canonical implementation is the YooKassaClient of
    app/services/yookassa.py. The contract is kept narrow on purpose: the
    service only reads the current state of a payment and never creates,
    captures, refunds or cancels one.

    The identity properties are non-secret. They bind the service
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

    async def get_payment(
        self,
        payment_id: str,
        *,
        expected_amount_kopecks: int | None = None,
        expected_operation_id: str | None = None,
    ) -> YooKassaPayment: ...


@dataclass(frozen=True, slots=True)
class PaymentNotification:
    """The validated content of one provider notification.

    Only the fields that may be trusted to identify an operation are kept.
    The status, the amount, the currency, the recipient, the provider mode
    and the confirmation target of the notification are deliberately absent:
    they are untrusted and they are never read as a proof of a payment.
    """

    event: str
    provider_payment_id: str
    operation_id: UUID | None


@dataclass(frozen=True, slots=True)
class ReconciliationOutcome:
    """The outcome of one reconciliation step.

    The outcome is a minimal internal disposition. It never contains a
    credential, a provider body or a confirmation URL.
    """

    disposition: str
    reason: str
    attempt_id: UUID | None = None
    attempt_state: str | None = None
    provider_status: str | None = None
    retryable: bool = False
    requires_registration_finalization: bool = False


@dataclass(frozen=True, slots=True)
class ReconciliationBatchResult:
    """The outcome of one bounded reconciliation batch.

    The batch advances its cursor past every examined attempt, including the
    ones that failed, so a record that keeps failing cannot permanently
    starve the operations behind it.
    """

    outcomes: tuple[ReconciliationOutcome, ...]
    next_cursor: UUID | None
    has_more: bool

    @property
    def processed(self) -> int:
        """The number of examined attempts."""
        return len(self.outcomes)

    @property
    def failed(self) -> int:
        """The number of attempts that were not reconciled."""
        return sum(
            1
            for outcome in self.outcomes
            if outcome.disposition
            in (
                DISPOSITION_REJECTED,
                DISPOSITION_CONFLICT,
                DISPOSITION_PROVIDER_UNAVAILABLE,
            )
        )


@dataclass(frozen=True, slots=True)
class _AttemptSnapshot:
    """The durable identity of an attempt, copied out of its session.

    The snapshot keeps the provider request outside of any database
    session, so the ORM row can never trigger a lazy load while the
    provider is contacted.
    """

    id: UUID
    provider: str
    merchant_id: str
    is_test_mode: bool
    operation_id: UUID
    idempotency_key: str
    provider_payment_id: str | None
    amount_kopecks: int
    currency: str
    state: str
    first_submitted_at: datetime | None
    idempotency_deadline_at: datetime | None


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


def _validate_batch_limit(value: object) -> int:
    """Validate the explicit bound of one reconciliation batch."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("the reconciliation batch limit must be an integer")
    if value < 1 or value > MAX_RECONCILIATION_BATCH_SIZE:
        raise ValueError(
            "the reconciliation batch limit must be between 1 and "
            f"{MAX_RECONCILIATION_BATCH_SIZE}"
        )
    return value


def _has_submission_evidence(attempt: _AttemptSnapshot) -> bool:
    """Return whether an attempt carries valid submission evidence.

    An attempt that was never submitted to the provider has no first
    submission and no idempotency deadline. Such an attempt is never
    reconciled, not even when it already carries a provider payment
    identifier: a provider payment can only be the answer to a request that
    was actually sent.
    """
    first_submitted_at = attempt.first_submitted_at
    deadline = attempt.idempotency_deadline_at
    if first_submitted_at is None or deadline is None:
        return False
    return deadline > first_submitted_at


def _submission_evidence(attempt: _AttemptSnapshot) -> tuple[datetime, datetime]:
    """Validate the submission evidence of an attempt.

    The evidence is the first submission and the deadline of the idempotency
    window. It is required on every reconciliation path, before any provider
    request and again under the lock of the transition.
    """
    first_submitted_at = attempt.first_submitted_at
    deadline = attempt.idempotency_deadline_at
    if (
        not _has_submission_evidence(attempt)
        or first_submitted_at is None
        or deadline is None
    ):
        raise ReconciliationStateError(
            "the attempt carries no submission evidence and is never reconciled",
            reason=REASON_UNSUBMITTED_OPERATION,
        )
    return first_submitted_at, deadline


async def _read_ledger(read: Callable[[], Awaitable[_T]]) -> _T:
    """Run one ledger read and sanitize a database failure.

    A database failure never exposes a statement, a parameter, a connection
    detail or the original exception. The sanitized error is raised outside
    of the database exception handler, so the database exception is not
    retained through the cause or the context of the raised error.

    A cancelled read is not a database failure: the cancellation of the task
    is never swallowed.
    """
    try:
        return await read()
    except SQLAlchemyError:
        logger.warning("the payment attempt ledger could not be read")
    raise ReconciliationPersistenceError(
        "the payment attempt ledger could not be read"
    ) from None


def _parse_operation_hint(body: Mapping[str, object]) -> UUID | None:
    """Read the optional opaque operation identity of a notification.

    The identity is only a lookup hint. It is validated as a canonical
    UUIDv5, because that is the only shape the canonical derivation of the
    provider adapter produces, and a hint that is not canonical can never
    match a stored attempt.
    """
    metadata = body.get("metadata")
    if metadata is None:
        return None
    if not isinstance(metadata, Mapping):
        raise NotificationParseError("the notification metadata is malformed")
    raw = metadata.get("operation_id")
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise NotificationParseError("the notification operation identity is malformed")
    # The length is bounded before the value is parsed, so a hostile
    # notification cannot make the parser work on an unbounded input.
    if len(raw) != _CANONICAL_UUID_LENGTH:
        raise NotificationParseError(
            "the notification operation identity is malformed"
        )
    parsed: UUID | None = None
    try:
        parsed = uuid.UUID(raw)
    except (ValueError, AttributeError, TypeError):
        # The parse error is not bound to a name, and the sanitized error is
        # raised outside of this handler, so the original exception is not
        # retained through the cause or the context of the raised error.
        parsed = None
    if parsed is None:
        raise NotificationParseError(
            "the notification operation identity is malformed"
        ) from None
    if parsed.version != OPERATION_ID_UUID_VERSION or parsed.variant != uuid.RFC_4122:
        raise NotificationParseError(
            "the notification operation identity is not a canonical operation identity"
        )
    if raw != str(parsed):
        raise NotificationParseError(
            "the notification operation identity is not a canonical operation identity"
        )
    return parsed


def parse_payment_notification(payload: object) -> PaymentNotification:
    """Parse one provider notification into a validated notification.

    The parser is a pure function. It never touches the database, never
    contacts the provider, never persists the notification and never logs
    it. A malformed notification and an unsupported event are refused with a
    sanitized error that carries no part of the notification body.
    """
    if not isinstance(payload, Mapping):
        raise NotificationParseError("the notification is not an object")
    if payload.get("type") != NOTIFICATION_TYPE:
        raise NotificationParseError("the notification type is not supported")
    event = payload.get("event")
    if not isinstance(event, str) or event not in SUPPORTED_NOTIFICATION_EVENTS:
        raise NotificationParseError("the notification event is not supported")
    body = payload.get("object")
    if not isinstance(body, Mapping):
        raise NotificationParseError("the notification object is missing")
    payment_id = body.get("id")
    if not isinstance(payment_id, str) or not _PROVIDER_PAYMENT_ID_PATTERN.fullmatch(
        payment_id
    ):
        raise NotificationParseError(
            "the notification does not carry a valid provider payment id"
        )
    operation_id = _parse_operation_hint(body)
    return PaymentNotification(
        event=event,
        provider_payment_id=payment_id,
        operation_id=operation_id,
    )


def validate_payment_notification(
    notification: PaymentNotification,
) -> PaymentNotification:
    """Validate a notification that was built outside the canonical parser.

    The canonical parser is the only way to read a notification from the
    provider, but a caller may also construct the value directly. The entry
    point therefore enforces the same invariants as the parser, so an
    unsupported event, a malformed provider payment identifier and an
    invalid operation identity are refused before the database is touched
    and before the provider is contacted.
    """
    if not isinstance(notification, PaymentNotification):
        raise NotificationParseError("the notification is not a notification")
    if (
        not isinstance(notification.event, str)
        or notification.event not in SUPPORTED_NOTIFICATION_EVENTS
    ):
        raise NotificationParseError("the notification event is not supported")
    payment_id = notification.provider_payment_id
    if not isinstance(payment_id, str) or not _PROVIDER_PAYMENT_ID_PATTERN.fullmatch(
        payment_id
    ):
        raise NotificationParseError(
            "the notification does not carry a valid provider payment id"
        )
    operation_id = notification.operation_id
    if operation_id is not None:
        if not isinstance(operation_id, UUID):
            raise NotificationParseError(
                "the notification operation identity is malformed"
            )
        if (
            operation_id.version != OPERATION_ID_UUID_VERSION
            or operation_id.variant != uuid.RFC_4122
        ):
            raise NotificationParseError(
                "the notification operation identity is not a canonical "
                "operation identity"
            )
    return notification


def _state_for_status(status: YooKassaPaymentStatus) -> str:
    """Map a verified provider status onto the local ledger state."""
    if status is YooKassaPaymentStatus.PENDING:
        return "pending"
    if status is YooKassaPaymentStatus.WAITING_FOR_CAPTURE:
        return "waiting_for_capture"
    if status is YooKassaPaymentStatus.SUCCEEDED:
        return "succeeded"
    if status is YooKassaPaymentStatus.CANCELED:
        return "canceled"
    raise ReconciliationStateError(
        "the provider reported an unsupported payment status"
    )


@dataclass(frozen=True, slots=True)
class _Resolution:
    """The local attempt a notification points at, if there is one."""

    attempt: _AttemptSnapshot | None
    provider_payment_id: str | None
    rejected_reason: str | None


class PaymentReconciliationService:
    """Verifies provider payment notifications and reconciles attempts.

    The service owns no global state: every dependency is injected, and the
    service is inert until it is explicitly enabled.
    """

    def __init__(
        self,
        *,
        session_factory: Callable[[], AsyncSession],
        provider: ProviderPaymentReader,
        merchant_id: str,
        expected_test_mode: bool,
        clock: Callable[[], datetime],
        enabled: bool = False,
        provider_name: str = YOOKASSA_PROVIDER_NAME,
    ) -> None:
        if not callable(session_factory):
            raise ValueError("the session factory must be callable")
        if not callable(clock):
            raise ValueError("the clock must be callable")
        if not isinstance(enabled, bool):
            raise ValueError("the reconciliation enablement must be a boolean")
        self._session_factory = session_factory
        self._provider = provider
        self._merchant_id = _validate_merchant_id(merchant_id)
        self._expected_test_mode = _validate_test_mode(expected_test_mode)
        self._provider_name = _validate_provider_name(provider_name)
        self._clock = clock
        self._enabled = enabled

    @property
    def enabled(self) -> bool:
        """Whether this service may reconcile a payment at all."""
        return self._enabled

    # ------------------------------------------------------------------
    # Public entry points
    # ------------------------------------------------------------------

    async def reconcile_notification(self, payload: object) -> ReconciliationOutcome:
        """Parse one notification and reconcile the attempt it points at.

        A malformed notification and an unsupported event are refused before
        the database is touched and before the provider is contacted.
        """
        if not self._enabled:
            raise ReconciliationDisabledError("payment reconciliation is disabled")
        notification = parse_payment_notification(payload)
        return await self.reconcile_parsed_notification(notification)

    async def reconcile_parsed_notification(
        self,
        notification: PaymentNotification,
    ) -> ReconciliationOutcome:
        """Reconcile the attempt a validated notification points at."""
        if not self._enabled:
            raise ReconciliationDisabledError("payment reconciliation is disabled")
        # A notification that was built outside the canonical parser is
        # validated with the same invariants, before the database is touched
        # and before the provider is contacted.
        validated = validate_payment_notification(notification)
        self._verify_provider_identity()

        resolution = await self._resolve_notification(validated)
        if resolution.rejected_reason is not None:
            return ReconciliationOutcome(
                disposition=DISPOSITION_REJECTED,
                reason=resolution.rejected_reason,
            )
        if resolution.attempt is None or resolution.provider_payment_id is None:
            # A provider payment that does not belong to a local operation
            # is never processed and never verified against the provider.
            return ReconciliationOutcome(
                disposition=DISPOSITION_UNSOLICITED,
                reason=REASON_UNSOLICITED,
            )
        return await self._reconcile_attempt(
            resolution.attempt,
            provider_payment_id=resolution.provider_payment_id,
        )

    async def reconcile_attempt(self, attempt_id: UUID) -> ReconciliationOutcome:
        """Reconcile one existing attempt with its bound provider payment.

        The attempt has to carry a provider payment identifier already: an
        attempt without one stays blocked and needs an operator or a
        verified notification.

        An explicitly requested reconciliation may also verify a payment that
        was already recorded as successful, so that an operation whose
        registration is still pending can be checked again. It never
        finalizes the registration: the registration finalization flow owns
        that decision.
        """
        if not self._enabled:
            raise ReconciliationDisabledError("payment reconciliation is disabled")
        if not isinstance(attempt_id, UUID):
            raise ValueError("the payment attempt id must be a UUID")
        self._verify_provider_identity()

        snapshot = await self._load_attempt(attempt_id)
        if snapshot.provider != self._provider_name:
            raise ReconciliationStateError(
                "the provider of the attempt does not match the configured provider",
                reason=REASON_FOREIGN_SCOPE,
            )
        if snapshot.merchant_id != self._merchant_id:
            raise ReconciliationStateError(
                "the merchant identity of the attempt does not match the configured merchant",
                reason=REASON_FOREIGN_SCOPE,
            )
        if snapshot.is_test_mode != self._expected_test_mode:
            raise ReconciliationStateError(
                "the provider mode of the attempt does not match the configured mode",
                reason=REASON_FOREIGN_SCOPE,
            )
        # An attempt without submission evidence was never sent to the
        # provider, so it is never reconciled, not even when it already
        # carries a provider payment identifier.
        _submission_evidence(snapshot)
        if snapshot.state not in _EXPLICITLY_RECONCILABLE_STATES:
            raise ReconciliationStateError(
                "the state of the attempt is not a state that may be reconciled"
            )
        if snapshot.provider_payment_id is None:
            raise ReconciliationStateError(
                "the attempt has no bound provider payment and stays blocked"
            )
        return await self._reconcile_attempt(
            snapshot,
            provider_payment_id=snapshot.provider_payment_id,
        )

    async def reconcile_batch(
        self,
        *,
        limit: int,
        cursor: UUID | None = None,
    ) -> ReconciliationBatchResult:
        """Reconcile a bounded batch of attempts with a known provider payment.

        The batch is explicit, bounded and paginated deterministically by
        the identifier of the attempt. An attempt that was never submitted
        and an attempt whose state is not reconcilable are excluded, and the
        cursor advances past every examined attempt, so an operation that
        keeps failing cannot permanently starve the operations behind it.

        The batch never submits a payment, never cancels one and never
        repeats a provider request. A provider failure leaves the durable
        state of the attempt unchanged and is reported as a retryable
        disposition.
        """
        if not self._enabled:
            raise ReconciliationDisabledError("payment reconciliation is disabled")
        validated_limit = _validate_batch_limit(limit)
        if cursor is not None and not isinstance(cursor, UUID):
            raise ValueError("the reconciliation cursor must be a UUID")
        self._verify_provider_identity()

        rows = await self._load_batch_page(limit=validated_limit, cursor=cursor)
        has_more = len(rows) > validated_limit
        page = rows[:validated_limit]
        outcomes: list[ReconciliationOutcome] = []
        for attempt in page:
            outcomes.append(await self._reconcile_batch_row(attempt))
        next_cursor = page[-1].id if page else cursor
        return ReconciliationBatchResult(
            outcomes=tuple(outcomes),
            next_cursor=next_cursor,
            has_more=has_more,
        )

    # ------------------------------------------------------------------
    # Identity and configuration
    # ------------------------------------------------------------------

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
            raise ReconciliationConfigurationError(
                "the provider adapter does not expose the provider identity contract"
            ) from None
        if not isinstance(provider_name, str) or not provider_name:
            raise ReconciliationConfigurationError(
                "the provider adapter does not expose a provider identity"
            )
        if provider_name != self._provider_name:
            raise ReconciliationConfigurationError(
                "the provider adapter serves another provider"
            )
        if not isinstance(merchant_identity, str) or not merchant_identity:
            raise ReconciliationConfigurationError(
                "the provider adapter does not expose a merchant identity"
            )
        if merchant_identity != self._merchant_id:
            raise ReconciliationConfigurationError(
                "the provider adapter authenticates as another merchant"
            )
        if not isinstance(expected_test_mode, bool):
            raise ReconciliationConfigurationError(
                "the provider adapter does not expose its provider mode"
            )
        if expected_test_mode != self._expected_test_mode:
            raise ReconciliationConfigurationError(
                "the provider adapter expects another provider mode"
            )

    def _now(self) -> datetime:
        value = self._clock()
        if not isinstance(value, datetime):
            raise ReconciliationStateError("the clock must return a datetime")
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)

    # ------------------------------------------------------------------
    # Resolution of the local attempt
    # ------------------------------------------------------------------

    async def _resolve_notification(
        self,
        notification: PaymentNotification,
    ) -> _Resolution:
        """Resolve the local attempt of a notification.

        A provider payment identifier is matched inside the configured
        provider, merchant and provider mode scope. The opaque operation
        identity of the notification is only a lookup hint: it may point at
        an existing submitted attempt whose provider payment identifier is
        not bound yet, and it may never bind a payment to an attempt that
        was never submitted.

        A database failure is sanitized: the read never exposes a statement,
        a parameter, a connection detail or the original exception.
        """
        return await _read_ledger(
            lambda: self._resolve_notification_read(notification)
        )

    async def _resolve_notification_read(
        self,
        notification: PaymentNotification,
    ) -> _Resolution:
        async with self._session_factory() as session:
            bound = await session.scalar(
                select(PaymentAttempt).where(
                    PaymentAttempt.provider == self._provider_name,
                    PaymentAttempt.merchant_id == self._merchant_id,
                    PaymentAttempt.is_test_mode == self._expected_test_mode,
                    PaymentAttempt.provider_payment_id
                    == notification.provider_payment_id,
                )
            )
            if bound is not None:
                snapshot = _snapshot(bound)
                if (
                    notification.operation_id is not None
                    and snapshot.operation_id != notification.operation_id
                ):
                    raise ReconciliationConflictError(
                        "the notification carries a conflicting operation identity"
                    )
                if not _has_submission_evidence(snapshot):
                    # The attempt was never submitted to the provider, so it
                    # is never reconciled, not even when it already carries
                    # a provider payment identifier.
                    return _Resolution(
                        attempt=None,
                        provider_payment_id=None,
                        rejected_reason=REASON_UNSUBMITTED_OPERATION,
                    )
                return _Resolution(
                    attempt=snapshot,
                    provider_payment_id=snapshot.provider_payment_id,
                    rejected_reason=None,
                )

            if notification.operation_id is None:
                return _Resolution(
                    attempt=None,
                    provider_payment_id=None,
                    rejected_reason=None,
                )

            candidate = await session.scalar(
                select(PaymentAttempt).where(
                    PaymentAttempt.operation_id == notification.operation_id
                )
            )
            if candidate is None:
                return _Resolution(
                    attempt=None,
                    provider_payment_id=None,
                    rejected_reason=None,
                )

            snapshot = _snapshot(candidate)
            if (
                snapshot.provider != self._provider_name
                or snapshot.merchant_id != self._merchant_id
                or snapshot.is_test_mode != self._expected_test_mode
            ):
                # The attempt belongs to another merchant or another
                # provider mode. It is refused, not reconciled.
                return _Resolution(
                    attempt=None,
                    provider_payment_id=None,
                    rejected_reason=REASON_FOREIGN_SCOPE,
                )
            if snapshot.provider_payment_id is not None:
                if snapshot.provider_payment_id != notification.provider_payment_id:
                    raise ReconciliationConflictError(
                        "the notification conflicts with the bound provider payment"
                    )
                return _Resolution(
                    attempt=snapshot,
                    provider_payment_id=snapshot.provider_payment_id,
                    rejected_reason=None,
                )
            if not _has_submission_evidence(snapshot):
                # A provider payment is never bound to an attempt that was
                # never submitted.
                return _Resolution(
                    attempt=None,
                    provider_payment_id=None,
                    rejected_reason=REASON_UNSUBMITTED_OPERATION,
                )
            if snapshot.state not in _RECONCILABLE_STATES:
                return _Resolution(
                    attempt=None,
                    provider_payment_id=None,
                    rejected_reason=REASON_UNSUPPORTED_STATE,
                )
            return _Resolution(
                attempt=snapshot,
                provider_payment_id=notification.provider_payment_id,
                rejected_reason=None,
            )

    async def _load_attempt(self, attempt_id: UUID) -> _AttemptSnapshot:
        """Read one attempt and sanitize a database failure."""
        return await _read_ledger(lambda: self._load_attempt_read(attempt_id))

    async def _load_attempt_read(self, attempt_id: UUID) -> _AttemptSnapshot:
        async with self._session_factory() as session:
            attempt = await session.scalar(
                select(PaymentAttempt).where(PaymentAttempt.id == attempt_id)
            )
            if attempt is None:
                raise ReconciliationStateError("the payment attempt does not exist")
            return _snapshot(attempt)

    async def _load_batch_page(
        self,
        *,
        limit: int,
        cursor: UUID | None,
    ) -> list[_AttemptSnapshot]:
        """Load one deterministic page of reconcilable attempts.

        The page is ordered by the identifier of the attempt and the cursor
        is the last examined identifier, so the pagination is stable and a
        failing record never blocks the records behind it.

        Only attempts with a bound provider payment, a reconcilable state
        and valid submission evidence are part of the page. A database
        failure is sanitized.
        """
        return await _read_ledger(
            lambda: self._load_batch_page_read(limit=limit, cursor=cursor)
        )

    async def _load_batch_page_read(
        self,
        *,
        limit: int,
        cursor: UUID | None,
    ) -> list[_AttemptSnapshot]:
        async with self._session_factory() as session:
            query = (
                select(PaymentAttempt)
                .where(
                    PaymentAttempt.provider == self._provider_name,
                    PaymentAttempt.merchant_id == self._merchant_id,
                    PaymentAttempt.is_test_mode == self._expected_test_mode,
                    PaymentAttempt.provider_payment_id.is_not(None),
                    PaymentAttempt.state.in_(_RECONCILABLE_STATES),
                    PaymentAttempt.first_submitted_at.is_not(None),
                    PaymentAttempt.idempotency_deadline_at.is_not(None),
                )
                .order_by(PaymentAttempt.id)
            )
            if cursor is not None:
                query = query.where(PaymentAttempt.id > cursor)
            rows = list(await session.scalars(query.limit(limit + 1)))
        return [_snapshot(row) for row in rows]

    # ------------------------------------------------------------------
    # Verification and transition
    # ------------------------------------------------------------------

    async def _reconcile_attempt(
        self,
        attempt: _AttemptSnapshot,
        *,
        provider_payment_id: str,
    ) -> ReconciliationOutcome:
        """Verify the payment state and apply the monotonic transition.

        The provider request runs without an open database session and
        without a held row lock. The transition then starts a new short
        transaction that locks the attempt row and revalidates it.
        """
        amount_kopecks, operation_id = self._expected_identity(attempt)
        # An attempt without submission evidence was never sent to the
        # provider, so it is never verified against the provider.
        _submission_evidence(attempt)

        payment, failure = await self._fetch_verified_payment(
            provider_payment_id=provider_payment_id,
            amount_kopecks=amount_kopecks,
            operation_id=operation_id,
        )
        if payment is None:
            if failure == REASON_PROVIDER_UNAVAILABLE:
                return ReconciliationOutcome(
                    disposition=DISPOSITION_PROVIDER_UNAVAILABLE,
                    reason=REASON_PROVIDER_UNAVAILABLE,
                    attempt_id=attempt.id,
                    attempt_state=attempt.state,
                    retryable=True,
                )
            return ReconciliationOutcome(
                disposition=DISPOSITION_REJECTED,
                reason=REASON_VERIFICATION_FAILED,
                attempt_id=attempt.id,
                attempt_state=attempt.state,
            )

        mismatch = self._verify_payment(
            payment,
            provider_payment_id=provider_payment_id,
            amount_kopecks=amount_kopecks,
            operation_id=operation_id,
        )
        if mismatch is not None:
            return ReconciliationOutcome(
                disposition=DISPOSITION_REJECTED,
                reason=REASON_VERIFICATION_FAILED,
                attempt_id=attempt.id,
                attempt_state=attempt.state,
            )

        target_state = _state_for_status(payment.status)
        return await self._apply_transition(
            attempt=attempt,
            provider_payment_id=provider_payment_id,
            target_state=target_state,
            provider_status=payment.status.value,
            now=self._now(),
        )

    def _expected_identity(self, attempt: _AttemptSnapshot) -> tuple[int, UUID]:
        """Validate the stored identity of an attempt.

        The operation identity has to be the canonical derivation of the
        stored idempotency key. An attempt whose stored identity does not
        match that derivation is refused before the provider is contacted.
        """
        if attempt.provider != self._provider_name:
            raise ReconciliationStateError(
                "the provider of the attempt does not match the configured provider",
                reason=REASON_IDENTITY_CONFLICT,
            )
        if attempt.merchant_id != self._merchant_id:
            raise ReconciliationStateError(
                "the merchant identity of the attempt does not match the configured merchant",
                reason=REASON_IDENTITY_CONFLICT,
            )
        if attempt.is_test_mode != self._expected_test_mode:
            raise ReconciliationStateError(
                "the provider mode of the attempt does not match the configured mode",
                reason=REASON_IDENTITY_CONFLICT,
            )
        if attempt.currency != LEDGER_CURRENCY:
            raise ReconciliationStateError(
                "the currency of the attempt is not supported",
                reason=REASON_IDENTITY_CONFLICT,
            )
        amount_kopecks = attempt.amount_kopecks
        if isinstance(amount_kopecks, bool) or not isinstance(amount_kopecks, int):
            raise ReconciliationStateError(
                "the amount of the attempt is malformed",
                reason=REASON_IDENTITY_CONFLICT,
            )
        if amount_kopecks <= 0 or amount_kopecks > MAX_LEDGER_AMOUNT_KOPECKS:
            raise ReconciliationStateError(
                "the amount of the attempt is out of range",
                reason=REASON_IDENTITY_CONFLICT,
            )
        expected_operation_id = UUID(
            operation_id_for_idempotency_key(attempt.idempotency_key)
        )
        if attempt.operation_id != expected_operation_id:
            raise ReconciliationStateError(
                "the operation identity of the attempt does not match its idempotency key",
                reason=REASON_IDENTITY_CONFLICT,
            )
        return amount_kopecks, expected_operation_id

    async def _fetch_verified_payment(
        self,
        *,
        provider_payment_id: str,
        amount_kopecks: int,
        operation_id: UUID,
    ) -> tuple[YooKassaPayment | None, str | None]:
        """Read the current state of a payment from the provider.

        The request is authenticated and it carries the expected amount and
        the expected operation identity, so the provider response can only
        be accepted when it describes exactly this operation.

        A failure never proves that a payment does not exist. The durable
        state of the attempt is left unchanged and the failure is reported
        as a sanitized disposition.
        """
        try:
            payment = await self._provider.get_payment(
                provider_payment_id,
                expected_amount_kopecks=amount_kopecks,
                expected_operation_id=str(operation_id),
            )
        except asyncio.CancelledError:
            # A cancelled request is not an outcome this service may record.
            raise
        except (YooKassaTransportError, YooKassaRateLimitError):
            return None, REASON_PROVIDER_UNAVAILABLE
        except (YooKassaProtocolError, YooKassaRejectedError):
            # The response was refused or could not be trusted. The payment
            # state stays unknown.
            return None, REASON_VERIFICATION_FAILED
        except YooKassaError:
            # An ambiguous provider outcome: the payment state is unknown.
            return None, REASON_PROVIDER_UNAVAILABLE
        if not isinstance(payment, YooKassaPayment):
            return None, REASON_VERIFICATION_FAILED
        return payment, None

    def _verify_payment(
        self,
        payment: YooKassaPayment,
        *,
        provider_payment_id: str,
        amount_kopecks: int,
        operation_id: UUID,
    ) -> str | None:
        """Verify the provider response against the local attempt.

        The provider payment identifier, the merchant identity, the provider
        mode, the exact amount in integer kopecks, the currency and the exact
        canonical operation identity are all verified. A response that does
        not match is refused and nothing is recorded.
        """
        if payment.payment_id != provider_payment_id:
            return REASON_VERIFICATION_FAILED
        if payment.amount_kopecks != amount_kopecks:
            return REASON_VERIFICATION_FAILED
        if payment.currency != LEDGER_CURRENCY:
            return REASON_VERIFICATION_FAILED
        if payment.test_mode != self._expected_test_mode:
            return REASON_VERIFICATION_FAILED
        if payment.operation_id != str(operation_id):
            return REASON_VERIFICATION_FAILED
        if not isinstance(payment.status, YooKassaPaymentStatus):
            return REASON_VERIFICATION_FAILED
        return None

    async def _apply_transition(
        self,
        *,
        attempt: _AttemptSnapshot,
        provider_payment_id: str,
        target_state: str,
        provider_status: str,
        now: datetime,
    ) -> ReconciliationOutcome:
        """Apply the verified state to the attempt inside a short transaction.

        The attempt row is locked and its identity, its submission evidence
        and its state are revalidated under the lock. The snapshot of the
        attempt before the provider request decides how a result that
        contradicts a newer durable state is classified.

        A terminal state is preserved, a newer durable state is never
        overwritten by an older verification result and the provider payment
        identifier is bound only once.
        """
        persistence_failed = False
        outcome: ReconciliationOutcome
        try:
            outcome = await self._apply_transition_locked(
                attempt=attempt,
                provider_payment_id=provider_payment_id,
                target_state=target_state,
                provider_status=provider_status,
                now=now,
            )
        except SQLAlchemyError:
            # The database exception is not bound to a name and the sanitized
            # error is raised outside of this handler, so the database
            # exception, its statement and its parameters are not retained
            # through the cause or the context of the raised error.
            logger.warning("the reconciled payment state could not be persisted")
            persistence_failed = True
            outcome = ReconciliationOutcome(
                disposition=DISPOSITION_REJECTED,
                reason=REASON_PERSISTENCE_FAILED,
                attempt_id=attempt.id,
            )
        if persistence_failed:
            raise ReconciliationPersistenceError(
                "the reconciled payment state could not be persisted"
            ) from None
        return outcome

    async def _apply_transition_locked(
        self,
        *,
        attempt: _AttemptSnapshot,
        provider_payment_id: str,
        target_state: str,
        provider_status: str,
        now: datetime,
    ) -> ReconciliationOutcome:
        async with self._session_factory() as session:
            async with session.begin():
                locked = await session.scalar(
                    select(PaymentAttempt)
                    .where(PaymentAttempt.id == attempt.id)
                    .with_for_update()
                )
                if locked is None:
                    raise ReconciliationStateError("the payment attempt does not exist")
                locked_snapshot = _snapshot(locked)

                # The identity and the submission evidence are revalidated
                # under the lock: the row may have changed while the
                # provider was contacted.
                self._expected_identity(locked_snapshot)
                _submission_evidence(locked_snapshot)

                current_state = locked.state
                if (
                    locked.provider_payment_id is not None
                    and locked.provider_payment_id != provider_payment_id
                ):
                    raise ReconciliationConflictError(
                        "the attempt is bound to another provider payment"
                    )

                if current_state in TERMINAL_PAYMENT_STATES:
                    if target_state == current_state:
                        return ReconciliationOutcome(
                            disposition=(
                                DISPOSITION_ALREADY_SUCCEEDED
                                if current_state == "succeeded"
                                else DISPOSITION_NO_CHANGE
                            ),
                            reason=REASON_DUPLICATE,
                            attempt_id=locked.id,
                            attempt_state=current_state,
                            provider_status=provider_status,
                            requires_registration_finalization=(
                                current_state == "succeeded"
                            ),
                        )
                    if (
                        target_state not in TERMINAL_PAYMENT_STATES
                        and attempt.state not in TERMINAL_PAYMENT_STATES
                    ):
                        # The status request started while the attempt was
                        # still nonterminal and it returned a nonterminal
                        # status. Another reconciliation has persisted the
                        # terminal state in the meantime, so the newer
                        # terminal state is preserved instead of being
                        # reported as a contradiction.
                        return ReconciliationOutcome(
                            disposition=DISPOSITION_NO_CHANGE,
                            reason=REASON_STALE_STATE,
                            attempt_id=locked.id,
                            attempt_state=current_state,
                            provider_status=provider_status,
                        )
                    raise ReconciliationConflictError(
                        "the provider reports a result that contradicts the "
                        "terminal state of the attempt",
                        reason=REASON_TERMINAL_CONFLICT,
                    )

                if target_state == current_state:
                    return ReconciliationOutcome(
                        disposition=DISPOSITION_NO_CHANGE,
                        reason=REASON_DUPLICATE,
                        attempt_id=locked.id,
                        attempt_state=current_state,
                        provider_status=provider_status,
                    )

                current_progress = _STATE_PROGRESS.get(current_state)
                target_progress = _STATE_PROGRESS.get(target_state)
                if (
                    current_progress is not None
                    and target_progress is not None
                    and target_progress < current_progress
                ):
                    # The verification result is older than the durable state
                    # of the attempt. The newer state is kept.
                    return ReconciliationOutcome(
                        disposition=DISPOSITION_NO_CHANGE,
                        reason=REASON_STALE_STATE,
                        attempt_id=locked.id,
                        attempt_state=current_state,
                        provider_status=provider_status,
                    )

                allowed = PAYMENT_ATTEMPT_STATE_TRANSITIONS.get(
                    current_state, frozenset()
                )
                if target_state not in allowed:
                    raise ReconciliationStateError(
                        "the state transition is not allowed by the ledger contract"
                    )

                if locked.provider_payment_id is None:
                    locked.provider_payment_id = provider_payment_id
                locked.state = target_state
                locked.updated_at = now

                return ReconciliationOutcome(
                    disposition=(
                        DISPOSITION_VERIFIED_SUCCESS
                        if target_state == "succeeded"
                        else DISPOSITION_STATE_RECORDED
                    ),
                    reason=REASON_APPLIED,
                    attempt_id=locked.id,
                    attempt_state=target_state,
                    provider_status=provider_status,
                    requires_registration_finalization=target_state == "succeeded",
                )

    async def _reconcile_batch_row(
        self,
        attempt: _AttemptSnapshot,
    ) -> ReconciliationOutcome:
        """Reconcile one attempt of a batch without failing the batch."""
        if attempt.provider_payment_id is None:
            return ReconciliationOutcome(
                disposition=DISPOSITION_REJECTED,
                reason=REASON_UNSUBMITTED_OPERATION,
                attempt_id=attempt.id,
                attempt_state=attempt.state,
            )
        try:
            return await self._reconcile_attempt(
                attempt,
                provider_payment_id=attempt.provider_payment_id,
            )
        except ReconciliationConflictError as exc:
            return ReconciliationOutcome(
                disposition=DISPOSITION_CONFLICT,
                reason=exc.reason,
                attempt_id=attempt.id,
                attempt_state=attempt.state,
            )
        except ReconciliationStateError as exc:
            return ReconciliationOutcome(
                disposition=DISPOSITION_REJECTED,
                reason=exc.reason,
                attempt_id=attempt.id,
                attempt_state=attempt.state,
            )
        except ReconciliationPersistenceError:
            # A record that cannot be written must not fail the whole
            # batch: the durable state stays unchanged and the operation is
            # reconciled again later.
            return ReconciliationOutcome(
                disposition=DISPOSITION_REJECTED,
                reason=REASON_PERSISTENCE_FAILED,
                attempt_id=attempt.id,
                attempt_state=attempt.state,
                retryable=True,
            )


def _snapshot(attempt: PaymentAttempt) -> _AttemptSnapshot:
    """Copy the durable identity of an attempt out of its session."""
    return _AttemptSnapshot(
        id=attempt.id,
        provider=attempt.provider,
        merchant_id=attempt.merchant_id,
        is_test_mode=attempt.is_test_mode,
        operation_id=attempt.operation_id,
        idempotency_key=attempt.idempotency_key,
        provider_payment_id=attempt.provider_payment_id,
        amount_kopecks=attempt.amount_kopecks,
        currency=attempt.currency,
        state=attempt.state,
        first_submitted_at=attempt.first_submitted_at,
        idempotency_deadline_at=attempt.idempotency_deadline_at,
    )
