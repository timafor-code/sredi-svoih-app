"""Financial ledger models for payment attempts and refund operations.

The ledger is an additive and inert schema boundary. It stores the minimum
financial history that is needed to reconstruct a provider request and to
prove what happened to a payment, and it protects that history from the
deletion paths of the account and the event.

There is no runtime behaviour in this module: no provider submission, no
retry, no application write path and no route. The tables stay empty until
the retention, erasure and restoration contracts are approved separately.

Invariants that the database enforces
-------------------------------------
The constraints below are the financial contract of the ledger. They are
enforced by the database itself, so no application code can talk around
them.

* **Terminal states.** `succeeded` and `canceled` are terminal for both
  ledger tables. A terminal row never changes its state again, so a
  successful payment cannot be rewritten as canceled and a canceled
  operation cannot be resurrected. The transitions that remain possible
  are the reconciliation transitions of a nonterminal attempt.
* **Provider identity binding.** A provider identifier may be bound once,
  from nothing to a valid identifier. Once it is bound it is frozen: it
  cannot be changed and it cannot be cleared. A state that means the
  provider confirmed the operation must carry the identifier, while an
  ambiguous submission outcome may carry none.
* **Refund identity scope.** A provider refund identifier is unique inside
  one merchant and one provider mode, and it stays unique after the refund
  operation is canceled. The scope columns of a refund operation are
  pinned to the scope of its parent payment attempt by a composite
  foreign key, so a refund can never claim an identity of another scope.
* **Immutable request.** The inputs of the original request are frozen,
  including the return target that describes where the provider has to
  send the customer back to.
* **Canonical return path.** The stored return path is a canonical
  internal path: exactly one leading slash, no empty segment, no trailing
  slash and only unreserved path characters. A network path reference, a
  backslash, a percent-encoded sequence, a control character, a query
  string, a fragment, a scheme separator and a traversal sequence are
  refused, so the path can never point outside the internal route space.

The ledger deliberately holds no redirect capability: it stores the
server-owned *path* of the return target and a digest of the exact return
URL, never a confirmation URL, a token, a user-provided redirect
destination or a raw provider payload.

Activation invariants that the database does **not** enforce
-------------------------------------------------------------
These are obligations of the write service that will be added when the
ledger is activated. They are listed here so that they are not mistaken
for guarantees the schema already provides.

* The operation identity of a row must be derived from the idempotency
  key of that row with the canonical provider derivation
  (`operation_id_for_idempotency_key` in `app/services/yookassa.py`).
  The database only proves that the identity is a UUID version 5; it
  cannot recompute the derivation without a PostgreSQL extension, which
  this ledger does not depend on. The write service must derive it.
* A submitted operation may only be canceled after the provider has
  authoritatively confirmed the outcome. The database records the
  cancellation, it cannot verify it.
* The runtime must rebuild the original request from the stored row and
  fail closed if it cannot reproduce it exactly. The stored return
  target digest exists for exactly that comparison.
* The runtime has to validate the trusted origin of the return URL and
  to compare the exact return URL with the stored digest before it sends
  a customer back. The database stores the digest, it cannot know which
  origin the digested URL belongs to.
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
    SmallInteger,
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

#: The states that are terminal. A terminal row never changes its state.
TERMINAL_PAYMENT_STATES: tuple[str, ...] = ("succeeded", "canceled")
TERMINAL_PAYMENT_REFUND_OPERATION_STATES: tuple[str, ...] = (
    "succeeded",
    "canceled",
)

#: The state that releases a registration for a new payable attempt.
CANCELED_PAYMENT_STATE: str = "canceled"

#: The state a payment attempt has to reach before a refund may reference
#: it, and the state it keeps while the refund exists.
REFUNDABLE_PAYMENT_STATE: str = "succeeded"

#: The legal state transitions of a payment attempt.
#:
#: A state that is not listed as a target is not reachable. The terminal
#: states have no target at all, and "canceled" is only a target, never a
#: source. The transition from "unknown" to a confirmed state is the
#: reconciliation of an ambiguous submission outcome.
PAYMENT_ATTEMPT_STATE_TRANSITIONS: dict[str, frozenset[str]] = {
    "created": frozenset({"submitting", "canceled"}),
    "submitting": frozenset(
        {"unknown", "pending", "waiting_for_capture", "succeeded", "canceled"}
    ),
    "unknown": frozenset(
        {"pending", "waiting_for_capture", "succeeded", "canceled"}
    ),
    "pending": frozenset({"waiting_for_capture", "succeeded", "canceled"}),
    "waiting_for_capture": frozenset({"succeeded", "canceled"}),
    "succeeded": frozenset(),
    "canceled": frozenset(),
}

#: The legal state transitions of a refund operation.
PAYMENT_REFUND_OPERATION_STATE_TRANSITIONS: dict[str, frozenset[str]] = {
    "created": frozenset({"submitting", "canceled"}),
    "submitting": frozenset({"unknown", "pending", "succeeded", "canceled"}),
    "unknown": frozenset({"pending", "succeeded", "canceled"}),
    "pending": frozenset({"succeeded", "canceled"}),
    "succeeded": frozenset(),
    "canceled": frozenset(),
}

#: The only currency the ledger accepts. The amount is always an exact
#: integer number of kopecks.
LEDGER_CURRENCY: str = "RUB"

#: The upper bound of a single ledger amount, in integer kopecks. It matches
#: the maximum amount the provider adapter accepts.
MAX_LEDGER_AMOUNT_KOPECKS: int = 10**12

#: The provider idempotency key format. The key is forwarded unchanged, so it
#: is restricted to characters that survive an HTTP header unchanged.
IDEMPOTENCY_KEY_PATTERN: str = r"^[0-9a-zA-Z+._-]{1,64}$"

#: The provider identifier format. It is the same alphabet that the
#: provider adapter accepts for a provider payment identifier.
PROVIDER_IDENTIFIER_PATTERN: str = r"^[A-Za-z0-9-]{1,64}$"

#: The window of the provider idempotency guarantee, counted from the first
#: submission that carried the idempotency key.
IDEMPOTENCY_WINDOW: str = "INTERVAL '24 hours'"

#: The operation identity of a payment attempt is a UUIDv5. This is the same
#: derivation the provider adapter applies to the idempotency key, so the
#: ledger identity and the provider request identity are the same kind of
#: value. The database proves the version, not the derivation.
OPERATION_ID_UUID_VERSION: int = 5

#: The version of the return target contract. A version change means the
#: way the runtime rebuilds the return URL changed, so a row written by an
#: older contract cannot be rebuilt by a newer one.
RETURN_TARGET_VERSION: int = 1

#: The server-owned kinds of return target. A kind names the shape of the
#: return path, never a destination that a customer chose.
RETURN_TARGET_KINDS: tuple[str, ...] = ("event_registration_payment_return",)

#: The maximum length of a stored return path and of a stored digest.
MAX_RETURN_TARGET_PATH_LENGTH: int = 512
RETURN_URL_DIGEST_LENGTH: int = 64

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

# A provider identifier is either absent or a valid identifier. It is never
# an empty string and never a malformed value.
_PROVIDER_PAYMENT_ID_CHECK = (
    "provider_payment_id IS NULL OR "
    "provider_payment_id ~ '^[A-Za-z0-9-]{1,64}$'"
)
_PROVIDER_REFUND_ID_CHECK = (
    "provider_refund_id IS NULL OR "
    "provider_refund_id ~ '^[A-Za-z0-9-]{1,64}$'"
)
# A state that means the provider confirmed the operation needs the
# identifier of that operation.
_PAYMENT_PROVIDER_ID_REQUIRED_CHECK = (
    "state NOT IN ('pending', 'waiting_for_capture', 'succeeded') OR "
    "provider_payment_id IS NOT NULL"
)
_REFUND_PROVIDER_ID_REQUIRED_CHECK = (
    "state NOT IN ('pending', 'succeeded') OR "
    "provider_refund_id IS NOT NULL"
)
# The return target is a server-owned path, never a full URL and never a
# user-provided destination.
_RETURN_TARGET_VERSION_CHECK = "return_target_version = 1"
_RETURN_TARGET_KIND_CHECK = (
    "return_target_kind IN ('event_registration_payment_return')"
)
# The return target is a server-owned path, never a full URL and never a
# user-provided destination. The path has to be a canonical internal path:
# exactly one leading slash, no empty segment, no trailing slash and only
# unreserved path characters. Everything that could leave the internal
# route space is refused: a network path reference, a backslash, a
# percent-encoded sequence, a control character, a query string, a
# fragment, a scheme separator and a traversal sequence.
_RETURN_TARGET_PATH_CHECK = (
    "char_length(return_target_path) BETWEEN 2 AND 512 AND "
    "return_target_path ~ '^/[A-Za-z0-9._~-]+(/[A-Za-z0-9._~-]+)*$' AND "
    "position('//' in return_target_path) = 0 AND "
    "position('..' in return_target_path) = 0 AND "
    "position('/.' in return_target_path) = 0 AND "
    "position('%' in return_target_path) = 0 AND "
    "position('?' in return_target_path) = 0 AND "
    "position('#' in return_target_path) = 0 AND "
    "position(':' in return_target_path) = 0 AND "
    "position(chr(92) in return_target_path) = 0 AND "
    "return_target_path !~ '[[:cntrl:]]' AND "
    "return_target_path !~ '[[:space:]]'"
)
_RETURN_URL_DIGEST_CHECK = "return_url_sha256 ~ '^[0-9a-f]{64}$'"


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
        CheckConstraint(
            "substring(operation_id::text, 20, 1) IN ('8', '9', 'a', 'b')",
            name="payment_attempts_operation_id_variant_check",
        ),
        CheckConstraint(
            _PROVIDER_PAYMENT_ID_CHECK,
            name="payment_attempts_provider_payment_id_format_check",
        ),
        CheckConstraint(
            _PAYMENT_PROVIDER_ID_REQUIRED_CHECK,
            name="payment_attempts_provider_payment_id_required_check",
        ),
        CheckConstraint(
            _RETURN_TARGET_VERSION_CHECK,
            name="payment_attempts_return_target_version_check",
        ),
        CheckConstraint(
            _RETURN_TARGET_KIND_CHECK,
            name="payment_attempts_return_target_kind_check",
        ),
        CheckConstraint(
            _RETURN_TARGET_PATH_CHECK,
            name="payment_attempts_return_target_path_check",
        ),
        CheckConstraint(
            _RETURN_URL_DIGEST_CHECK,
            name="payment_attempts_return_url_sha256_check",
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
        UniqueConstraint(
            "id",
            "provider",
            "merchant_id",
            "is_test_mode",
            name="payment_attempts_id_provider_merchant_mode_key",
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
    return_target_version: Mapped[int] = mapped_column(
        SmallInteger,
        nullable=False,
        server_default=text("1"),
    )
    return_target_kind: Mapped[str] = mapped_column(Text, nullable=False)
    return_target_path: Mapped[str] = mapped_column(Text, nullable=False)
    return_url_sha256: Mapped[str] = mapped_column(Text, nullable=False)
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
        ForeignKeyConstraint(
            ["payment_attempt_id", "provider", "merchant_id", "is_test_mode"],
            [
                "payment_attempts.id",
                "payment_attempts.provider",
                "payment_attempts.merchant_id",
                "payment_attempts.is_test_mode",
            ],
            name="payment_refund_operations_payment_attempt_scope_fkey",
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
            "btrim(provider) <> ''",
            name="payment_refund_operations_provider_not_empty",
        ),
        CheckConstraint(
            "btrim(merchant_id) <> ''",
            name="payment_refund_operations_merchant_id_not_empty",
        ),
        CheckConstraint(
            "btrim(idempotency_key) <> ''",
            name="payment_refund_operations_idempotency_key_not_empty",
        ),
        CheckConstraint(
            "idempotency_key ~ '^[0-9a-zA-Z+._-]{1,64}$'",
            name="payment_refund_operations_idempotency_key_format_check",
        ),
        CheckConstraint(
            _PROVIDER_REFUND_ID_CHECK,
            name="payment_refund_operations_provider_refund_id_format_check",
        ),
        CheckConstraint(
            _REFUND_PROVIDER_ID_REQUIRED_CHECK,
            name="payment_refund_operations_provider_refund_id_required_check",
        ),
        CheckConstraint(
            "substring(operation_id::text, 15, 1) = '5'",
            name="payment_refund_operations_operation_id_version_check",
        ),
        CheckConstraint(
            "substring(operation_id::text, 20, 1) IN ('8', '9', 'a', 'b')",
            name="payment_refund_operations_operation_id_variant_check",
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
        Index(
            "payment_refund_operations_provider_refund_identity_idx",
            "provider",
            "merchant_id",
            "is_test_mode",
            "provider_refund_id",
            unique=True,
            postgresql_where=text("provider_refund_id IS NOT NULL"),
        ),
    )

    id: Mapped[UUID] = uuid_pk()
    payment_attempt_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    provider: Mapped[str] = mapped_column(Text, nullable=False)
    merchant_id: Mapped[str] = mapped_column(Text, nullable=False)
    is_test_mode: Mapped[bool] = mapped_column(Boolean, nullable=False)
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
