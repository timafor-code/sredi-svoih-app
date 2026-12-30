"""Financial ledger models for payment attempts and refund operations.

The ledger is an additive and inert schema boundary. It stores the minimum
financial history that is needed to reconstruct a provider request and to
prove what happened to a payment, and it protects that history from the
deletion paths of the account and the event.

There is no runtime behaviour in this module: no provider submission, no
retry, no application write path and no route. The tables stay empty until
the retention, erasure and restoration contracts are approved separately.

The ledger deliberately holds no redirect capability: the provider return
URL of a payment is never stored. What is stored is the operation identity,
the idempotency key and the immutable financial inputs of the request, which
are the values a later reconciliation needs.
"""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Index,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.models.base import Base
from app.db.models.core import timestamptz_now, uuid_pk

#: The explicit local payment states of a payment attempt.
#:
#: "unknown" is not a synonym for "canceled". An unknown outcome means the
#: provider did not confirm whether a payment exists, so the attempt stays
#: payable and blocks a second attempt for the same registration. Only
#: "canceled" is a terminal state that releases the registration.
PAYMENT_ATTEMPT_STATES: tuple[str, ...] = (
    "created",
    "submitting",
    "unknown",
    "pending",
    "waiting_for_capture",
    "succeeded",
    "canceled",
)

#: The explicit local states of a refund operation.
#:
#: A refund operation has its own lifecycle, so it never shares the state
#: vocabulary of the payment attempt it belongs to.
PAYMENT_REFUND_OPERATION_STATES: tuple[str, ...] = (
    "created",
    "submitting",
    "unknown",
    "pending",
    "succeeded",
    "canceled",
)

#: The state that releases a registration for a new payable attempt.
CANCELED_PAYMENT_STATE: str = "canceled"

#: The only currency the ledger accepts. The amount is always an exact
#: integer number of kopecks.
LEDGER_CURRENCY: str = "RUB"

#: The upper bound of a single ledger amount, in integer kopecks. It matches
#: the maximum amount the provider adapter accepts.
MAX_LEDGER_AMOUNT_KOPECKS: int = 10**12

#: The provider idempotency key format. The key is forwarded unchanged, so it
#: is restricted to characters that survive an HTTP header unchanged.
IDEMPOTENCY_KEY_PATTERN: str = r"^[0-9a-zA-Z+._-]{1,64}$"

#: The window of the provider idempotency guarantee, counted from the first
#: submission that carried the idempotency key.
IDEMPOTENCY_WINDOW: str = "INTERVAL '24 hours'"

#: The operation identity of a payment attempt is a UUIDv5. This is the same
#: derivation the provider adapter applies to the idempotency key, so the
#: ledger identity and the provider request identity are the same kind of
#: value.
OPERATION_ID_UUID_VERSION: int = 5

#: The state a payment attempt has to reach before a refund may reference it.
REFUNDABLE_PAYMENT_STATE: str = "succeeded"

_PAYMENT_ATTEMPT_STATE_CHECK = (
    "state IN ('created', 'submitting', 'unknown', 'pending', "
    "'waiting_for_capture', 'succeeded', 'canceled')"
)
_PAYMENT_REFUND_STATE_CHECK = (
    "state IN ('created', 'submitting', 'unknown', 'pending', "
    "'succeeded', 'canceled')"
)
_IDEMPOTENCY_WINDOW_CHECK = (
    "(first_submitted_at IS NULL AND idempotency_deadline_at IS NULL) OR "
    "(first_submitted_at IS NOT NULL AND idempotency_deadline_at IS NOT NULL "
    "AND idempotency_deadline_at > first_submitted_at AND "
    "idempotency_deadline_at <= first_submitted_at + INTERVAL '24 hours')"
)
_PAYMENT_STATE_SUBMISSION_CHECK = (
    "(state = 'created' AND first_submitted_at IS NULL) OR "
    "(state IN ('submitting', 'unknown', 'pending', 'waiting_for_capture', "
    "'succeeded') AND first_submitted_at IS NOT NULL) OR "
    "(state = 'canceled')"
)
_REFUND_STATE_SUBMISSION_CHECK = (
    "(state = 'created' AND first_submitted_at IS NULL) OR "
    "(state IN ('submitting', 'unknown', 'pending', 'succeeded') "
    "AND first_submitted_at IS NOT NULL) OR "
    "(state = 'canceled')"
)
_AMOUNT_CHECK = "amount_kopecks > 0 AND amount_kopecks <= 1000000000000"
_CURRENCY_CHECK = "currency = 'RUB'"


class PaymentAttempt(Base):
    """One payment attempt for one registration.

    The row holds the identity of the operation, the immutable inputs that
    are needed to repeat the original request and the local outcome state.
    It never holds card data, a raw provider response, an authorization
    header or a redirect capability.
    """

    __tablename__ = "payment_attempts"
    __table_args__ = (
        ForeignKeyConstraint(
            ["registration_id"],
            ["event_registrations.id"],
            name="payment_attempts_registration_id_fkey",
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            _AMOUNT_CHECK,
            name="payment_attempts_amount_check",
        ),
        CheckConstraint(
            _CURRENCY_CHECK,
            name="payment_attempts_currency_check",
        ),
        CheckConstraint(
            _PAYMENT_ATTEMPT_STATE_CHECK,
            name="payment_attempts_state_check",
        ),
        CheckConstraint(
            _PAYMENT_STATE_SUBMISSION_CHECK,
            name="payment_attempts_state_submission_check",
        ),
        CheckConstraint(
            _IDEMPOTENCY_WINDOW_CHECK,
            name="payment_attempts_idempotency_window_check",
        ),
        CheckConstraint(
            "btrim(provider) <> ''",
            name="payment_attempts_provider_not_empty",
        ),
        CheckConstraint(
            "btrim(merchant_id) <> ''",
            name="payment_attempts_merchant_id_not_empty",
        ),
        CheckConstraint(
            "btrim(idempotency_key) <> ''",
            name="payment_attempts_idempotency_key_not_empty",
        ),
        CheckConstraint(
            "idempotency_key ~ '^[0-9a-zA-Z+._-]{1,64}$'",
            name="payment_attempts_idempotency_key_format_check",
        ),
        CheckConstraint(
            "substring(operation_id::text, 15, 1) = '5'",
            name="payment_attempts_operation_id_version_check",
        ),
        UniqueConstraint(
            "operation_id",
            name="payment_attempts_operation_id_key",
        ),
        UniqueConstraint(
            "idempotency_key",
            name="payment_attempts_idempotency_key_key",
        ),
        UniqueConstraint(
            "id",
            "amount_kopecks",
            "currency",
            name="payment_attempts_id_amount_currency_key",
        ),
        Index("payment_attempts_registration_id_idx", "registration_id"),
        Index("payment_attempts_state_idx", "state"),
        Index(
            "payment_attempts_registration_active_idx",
            "registration_id",
            unique=True,
            postgresql_where=text("state <> 'canceled'"),
        ),
        Index(
            "payment_attempts_provider_payment_identity_idx",
            "provider",
            "merchant_id",
            "is_test_mode",
            "provider_payment_id",
            unique=True,
            postgresql_where=text("provider_payment_id IS NOT NULL"),
        ),
    )

    id: Mapped[UUID] = uuid_pk()
    registration_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        nullable=False,
    )
    provider: Mapped[str] = mapped_column(Text, nullable=False)
    merchant_id: Mapped[str] = mapped_column(Text, nullable=False)
    is_test_mode: Mapped[bool] = mapped_column(Boolean, nullable=False)
    operation_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(Text, nullable=False)
    provider_payment_id: Mapped[str | None] = mapped_column(Text)
    amount_kopecks: Mapped[int] = mapped_column(BigInteger, nullable=False)
    currency: Mapped[str] = mapped_column(Text, nullable=False)
    state: Mapped[str] = mapped_column(Text, nullable=False)
    first_submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    idempotency_deadline_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    created_at: Mapped[datetime] = timestamptz_now()
    updated_at: Mapped[datetime] = timestamptz_now()


class PaymentRefundOperation(Base):
    """One refund operation that belongs to a payment attempt.

    The MVP supports the full refund model only, so the refunded amount is
    exactly the amount of the original successful payment attempt. The
    original payment record is preserved: a refund never replaces it and the
    foreign key never cascades.
    """

    __tablename__ = "payment_refund_operations"
    __table_args__ = (
        ForeignKeyConstraint(
            ["payment_attempt_id", "amount_kopecks", "currency"],
            [
                "payment_attempts.id",
                "payment_attempts.amount_kopecks",
                "payment_attempts.currency",
            ],
            name="payment_refund_operations_payment_attempt_fkey",
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            _AMOUNT_CHECK,
            name="payment_refund_operations_amount_check",
        ),
        CheckConstraint(
            _CURRENCY_CHECK,
            name="payment_refund_operations_currency_check",
        ),
        CheckConstraint(
            _PAYMENT_REFUND_STATE_CHECK,
            name="payment_refund_operations_state_check",
        ),
        CheckConstraint(
            _REFUND_STATE_SUBMISSION_CHECK,
            name="payment_refund_operations_state_submission_check",
        ),
        CheckConstraint(
            _IDEMPOTENCY_WINDOW_CHECK,
            name="payment_refund_operations_idempotency_window_check",
        ),
        CheckConstraint(
            "btrim(idempotency_key) <> ''",
            name="payment_refund_operations_idempotency_key_not_empty",
        ),
        CheckConstraint(
            "idempotency_key ~ '^[0-9a-zA-Z+._-]{1,64}$'",
            name="payment_refund_operations_idempotency_key_format_check",
        ),
        UniqueConstraint(
            "operation_id",
            name="payment_refund_operations_operation_id_key",
        ),
        UniqueConstraint(
            "idempotency_key",
            name="payment_refund_operations_idempotency_key_key",
        ),
        Index("payment_refund_operations_payment_attempt_id_idx", "payment_attempt_id"),
        Index("payment_refund_operations_state_idx", "state"),
        Index(
            "payment_refund_operations_payment_attempt_active_idx",
            "payment_attempt_id",
            unique=True,
            postgresql_where=text("state <> 'canceled'"),
        ),
    )

    id: Mapped[UUID] = uuid_pk()
    payment_attempt_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    operation_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(Text, nullable=False)
    provider_refund_id: Mapped[str | None] = mapped_column(Text)
    amount_kopecks: Mapped[int] = mapped_column(BigInteger, nullable=False)
    currency: Mapped[str] = mapped_column(Text, nullable=False)
    state: Mapped[str] = mapped_column(Text, nullable=False)
    first_submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    idempotency_deadline_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    created_at: Mapped[datetime] = timestamptz_now()
    updated_at: Mapped[datetime] = timestamptz_now()
