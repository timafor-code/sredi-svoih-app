"""Add PostgreSQL-backed password-login rate-limit buckets.

Revision ID: 20261224160900
Revises: 20260928180000
Create Date: 2026-12-24 16:09:00.000000
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "20261224160900"
down_revision: str | Sequence[str] | None = "20260928180000"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "auth_login_rate_limit_buckets",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("scope", sa.Text(), nullable=False),
        sa.Column("bucket_key", sa.Text(), nullable=False),
        sa.Column("window_started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "attempt_count",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "btrim(scope) <> ''",
            name="auth_login_rate_limit_buckets_scope_not_empty",
        ),
        sa.CheckConstraint(
            "btrim(bucket_key) <> ''",
            name="auth_login_rate_limit_buckets_bucket_key_not_empty",
        ),
        sa.CheckConstraint(
            "attempt_count >= 0",
            name="auth_login_rate_limit_buckets_attempt_count_check",
        ),
        sa.CheckConstraint(
            "expires_at > window_started_at",
            name="auth_login_rate_limit_buckets_window_check",
        ),
        sa.PrimaryKeyConstraint("id", name="auth_login_rate_limit_buckets_pkey"),
        sa.UniqueConstraint(
            "scope",
            "bucket_key",
            name="auth_login_rate_limit_buckets_scope_bucket_key_key",
        ),
    )
    op.create_index(
        "auth_login_rate_limit_buckets_expires_at_idx",
        "auth_login_rate_limit_buckets",
        ["expires_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "auth_login_rate_limit_buckets_expires_at_idx",
        table_name="auth_login_rate_limit_buckets",
    )
    op.drop_table("auth_login_rate_limit_buckets")
