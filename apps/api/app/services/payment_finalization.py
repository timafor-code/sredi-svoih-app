"""Isolated finalization of a registration after a verified successful payment.

The service is a backend-only slice: it is not imported by the FastAPI
application, it has no routes, no environment configuration, no webhook
endpoint, no worker and no scheduler. It finalizes a registration from the
durable payment ledger alone, so it also works when no notification was
received after a payment was persisted as succeeded.

The scope of the service
-------------------------

The durable payment ledger is the single source of financial truth. The
service accepts the internal identifier of a payment attempt and never
accepts a client supplied payment status, a notification body or a
reconciliation result as proof of a successful payment. The service never
initiates an external provider request: it only reads what the ledger
already stores.

The service is disabled by default. A disabled service refuses every request
before it opens a database session. The runtime finalization stays disabled
until the durable confirmation notification contract is implemented and
approved.

The lock order and the atomicity contract
-----------------------------------------

The canonical lock order of the registration writers is reused: the event,
then the participant, then the occurrence, then the registration. The
payment attempt is locked after the registration and the capacity evidence
after the attempt, so the ledger never runs ahead of the registration it
pays for. Every row is re-read and validated under its own lock, so the
authoritative values are the validated ones, and the scope of a locked
registration is revalidated before anything is confirmed. The selection
evidence and the reservation evidence are both locked, so the payable
amount and the capacity hold of a registration are proven by one
consistent read.

The participant is locked before the registration on purpose. The privacy
erasure locks the participant before the registrations of that participant,
so a finalization and an erasure of the same participant serialize instead
of contradicting each other: a finalization that waits for an erasure
re-reads the deletion state and refuses, and an erasure that waits for a
finalization sees a confirmed registration. No database transaction is ever
held across an external request, because this service never performs an
external request.

The finalization of one registration is one transaction: the confirmation
of the registration, its payment status and its update timestamp are
committed together, or none of them is. A repeated finalization of an
already finalized registration returns the already finalized disposition
without changing its original confirmation timestamp, and two concurrent
finalizations produce exactly one logical confirmation transition.

The proof of the capacity hold
------------------------------

A successful payment never authorizes a confirmation on its own. The
capacity hold of a registration is proven from the durable evidence and
never from the reservation rows alone: the expected reservation set is
derived from the durable hold topology of the participation option
selections of the registration, and the stored reservations must be
exactly that set. Every part of every reservation is validated: its
event and its occurrence, the event of its capacity unit, its option and
its quantity, and the seats it holds.

The hold topology of a selection is written once, when the selection is
written, and it is never changed. It is therefore the only proof of what
the hold of a selection looked like when it was written. Its three states
are the three states of the evidence:

* a missing topology on a selection that reserves a seat is an unknown
  historical topology. The hold cannot be proven, the finalization is
  refused and the successful payment is preserved for an operator.
* an empty topology on a selection that reserves a seat is a proven
  legacy hold: the option of the selection was never mapped to a capacity
  unit, and the canonical legacy counter owns its seats.
* a non-empty topology is the exact set of capacity units that the option
  reserved and of the seats that every unit holds per quantity.

A selection that reserves no seat owns no topology, so a donation and a
non-capacity selection never hold a seat. A cleared option of a selection
that reserves a seat is never reinterpreted as a legacy selection.

The current capacity mappings of an option are mutable and therefore
never prove a historical topology. A mapping that was changed or removed
after the checkout does not affect the hold of the registration, and a
mapping that was added after the checkout does not become a part of it.
The expected reservation set is never reconstructed from the current
mappings and a missing topology is never backfilled.

The canonical counters prove that every hold is counted exactly once and
that a confirmation does not change the occupied capacity. A legacy hold
and a mapped hold can live in the same registration, and the seats of
both are counted by their own canonical counter only.

The fail-closed rules
---------------------

A successful payment never authorizes a confirmation on its own. The
payment attempt must be a durable successful payment of this
configuration, and the registration must still be pending, payment
required, backed by an intact capacity hold and owned by a participant that
is neither erased nor blocked by a deletion request. A payment that cannot
be finalized safely stays recorded as succeeded in the ledger and requires
operator reconciliation: this service never restores a canceled
registration, never creates a replacement registration or reservation,
never releases capacity, never cancels or refunds a payment and never
invents a business rule for a late payment. A payment outside the
registration window of its occurrence is refused as well, because no late
payment policy is approved yet.

The future durable confirmation outbox
--------------------------------------

This service sends no email and keeps no in-memory send-once state. The
durable confirmation outbox of a later, separately approved contract is
inserted inside the same transaction as the confirmation of the
registration: the outbox row is written directly after the confirmation
call, next to the payment status update, before the transaction commits.
The confirmation of a registration alone does not guarantee a durable or
exactly-once email delivery; that guarantee belongs to the outbox.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
import logging
import re
from typing import Final
from uuid import UUID

from sqlalchemy import and_, not_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.core import EventCapacityUnit, EventRegistration
from app.db.models.payments import (
    CANCELED_PAYMENT_STATE,
    LEDGER_CURRENCY,
    PROVIDER_IDENTIFIER_PATTERN,
    PaymentAttempt,
    PaymentRefundOperation,
)
from app.services import registrations as registrations_service
from app.services.authorization import ACTIVE_STATUS
from app.services.events import OCCURRENCE_VISIBLE_STATUS, PUBLISHED_STATUS
from app.services.payment_checkout import (
    PaymentCheckoutError,
    payable_kopecks_from_snapshot,
)
from app.services.yookassa import (
    YOOKASSA_PROVIDER_NAME,
    operation_id_for_idempotency_key,
)

logger = logging.getLogger(__name__)

__all__ = [
    "DISPOSITION_ALREADY_FINALIZED",
    "DISPOSITION_CONFLICT",
    "DISPOSITION_FINALIZED",
    "DISPOSITION_REJECTED",
    "DISPOSITION_REQUIRES_RECONCILIATION",
    "DISPOSITION_UNSAFE",
    "FinalizationConflictError",
    "FinalizationDisabledError",
    "FinalizationPersistenceError",
    "FinalizationStateError",
    "MAX_FINALIZATION_BATCH_SIZE",
    "PaymentFinalizationBatchResult",
    "PaymentFinalizationError",
    "PaymentFinalizationOutcome",
    "PaymentFinalizationService",
    "REASON_AMOUNT_MISMATCH",
    "REASON_APPLIED",
    "REASON_CAPACITY_CONFLICT",
    "REASON_CONFLICTING_OPERATION",
    "REASON_DUPLICATE",
    "REASON_FOREIGN_SCOPE",
    "REASON_HOLD_INCONSISTENT",
    "REASON_HOLD_UNPROVABLE",
    "REASON_IDENTITY_CONFLICT",
    "REASON_LEGACY_PAYMENT_STATE",
    "REASON_PAYMENT_MISSING",
    "REASON_PERSISTENCE_FAILED",
    "REASON_REGISTRATION_NOT_PENDING",
    "REASON_REGISTRATION_SCOPE",
    "REASON_REGISTRATION_WINDOW",
    "REASON_UNSAFE_REGISTRATION",
    "REASON_UNSUBMITTED_OPERATION",
    "REASON_UNSUPPORTED_STATE",
]

#: The explicit bound of one bounded finalization batch.
MAX_FINALIZATION_BATCH_SIZE: Final = 100

#: The durable state of a successful payment attempt.
PAYMENT_SUCCEEDED_STATE: Final = "succeeded"

#: The durable state of a registration that still waits for its payment.
PENDING_REGISTRATION_STATUS: Final = "pending"

#: The durable payment status of a registration that waits for its payment.
PENDING_PAYMENT_STATUS: Final = "pending"

#: The durable payment status of a registration whose payment succeeded.
SUCCEEDED_PAYMENT_STATUS: Final = "succeeded"

#: The disposition of a registration that this service confirmed.
DISPOSITION_FINALIZED: Final = "finalized"

#: The disposition of a registration that was already finalized.
DISPOSITION_ALREADY_FINALIZED: Final = "already_finalized"

#: The disposition of a payment that is not a usable proof of a success.
DISPOSITION_REJECTED: Final = "rejected"

#: The disposition of a successful payment whose registration is unsafe.
DISPOSITION_UNSAFE: Final = "unsafe"

#: The disposition of a payment that conflicts with another operation.
DISPOSITION_CONFLICT: Final = "conflict"

#: The disposition of a successful payment of a registration that is in an
#: exceptional state. The registration is never confirmed and the payment
#: waits for an operator.
DISPOSITION_REQUIRES_RECONCILIATION: Final = "requires_reconciliation"

#: The reason of a finalization that changed the registration.
REASON_APPLIED: Final = "applied"

#: The reason of a finalization of an already finalized registration.
REASON_DUPLICATE: Final = "duplicate"

#: The reason of a payment attempt that does not exist.
REASON_PAYMENT_MISSING: Final = "payment_missing"

#: The reason of a payment attempt whose durable state is not a success.
REASON_UNSUPPORTED_STATE: Final = "unsupported_state"

#: The reason of a payment attempt of another provider, merchant or mode.
REASON_FOREIGN_SCOPE: Final = "foreign_scope"

#: The reason of a payment attempt with a conflicting identity.
REASON_IDENTITY_CONFLICT: Final = "identity_conflict"

#: The reason of a payment attempt whose amount or currency does not match.
REASON_AMOUNT_MISMATCH: Final = "amount_mismatch"

#: The reason of a payment attempt without valid submission evidence.
REASON_UNSUBMITTED_OPERATION: Final = "unsubmitted_operation"

#: The reason of a payment that conflicts with another payment operation.
REASON_CONFLICTING_OPERATION: Final = "conflicting_operation"

#: The reason of a registration that is not safe to finalize.
REASON_UNSAFE_REGISTRATION: Final = "unsafe_registration"

#: The reason of a registration that is not pending and payment required.
REASON_REGISTRATION_NOT_PENDING: Final = "registration_not_pending"

#: The reason of a registration whose scope could not be locked.
REASON_REGISTRATION_SCOPE: Final = "registration_scope"

#: The reason of a payment outside the registration window of its
#: occurrence. No late payment policy is approved yet.
REASON_REGISTRATION_WINDOW: Final = "registration_window"

#: The reason of a capacity hold that contradicts its own evidence.
REASON_HOLD_INCONSISTENT: Final = "hold_inconsistent"

#: The reason of a capacity hold that cannot be proven from the durable
#: evidence of the registration.
REASON_HOLD_UNPROVABLE: Final = "hold_unprovable"

#: The reason of a capacity hold that violates a capacity limit.
REASON_CAPACITY_CONFLICT: Final = "capacity_conflict"

#: The reason of a registration whose legacy payment state is preserved.
REASON_LEGACY_PAYMENT_STATE: Final = "legacy_payment_state"

#: The reason of a finalization whose write could not be persisted.
REASON_PERSISTENCE_FAILED: Final = "persistence_failed"

#: The provider payment identifier format of the ledger.
_PROVIDER_PAYMENT_ID_PATTERN: Final = re.compile(PROVIDER_IDENTIFIER_PATTERN)

#: The reasons that describe a registration that is not safe to finalize.
_UNSAFE_REASONS: Final = frozenset(
    {
        REASON_UNSAFE_REGISTRATION,
        REASON_HOLD_INCONSISTENT,
        REASON_HOLD_UNPROVABLE,
        REASON_CAPACITY_CONFLICT,
        REASON_REGISTRATION_WINDOW,
    }
)

#: The reasons that describe a successful payment of an exceptional
#: registration. The registration is never confirmed.
_RECONCILIATION_REASONS: Final = frozenset(
    {
        REASON_REGISTRATION_NOT_PENDING,
        REASON_LEGACY_PAYMENT_STATE,
    }
)


class PaymentFinalizationError(Exception):
    """Base class of every finalization failure.

    A finalization failure never carries a credential, a database
    statement, a database parameter, a raw provider body or personal
    information.
    """


class FinalizationDisabledError(PaymentFinalizationError):
    """The finalization is disabled.

    The service is disabled by default. A disabled service refuses every
    request before it opens a database session.
    """


class FinalizationStateError(PaymentFinalizationError):
    """The durable state of the payment or of the registration is not usable.

    The state error is never repaired automatically. A registration whose
    state is not finalizable stays as it is and requires operator
    reconciliation.
    """

    def __init__(self, message: str, *, reason: str = REASON_UNSUPPORTED_STATE) -> None:
        super().__init__(message)
        self.reason = reason


class FinalizationConflictError(PaymentFinalizationError):
    """Two payment operations contradict each other.

    A conflict is never resolved automatically. It requires an operator.
    """

    def __init__(
        self,
        message: str,
        *,
        reason: str = REASON_CONFLICTING_OPERATION,
    ) -> None:
        super().__init__(message)
        self.reason = reason


class FinalizationPersistenceError(PaymentFinalizationError):
    """The finalization could not be persisted.

    The durable state of the registration and of the payment attempt stay
    unchanged, so the registration remains eligible for a later safe
    finalization.
    """


@dataclass(frozen=True, slots=True)
class PaymentFinalizationOutcome:
    """The outcome of one finalization step.

    The outcome carries the disposition and the reason of the step. It
    never carries personal information, an amount that is not the stored
    one or a provider body.
    """

    disposition: str
    reason: str
    attempt_id: UUID
    registration_id: UUID | None = None
    registration_status: str | None = None
    attempt_state: str | None = None
    confirmed_at: datetime | None = None
    requires_operator_reconciliation: bool = False
    retryable: bool = False


@dataclass(frozen=True, slots=True)
class PaymentFinalizationBatchResult:
    """The outcome of one bounded finalization batch.

    The batch advances its cursor past every examined attempt, including
    the ones that failed, so a record that keeps failing cannot
    permanently starve the records behind it.
    """

    outcomes: tuple[PaymentFinalizationOutcome, ...]
    next_cursor: UUID | None
    has_more: bool

    @property
    def processed(self) -> int:
        """The number of examined attempts."""
        return len(self.outcomes)

    @property
    def finalized(self) -> int:
        """The number of confirmed registrations."""
        return sum(
            1
            for outcome in self.outcomes
            if outcome.disposition == DISPOSITION_FINALIZED
        )

    @property
    def failed(self) -> int:
        """The number of attempts that were not finalized."""
        return sum(
            1
            for outcome in self.outcomes
            if outcome.disposition
            in (
                DISPOSITION_REJECTED,
                DISPOSITION_UNSAFE,
                DISPOSITION_CONFLICT,
                DISPOSITION_REQUIRES_RECONCILIATION,
            )
        )


def _validate_merchant_id(value: object) -> str:
    """Validate the merchant identity of the configuration."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("the merchant identity must be a non-empty string")
    if value != value.strip():
        raise ValueError("the merchant identity must not be padded")
    return value


def _validate_test_mode(value: object) -> bool:
    """Validate the expected provider mode of the configuration."""
    if not isinstance(value, bool):
        raise ValueError("the expected test mode must be a boolean")
    return value


def _validate_provider_name(value: object) -> str:
    """Validate the provider identity of the configuration."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("the provider identity must be a non-empty string")
    if value != value.strip():
        raise ValueError("the provider identity must not be padded")
    return value


def _validate_batch_limit(value: object) -> int:
    """Validate the explicit bound of one finalization batch."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("the finalization batch limit must be an integer")
    if value < 1 or value > MAX_FINALIZATION_BATCH_SIZE:
        raise ValueError(
            "the finalization batch limit must be between 1 and "
            f"{MAX_FINALIZATION_BATCH_SIZE}"
        )
    return value


class PaymentFinalizationService:
    """Finalize registrations that a verified successful payment pays for.

    The service reads the durable payment ledger, verifies the payment and
    the capacity hold inside one transaction and confirms the registration
    when both are intact. It never contacts the provider and it never sends
    an email.
    """

    def __init__(
        self,
        *,
        session_factory: Callable[[], AsyncSession],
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
            raise ValueError("the finalization enablement must be a boolean")
        self._session_factory = session_factory
        self._provider_name = _validate_provider_name(provider_name)
        self._merchant_id = _validate_merchant_id(merchant_id)
        self._expected_test_mode = _validate_test_mode(expected_test_mode)
        self._clock = clock
        self._enabled = enabled

    @property
    def enabled(self) -> bool:
        """Whether the runtime finalization is enabled."""
        return self._enabled

    def _now(self) -> datetime:
        """Read the injected clock in UTC."""
        value = self._clock()
        if not isinstance(value, datetime):
            raise FinalizationStateError("the clock must return a datetime")
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)

    async def finalize_registration(
        self,
        *,
        attempt_id: UUID,
    ) -> PaymentFinalizationOutcome:
        """Finalize the registration of one successful payment attempt.

        The attempt identifier is the internal identifier of a durable
        payment attempt. The service verifies that attempt and the
        capacity hold of its registration inside one transaction and
        confirms the registration when both are intact.

        A registration that is already finalized returns the already
        finalized disposition without changing its original confirmation
        timestamp. Every other unusable state raises a typed error and
        changes nothing.
        """
        if not self._enabled:
            raise FinalizationDisabledError("payment finalization is disabled")
        if not isinstance(attempt_id, UUID):
            raise ValueError("the payment attempt identifier must be a UUID")
        return await self._finalize_in_transaction(attempt_id, now=self._now())

    async def finalize_pending_registrations(
        self,
        *,
        limit: int,
        cursor: UUID | None = None,
    ) -> PaymentFinalizationBatchResult:
        """Finalize a bounded page of registrations that await a finalization.

        The batch is explicit, bounded and paginated deterministically by
        the identifier of the payment attempt. Only durable successful
        payments are examined, so the recovery works even when no
        notification was received after the payment was persisted as
        succeeded.

        A successful payment of a registration that is in an exceptional
        state is reported for an operator and never confirmed. A
        registration that is normally completed is never processed again.

        The batch never submits a payment, never cancels one and never
        repeats a provider request. A registration that is blocked or
        inconsistent never fails the batch and never starves the
        registrations behind it: the cursor advances past every examined
        attempt.
        """
        if not self._enabled:
            raise FinalizationDisabledError("payment finalization is disabled")
        validated_limit = _validate_batch_limit(limit)
        if cursor is not None and not isinstance(cursor, UUID):
            raise ValueError("the finalization cursor must be a UUID")
        now = self._now()

        page: list[UUID] = []
        read_failed = False
        try:
            page = await self._load_recovery_page(
                limit=validated_limit,
                cursor=cursor,
            )
        except SQLAlchemyError:
            # The database exception is not bound to a name and the
            # sanitized error is raised outside of this handler, so the
            # database exception, its statement and its parameters are not
            # retained through the cause or the context of the raised
            # error.
            read_failed = True
        if read_failed:
            raise FinalizationPersistenceError(
                "the finalization recovery page could not be read"
            ) from None

        has_more = len(page) > validated_limit
        examined = page[:validated_limit]
        outcomes: list[PaymentFinalizationOutcome] = []
        for attempt_id in examined:
            outcomes.append(await self._finalize_one(attempt_id, now=now))
        next_cursor = examined[-1] if examined else cursor
        return PaymentFinalizationBatchResult(
            outcomes=tuple(outcomes),
            next_cursor=next_cursor,
            has_more=has_more,
        )

    async def _finalize_one(
        self,
        attempt_id: UUID,
        *,
        now: datetime,
    ) -> PaymentFinalizationOutcome:
        """Finalize one attempt and isolate its failure from the batch."""
        try:
            return await self._finalize_in_transaction(attempt_id, now=now)
        except FinalizationConflictError as error:
            return PaymentFinalizationOutcome(
                disposition=DISPOSITION_CONFLICT,
                reason=error.reason,
                attempt_id=attempt_id,
                requires_operator_reconciliation=True,
            )
        except FinalizationStateError as error:
            if error.reason in _RECONCILIATION_REASONS:
                disposition = DISPOSITION_REQUIRES_RECONCILIATION
            elif error.reason in _UNSAFE_REASONS:
                disposition = DISPOSITION_UNSAFE
            else:
                disposition = DISPOSITION_REJECTED
            return PaymentFinalizationOutcome(
                disposition=disposition,
                reason=error.reason,
                attempt_id=attempt_id,
                requires_operator_reconciliation=True,
            )
        except FinalizationPersistenceError:
            # A record that cannot be written must not fail the whole
            # batch: the durable state stays unchanged and the record is
            # finalized again later.
            return PaymentFinalizationOutcome(
                disposition=DISPOSITION_REJECTED,
                reason=REASON_PERSISTENCE_FAILED,
                attempt_id=attempt_id,
                retryable=True,
            )

    async def _finalize_in_transaction(
        self,
        attempt_id: UUID,
        *,
        now: datetime,
    ) -> PaymentFinalizationOutcome:
        """Run one finalization inside a single transaction."""
        try:
            async with self._session_factory() as session:
                async with session.begin():
                    return await self._finalize_locked(
                        session,
                        attempt_id=attempt_id,
                        now=now,
                    )
        except SQLAlchemyError:
            # The database exception is not bound to a name and the
            # sanitized error is raised outside of this handler, so the
            # database exception, its statement and its parameters are not
            # retained through the cause or the context of the raised
            # error. The rolled back transaction leaves the registration
            # eligible for a later safe finalization.
            logger.warning("the registration finalization could not be persisted")
        raise FinalizationPersistenceError(
            "the registration finalization could not be persisted"
        ) from None

    async def _finalize_locked(
        self,
        session: AsyncSession,
        *,
        attempt_id: UUID,
        now: datetime,
    ) -> PaymentFinalizationOutcome:
        """Finalize one registration under the canonical locks."""
        discovered = await session.scalar(
            select(PaymentAttempt).where(PaymentAttempt.id == attempt_id),
        )
        if discovered is None:
            raise FinalizationStateError(
                "the payment attempt does not exist",
                reason=REASON_PAYMENT_MISSING,
            )

        scope: registrations_service.RegistrationScope | None = None
        scope_failed = False
        try:
            scope = await registrations_service.lock_registration_scope(
                session,
                registration_id=discovered.registration_id,
            )
        except registrations_service.RegistrationScopeError:
            # The scope error is not bound to a name and the sanitized
            # error is raised outside of this handler, so the scope error
            # is not retained through the cause or the context of the
            # raised error.
            scope_failed = True
        if scope_failed or scope is None:
            raise FinalizationStateError(
                "the scope of the registration could not be locked",
                reason=REASON_REGISTRATION_SCOPE,
            ) from None

        registration = scope.registration
        attempt = await session.scalar(
            select(PaymentAttempt)
            .where(PaymentAttempt.id == attempt_id)
            .with_for_update()
            .execution_options(populate_existing=True),
        )
        if attempt is None:
            raise FinalizationStateError(
                "the payment attempt does not exist",
                reason=REASON_PAYMENT_MISSING,
            )
        if attempt.registration_id != registration.id:
            raise FinalizationStateError(
                "the payment attempt does not pay for the registration",
                reason=REASON_IDENTITY_CONFLICT,
            )

        self._verify_attempt(attempt)
        selections = await self._load_selection_evidence(session, registration)
        await self._verify_amount(attempt, selections)
        await self._verify_no_conflicting_operation(session, attempt)

        # The idempotent answer comes after the financial validation: an
        # arbitrary confirmed registration is not a valid previous
        # finalization. The eligibility of a registration that was
        # finalized legitimately is never required again.
        if (
            registration.status == "confirmed"
            and registration.payment_status == SUCCEEDED_PAYMENT_STATUS
        ):
            self._verify_confirmation_evidence(registration, attempt)
            return PaymentFinalizationOutcome(
                disposition=DISPOSITION_ALREADY_FINALIZED,
                reason=REASON_DUPLICATE,
                attempt_id=attempt.id,
                registration_id=registration.id,
                registration_status=registration.status,
                attempt_state=attempt.state,
                confirmed_at=registration.confirmed_at,
            )

        self._verify_registration_state(registration)
        self._verify_participant(scope)
        self._verify_eligibility(scope, now=now)
        await self._verify_capacity(session, scope, selections=selections)

        confirmed = registrations_service.confirm_registration(
            registration,
            now=now,
        )
        if not confirmed:
            raise FinalizationStateError(
                "the registration is not pending anymore",
                reason=REASON_REGISTRATION_NOT_PENDING,
            )
        registration.payment_status = SUCCEEDED_PAYMENT_STATUS
        registration.updated_at = now
        # The provider payment identifier stays in the protected payment
        # ledger. The client visible payment identifier of the registration
        # is never filled with a provider payment identifier.
        #
        # The durable confirmation outbox of a later, separately approved
        # contract is inserted here, inside this transaction: the outbox
        # row is written next to the confirmation of the registration, so a
        # confirmed registration and its notification are committed
        # together. This service sends no email.
        await session.flush()
        return PaymentFinalizationOutcome(
            disposition=DISPOSITION_FINALIZED,
            reason=REASON_APPLIED,
            attempt_id=attempt.id,
            registration_id=registration.id,
            registration_status=registration.status,
            attempt_state=attempt.state,
            confirmed_at=registration.confirmed_at,
        )

    def _verify_attempt(self, attempt: PaymentAttempt) -> None:
        """Verify the durable evidence of one payment attempt.

        The attempt must be a durable successful payment of this
        configuration, with a valid provider payment identifier, with the
        canonical operation identity and with valid submission evidence.
        """
        if attempt.state != PAYMENT_SUCCEEDED_STATE:
            raise FinalizationStateError(
                "the payment attempt is not a successful payment",
                reason=REASON_UNSUPPORTED_STATE,
            )
        if attempt.provider != self._provider_name:
            raise FinalizationStateError(
                "the provider of the attempt does not match the configured provider",
                reason=REASON_FOREIGN_SCOPE,
            )
        if attempt.merchant_id != self._merchant_id:
            raise FinalizationStateError(
                "the merchant identity of the attempt does not match the merchant",
                reason=REASON_FOREIGN_SCOPE,
            )
        if attempt.is_test_mode != self._expected_test_mode:
            raise FinalizationStateError(
                "the provider mode of the attempt does not match the configured mode",
                reason=REASON_FOREIGN_SCOPE,
            )
        provider_payment_id = attempt.provider_payment_id
        if provider_payment_id is None or not _PROVIDER_PAYMENT_ID_PATTERN.fullmatch(
            provider_payment_id
        ):
            raise FinalizationStateError(
                "the attempt carries no valid provider payment identifier",
                reason=REASON_IDENTITY_CONFLICT,
            )
        expected_operation_id = UUID(
            operation_id_for_idempotency_key(attempt.idempotency_key)
        )
        if attempt.operation_id != expected_operation_id:
            raise FinalizationStateError(
                "the operation identity of the attempt does not match its idempotency key",
                reason=REASON_IDENTITY_CONFLICT,
            )
        first_submitted_at = attempt.first_submitted_at
        deadline = attempt.idempotency_deadline_at
        if (
            first_submitted_at is None
            or deadline is None
            or deadline <= first_submitted_at
        ):
            raise FinalizationStateError(
                "the attempt carries no valid submission evidence",
                reason=REASON_UNSUBMITTED_OPERATION,
            )

    def _verify_registration_state(self, registration: EventRegistration) -> None:
        """Verify that the registration is still pending and payment required.

        An inconsistent combination of a status and a payment status is
        never repaired and never overwritten. A registration that is not
        pending anymore is reported for an operator instead of being
        restored.
        """
        if registration.status != PENDING_REGISTRATION_STATUS:
            raise FinalizationStateError(
                "the registration is not pending anymore",
                reason=REASON_REGISTRATION_NOT_PENDING,
            )
        if registration.payment_status == SUCCEEDED_PAYMENT_STATUS:
            raise FinalizationStateError(
                "the registration carries a succeeded payment without a confirmation",
                reason=REASON_REGISTRATION_NOT_PENDING,
            )
        if registration.payment_status == "paid":
            # A historical gatewayless payment is never overwritten.
            raise FinalizationStateError(
                "the registration carries a historical gatewayless payment",
                reason=REASON_LEGACY_PAYMENT_STATE,
            )
        if registration.payment_status != PENDING_PAYMENT_STATUS:
            raise FinalizationStateError(
                "the registration does not require a payment anymore",
                reason=REASON_REGISTRATION_NOT_PENDING,
            )

    def _verify_confirmation_evidence(
        self,
        registration: EventRegistration,
        attempt: PaymentAttempt,
    ) -> None:
        """Verify the evidence of an existing confirmation of a registration.

        A registration that is confirmed with a succeeded payment is a
        valid previous finalization only when its own evidence agrees with
        the ledger: the confirmation timestamp exists, it does not predate
        the registration and it does not lie after the last update, and the
        client visible payment identifier is the identifier of the payment
        of the ledger.
        """
        confirmed_at = registration.confirmed_at
        if confirmed_at is None:
            raise FinalizationStateError(
                "the confirmed registration carries no confirmation timestamp",
                reason=REASON_UNSAFE_REGISTRATION,
            )
        registered_at = registration.registered_at
        if registered_at is not None and confirmed_at < registered_at:
            raise FinalizationStateError(
                "the confirmation of the registration predates the registration",
                reason=REASON_UNSAFE_REGISTRATION,
            )
        updated_at = registration.updated_at
        if updated_at is not None and confirmed_at > updated_at:
            raise FinalizationStateError(
                "the confirmation of the registration is after its last update",
                reason=REASON_UNSAFE_REGISTRATION,
            )
        payment_id = registration.payment_id
        if payment_id is not None and payment_id != attempt.provider_payment_id:
            raise FinalizationStateError(
                "the registration carries the identifier of another payment",
                reason=REASON_IDENTITY_CONFLICT,
            )

    def _verify_participant(
        self,
        scope: registrations_service.RegistrationScope,
    ) -> None:
        """Verify that the participant is neither erased nor deletion blocked.

        The participant is read under its own lock, which is taken before
        the registration, so the erasure of the participant and the
        confirmation of the registration serialize instead of contradicting
        each other.
        """
        participant = scope.participant
        if (
            participant.status != ACTIVE_STATUS
            or participant.deletion_requested_at is not None
            or participant.erased_at is not None
        ):
            raise FinalizationStateError(
                "the participant of the registration is erased or deletion blocked",
                reason=REASON_UNSAFE_REGISTRATION,
            )

    def _verify_eligibility(
        self,
        scope: registrations_service.RegistrationScope,
        *,
        now: datetime,
    ) -> None:
        """Verify that the event and the occurrence are still eligible.

        The eligibility of an event and of an occurrence is the canonical
        one of the registration writer: a published event and an active
        occurrence. A changed eligibility is never repaired.

        A payment outside the registration window of its occurrence is
        refused as well: no late payment policy is approved yet, so the
        eligibility of such a payment is ambiguous.
        """
        if scope.event.status != PUBLISHED_STATUS:
            raise FinalizationStateError(
                "the event of the registration is not eligible for a confirmation",
                reason=REASON_UNSAFE_REGISTRATION,
            )
        if scope.event.registration_mode != registrations_service.PAID_REGISTRATION_MODE:
            raise FinalizationStateError(
                "the event of the registration does not require a payment",
                reason=REASON_UNSAFE_REGISTRATION,
            )
        occurrence = scope.occurrence
        if occurrence is None:
            return
        if occurrence.status != OCCURRENCE_VISIBLE_STATUS:
            raise FinalizationStateError(
                "the occurrence of the registration is not eligible for a confirmation",
                reason=REASON_UNSAFE_REGISTRATION,
            )
        opens_at = occurrence.registration_opens_at
        closes_at = occurrence.registration_closes_at
        if opens_at is not None and now < opens_at:
            raise FinalizationStateError(
                "the payment is outside the registration window of the occurrence",
                reason=REASON_REGISTRATION_WINDOW,
            )
        if closes_at is not None and now > closes_at:
            raise FinalizationStateError(
                "the payment is outside the registration window of the occurrence",
                reason=REASON_REGISTRATION_WINDOW,
            )

    async def _load_selection_evidence(
        self,
        session: AsyncSession,
        registration: EventRegistration,
    ) -> tuple[registrations_service.RegistrationSelectionEvidence, ...]:
        """Load and lock the durable selection evidence of a registration.

        The selections are locked and read again under their own lock, so
        the price snapshot and the hold topology of the registration are
        proven by one consistent read.

        A malformed hold topology is refused: a hold that cannot be read
        cannot be proven, and it is never reconstructed from the current
        capacity mappings.
        """
        topology_failed = False
        selections: tuple[
            registrations_service.RegistrationSelectionEvidence, ...
        ] = ()
        try:
            selections = await registrations_service.load_registration_selection_evidence(
                session,
                registration=registration,
            )
        except registrations_service.RegistrationCapacityTopologyError:
            # The topology error is not bound to a name and the sanitized
            # error is raised outside of this handler, so the topology
            # error is not retained through the cause or the context of
            # the raised error.
            topology_failed = True
        if topology_failed:
            raise FinalizationStateError(
                "the hold topology of a selection is malformed",
                reason=REASON_HOLD_UNPROVABLE,
            ) from None
        return selections

    async def _verify_amount(
        self,
        attempt: PaymentAttempt,
        selections: tuple[registrations_service.RegistrationSelectionEvidence, ...],
    ) -> None:
        """Verify that the payment pays exactly the persisted price snapshot.

        The amount is never recalculated with the current option prices:
        the persisted snapshot of the registration is the only source of
        the amount, and the conversion to kopecks is an integer
        multiplication, so no floating point arithmetic can round it.

        The snapshot is derived from the locked selection evidence of the
        registration, so the amount and the capacity hold of the same
        registration are proven by one consistent read.
        """
        snapshot = registrations_service.registration_price_snapshot(selections)
        amount_kopecks = 0
        amount_failed = False
        try:
            amount_kopecks = payable_kopecks_from_snapshot(snapshot)
        except PaymentCheckoutError:
            # The checkout error is not bound to a name and the sanitized
            # error is raised outside of this handler, so the checkout
            # error is not retained through the cause or the context of
            # the raised error.
            amount_failed = True
        if amount_failed:
            raise FinalizationStateError(
                "the persisted price snapshot of the registration is not payable",
                reason=REASON_AMOUNT_MISMATCH,
            ) from None
        if attempt.amount_kopecks != amount_kopecks:
            raise FinalizationStateError(
                "the amount of the payment does not match the persisted price snapshot",
                reason=REASON_AMOUNT_MISMATCH,
            )
        if (
            attempt.currency != LEDGER_CURRENCY
            or snapshot.currency != attempt.currency
        ):
            raise FinalizationStateError(
                "the currency of the payment does not match the persisted price snapshot",
                reason=REASON_AMOUNT_MISMATCH,
            )

    async def _verify_no_conflicting_operation(
        self,
        session: AsyncSession,
        attempt: PaymentAttempt,
    ) -> None:
        """Verify that no conflicting payment or refund operation exists.

        A refund operation of a successful payment, even one that never
        reached the provider, makes the registration unsafe to finalize.
        """
        refund = await session.scalar(
            select(PaymentRefundOperation.id)
            .where(
                PaymentRefundOperation.payment_attempt_id == attempt.id,
                PaymentRefundOperation.state != CANCELED_PAYMENT_STATE,
            )
            .limit(1),
        )
        if refund is not None:
            raise FinalizationConflictError(
                "a refund operation of the payment makes the registration unsafe",
                reason=REASON_CONFLICTING_OPERATION,
            )
        other = await session.scalar(
            select(PaymentAttempt.id)
            .where(
                PaymentAttempt.registration_id == attempt.registration_id,
                PaymentAttempt.id != attempt.id,
                PaymentAttempt.state == PAYMENT_SUCCEEDED_STATE,
            )
            .limit(1),
        )
        if other is not None:
            raise FinalizationConflictError(
                "another successful payment pays for the same registration",
                reason=REASON_CONFLICTING_OPERATION,
            )

    async def _verify_capacity(
        self,
        session: AsyncSession,
        scope: registrations_service.RegistrationScope,
        *,
        selections: tuple[registrations_service.RegistrationSelectionEvidence, ...],
    ) -> None:
        """Verify the capacity hold of the registration.

        The hold is verified with the canonical capacity semantics. The
        expected reservation set is derived from the durable hold topology
        of the persisted selections and from nothing else: the current
        capacity mappings of an option are mutable, so they never prove
        what a hold looked like when it was written. The stored
        reservations must be exactly that set.

        The three states of the stored topology are the three states of
        the evidence:

        * a missing topology on a selection that reserves a seat is an
          unknown historical topology. The hold cannot be proven and the
          finalization is refused.
        * an empty topology on a selection that reserves a seat is a
          proven legacy hold: the option was never mapped to a capacity
          unit and the canonical legacy counter owns its seats.
        * a non-empty topology is the exact set of capacity units that
          the option reserved and of the seats that every unit holds per
          quantity.

        A selection that reserves no seat owns no topology, so a donation
        and a non-capacity selection never hold a seat.

        The counters of the canonical capacity system prove that every
        hold is counted exactly once and that a confirmation does not
        change the occupied capacity.
        """
        registration = scope.registration
        event = scope.event
        occurrence = scope.occurrence
        occurrence_id = occurrence.id if occurrence is not None else None

        evidence = await registrations_service.load_registration_capacity_evidence(
            session,
            registration=registration,
        )

        # A confirmation must not change the occupied capacity: the
        # canonical capacity system counts a pending and a confirmed
        # registration the same way.
        if not _confirmation_is_capacity_neutral():
            raise FinalizationStateError(
                "the canonical capacity system does not count a confirmation neutrally",
                reason=REASON_CAPACITY_CONFLICT,
            )

        if not selections:
            raise FinalizationStateError(
                "the registration holds no participation option selection",
                reason=REASON_HOLD_UNPROVABLE,
            )

        # The seat count of every selection must be the canonical one of
        # the checkout: a selection reserves a seat per quantity when it
        # counts toward the capacity and it is not a donation.
        total_seats = 0
        capacity_selections = 0
        for selection in selections:
            expected_seats = (
                selection.quantity
                if selection.counts_toward_capacity and not selection.is_donation
                else 0
            )
            if selection.seats_count != expected_seats:
                raise FinalizationStateError(
                    "the seat count of a selection is not the canonical one",
                    reason=REASON_HOLD_INCONSISTENT,
                )
            total_seats += selection.seats_count
            if selection.seats_count > 0:
                capacity_selections += 1

        # The seats of the selections are the seats of the registration.
        if total_seats != registration.seats_count:
            raise FinalizationStateError(
                "the seats of the registration do not match its selections",
                reason=REASON_HOLD_INCONSISTENT,
            )

        if capacity_selections == 0:
            raise FinalizationStateError(
                "the registration holds no seat that a capacity unit can prove",
                reason=REASON_HOLD_UNPROVABLE,
            )

        # The expected reservation set comes from the durable hold
        # topology of the selections. A missing topology is an unknown
        # historical topology and is never reconstructed from the current
        # capacity mappings.
        expected: dict[tuple[UUID, UUID], tuple[int, int, int]] = {}
        legacy_seats = 0
        seen_option_ids: set[UUID] = set()
        for selection in selections:
            topology = selection.capacity_topology
            if selection.seats_count <= 0:
                # A selection that reserves no seat owns no topology.
                if topology is not None:
                    raise FinalizationStateError(
                        "a selection without a seat owns a hold topology",
                        reason=REASON_HOLD_INCONSISTENT,
                    )
                continue

            # A selection that reserves a seat belongs to an option. A
            # cleared option is never reinterpreted as a legacy
            # selection.
            option_id = selection.option_id
            if option_id is None:
                raise FinalizationStateError(
                    "a capacity selection of the registration has no option",
                    reason=REASON_HOLD_UNPROVABLE,
                )
            if option_id in seen_option_ids:
                raise FinalizationStateError(
                    "the registration holds the same option twice",
                    reason=REASON_HOLD_INCONSISTENT,
                )
            seen_option_ids.add(option_id)

            if topology is None:
                raise FinalizationStateError(
                    "the hold topology of a selection is unknown",
                    reason=REASON_HOLD_UNPROVABLE,
                )
            if not topology:
                # The option reserves seats but was never mapped to a
                # capacity unit. The empty topology is the durable proof
                # of that legacy hold, and the canonical legacy counter
                # owns its seats.
                legacy_seats += selection.seats_count
                continue

            for entry in topology:
                key = (option_id, entry.capacity_unit_id)
                if key in expected:
                    raise FinalizationStateError(
                        "a capacity unit is expected twice for the registration",
                        reason=REASON_HOLD_INCONSISTENT,
                    )
                expected[key] = (
                    selection.quantity,
                    entry.seats_per_quantity,
                    selection.quantity * entry.seats_per_quantity,
                )

        # The stored reservations must be exactly the expected ones: a
        # missing reservation is a released hold and an unexpected
        # reservation is a hold this service never accepted.
        actual: dict[
            tuple[UUID, UUID],
            registrations_service.RegistrationCapacityReservationEvidence,
        ] = {}
        for reservation in evidence.reservations:
            if reservation.option_id is None:
                raise FinalizationStateError(
                    "a capacity reservation of the registration has no option",
                    reason=REASON_HOLD_INCONSISTENT,
                )
            key = (reservation.option_id, reservation.capacity_unit_id)
            if key in actual:
                raise FinalizationStateError(
                    "a capacity unit is reserved twice for the registration",
                    reason=REASON_HOLD_INCONSISTENT,
                )
            actual[key] = reservation
        if set(expected) != set(actual):
            raise FinalizationStateError(
                "the capacity reservations of the registration are not the expected ones",
                reason=REASON_HOLD_INCONSISTENT,
            )

        # Every part of every reservation is validated on its own.
        for key, (
            expected_quantity,
            expected_seats_per_quantity,
            expected_seats_count,
        ) in expected.items():
            reservation = actual[key]
            if reservation.quantity != expected_quantity:
                raise FinalizationStateError(
                    "a capacity reservation does not match its selection",
                    reason=REASON_HOLD_INCONSISTENT,
                )
            if reservation.seats_per_quantity != expected_seats_per_quantity:
                # The durable reservation has to reproduce the hold
                # topology of its selection. A reservation that does not
                # reproduce it cannot be told apart from a forged
                # reservation, so the hold is refused instead of being
                # trusted.
                raise FinalizationStateError(
                    "a capacity reservation does not match its hold topology",
                    reason=REASON_HOLD_INCONSISTENT,
                )
            if reservation.quantity < 1 or reservation.seats_per_quantity < 1:
                raise FinalizationStateError(
                    "a capacity reservation has an invalid quantity",
                    reason=REASON_HOLD_INCONSISTENT,
                )
            if (
                reservation.seats_count
                != reservation.quantity * reservation.seats_per_quantity
            ):
                raise FinalizationStateError(
                    "the seats of a capacity reservation do not match its quantity",
                    reason=REASON_HOLD_INCONSISTENT,
                )
            if reservation.seats_count != expected_seats_count:
                raise FinalizationStateError(
                    "the seats of a capacity reservation do not match its selection",
                    reason=REASON_HOLD_INCONSISTENT,
                )
            if reservation.event_id != registration.event_id:
                raise FinalizationStateError(
                    "a capacity reservation belongs to another event",
                    reason=REASON_HOLD_INCONSISTENT,
                )
            if reservation.occurrence_id != registration.occurrence_id:
                raise FinalizationStateError(
                    "a capacity reservation belongs to another occurrence",
                    reason=REASON_HOLD_INCONSISTENT,
                )
            capacity_unit = await session.get(EventCapacityUnit, key[1])
            if capacity_unit is None or capacity_unit.event_id != event.id:
                raise FinalizationStateError(
                    "a capacity unit of the registration belongs to another event",
                    reason=REASON_HOLD_INCONSISTENT,
                )

        # The canonical capacity counter owns the seats of the mapped
        # holds. Every hold has to be counted exactly once by it.
        seats_by_unit: dict[UUID, int] = defaultdict(int)
        for reservation in evidence.reservations:
            seats_by_unit[reservation.capacity_unit_id] += reservation.seats_count

        for capacity_unit_id in sorted(seats_by_unit):
            taken = await registrations_service.count_taken_capacity_unit_seats(
                session,
                event_id=event.id,
                occurrence_id=occurrence_id,
                capacity_unit_id=capacity_unit_id,
            )
            taken_without = await registrations_service.count_taken_capacity_unit_seats(
                session,
                event_id=event.id,
                occurrence_id=occurrence_id,
                capacity_unit_id=capacity_unit_id,
                exclude_registration_id=registration.id,
            )
            if taken - taken_without != seats_by_unit[capacity_unit_id]:
                raise FinalizationStateError(
                    "the capacity hold is not counted by the capacity system",
                    reason=REASON_HOLD_INCONSISTENT,
                )
            capacity_unit = await session.get(EventCapacityUnit, capacity_unit_id)
            limit = registrations_service.effective_capacity(
                event,
                occurrence,
                capacity_unit,
            )
            if limit is not None and taken > limit:
                raise FinalizationStateError(
                    "the capacity limit of the capacity unit is violated",
                    reason=REASON_CAPACITY_CONFLICT,
                )

        # The canonical legacy counter owns the seats of a legacy hold.
        # The legacy seats of the registration are added to the seats of
        # the other registrations only, exactly like the canonical writer
        # adds them, so no seat is counted twice.
        if legacy_seats > 0:
            taken_legacy = await registrations_service.count_taken_legacy_seats(
                session,
                event_id=event.id,
                occurrence_id=occurrence_id,
            )
            taken_legacy_without = await registrations_service.count_taken_legacy_seats(
                session,
                event_id=event.id,
                occurrence_id=occurrence_id,
                exclude_registration_id=registration.id,
            )
            if taken_legacy - taken_legacy_without != registration.seats_count:
                raise FinalizationStateError(
                    "the legacy hold is not counted by the legacy capacity system",
                    reason=REASON_HOLD_INCONSISTENT,
                )
            limit = registrations_service.effective_capacity(event, occurrence)
            if limit is not None and taken_legacy_without + legacy_seats > limit:
                raise FinalizationStateError(
                    "the capacity limit of the event is violated",
                    reason=REASON_CAPACITY_CONFLICT,
                )

    async def _load_recovery_page(
        self,
        *,
        limit: int,
        cursor: UUID | None,
    ) -> list[UUID]:
        """Load one bounded page of attempts whose registration needs attention.

        A normally completed registration is never examined again. A
        successful payment of an exceptional registration is examined, so
        that it can be reported for an operator.
        """
        async with self._session_factory() as session:
            query = (
                select(PaymentAttempt.id)
                .join(
                    EventRegistration,
                    EventRegistration.id == PaymentAttempt.registration_id,
                )
                .where(
                    PaymentAttempt.provider == self._provider_name,
                    PaymentAttempt.merchant_id == self._merchant_id,
                    PaymentAttempt.is_test_mode == self._expected_test_mode,
                    PaymentAttempt.state == PAYMENT_SUCCEEDED_STATE,
                    PaymentAttempt.provider_payment_id.is_not(None),
                    PaymentAttempt.first_submitted_at.is_not(None),
                    PaymentAttempt.idempotency_deadline_at.is_not(None),
                    not_(
                        and_(
                            EventRegistration.status == "confirmed",
                            EventRegistration.payment_status
                            == SUCCEEDED_PAYMENT_STATUS,
                        )
                    ),
                )
                .order_by(PaymentAttempt.id)
            )
            if cursor is not None:
                query = query.where(PaymentAttempt.id > cursor)
            rows = list(await session.scalars(query.limit(limit + 1)))
        return list(rows)


def _confirmation_is_capacity_neutral() -> bool:
    """Return whether a confirmation does not change the occupied capacity.

    The canonical capacity system counts a registration by its status. A
    confirmation must not change the occupied capacity of an event, so the
    pending state and the confirmed state must be counted the same way.
    """
    return (
        PENDING_REGISTRATION_STATUS
        in registrations_service.CAPACITY_REGISTRATION_STATUSES
        and "confirmed" in registrations_service.CAPACITY_REGISTRATION_STATUSES
        and PENDING_REGISTRATION_STATUS
        in registrations_service.LEGACY_CAPACITY_STATUSES
        and "confirmed" in registrations_service.LEGACY_CAPACITY_STATUSES
    )
