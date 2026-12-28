from __future__ import annotations

from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.models.base import Base
from app.db.models.core import timestamptz_now, uuid_pk


class AuthSession(Base):
    __tablename__ = "auth_sessions"
    __table_args__ = (
        CheckConstraint(
            "btrim(refresh_token_hash) <> ''",
            name="auth_sessions_refresh_token_hash_not_empty",
        ),
        CheckConstraint(
            "expires_at > created_at",
            name="auth_sessions_expires_after_created_check",
        ),
        CheckConstraint(
            "revoked_at IS NULL OR revoked_at >= created_at",
            name="auth_sessions_revoked_after_created_check",
        ),
        UniqueConstraint("refresh_token_hash", name="auth_sessions_refresh_token_hash_key"),
        Index("auth_sessions_user_id_idx", "user_id"),
        Index("auth_sessions_expires_at_idx", "expires_at"),
        Index("auth_sessions_revoked_at_idx", "revoked_at"),
    )

    id: Mapped[UUID] = uuid_pk()
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("app_users.id", ondelete="CASCADE"),
        nullable=False,
    )
    refresh_token_hash: Mapped[str] = mapped_column(Text, nullable=False)
    device_name: Mapped[str | None] = mapped_column(Text)
    user_agent_hash: Mapped[str | None] = mapped_column(Text)
    ip_hash: Mapped[str | None] = mapped_column(Text)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = timestamptz_now()
    updated_at: Mapped[datetime] = timestamptz_now()


class AuthEmailVerificationCode(Base):
    __tablename__ = "auth_email_verification_codes"
    __table_args__ = (
        CheckConstraint(
            "btrim(code_hash) <> ''",
            name="auth_email_verification_codes_code_hash_not_empty",
        ),
        CheckConstraint(
            "expires_at > created_at",
            name="auth_email_verification_codes_expires_after_created_check",
        ),
        CheckConstraint(
            "consumed_at IS NULL OR consumed_at >= created_at",
            name="auth_email_verification_codes_consumed_after_created_check",
        ),
        CheckConstraint(
            "attempt_count >= 0",
            name="auth_email_verification_codes_attempt_count_check",
        ),
        Index("auth_email_verification_codes_user_id_idx", "user_id"),
        Index("auth_email_verification_codes_expires_at_idx", "expires_at"),
        Index("auth_email_verification_codes_consumed_at_idx", "consumed_at"),
    )

    id: Mapped[UUID] = uuid_pk()
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("app_users.id", ondelete="CASCADE"),
        nullable=False,
    )
    code_hash: Mapped[str] = mapped_column(Text, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempt_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        server_default="0",
    )
    created_at: Mapped[datetime] = timestamptz_now()
    updated_at: Mapped[datetime] = timestamptz_now()


class PasswordResetCode(Base):
    __tablename__ = "password_reset_codes"
    __table_args__ = (
        CheckConstraint(
            "btrim(code_hash) <> ''",
            name="password_reset_codes_code_hash_not_empty",
        ),
        CheckConstraint(
            "expires_at > created_at",
            name="password_reset_codes_expires_after_created_check",
        ),
        CheckConstraint(
            "consumed_at IS NULL OR consumed_at >= created_at",
            name="password_reset_codes_consumed_after_created_check",
        ),
        CheckConstraint(
            "attempt_count >= 0",
            name="password_reset_codes_attempt_count_check",
        ),
        Index("password_reset_codes_user_id_idx", "user_id"),
        Index("password_reset_codes_expires_at_idx", "expires_at"),
        Index("password_reset_codes_consumed_at_idx", "consumed_at"),
    )

    id: Mapped[UUID] = uuid_pk()
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("app_users.id", ondelete="CASCADE"),
        nullable=False,
    )
    code_hash: Mapped[str] = mapped_column(Text, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempt_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        server_default="0",
    )
    created_at: Mapped[datetime] = timestamptz_now()
    updated_at: Mapped[datetime] = timestamptz_now()


class AuthSetPasswordCode(Base):
    __tablename__ = "auth_set_password_codes"
    __table_args__ = (
        CheckConstraint(
            "btrim(code_hash) <> ''",
            name="auth_set_password_codes_code_hash_not_empty",
        ),
        CheckConstraint(
            "expires_at > created_at",
            name="auth_set_password_codes_expires_after_created_check",
        ),
        CheckConstraint(
            "consumed_at IS NULL OR consumed_at >= created_at",
            name="auth_set_password_codes_consumed_after_created_check",
        ),
        CheckConstraint(
            "attempt_count >= 0",
            name="auth_set_password_codes_attempt_count_check",
        ),
        Index("auth_set_password_codes_user_id_idx", "user_id"),
        Index("auth_set_password_codes_code_hash_idx", "code_hash"),
        Index("auth_set_password_codes_expires_at_idx", "expires_at"),
        Index("auth_set_password_codes_consumed_at_idx", "consumed_at"),
    )

    id: Mapped[UUID] = uuid_pk()
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("app_users.id", ondelete="CASCADE"),
        nullable=False,
    )
    code_hash: Mapped[str] = mapped_column(Text, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempt_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        server_default="0",
    )
    created_at: Mapped[datetime] = timestamptz_now()
    updated_at: Mapped[datetime] = timestamptz_now()


class WebRegistrationVerificationCode(Base):
    __tablename__ = "web_registration_verification_codes"
    __table_args__ = (
        CheckConstraint(
            "btrim(code_hash) <> ''",
            name="web_registration_verification_codes_hash_not_empty",
        ),
        CheckConstraint(
            "attempt_count >= 0",
            name="web_registration_verification_codes_attempt_count_check",
        ),
        CheckConstraint(
            "expires_at > created_at",
            name="web_registration_verification_codes_expiry_check",
        ),
        CheckConstraint(
            "consumed_at IS NULL OR consumed_at >= created_at",
            name="web_registration_verification_codes_consumed_check",
        ),
        UniqueConstraint(
            "registration_intent_id",
            "code_hash",
            name="web_registration_verification_codes_intent_code_hash_key",
        ),
        Index(
            "web_registration_verification_codes_intent_id_idx",
            "registration_intent_id",
        ),
        Index("web_registration_verification_codes_expires_at_idx", "expires_at"),
        Index("web_registration_verification_codes_consumed_at_idx", "consumed_at"),
    )

    id: Mapped[UUID] = uuid_pk()
    registration_intent_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("web_registration_intents.id", ondelete="CASCADE"),
        nullable=False,
    )
    code_hash: Mapped[str] = mapped_column(Text, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempt_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        server_default="0",
    )
    created_at: Mapped[datetime] = timestamptz_now()


class PrivacyAccessCode(Base):
    __tablename__ = "privacy_access_codes"
    __table_args__ = (
        CheckConstraint(
            "btrim(code_hash) <> ''",
            name="privacy_access_codes_code_hash_not_empty",
        ),
        CheckConstraint(
            "expires_at > created_at",
            name="privacy_access_codes_expires_after_created_check",
        ),
        CheckConstraint(
            "attempt_count >= 0",
            name="privacy_access_codes_attempt_count_check",
        ),
        CheckConstraint(
            "consumed_at IS NULL OR consumed_at >= created_at",
            name="privacy_access_codes_consumed_after_created_check",
        ),
        UniqueConstraint("code_hash", name="privacy_access_codes_code_hash_key"),
        Index("privacy_access_codes_user_id_idx", "user_id"),
        Index("privacy_access_codes_expires_at_idx", "expires_at"),
        Index(
            "privacy_access_codes_active_user_expires_idx",
            "user_id",
            "expires_at",
            postgresql_where=text("consumed_at IS NULL"),
        ),
    )

    id: Mapped[UUID] = uuid_pk()
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("app_users.id", ondelete="CASCADE"),
        nullable=False,
    )
    code_hash: Mapped[str] = mapped_column(Text, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempt_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        server_default="0",
    )
    created_at: Mapped[datetime] = timestamptz_now()
    updated_at: Mapped[datetime] = timestamptz_now()


class PrivacyAccessSession(Base):
    __tablename__ = "privacy_access_sessions"
    __table_args__ = (
        CheckConstraint(
            "btrim(token_hash) <> ''",
            name="privacy_access_sessions_token_hash_not_empty",
        ),
        CheckConstraint(
            "scope = 'privacy_self_service'",
            name="privacy_access_sessions_scope_check",
        ),
        CheckConstraint(
            "expires_at > created_at",
            name="privacy_access_sessions_expires_after_created_check",
        ),
        CheckConstraint(
            "revoked_at IS NULL OR revoked_at >= created_at",
            name="privacy_access_sessions_revoked_after_created_check",
        ),
        CheckConstraint(
            "last_used_at IS NULL OR last_used_at >= created_at",
            name="privacy_access_sessions_last_used_after_created_check",
        ),
        UniqueConstraint(
            "token_hash",
            name="privacy_access_sessions_token_hash_key",
        ),
        Index("privacy_access_sessions_user_id_idx", "user_id"),
        Index("privacy_access_sessions_expires_at_idx", "expires_at"),
        Index(
            "privacy_access_sessions_active_user_expires_idx",
            "user_id",
            "expires_at",
            postgresql_where=text("revoked_at IS NULL"),
        ),
    )

    id: Mapped[UUID] = uuid_pk()
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("app_users.id", ondelete="CASCADE"),
        nullable=False,
    )
    token_hash: Mapped[str] = mapped_column(Text, nullable=False)
    scope: Mapped[str] = mapped_column(Text, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = timestamptz_now()


class AuthLoginRateLimitBucket(Base):
    """Pseudonymous, expiring counters for password-login admission control.

    Rows never reference an account and never store raw email addresses, raw
    IP addresses, passwords or tokens: ``bucket_key`` holds a purpose-separated
    HMAC digest only. One row exists per ``(scope, bucket_key)``; an expired row
    is reset in place by the next admitted attempt, so a key never accumulates
    more than one bucket.
    """

    __tablename__ = "auth_login_rate_limit_buckets"
    __table_args__ = (
        CheckConstraint(
            "btrim(scope) <> ''",
            name="auth_login_rate_limit_buckets_scope_not_empty",
        ),
        CheckConstraint(
            "btrim(bucket_key) <> ''",
            name="auth_login_rate_limit_buckets_bucket_key_not_empty",
        ),
        CheckConstraint(
            "attempt_count >= 0",
            name="auth_login_rate_limit_buckets_attempt_count_check",
        ),
        CheckConstraint(
            "expires_at > window_started_at",
            name="auth_login_rate_limit_buckets_window_check",
        ),
        UniqueConstraint(
            "scope",
            "bucket_key",
            name="auth_login_rate_limit_buckets_scope_bucket_key_key",
        ),
        Index("auth_login_rate_limit_buckets_expires_at_idx", "expires_at"),
    )

    id: Mapped[UUID] = uuid_pk()
    scope: Mapped[str] = mapped_column(Text, nullable=False)
    bucket_key: Mapped[str] = mapped_column(Text, nullable=False)
    window_started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
    )
    attempt_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        server_default="0",
    )
    created_at: Mapped[datetime] = timestamptz_now()
    updated_at: Mapped[datetime] = timestamptz_now()


class RateLimitAttempt(Base):
    """Pseudonymous, expiring rows for the shared sliding rate-limit windows.

    One row is one admitted attempt, so the window can slide: an attempt
    counts while ``attempted_at`` is newer than the window cut-off. The rows
    never reference an account and never store raw email addresses, raw IP
    addresses, passwords or tokens: ``bucket_key`` holds a purpose-separated
    HMAC digest only.
    """

    __tablename__ = "rate_limit_attempts"
    __table_args__ = (
        CheckConstraint(
            "btrim(scope) <> ''",
            name="rate_limit_attempts_scope_not_empty",
        ),
        CheckConstraint(
            "btrim(bucket_key) <> ''",
            name="rate_limit_attempts_bucket_key_not_empty",
        ),
        CheckConstraint(
            "expires_at > attempted_at",
            name="rate_limit_attempts_window_check",
        ),
        Index(
            "rate_limit_attempts_scope_bucket_key_attempted_at_idx",
            "scope",
            "bucket_key",
            "attempted_at",
        ),
        Index("rate_limit_attempts_expires_at_idx", "expires_at"),
    )

    id: Mapped[UUID] = uuid_pk()
    scope: Mapped[str] = mapped_column(Text, nullable=False)
    bucket_key: Mapped[str] = mapped_column(Text, nullable=False)
    attempted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
    )
    created_at: Mapped[datetime] = timestamptz_now()
