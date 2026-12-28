"""Add PostgreSQL-backed shared rate-limit attempt rows.

The rows replace the process-local sliding-window limiter. One row is one
admitted attempt, so the window keeps sliding exactly as the in-memory
limiter did, and the counters survive an API restart.

Revision ID: 20261228120000
Revises: 20261224160900
Create Date: 2026-12-28 12:00:00.000000
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "20261228120000"
down_revision: str | Sequence[str] | None = "20261224160900"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "rate_limit_attempts",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("scope", sa.Text(), nullable=False),
        sa.Column("bucket_key", sa.Text(), nullable=False),
        sa.Column("attempted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "btrim(scope) <> ''",
            name="rate_limit_attempts_scope_not_empty",
        ),
        sa.CheckConstraint(
            "btrim(bucket_key) <> ''",
            name="rate_limit_attempts_bucket_key_not_empty",
        ),
        sa.CheckConstraint(
            "expires_at > attempted_at",
            name="rate_limit_attempts_window_check",
        ),
        sa.PrimaryKeyConstraint("id", name="rate_limit_attempts_pkey"),
    )
    op.create_index(
        "rate_limit_attempts_scope_bucket_key_attempted_at_idx",
        "rate_limit_attempts",
        ["scope", "bucket_key", "attempted_at"],
    )
    op.create_index(
        "rate_limit_attempts_expires_at_idx",
        "rate_limit_attempts",
        ["expires_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "rate_limit_attempts_expires_at_idx",
        table_name="rate_limit_attempts",
    )
    op.drop_index(
        "rate_limit_attempts_scope_bucket_key_attempted_at_idx",
        table_name="rate_limit_attempts",
    )
    op.drop_table("rate_limit_attempts")
