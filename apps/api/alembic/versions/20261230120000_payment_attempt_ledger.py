"""Add the isolated payment attempt and refund operation ledger.

The ledger is additive and inert. It records the minimum financial history
that is needed to reconstruct a provider request and to prove what happened
to a payment, and it protects that history from the deletion paths of the
account and the event.

No application write path exists yet: the tables stay empty until the
retention, erasure and restoration contracts are approved separately.

Financial contract
------------------
The database enforces the financial contract of the ledger itself:

* `succeeded` and `canceled` are terminal states. A terminal row never
  changes its state again, so a successful payment cannot be rewritten as
  canceled and a canceled operation cannot be resurrected.
* A provider identifier may be bound once, from nothing to a valid
  identifier, and is frozen afterwards. A state that means the provider
  confirmed the operation carries the identifier.
* A provider refund identifier is unique inside one merchant and one
  provider mode and stays unique after the refund operation is canceled.
  The scope columns of a refund operation are pinned to the scope of its
  parent payment attempt by a composite foreign key.
* The inputs of the original request are frozen, including the versioned
  return target that describes where the provider has to send the customer
  back to. The ledger stores a server-owned path and a digest of the exact
  return URL, never a confirmation URL, a token, a user-provided redirect
  destination or a raw provider payload.
* The stored return path is a canonical internal path: exactly one leading
  slash, no empty segment, no trailing slash and only unreserved path
  characters. A network path reference, a backslash, a percent-encoded
  sequence, a control character, a query string, a fragment, a scheme
  separator and a traversal sequence are refused, so the path can never
  point outside the internal route space.

Reversibility
-------------
This revision is reversible only while the ledger is empty. The downgrade
takes an exclusive lock on both ledger tables, refuses to run when either
table holds a record, and never deletes or truncates a financial record.
A refused downgrade leaves the schema, the migration revision and the
existing rows untouched.

Activation invariants
---------------------
The database proves that an operation identity is a UUID version 5. It
cannot prove that the identity was derived from the idempotency key of the
same row, because that derivation would need a PostgreSQL extension that
this ledger does not depend on. The derivation, the cancellation of a
submitted operation after an authoritative provider verification, the
fail-closed reconstruction of the original request, the validation of the
trusted origin of the return URL and the verification of the exact return
URL against the stored digest are obligations of the future write service.

Revision ID: 20261230120000
Revises: 20261228120000
Create Date: 2026-12-30 12:00:00.000000
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "20261230120000"
down_revision: str | Sequence[str] | None = "20261228120000"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_AMOUNT_CHECK = "amount_kopecks > 0 AND amount_kopecks <= 1000000000000"
_CURRENCY_CHECK = "currency = 'RUB'"
_PAYMENT_STATE_CHECK = (
    "state IN ('created', 'submitting', 'unknown', 'pending', "
    "'waiting_for_capture', 'succeeded', 'canceled')"
)
_REFUND_STATE_CHECK = (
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
_IDEMPOTENCY_KEY_FORMAT_CHECK = "idempotency_key ~ '^[0-9a-zA-Z+._-]{1,64}$'"
_OPERATION_ID_VERSION_CHECK = "substring(operation_id::text, 15, 1) = '5'"
_OPERATION_ID_VARIANT_CHECK = (
    "substring(operation_id::text, 20, 1) IN ('8', '9', 'a', 'b')"
)
_PROVIDER_PAYMENT_ID_CHECK = (
    "provider_payment_id IS NULL OR "
    "provider_payment_id ~ '^[A-Za-z0-9-]{1,64}$'"
)
_PROVIDER_REFUND_ID_CHECK = (
    "provider_refund_id IS NULL OR "
    "provider_refund_id ~ '^[A-Za-z0-9-]{1,64}$'"
)
_PAYMENT_PROVIDER_ID_REQUIRED_CHECK = (
    "state NOT IN ('pending', 'waiting_for_capture', 'succeeded') OR "
    "provider_payment_id IS NOT NULL"
)
_REFUND_PROVIDER_ID_REQUIRED_CHECK = (
    "state NOT IN ('pending', 'succeeded') OR "
    "provider_refund_id IS NOT NULL"
)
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

#: The message of the refusal of a downgrade that would destroy a financial
#: record.
DOWNGRADE_REFUSAL_MESSAGE = (
    "the payment attempt ledger is not empty, so the downgrade is refused "
    "to protect the financial history"
)


def _assert_ledger_is_empty() -> None:
    """Refuse the downgrade while the ledger holds a financial record.

    The lock is taken before the emptiness is checked, so a concurrent
    insert cannot slip a row into the ledger between the check and the
    drop of the tables.
    """
    op.execute(
        "LOCK TABLE payment_attempts, payment_refund_operations "
        "IN ACCESS EXCLUSIVE MODE"
    )
    ledger_rows = op.get_bind().execute(
        sa.text(
            "SELECT (SELECT count(*) FROM payment_attempts) "
            "+ (SELECT count(*) FROM payment_refund_operations) AS ledger_rows"
        )
    ).scalar()
    if ledger_rows:
        raise RuntimeError(DOWNGRADE_REFUSAL_MESSAGE)


def upgrade() -> None:
    op.create_table(
        "payment_attempts",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            nullable=False,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column(
            "registration_id",
            postgresql.UUID(as_uuid=True),
            nullable=False,
        ),
        sa.Column("provider", sa.Text(), nullable=False),
        sa.Column("merchant_id", sa.Text(), nullable=False),
        sa.Column("is_test_mode", sa.Boolean(), nullable=False),
        sa.Column("operation_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("idempotency_key", sa.Text(), nullable=False),
        sa.Column("provider_payment_id", sa.Text(), nullable=True),
        sa.Column("amount_kopecks", sa.BigInteger(), nullable=False),
        sa.Column("currency", sa.Text(), nullable=False),
        sa.Column("state", sa.Text(), nullable=False),
        sa.Column(
            "first_submitted_at",
            sa.DateTime(timezone=True),
            nullable=True,
        ),
        sa.Column(
            "idempotency_deadline_at",
            sa.DateTime(timezone=True),
            nullable=True,
        ),
        sa.Column(
            "return_target_version",
            sa.SmallInteger(),
            nullable=False,
            server_default=sa.text("1"),
        ),
        sa.Column("return_target_kind", sa.Text(), nullable=False),
        sa.Column("return_target_path", sa.Text(), nullable=False),
        sa.Column("return_url_sha256", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            _AMOUNT_CHECK,
            name="payment_attempts_amount_check",
        ),
        sa.CheckConstraint(
            _CURRENCY_CHECK,
            name="payment_attempts_currency_check",
        ),
        sa.CheckConstraint(
            _PAYMENT_STATE_CHECK,
            name="payment_attempts_state_check",
        ),
        sa.CheckConstraint(
            _PAYMENT_STATE_SUBMISSION_CHECK,
            name="payment_attempts_state_submission_check",
        ),
        sa.CheckConstraint(
            _IDEMPOTENCY_WINDOW_CHECK,
            name="payment_attempts_idempotency_window_check",
        ),
        sa.CheckConstraint(
            "btrim(provider) <> ''",
            name="payment_attempts_provider_not_empty",
        ),
        sa.CheckConstraint(
            "btrim(merchant_id) <> ''",
            name="payment_attempts_merchant_id_not_empty",
        ),
        sa.CheckConstraint(
            "btrim(idempotency_key) <> ''",
            name="payment_attempts_idempotency_key_not_empty",
        ),
        sa.CheckConstraint(
            _IDEMPOTENCY_KEY_FORMAT_CHECK,
            name="payment_attempts_idempotency_key_format_check",
        ),
        sa.CheckConstraint(
            _OPERATION_ID_VERSION_CHECK,
            name="payment_attempts_operation_id_version_check",
        ),
        sa.CheckConstraint(
            _OPERATION_ID_VARIANT_CHECK,
            name="payment_attempts_operation_id_variant_check",
        ),
        sa.CheckConstraint(
            _PROVIDER_PAYMENT_ID_CHECK,
            name="payment_attempts_provider_payment_id_format_check",
        ),
        sa.CheckConstraint(
            _PAYMENT_PROVIDER_ID_REQUIRED_CHECK,
            name="payment_attempts_provider_payment_id_required_check",
        ),
        sa.CheckConstraint(
            _RETURN_TARGET_VERSION_CHECK,
            name="payment_attempts_return_target_version_check",
        ),
        sa.CheckConstraint(
            _RETURN_TARGET_KIND_CHECK,
            name="payment_attempts_return_target_kind_check",
        ),
        sa.CheckConstraint(
            _RETURN_TARGET_PATH_CHECK,
            name="payment_attempts_return_target_path_check",
        ),
        sa.CheckConstraint(
            _RETURN_URL_DIGEST_CHECK,
            name="payment_attempts_return_url_sha256_check",
        ),
        sa.ForeignKeyConstraint(
            ["registration_id"],
            ["event_registrations.id"],
            name="payment_attempts_registration_id_fkey",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name="payment_attempts_pkey"),
        sa.UniqueConstraint(
            "operation_id",
            name="payment_attempts_operation_id_key",
        ),
        sa.UniqueConstraint(
            "idempotency_key",
            name="payment_attempts_idempotency_key_key",
        ),
        sa.UniqueConstraint(
            "id",
            "amount_kopecks",
            "currency",
            name="payment_attempts_id_amount_currency_key",
        ),
        sa.UniqueConstraint(
            "id",
            "provider",
            "merchant_id",
            "is_test_mode",
            name="payment_attempts_id_provider_merchant_mode_key",
        ),
    )
    op.create_index(
        "payment_attempts_registration_id_idx",
        "payment_attempts",
        ["registration_id"],
    )
    op.create_index(
        "payment_attempts_state_idx",
        "payment_attempts",
        ["state"],
    )
    op.create_index(
        "payment_attempts_registration_active_idx",
        "payment_attempts",
        ["registration_id"],
        unique=True,
        postgresql_where=sa.text("state <> 'canceled'"),
    )
    op.create_index(
        "payment_attempts_provider_payment_identity_idx",
        "payment_attempts",
        ["provider", "merchant_id", "is_test_mode", "provider_payment_id"],
        unique=True,
        postgresql_where=sa.text("provider_payment_id IS NOT NULL"),
    )

    op.create_table(
        "payment_refund_operations",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            nullable=False,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column(
            "payment_attempt_id",
            postgresql.UUID(as_uuid=True),
            nullable=False,
        ),
        sa.Column("provider", sa.Text(), nullable=False),
        sa.Column("merchant_id", sa.Text(), nullable=False),
        sa.Column("is_test_mode", sa.Boolean(), nullable=False),
        sa.Column("operation_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("idempotency_key", sa.Text(), nullable=False),
        sa.Column("provider_refund_id", sa.Text(), nullable=True),
        sa.Column("amount_kopecks", sa.BigInteger(), nullable=False),
        sa.Column("currency", sa.Text(), nullable=False),
        sa.Column("state", sa.Text(), nullable=False),
        sa.Column(
            "first_submitted_at",
            sa.DateTime(timezone=True),
            nullable=True,
        ),
        sa.Column(
            "idempotency_deadline_at",
            sa.DateTime(timezone=True),
            nullable=True,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            _AMOUNT_CHECK,
            name="payment_refund_operations_amount_check",
        ),
        sa.CheckConstraint(
            _CURRENCY_CHECK,
            name="payment_refund_operations_currency_check",
        ),
        sa.CheckConstraint(
            _REFUND_STATE_CHECK,
            name="payment_refund_operations_state_check",
        ),
        sa.CheckConstraint(
            _REFUND_STATE_SUBMISSION_CHECK,
            name="payment_refund_operations_state_submission_check",
        ),
        sa.CheckConstraint(
            _IDEMPOTENCY_WINDOW_CHECK,
            name="payment_refund_operations_idempotency_window_check",
        ),
        sa.CheckConstraint(
            "btrim(provider) <> ''",
            name="payment_refund_operations_provider_not_empty",
        ),
        sa.CheckConstraint(
            "btrim(merchant_id) <> ''",
            name="payment_refund_operations_merchant_id_not_empty",
        ),
        sa.CheckConstraint(
            "btrim(idempotency_key) <> ''",
            name="payment_refund_operations_idempotency_key_not_empty",
        ),
        sa.CheckConstraint(
            _IDEMPOTENCY_KEY_FORMAT_CHECK,
            name="payment_refund_operations_idempotency_key_format_check",
        ),
        sa.CheckConstraint(
            _PROVIDER_REFUND_ID_CHECK,
            name="payment_refund_operations_provider_refund_id_format_check",
        ),
        sa.CheckConstraint(
            _REFUND_PROVIDER_ID_REQUIRED_CHECK,
            name="payment_refund_operations_provider_refund_id_required_check",
        ),
        sa.CheckConstraint(
            "substring(operation_id::text, 15, 1) = '5'",
            name="payment_refund_operations_operation_id_version_check",
        ),
        sa.CheckConstraint(
            "substring(operation_id::text, 20, 1) IN ('8', '9', 'a', 'b')",
            name="payment_refund_operations_operation_id_variant_check",
        ),
        sa.ForeignKeyConstraint(
            ["payment_attempt_id", "amount_kopecks", "currency"],
            [
                "payment_attempts.id",
                "payment_attempts.amount_kopecks",
                "payment_attempts.currency",
            ],
            name="payment_refund_operations_payment_attempt_fkey",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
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
        sa.PrimaryKeyConstraint("id", name="payment_refund_operations_pkey"),
        sa.UniqueConstraint(
            "operation_id",
            name="payment_refund_operations_operation_id_key",
        ),
        sa.UniqueConstraint(
            "idempotency_key",
            name="payment_refund_operations_idempotency_key_key",
        ),
    )
    op.create_index(
        "payment_refund_operations_payment_attempt_id_idx",
        "payment_refund_operations",
        ["payment_attempt_id"],
    )
    op.create_index(
        "payment_refund_operations_state_idx",
        "payment_refund_operations",
        ["state"],
    )
    op.create_index(
        "payment_refund_operations_payment_attempt_active_idx",
        "payment_refund_operations",
        ["payment_attempt_id"],
        unique=True,
        postgresql_where=sa.text("state <> 'canceled'"),
    )
    op.create_index(
        "payment_refund_operations_provider_refund_identity_idx",
        "payment_refund_operations",
        ["provider", "merchant_id", "is_test_mode", "provider_refund_id"],
        unique=True,
        postgresql_where=sa.text("provider_refund_id IS NOT NULL"),
    )

    op.execute(
        """
        CREATE FUNCTION protect_payment_attempt_immutable_identity()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
          IF NEW.id IS DISTINCT FROM OLD.id
             OR NEW.registration_id IS DISTINCT FROM OLD.registration_id
             OR NEW.provider IS DISTINCT FROM OLD.provider
             OR NEW.merchant_id IS DISTINCT FROM OLD.merchant_id
             OR NEW.is_test_mode IS DISTINCT FROM OLD.is_test_mode
             OR NEW.operation_id IS DISTINCT FROM OLD.operation_id
             OR NEW.idempotency_key IS DISTINCT FROM OLD.idempotency_key
             OR NEW.amount_kopecks IS DISTINCT FROM OLD.amount_kopecks
             OR NEW.currency IS DISTINCT FROM OLD.currency
             OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
            RAISE EXCEPTION 'the payment attempt identity and its request inputs are immutable'
              USING ERRCODE = '23514';
          END IF;

          IF NEW.return_target_version IS DISTINCT FROM OLD.return_target_version
             OR NEW.return_target_kind IS DISTINCT FROM OLD.return_target_kind
             OR NEW.return_target_path IS DISTINCT FROM OLD.return_target_path
             OR NEW.return_url_sha256 IS DISTINCT FROM OLD.return_url_sha256 THEN
            RAISE EXCEPTION 'the return target of the original request is immutable'
              USING ERRCODE = '23514';
          END IF;

          IF OLD.provider_payment_id IS NOT NULL
             AND NEW.provider_payment_id IS DISTINCT FROM OLD.provider_payment_id THEN
            RAISE EXCEPTION 'the provider payment identity is bound once and cannot be changed'
              USING ERRCODE = '23514';
          END IF;

          IF OLD.first_submitted_at IS NOT NULL
             AND NEW.first_submitted_at IS DISTINCT FROM OLD.first_submitted_at THEN
            RAISE EXCEPTION 'the first submission timestamp is immutable'
              USING ERRCODE = '23514';
          END IF;

          IF OLD.idempotency_deadline_at IS NOT NULL
             AND NEW.idempotency_deadline_at IS DISTINCT FROM OLD.idempotency_deadline_at THEN
            RAISE EXCEPTION 'the idempotency deadline is immutable'
              USING ERRCODE = '23514';
          END IF;

          NEW.updated_at := now();
          RETURN NEW;
        END;
        $$
        """,
    )
    op.execute(
        """
        CREATE TRIGGER payment_attempts_immutable_identity_trigger
        BEFORE UPDATE ON payment_attempts
        FOR EACH ROW EXECUTE FUNCTION protect_payment_attempt_immutable_identity()
        """,
    )
    op.execute(
        """
        CREATE FUNCTION protect_payment_attempt_state_transition()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
          transition_allowed boolean;
        BEGIN
          IF NEW.state IS DISTINCT FROM OLD.state THEN
            IF OLD.state IN ('succeeded', 'canceled') THEN
              RAISE EXCEPTION 'the payment attempt state % is terminal and cannot change', OLD.state
                USING ERRCODE = '23514';
            END IF;

            transition_allowed := CASE OLD.state
              WHEN 'created'
                THEN NEW.state IN ('submitting', 'canceled')
              WHEN 'submitting'
                THEN NEW.state IN ('unknown', 'pending', 'waiting_for_capture',
                                   'succeeded', 'canceled')
              WHEN 'unknown'
                THEN NEW.state IN ('pending', 'waiting_for_capture',
                                   'succeeded', 'canceled')
              WHEN 'pending'
                THEN NEW.state IN ('waiting_for_capture', 'succeeded', 'canceled')
              WHEN 'waiting_for_capture'
                THEN NEW.state IN ('succeeded', 'canceled')
              ELSE false
            END;

            IF NOT transition_allowed THEN
              RAISE EXCEPTION 'the payment attempt cannot move from state % to %', OLD.state, NEW.state
                USING ERRCODE = '23514';
            END IF;
          END IF;

          RETURN NEW;
        END;
        $$
        """,
    )
    op.execute(
        """
        CREATE TRIGGER payment_attempts_state_transition_trigger
        BEFORE UPDATE ON payment_attempts
        FOR EACH ROW EXECUTE FUNCTION protect_payment_attempt_state_transition()
        """,
    )
    op.execute(
        """
        CREATE FUNCTION protect_payment_refund_operation_immutable_identity()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
          parent_state text;
        BEGIN
          IF TG_OP = 'INSERT' THEN
            SELECT state INTO parent_state
              FROM payment_attempts WHERE id = NEW.payment_attempt_id;
            IF parent_state IS DISTINCT FROM 'succeeded' THEN
              RAISE EXCEPTION 'a refund operation requires a successful payment attempt'
                USING ERRCODE = '23514';
            END IF;
            NEW.updated_at := now();
            RETURN NEW;
          END IF;

          IF NEW.id IS DISTINCT FROM OLD.id
             OR NEW.payment_attempt_id IS DISTINCT FROM OLD.payment_attempt_id
             OR NEW.provider IS DISTINCT FROM OLD.provider
             OR NEW.merchant_id IS DISTINCT FROM OLD.merchant_id
             OR NEW.is_test_mode IS DISTINCT FROM OLD.is_test_mode
             OR NEW.operation_id IS DISTINCT FROM OLD.operation_id
             OR NEW.idempotency_key IS DISTINCT FROM OLD.idempotency_key
             OR NEW.amount_kopecks IS DISTINCT FROM OLD.amount_kopecks
             OR NEW.currency IS DISTINCT FROM OLD.currency
             OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
            RAISE EXCEPTION 'the refund operation identity and its request inputs are immutable'
              USING ERRCODE = '23514';
          END IF;

          IF OLD.provider_refund_id IS NOT NULL
             AND NEW.provider_refund_id IS DISTINCT FROM OLD.provider_refund_id THEN
            RAISE EXCEPTION 'the provider refund identity is bound once and cannot be changed'
              USING ERRCODE = '23514';
          END IF;

          IF OLD.first_submitted_at IS NOT NULL
             AND NEW.first_submitted_at IS DISTINCT FROM OLD.first_submitted_at THEN
            RAISE EXCEPTION 'the first submission timestamp is immutable'
              USING ERRCODE = '23514';
          END IF;

          IF OLD.idempotency_deadline_at IS NOT NULL
             AND NEW.idempotency_deadline_at IS DISTINCT FROM OLD.idempotency_deadline_at THEN
            RAISE EXCEPTION 'the idempotency deadline is immutable'
              USING ERRCODE = '23514';
          END IF;

          IF NEW.state = 'succeeded' THEN
            SELECT state INTO parent_state
              FROM payment_attempts WHERE id = NEW.payment_attempt_id;
            IF parent_state IS DISTINCT FROM 'succeeded' THEN
              RAISE EXCEPTION 'a successful refund operation requires a successful payment attempt'
                USING ERRCODE = '23514';
            END IF;
          END IF;

          NEW.updated_at := now();
          RETURN NEW;
        END;
        $$
        """,
    )
    op.execute(
        """
        CREATE TRIGGER payment_refund_operations_immutable_identity_trigger
        BEFORE INSERT OR UPDATE ON payment_refund_operations
        FOR EACH ROW EXECUTE FUNCTION protect_payment_refund_operation_immutable_identity()
        """,
    )
    op.execute(
        """
        CREATE FUNCTION protect_payment_refund_operation_state_transition()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
          transition_allowed boolean;
        BEGIN
          IF NEW.state IS DISTINCT FROM OLD.state THEN
            IF OLD.state IN ('succeeded', 'canceled') THEN
              RAISE EXCEPTION 'the refund operation state % is terminal and cannot change', OLD.state
                USING ERRCODE = '23514';
            END IF;

            transition_allowed := CASE OLD.state
              WHEN 'created'
                THEN NEW.state IN ('submitting', 'canceled')
              WHEN 'submitting'
                THEN NEW.state IN ('unknown', 'pending', 'succeeded', 'canceled')
              WHEN 'unknown'
                THEN NEW.state IN ('pending', 'succeeded', 'canceled')
              WHEN 'pending'
                THEN NEW.state IN ('succeeded', 'canceled')
              ELSE false
            END;

            IF NOT transition_allowed THEN
              RAISE EXCEPTION 'the refund operation cannot move from state % to %', OLD.state, NEW.state
                USING ERRCODE = '23514';
            END IF;
          END IF;

          RETURN NEW;
        END;
        $$
        """,
    )
    op.execute(
        """
        CREATE TRIGGER payment_refund_operations_state_transition_trigger
        BEFORE UPDATE ON payment_refund_operations
        FOR EACH ROW EXECUTE FUNCTION protect_payment_refund_operation_state_transition()
        """,
    )


def downgrade() -> None:
    _assert_ledger_is_empty()

    op.execute(
        "DROP TRIGGER payment_refund_operations_state_transition_trigger "
        "ON payment_refund_operations",
    )
    op.execute(
        "DROP FUNCTION protect_payment_refund_operation_state_transition()",
    )
    op.execute(
        "DROP TRIGGER payment_refund_operations_immutable_identity_trigger "
        "ON payment_refund_operations",
    )
    op.execute(
        "DROP FUNCTION protect_payment_refund_operation_immutable_identity()",
    )
    op.execute(
        "DROP TRIGGER payment_attempts_state_transition_trigger "
        "ON payment_attempts",
    )
    op.execute(
        "DROP FUNCTION protect_payment_attempt_state_transition()",
    )
    op.execute(
        "DROP TRIGGER payment_attempts_immutable_identity_trigger "
        "ON payment_attempts",
    )
    op.execute(
        "DROP FUNCTION protect_payment_attempt_immutable_identity()",
    )
    op.drop_index(
        "payment_refund_operations_provider_refund_identity_idx",
        table_name="payment_refund_operations",
    )
    op.drop_index(
        "payment_refund_operations_payment_attempt_active_idx",
        table_name="payment_refund_operations",
    )
    op.drop_index(
        "payment_refund_operations_state_idx",
        table_name="payment_refund_operations",
    )
    op.drop_index(
        "payment_refund_operations_payment_attempt_id_idx",
        table_name="payment_refund_operations",
    )
    op.drop_table("payment_refund_operations")
    op.drop_index(
        "payment_attempts_provider_payment_identity_idx",
        table_name="payment_attempts",
    )
    op.drop_index(
        "payment_attempts_registration_active_idx",
        table_name="payment_attempts",
    )
    op.drop_index(
        "payment_attempts_state_idx",
        table_name="payment_attempts",
    )
    op.drop_index(
        "payment_attempts_registration_id_idx",
        table_name="payment_attempts",
    )
    op.drop_table("payment_attempts")
