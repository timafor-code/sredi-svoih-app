"""Add the isolated payment attempt and refund operation ledger.

The ledger is additive and inert. It records the minimum financial history
that is needed to reconstruct a provider request and to prove what happened
to a payment, and it protects that history from the deletion paths of the
account and the event.

No application write path exists yet: the tables stay empty until the
retention, erasure and restoration contracts are approved separately.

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
            "btrim(idempotency_key) <> ''",
            name="payment_refund_operations_idempotency_key_not_empty",
        ),
        sa.CheckConstraint(
            _IDEMPOTENCY_KEY_FORMAT_CHECK,
            name="payment_refund_operations_idempotency_key_format_check",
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
             OR NEW.operation_id IS DISTINCT FROM OLD.operation_id
             OR NEW.idempotency_key IS DISTINCT FROM OLD.idempotency_key
             OR NEW.amount_kopecks IS DISTINCT FROM OLD.amount_kopecks
             OR NEW.currency IS DISTINCT FROM OLD.currency
             OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
            RAISE EXCEPTION 'the refund operation identity and its request inputs are immutable'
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
        CREATE TRIGGER payment_refund_operations_immutable_identity_trigger
        BEFORE INSERT OR UPDATE ON payment_refund_operations
        FOR EACH ROW EXECUTE FUNCTION protect_payment_refund_operation_immutable_identity()
        """,
    )


def downgrade() -> None:
    op.execute(
        "DROP TRIGGER payment_refund_operations_immutable_identity_trigger "
        "ON payment_refund_operations",
    )
    op.execute(
        "DROP FUNCTION protect_payment_refund_operation_immutable_identity()",
    )
    op.execute(
        "DROP TRIGGER payment_attempts_immutable_identity_trigger "
        "ON payment_attempts",
    )
    op.execute(
        "DROP FUNCTION protect_payment_attempt_immutable_identity()",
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
