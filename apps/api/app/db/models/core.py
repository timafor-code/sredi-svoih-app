from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    LargeBinary,
    Numeric,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.models.base import Base


def uuid_pk():
    return mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )


def timestamptz_now():
    return mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )


class Community(Base):
    __tablename__ = "communities"
    __table_args__ = (
        Index(
            "communities_slug_key",
            "slug",
            unique=True,
            postgresql_where=text("slug IS NOT NULL"),
        ),
    )

    id: Mapped[UUID] = uuid_pk()
    name: Mapped[str] = mapped_column(Text, nullable=False)
    city: Mapped[str] = mapped_column(Text, nullable=False)
    slug: Mapped[str | None] = mapped_column(Text)
    country: Mapped[str | None] = mapped_column(Text, server_default=text("'RU'"))
    timezone: Mapped[str | None] = mapped_column(
        Text,
        server_default=text("'Europe/Moscow'"),
    )
    logo_url: Mapped[str | None] = mapped_column(Text)
    website_url: Mapped[str | None] = mapped_column(Text)
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        server_default=text("true"),
    )
    created_at: Mapped[datetime] = timestamptz_now()


class CommunityEventLocation(Base):
    __tablename__ = "community_event_locations"
    __table_args__ = (
        CheckConstraint(
            "btrim(title) <> ''",
            name="community_event_locations_title_not_empty_check",
        ),
        CheckConstraint(
            "btrim(address) <> ''",
            name="community_event_locations_address_not_empty_check",
        ),
        Index("community_event_locations_community_id_idx", "community_id"),
        Index(
            "community_event_locations_active_sort_idx",
            "community_id",
            "is_active",
            text("is_default DESC"),
            "sort_order",
            "title",
        ),
        Index(
            "community_event_locations_one_default_idx",
            "community_id",
            unique=True,
            postgresql_where=text("is_default"),
        ),
    )

    id: Mapped[UUID] = uuid_pk()
    community_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("communities.id", ondelete="CASCADE"),
        nullable=False,
    )
    title: Mapped[str] = mapped_column(Text, nullable=False)
    address: Mapped[str] = mapped_column(Text, nullable=False)
    is_default: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        server_default=text("false"),
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        server_default=text("true"),
    )
    sort_order: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        server_default=text("100"),
    )
    created_at: Mapped[datetime] = timestamptz_now()
    updated_at: Mapped[datetime] = timestamptz_now()


class AppUser(Base):
    __tablename__ = "app_users"
    __table_args__ = (
        UniqueConstraint("phone", name="app_users_phone_key"),
        CheckConstraint("btrim(status) <> ''", name="app_users_status_not_empty"),
        CheckConstraint(
            "auth_token_version >= 0",
            name="app_users_auth_token_version_nonnegative_check",
        ),
        CheckConstraint(
            "account_origin IN ('password_signup', 'invite', 'web_guest', 'migration', 'admin')",
            name="app_users_account_origin_check",
        ),
        CheckConstraint(
            "claim_state IN ('unclaimed', 'claimed', 'legacy_external')",
            name="app_users_claim_state_check",
        ),
        Index(
            "app_users_email_lower_key",
            text("lower(email)"),
            unique=True,
            postgresql_where=text("email IS NOT NULL"),
        ),
    )

    id: Mapped[UUID] = uuid_pk()
    email: Mapped[str | None] = mapped_column(Text)
    phone: Mapped[str | None] = mapped_column(Text)
    password_hash: Mapped[str | None] = mapped_column(Text)
    account_origin: Mapped[str] = mapped_column(Text, nullable=False)
    claim_state: Mapped[str] = mapped_column(Text, nullable=False)
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deletion_requested_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
    )
    erased_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        server_default=text("'active'"),
    )
    auth_token_version: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        server_default=text("0"),
    )
    email_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    phone_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = timestamptz_now()
    updated_at: Mapped[datetime] = timestamptz_now()


class Profile(Base):
    __tablename__ = "profiles"
    __table_args__ = (
        UniqueConstraint("user_id", name="profiles_user_id_key"),
        CheckConstraint(
            "tribe_status IS NULL OR tribe_status IN ('kohen', 'levi', 'israel')",
            name="profiles_tribe_status_check",
        ),
        CheckConstraint(
            (
                "marital_status IS NULL OR marital_status IN "
                "('single', 'married', 'divorced', 'widowed', 'other')"
            ),
            name="profiles_marital_status_check",
        ),
        CheckConstraint(
            "about IS NULL OR char_length(about) <= 200",
            name="profiles_about_length_check",
        ),
        CheckConstraint(
            "profile_visibility IN ('rabbi_only', 'members', 'public')",
            name="profiles_profile_visibility_check",
        ),
        CheckConstraint(
            "birthday_visibility IN ('rabbi_only', 'members', 'public')",
            name="profiles_birthday_visibility_check",
        ),
        CheckConstraint(
            "phone_visibility IN ('rabbi_only', 'members', 'public')",
            name="profiles_phone_visibility_check",
        ),
        CheckConstraint(
            "birth_time_context IN ('before_sunset', 'after_sunset', 'unknown')",
            name="profiles_birth_time_context_check",
        ),
        Index("profiles_user_id_idx", "user_id"),
        Index("profiles_community_id_idx", "community_id"),
        Index("profiles_avatar_id_idx", "avatar_id"),
    )

    id: Mapped[UUID] = uuid_pk()
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("app_users.id", ondelete="CASCADE"),
        nullable=False,
    )
    community_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("communities.id", ondelete="SET NULL"),
    )
    full_name: Mapped[str | None] = mapped_column(Text)
    hebrew_name: Mapped[str | None] = mapped_column(Text)
    display_name: Mapped[str | None] = mapped_column(Text)
    first_name: Mapped[str | None] = mapped_column(Text)
    last_name: Mapped[str | None] = mapped_column(Text)
    phone: Mapped[str | None] = mapped_column(Text)
    email: Mapped[str | None] = mapped_column(Text)
    avatar_url: Mapped[str | None] = mapped_column(Text)
    avatar_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("profile_avatars.id", ondelete="SET NULL"),
    )
    birth_date: Mapped[date | None] = mapped_column(Date)
    hebrew_birth_date: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    birth_time_context: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        server_default=text("'unknown'"),
    )
    nusach: Mapped[str | None] = mapped_column(Text, server_default=text("'chabad'"))
    city: Mapped[str | None] = mapped_column(Text)
    tribe_status: Mapped[str | None] = mapped_column(Text)
    marital_status: Mapped[str | None] = mapped_column(Text)
    about: Mapped[str | None] = mapped_column(Text)
    profile_visibility: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        server_default=text("'members'"),
    )
    birthday_visibility: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        server_default=text("'members'"),
    )
    phone_visibility: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        server_default=text("'rabbi_only'"),
    )
    notification_preferences: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        server_default=text("'{}'::jsonb"),
    )
    onboarding_completed: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        server_default=text("false"),
    )
    created_at: Mapped[datetime] = timestamptz_now()
    updated_at: Mapped[datetime] = timestamptz_now()


class CommunityMembership(Base):
    __tablename__ = "community_memberships"
    __table_args__ = (
        CheckConstraint(
            "role IN ('member', 'rabbi', 'event_manager', 'admin')",
            name="community_memberships_role_check",
        ),
        CheckConstraint(
            "status IN ('pending', 'active', 'suspended', 'left')",
            name="community_memberships_status_check",
        ),
        UniqueConstraint(
            "community_id",
            "user_id",
            name="community_memberships_unique_user_community",
        ),
        Index("community_memberships_user_id_idx", "user_id"),
        Index("community_memberships_community_id_idx", "community_id"),
    )

    id: Mapped[UUID] = uuid_pk()
    community_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("communities.id", ondelete="CASCADE"),
        nullable=False,
    )
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("app_users.id", ondelete="CASCADE"),
        nullable=False,
    )
    role: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        server_default=text("'member'"),
    )
    status: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        server_default=text("'pending'"),
    )
    invited_by: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("app_users.id", ondelete="SET NULL"),
    )
    joined_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = timestamptz_now()


class Invite(Base):
    __tablename__ = "invites"
    __table_args__ = (
        CheckConstraint(
            "role IN ('member', 'rabbi', 'event_manager', 'admin')",
            name="invites_role_check",
        ),
        CheckConstraint(
            "status IN ('active', 'used', 'expired', 'revoked')",
            name="invites_status_check",
        ),
        CheckConstraint(
            "max_uses > 0 AND used_count >= 0 AND used_count <= max_uses",
            name="invites_usage_check",
        ),
        UniqueConstraint("code_hash", name="invites_code_hash_key"),
        Index("invites_community_id_idx", "community_id"),
    )

    id: Mapped[UUID] = uuid_pk()
    community_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("communities.id", ondelete="CASCADE"),
        nullable=False,
    )
    code_hash: Mapped[str] = mapped_column(Text, nullable=False)
    email: Mapped[str | None] = mapped_column(Text)
    phone: Mapped[str | None] = mapped_column(Text)
    role: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        server_default=text("'member'"),
    )
    max_uses: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        server_default=text("1"),
    )
    used_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        server_default=text("0"),
    )
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_by: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("app_users.id", ondelete="SET NULL"),
    )
    accepted_by: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("app_users.id", ondelete="SET NULL"),
    )
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        server_default=text("'active'"),
    )
    created_at: Mapped[datetime] = timestamptz_now()


class EventCategory(Base):
    __tablename__ = "event_categories"
    __table_args__ = (
        CheckConstraint(
            "slug ~ '^[a-z0-9][a-z0-9_]{1,63}$'",
            name="event_categories_slug_format_check",
        ),
        CheckConstraint(
            "color ~ '^#[0-9a-fA-F]{6}$'",
            name="event_categories_color_format_check",
        ),
        CheckConstraint(
            "btrim(title) <> ''",
            name="event_categories_title_not_empty_check",
        ),
        CheckConstraint(
            "btrim(icon) <> ''",
            name="event_categories_icon_not_empty_check",
        ),
        UniqueConstraint(
            "community_id",
            "slug",
            name="event_categories_unique_slug_per_community",
        ),
        Index("event_categories_community_id_idx", "community_id"),
        Index(
            "event_categories_active_sort_idx",
            "community_id",
            "is_active",
            "sort_order",
        ),
    )

    id: Mapped[UUID] = uuid_pk()
    community_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("communities.id", ondelete="CASCADE"),
        nullable=False,
    )
    slug: Mapped[str] = mapped_column(Text, nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    color: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        server_default=text("'#7B68EE'"),
    )
    icon: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'*'"))
    sort_order: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        server_default=text("100"),
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        server_default=text("true"),
    )
    created_by: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("app_users.id", ondelete="SET NULL"),
    )
    updated_by: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("app_users.id", ondelete="SET NULL"),
    )
    created_at: Mapped[datetime] = timestamptz_now()
    updated_at: Mapped[datetime] = timestamptz_now()


class Event(Base):
    __tablename__ = "events"
    __table_args__ = (
        ForeignKeyConstraint(
            ["community_id", "category"],
            ["event_categories.community_id", "event_categories.slug"],
            name="events_category_event_categories_fkey",
            onupdate="CASCADE",
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            (
                "event_kind IN ('single', 'course', 'sunday_school', 'shabbat', "
                "'holiday', 'announcement')"
            ),
            name="events_event_kind_check",
        ),
        CheckConstraint(
            "visibility IN ('public', 'members_only', 'hidden')",
            name="events_visibility_check",
        ),
        CheckConstraint(
            "status IN ('draft', 'published', 'cancelled', 'archived')",
            name="events_status_check",
        ),
        CheckConstraint(
            "source_type IN ('manual', 'website_scrape')",
            name="events_source_type_check",
        ),
        CheckConstraint(
            (
                "registration_mode IN "
                "('none', 'external_link', 'internal_free', 'internal_paid')"
            ),
            name="events_registration_mode_check",
        ),
        CheckConstraint(
            "web_visibility IN ('disabled', 'unlisted', 'listed')",
            name="events_web_visibility_check",
        ),
        CheckConstraint("capacity IS NULL OR capacity > 0", name="events_capacity_check"),
        CheckConstraint(
            "price_amount IS NULL OR price_amount >= 0",
            name="events_price_amount_check",
        ),
        CheckConstraint(
            "price_currency IS NULL OR btrim(price_currency) <> ''",
            name="events_price_currency_check",
        ),
        CheckConstraint(
            "ends_at IS NULL OR ends_at > starts_at",
            name="events_ends_at_check",
        ),
        Index("events_community_id_idx", "community_id"),
        Index(
            "events_status_visibility_starts_at_idx",
            "status",
            "visibility",
            "starts_at",
        ),
        Index(
            "events_source_external_id_idx",
            "source_type",
            "source_external_id",
            postgresql_where=text("source_external_id IS NOT NULL"),
        ),
        Index("events_community_id_category_idx", "community_id", "category"),
    )

    id: Mapped[UUID] = uuid_pk()
    community_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("communities.id", ondelete="CASCADE"),
        nullable=False,
    )
    event_kind: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        server_default=text("'single'"),
    )
    title: Mapped[str] = mapped_column(Text, nullable=False)
    subtitle: Mapped[str | None] = mapped_column(Text)
    description: Mapped[str | None] = mapped_column(Text)
    short_description: Mapped[str | None] = mapped_column(Text)
    schedule: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB(none_as_null=True), nullable=True,
    )
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    is_permanent: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        server_default=text("false"),
    )
    timezone: Mapped[str | None] = mapped_column(
        Text,
        server_default=text("'Europe/Moscow'"),
    )
    location_name: Mapped[str | None] = mapped_column(Text)
    address: Mapped[str | None] = mapped_column(Text)
    latitude: Mapped[Decimal | None] = mapped_column(Numeric(10, 7))
    longitude: Mapped[Decimal | None] = mapped_column(Numeric(10, 7))
    image_url: Mapped[str | None] = mapped_column(Text)
    category: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        server_default=text("'community'"),
    )
    audience: Mapped[str | None] = mapped_column(Text, server_default=text("'all'"))
    visibility: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        server_default=text("'public'"),
    )
    status: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        server_default=text("'published'"),
    )
    source_type: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        server_default=text("'manual'"),
    )
    source_url: Mapped[str | None] = mapped_column(Text)
    source_external_id: Mapped[str | None] = mapped_column(Text)
    manual_override: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        server_default=text("false"),
    )
    registration_mode: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        server_default=text("'none'"),
    )
    web_visibility: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        default="disabled",
        server_default=text("'disabled'"),
    )
    registration_url: Mapped[str | None] = mapped_column(Text)
    capacity: Mapped[int | None] = mapped_column(Integer)
    waitlist_enabled: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        server_default=text("false"),
    )
    requires_approval: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        server_default=text("false"),
    )
    price_amount: Mapped[int | None] = mapped_column(Integer)
    price_currency: Mapped[str | None] = mapped_column(Text, server_default=text("'RUB'"))
    created_by: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("app_users.id", ondelete="SET NULL"),
    )
    updated_by: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("app_users.id", ondelete="SET NULL"),
    )
    created_at: Mapped[datetime] = timestamptz_now()
    updated_at: Mapped[datetime] = timestamptz_now()
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class EventPublicSlug(Base):
    __tablename__ = "event_public_slugs"
    __table_args__ = (
        CheckConstraint(
            (
                "slug = lower(slug) AND length(slug) BETWEEN 2 AND 80 AND "
                "slug ~ '^[a-z0-9]+(-[a-z0-9]+)*$'"
            ),
            name="event_public_slugs_format_check",
        ),
        CheckConstraint(
            (
                "slug !~ "
                "'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'"
            ),
            name="event_public_slugs_not_uuid_check",
        ),
        CheckConstraint(
            (
                "slug NOT IN ('new', 'admin', 'api', 'auth', 'privacy', "
                "'support', 'assets', 'static', 'null', 'undefined')"
            ),
            name="event_public_slugs_reserved_check",
        ),
        Index(
            "event_public_slugs_lower_slug_key",
            text("lower(slug)"),
            unique=True,
        ),
        Index(
            "event_public_slugs_one_canonical_per_event_idx",
            "event_id",
            unique=True,
            postgresql_where=text("is_canonical"),
        ),
        Index("event_public_slugs_event_id_idx", "event_id"),
    )

    id: Mapped[UUID] = uuid_pk()
    event_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("events.id", ondelete="CASCADE"),
        nullable=False,
    )
    slug: Mapped[str] = mapped_column(Text, nullable=False)
    is_canonical: Mapped[bool] = mapped_column(Boolean, nullable=False)
    created_at: Mapped[datetime] = timestamptz_now()
    created_by: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True))


class EventRegistrationForm(Base):
    __tablename__ = "event_registration_forms"
    __table_args__ = (
        CheckConstraint(
            "channel = 'web'",
            name="event_registration_forms_channel_check",
        ),
        CheckConstraint(
            "status IN ('draft', 'published', 'retired')",
            name="event_registration_forms_status_check",
        ),
        CheckConstraint(
            "version > 0",
            name="event_registration_forms_version_positive_check",
        ),
        CheckConstraint(
            "btrim(purpose) <> ''",
            name="event_registration_forms_purpose_not_empty_check",
        ),
        CheckConstraint(
            "((status = 'draft' AND published_at IS NULL) OR "
            "(status IN ('published', 'retired') AND published_at IS NOT NULL))",
            name="event_registration_forms_published_at_status_check",
        ),
        UniqueConstraint(
            "event_id",
            "channel",
            "version",
            name="event_registration_forms_event_channel_version_key",
        ),
        Index("event_registration_forms_event_id_idx", "event_id"),
        Index(
            "event_registration_forms_one_draft_idx",
            "event_id",
            "channel",
            unique=True,
            postgresql_where=text("status = 'draft'"),
        ),
        Index(
            "event_registration_forms_one_published_idx",
            "event_id",
            "channel",
            unique=True,
            postgresql_where=text("status = 'published'"),
        ),
    )

    id: Mapped[UUID] = uuid_pk()
    event_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("events.id", ondelete="CASCADE"),
        nullable=False,
    )
    channel: Mapped[str] = mapped_column(Text, nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    purpose: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    created_by: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("app_users.id", ondelete="SET NULL"),
    )
    updated_by: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("app_users.id", ondelete="SET NULL"),
    )
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = timestamptz_now()
    updated_at: Mapped[datetime] = timestamptz_now()


class EventRegistrationFormField(Base):
    __tablename__ = "event_registration_form_fields"
    __table_args__ = (
        CheckConstraint(
            (
                "field_type IN ('short_text', 'long_text', 'single_select', "
                "'multi_select', 'boolean')"
            ),
            name="event_registration_form_fields_type_check",
        ),
        CheckConstraint(
            "data_category = 'ordinary'",
            name="event_registration_form_fields_data_category_check",
        ),
        CheckConstraint(
            "btrim(field_key) <> ''",
            name="event_registration_form_fields_key_not_empty_check",
        ),
        CheckConstraint(
            "btrim(label) <> ''",
            name="event_registration_form_fields_label_not_empty_check",
        ),
        CheckConstraint(
            "btrim(purpose) <> ''",
            name="event_registration_form_fields_purpose_not_empty_check",
        ),
        CheckConstraint(
            "retention_days > 0",
            name="event_registration_form_fields_retention_positive_check",
        ),
        CheckConstraint(
            "jsonb_typeof(options_payload) = 'array'",
            name="event_registration_form_fields_options_array_check",
        ),
        CheckConstraint(
            (
                "((field_type IN ('single_select', 'multi_select') "
                "AND jsonb_array_length(options_payload) > 0) OR "
                "(field_type IN ('short_text', 'long_text', 'boolean') "
                "AND options_payload = '[]'::jsonb))"
            ),
            name="event_registration_form_fields_options_by_type_check",
        ),
        CheckConstraint(
            "jsonb_typeof(validation_payload) = 'object'",
            name="event_registration_form_fields_validation_object_check",
        ),
        UniqueConstraint(
            "form_id",
            "field_key",
            name="event_registration_form_fields_form_key_key",
        ),
        Index(
            "event_registration_form_fields_form_sort_idx",
            "form_id",
            "sort_order",
            "id",
        ),
    )

    id: Mapped[UUID] = uuid_pk()
    form_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("event_registration_forms.id", ondelete="CASCADE"),
        nullable=False,
    )
    field_key: Mapped[str] = mapped_column(Text, nullable=False)
    field_type: Mapped[str] = mapped_column(Text, nullable=False)
    label: Mapped[str] = mapped_column(Text, nullable=False)
    required: Mapped[bool] = mapped_column(Boolean, nullable=False)
    purpose: Mapped[str] = mapped_column(Text, nullable=False)
    retention_days: Mapped[int] = mapped_column(Integer, nullable=False)
    options_payload: Mapped[list[Any]] = mapped_column(
        JSONB,
        nullable=False,
        server_default=text("'[]'::jsonb"),
    )
    validation_payload: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        server_default=text("'{}'::jsonb"),
    )
    data_category: Mapped[str] = mapped_column(Text, nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = timestamptz_now()
    updated_at: Mapped[datetime] = timestamptz_now()


class EventOccurrence(Base):
    __tablename__ = "event_occurrences"
    __table_args__ = (
        CheckConstraint(
            "status IN ('active', 'hidden', 'cancelled', 'archived')",
            name="event_occurrences_status_check",
        ),
        CheckConstraint(
            "capacity IS NULL OR capacity > 0",
            name="event_occurrences_capacity_check",
        ),
        CheckConstraint(
            "ends_at IS NULL OR ends_at > starts_at",
            name="event_occurrences_ends_at_check",
        ),
        CheckConstraint(
            (
                "registration_closes_at IS NULL OR registration_opens_at IS NULL "
                "OR registration_closes_at > registration_opens_at"
            ),
            name="event_occurrences_registration_window_check",
        ),
        Index("event_occurrences_event_id_idx", "event_id"),
        Index("event_occurrences_event_starts_at_idx", "event_id", "starts_at"),
        Index("event_occurrences_status_starts_at_idx", "status", "starts_at"),
    )

    id: Mapped[UUID] = uuid_pk()
    event_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("events.id", ondelete="CASCADE"),
        nullable=False,
    )
    title: Mapped[str | None] = mapped_column(Text)
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    timezone: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        server_default=text("'Europe/Moscow'"),
    )
    registration_opens_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    registration_closes_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
    )
    capacity: Mapped[int | None] = mapped_column(Integer)
    waitlist_enabled: Mapped[bool | None] = mapped_column(Boolean)
    requires_approval: Mapped[bool | None] = mapped_column(Boolean)
    status: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        server_default=text("'active'"),
    )
    sort_order: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        server_default=text("0"),
    )
    created_at: Mapped[datetime] = timestamptz_now()
    updated_at: Mapped[datetime] = timestamptz_now()


class EventParticipationOption(Base):
    __tablename__ = "event_participation_options"
    __table_args__ = (
        UniqueConstraint(
            "id",
            "event_id",
            name="event_participation_options_id_event_id_unique",
        ),
        CheckConstraint(
            "price_amount >= 0",
            name="event_participation_options_price_amount_check",
        ),
        CheckConstraint(
            "btrim(price_currency) <> ''",
            name="event_participation_options_price_currency_check",
        ),
        CheckConstraint(
            (
                "option_type IN ('participation', 'meal', 'package', 'donation', "
                "'child', 'family', 'other')"
            ),
            name="event_participation_options_option_type_check",
        ),
        CheckConstraint(
            "seat_limit IS NULL OR seat_limit > 0",
            name="event_participation_options_seat_limit_check",
        ),
        CheckConstraint(
            "min_quantity >= 1",
            name="event_participation_options_min_quantity_check",
        ),
        CheckConstraint(
            "max_quantity >= min_quantity",
            name="event_participation_options_max_quantity_check",
        ),
        CheckConstraint(
            "allow_quantity = true OR (min_quantity = 1 AND max_quantity = 1)",
            name="event_participation_options_allow_quantity_check",
        ),
        CheckConstraint(
            "jsonb_typeof(conflicts_with) = 'array'",
            name="event_participation_options_conflicts_with_array_check",
        ),
        Index("event_participation_options_event_id_idx", "event_id"),
        Index(
            "event_participation_options_active_sort_idx",
            "event_id",
            "is_active",
            "sort_order",
        ),
    )

    id: Mapped[UUID] = uuid_pk()
    event_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("events.id", ondelete="CASCADE"),
        nullable=False,
    )
    title: Mapped[str] = mapped_column(Text, nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    price_amount: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        server_default=text("0"),
    )
    price_currency: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        server_default=text("'RUB'"),
    )
    option_type: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        server_default=text("'participation'"),
    )
    seat_limit: Mapped[int | None] = mapped_column(Integer)
    allow_quantity: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        server_default=text("false"),
    )
    min_quantity: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        server_default=text("1"),
    )
    max_quantity: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        server_default=text("1"),
    )
    is_donation: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        server_default=text("false"),
    )
    counts_toward_capacity: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        server_default=text("true"),
    )
    group_key: Mapped[str | None] = mapped_column(Text)
    conflicts_with: Mapped[list[Any]] = mapped_column(
        JSONB,
        nullable=False,
        server_default=text("'[]'::jsonb"),
    )
    sort_order: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        server_default=text("0"),
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        server_default=text("true"),
    )
    created_at: Mapped[datetime] = timestamptz_now()
    updated_at: Mapped[datetime] = timestamptz_now()


class EventCapacityUnit(Base):
    __tablename__ = "event_capacity_units"
    __table_args__ = (
        UniqueConstraint("event_id", "key", name="event_capacity_units_event_key_unique"),
        UniqueConstraint("id", "event_id", name="event_capacity_units_id_event_id_unique"),
        CheckConstraint("btrim(key) <> ''", name="event_capacity_units_key_not_empty"),
        CheckConstraint("btrim(title) <> ''", name="event_capacity_units_title_not_empty"),
        CheckConstraint(
            "capacity IS NULL OR capacity > 0",
            name="event_capacity_units_capacity_check",
        ),
        Index(
            "event_capacity_units_event_active_sort_idx",
            "event_id",
            "is_active",
            "sort_order",
        ),
    )

    id: Mapped[UUID] = uuid_pk()
    event_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("events.id", ondelete="CASCADE"),
        nullable=False,
    )
    key: Mapped[str] = mapped_column(Text, nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    capacity: Mapped[int | None] = mapped_column(Integer)
    sort_order: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        server_default=text("0"),
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        server_default=text("true"),
    )
    created_at: Mapped[datetime] = timestamptz_now()
    updated_at: Mapped[datetime] = timestamptz_now()


class EventParticipationOptionCapacityUnit(Base):
    __tablename__ = "event_participation_option_capacity_units"
    __table_args__ = (
        ForeignKeyConstraint(
            ["option_id", "event_id"],
            ["event_participation_options.id", "event_participation_options.event_id"],
            name="event_option_capacity_units_option_event_fkey",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["capacity_unit_id", "event_id"],
            ["event_capacity_units.id", "event_capacity_units.event_id"],
            name="event_option_capacity_units_unit_event_fkey",
            ondelete="CASCADE",
        ),
        UniqueConstraint(
            "option_id",
            "capacity_unit_id",
            name="event_option_capacity_units_option_unit_unique",
        ),
        CheckConstraint(
            "seats_per_quantity > 0",
            name="event_option_capacity_units_seats_per_quantity_check",
        ),
        Index("event_option_capacity_units_event_id_idx", "event_id"),
        Index("event_option_capacity_units_option_id_idx", "option_id"),
        Index(
            "event_option_capacity_units_capacity_unit_id_idx",
            "capacity_unit_id",
        ),
    )

    id: Mapped[UUID] = uuid_pk()
    event_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("events.id", ondelete="CASCADE"),
        nullable=False,
    )
    option_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    capacity_unit_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    seats_per_quantity: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        server_default=text("1"),
    )
    created_at: Mapped[datetime] = timestamptz_now()


class EventRegistration(Base):
    __tablename__ = "event_registrations"
    __table_args__ = (
        CheckConstraint(
            (
                "status IN ('pending', 'confirmed', 'waitlisted', 'cancelled', "
                "'rejected', 'attended', 'no_show')"
            ),
            name="event_registrations_status_check",
        ),
        CheckConstraint("seats_count > 0", name="event_registrations_seats_count_check"),
        CheckConstraint(
            "source_channel IN ('mobile', 'public_web', 'admin')",
            name="event_registrations_source_channel_check",
        ),
        CheckConstraint(
            (
                "payment_status IN ('not_required', 'pending', 'succeeded', "
                "'failed', 'cancelled', 'refunded', 'paid')"
            ),
            name="event_registrations_payment_status_check",
        ),
        Index("event_registrations_event_id_idx", "event_id"),
        Index("event_registrations_user_id_idx", "user_id"),
        Index("event_registrations_status_idx", "status"),
        Index("event_registrations_occurrence_id_idx", "occurrence_id"),
        Index(
            "event_registrations_created_by_admin_user_id_idx",
            "created_by_admin_user_id",
        ),
    )

    id: Mapped[UUID] = uuid_pk()
    event_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("events.id", ondelete="CASCADE"),
        nullable=False,
    )
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("app_users.id", ondelete="CASCADE"),
        nullable=False,
    )
    created_by_admin_user_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("app_users.id", ondelete="SET NULL"),
    )
    occurrence_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("event_occurrences.id", ondelete="SET NULL"),
    )
    status: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        server_default=text("'pending'"),
    )
    source_channel: Mapped[str] = mapped_column(Text, nullable=False)
    seats_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        server_default=text("1"),
    )
    guest_names: Mapped[list[Any]] = mapped_column(
        JSONB,
        nullable=False,
        server_default=text("'[]'::jsonb"),
    )
    comment: Mapped[str | None] = mapped_column(Text)
    registered_at: Mapped[datetime] = timestamptz_now()
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    payment_status: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        server_default=text("'not_required'"),
    )
    payment_id: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = timestamptz_now()
    updated_at: Mapped[datetime] = timestamptz_now()


class EventRegistrationAnswer(Base):
    __tablename__ = "event_registration_answers"
    __table_args__ = (
        CheckConstraint(
            "jsonb_typeof(value_payload) IN ('string', 'boolean') OR "
            "(jsonb_typeof(value_payload) = 'array' AND "
            "NOT jsonb_path_exists(value_payload, "
            "'$[*] ? (@.type() != \"string\")'))",
            name="event_registration_answers_value_shape_check",
        ),
        UniqueConstraint(
            "registration_id",
            "field_id",
            name="event_registration_answers_registration_field_key",
        ),
        Index(
            "event_registration_answers_registration_id_idx",
            "registration_id",
        ),
        Index("event_registration_answers_purge_at_idx", "purge_at"),
    )

    id: Mapped[UUID] = uuid_pk()
    registration_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("event_registrations.id", ondelete="CASCADE"),
        nullable=False,
    )
    field_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("event_registration_form_fields.id", ondelete="CASCADE"),
        nullable=False,
    )
    value_payload: Mapped[Any] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = timestamptz_now()
    purge_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
    )


class LegalDocument(Base):
    __tablename__ = "legal_documents"
    __table_args__ = (
        CheckConstraint(
            "document_type IN ('privacy_policy', 'event_registration_consent', "
            "'marketing_consent', 'special_category_consent', "
            "'account_personal_data_consent', 'user_agreement')",
            name="legal_documents_document_type_check",
        ),
        CheckConstraint("btrim(version) <> ''", name="legal_documents_version_not_empty"),
        CheckConstraint("btrim(title) <> ''", name="legal_documents_title_not_empty"),
        CheckConstraint(
            "btrim(content_hash) <> ''",
            name="legal_documents_content_hash_not_empty",
        ),
        CheckConstraint(
            "btrim(published_url) <> ''",
            name="legal_documents_published_url_not_empty",
        ),
        CheckConstraint(
            "retired_at IS NULL OR retired_at >= effective_at",
            name="legal_documents_retired_after_effective_check",
        ),
        UniqueConstraint(
            "document_type",
            "version",
            name="legal_documents_document_type_version_key",
        ),
    )

    id: Mapped[UUID] = uuid_pk()
    document_type: Mapped[str] = mapped_column(Text, nullable=False)
    version: Mapped[str] = mapped_column(Text, nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    content_hash: Mapped[str] = mapped_column(Text, nullable=False)
    published_url: Mapped[str] = mapped_column(Text, nullable=False)
    effective_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    retired_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = timestamptz_now()
    updated_at: Mapped[datetime] = timestamptz_now()


class LegalAcceptance(Base):
    __tablename__ = "legal_acceptances"
    __table_args__ = (
        CheckConstraint(
            "acceptance_method IN ('checkbox_plus_email_verification', 'authenticated_action', "
            "'checkbox')",
            name="legal_acceptances_acceptance_method_check",
        ),
        CheckConstraint(
            "source_channel IN ('mobile', 'public_web', 'admin')",
            name="legal_acceptances_source_channel_check",
        ),
        CheckConstraint(
            "btrim(evidence_version) <> ''",
            name="legal_acceptances_evidence_version_not_empty",
        ),
        Index("legal_acceptances_user_id_idx", "user_id"),
        Index("legal_acceptances_registration_id_idx", "registration_id"),
        Index("legal_acceptances_legal_document_id_idx", "legal_document_id"),
        Index("legal_acceptances_accepted_at_idx", "accepted_at"),
    )

    id: Mapped[UUID] = uuid_pk()
    # Acceptances are personal evidence and are removed with the canonical user.
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("app_users.id", ondelete="CASCADE"),
        nullable=False,
    )
    # Registration deletion preserves account-level evidence without a dangling FK.
    registration_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("event_registrations.id", ondelete="SET NULL"),
    )
    # Published legal versions cannot be deleted while acceptance evidence refers to them.
    legal_document_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("legal_documents.id", ondelete="RESTRICT"),
        nullable=False,
    )
    accepted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    acceptance_method: Mapped[str] = mapped_column(Text, nullable=False)
    source_channel: Mapped[str] = mapped_column(Text, nullable=False)
    evidence_version: Mapped[str] = mapped_column(Text, nullable=False)
    retention_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = timestamptz_now()


class WebParticipantSession(Base):
    __tablename__ = "web_participant_sessions"
    __table_args__ = (
        CheckConstraint(
            "btrim(token_hash) <> ''",
            name="web_participant_sessions_token_hash_not_empty",
        ),
        CheckConstraint(
            "expires_at > created_at",
            name="web_participant_sessions_expiry_check",
        ),
        UniqueConstraint("token_hash", name="web_participant_sessions_token_hash_key"),
        Index("web_participant_sessions_user_id_idx", "user_id"),
        Index("web_participant_sessions_expires_at_idx", "expires_at"),
    )

    id: Mapped[UUID] = uuid_pk()
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("app_users.id", ondelete="CASCADE"),
        nullable=False,
    )
    token_hash: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = timestamptz_now()
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ParticipantLineageDeclaration(Base):
    __tablename__ = "participant_lineage_declarations"
    __table_args__ = (
        UniqueConstraint(
            "user_id",
            name="participant_lineage_declarations_user_id_key",
        ),
        CheckConstraint(
            "source_channel IN ('mobile', 'public_web', 'admin')",
            name="participant_lineage_declarations_source_channel_check",
        ),
        CheckConstraint(
            "jsonb_typeof(\"values\") = 'array' "
            "AND jsonb_array_length(\"values\") > 0 "
            "AND \"values\" <@ '[\"maternal_grandmother\", \"maternal_grandfather\", "
            "\"paternal_grandmother\", \"paternal_grandfather\", \"father\", \"mother\", "
            "\"giyur\", \"unknown\"]'::jsonb",
            name="participant_lineage_declarations_values_allowlist_check",
        ),
        CheckConstraint(
            "NOT (\"values\" @> '[\"unknown\"]'::jsonb AND jsonb_array_length(\"values\") > 1)",
            name="participant_lineage_declarations_unknown_exclusive_check",
        ),
        Index(
            "participant_lineage_declarations_community_id_idx",
            "community_id",
        ),
    )

    id: Mapped[UUID] = uuid_pk()
    # One declaration per canonical user; erased with the account.
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("app_users.id", ondelete="CASCADE"),
        nullable=False,
    )
    community_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("communities.id", ondelete="SET NULL"),
    )
    values: Mapped[list[str]] = mapped_column(JSONB, nullable=False)
    # Declaration evidence cannot be deleted while this row references it.
    consent_acceptance_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("legal_acceptances.id", ondelete="RESTRICT"),
        nullable=False,
    )
    source_channel: Mapped[str] = mapped_column(Text, nullable=False)
    declared_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class WebRegistrationIntent(Base):
    __tablename__ = "web_registration_intents"
    __table_args__ = (
        CheckConstraint("btrim(flow_token_hash) <> ''", name="web_registration_intents_flow_hash_not_empty"),
        CheckConstraint("btrim(first_name) <> ''", name="web_registration_intents_first_name_not_empty"),
        CheckConstraint("btrim(last_name) <> ''", name="web_registration_intents_last_name_not_empty"),
        CheckConstraint("btrim(email_normalized) <> ''", name="web_registration_intents_email_not_empty"),
        CheckConstraint("btrim(phone_normalized) <> ''", name="web_registration_intents_phone_not_empty"),
        CheckConstraint("seats_count > 0", name="web_registration_intents_seats_positive"),
        CheckConstraint("account_choice IN ('without_password', 'create_account')", name="web_registration_intents_account_choice_check"),
        CheckConstraint("status IN ('email_verification_required', 'confirmed', 'expired', 'failed')", name="web_registration_intents_status_check"),
        CheckConstraint("btrim(idempotency_key_hash) <> ''", name="web_registration_intents_idempotency_hash_not_empty"),
        CheckConstraint("btrim(request_fingerprint_hash) <> ''", name="web_registration_intents_fingerprint_not_empty"),
        CheckConstraint("expires_at > created_at", name="web_registration_intents_expiry_check"),
        CheckConstraint("confirmed_at IS NULL OR status = 'confirmed'", name="web_registration_intents_confirmed_at_check"),
        CheckConstraint("registration_outcome IS NULL OR registration_outcome IN ('created', 'already_registered')", name="web_registration_intents_outcome_check"),
        UniqueConstraint("flow_token_hash", name="web_registration_intents_flow_token_hash_key"),
        UniqueConstraint("idempotency_key_hash", name="web_registration_intents_idempotency_key_hash_key"),
        Index("web_registration_intents_expires_at_idx", "expires_at"),
        Index("web_registration_intents_event_id_idx", "event_id"),
        Index("web_registration_intents_occurrence_id_idx", "occurrence_id"),
        Index("web_registration_intents_status_idx", "status"),
    )

    id: Mapped[UUID] = uuid_pk()
    flow_token_hash: Mapped[str] = mapped_column(Text, nullable=False)
    event_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("events.id", ondelete="CASCADE"), nullable=False)
    occurrence_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("event_occurrences.id", ondelete="CASCADE"))
    questionnaire_form_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("event_registration_forms.id", ondelete="CASCADE"),
    )
    matched_user_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("app_users.id", ondelete="SET NULL"))
    first_name: Mapped[str] = mapped_column(Text, nullable=False)
    last_name: Mapped[str] = mapped_column(Text, nullable=False)
    email_normalized: Mapped[str] = mapped_column(Text, nullable=False)
    phone_normalized: Mapped[str] = mapped_column(Text, nullable=False)
    seats_count: Mapped[int] = mapped_column(Integer, nullable=False)
    option_payload: Mapped[list[Any]] = mapped_column(JSONB, nullable=False)
    answer_payload: Mapped[list[Any] | None] = mapped_column(JSONB)
    legal_acceptance_payload: Mapped[list[Any]] = mapped_column(JSONB, nullable=False)
    account_choice: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    idempotency_key_hash: Mapped[str] = mapped_column(Text, nullable=False)
    request_fingerprint_hash: Mapped[str] = mapped_column(Text, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    registration_outcome: Mapped[str | None] = mapped_column(Text)
    registration_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("event_registrations.id", ondelete="SET NULL"),
    )
    created_at: Mapped[datetime] = timestamptz_now()


class WebRegistrationIdentityConflict(Base):
    __tablename__ = "web_registration_identity_conflicts"
    __table_args__ = (
        CheckConstraint("category = 'email_phone_different_users'", name="web_registration_identity_conflicts_category_check"),
        CheckConstraint("status IN ('open', 'resolved')", name="web_registration_identity_conflicts_status_check"),
        CheckConstraint("resolved_at IS NULL OR status = 'resolved'", name="web_registration_identity_conflicts_resolved_at_check"),
        UniqueConstraint("registration_intent_id", name="web_registration_identity_conflicts_intent_key"),
        Index("web_registration_identity_conflicts_status_idx", "status"),
    )

    id: Mapped[UUID] = uuid_pk()
    registration_intent_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("web_registration_intents.id", ondelete="CASCADE"), nullable=False)
    category: Mapped[str] = mapped_column(Text, nullable=False)
    email_user_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("app_users.id", ondelete="SET NULL"), nullable=True)
    phone_user_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("app_users.id", ondelete="SET NULL"), nullable=True)
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'open'"))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = timestamptz_now()


class EventRegistrationOptionSelection(Base):
    __tablename__ = "event_registration_option_selections"
    __table_args__ = (
        CheckConstraint(
            "quantity > 0",
            name="event_registration_option_selections_quantity_check",
        ),
        CheckConstraint(
            "unit_price_amount >= 0",
            name="event_registration_option_selections_unit_price_amount_check",
        ),
        CheckConstraint(
            "total_amount >= 0",
            name="event_registration_option_selections_total_amount_check",
        ),
        CheckConstraint(
            "btrim(currency) <> ''",
            name="event_registration_option_selections_currency_check",
        ),
        CheckConstraint(
            "seats_count >= 0",
            name="event_registration_option_selections_seats_count_check",
        ),
        CheckConstraint(
            "capacity_topology_snapshot IS NULL OR ("
            "jsonb_typeof(capacity_topology_snapshot) = 'array' AND NOT "
            "jsonb_path_exists(capacity_topology_snapshot, '$[*] ? "
            "(@.type() != \"object\" || !exists(@.capacity_unit_id) || "
            "@.capacity_unit_id.type() != \"string\" || "
            "!exists(@.seats_per_quantity) || "
            "@.seats_per_quantity.type() != \"number\" || "
            "@.seats_per_quantity <= 0)')"
            ")",
            name="event_registration_option_selections_topology_check",
        ),
        Index(
            "event_registration_option_selections_registration_id_idx",
            "registration_id",
        ),
        Index("event_registration_option_selections_option_id_idx", "option_id"),
    )

    id: Mapped[UUID] = uuid_pk()
    registration_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("event_registrations.id", ondelete="CASCADE"),
        nullable=False,
    )
    option_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("event_participation_options.id", ondelete="SET NULL"),
    )
    title_snapshot: Mapped[str] = mapped_column(Text, nullable=False)
    description_snapshot: Mapped[str | None] = mapped_column(Text)
    option_type_snapshot: Mapped[str] = mapped_column(Text, nullable=False)
    quantity: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        server_default=text("1"),
    )
    unit_price_amount: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        server_default=text("0"),
    )
    total_amount: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        server_default=text("0"),
    )
    currency: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        server_default=text("'RUB'"),
    )
    counts_toward_capacity: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        server_default=text("true"),
    )
    seats_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        server_default=text("0"),
    )
    is_donation: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        server_default=text("false"),
    )
    #: The durable capacity topology of the selection. It holds the
    #: capacity units that the option reserved and the seats that every
    #: unit holds per quantity. An empty list proves a legacy hold, an
    #: option that reserves seats but was never mapped to a capacity
    #: unit. A null value means that the selection reserves no seat, so
    #: no capacity unit applies to it. A row that was written before the
    #: topology existed also has a null value and therefore never proves
    #: a hold.
    capacity_topology_snapshot: Mapped[list[Any] | None] = mapped_column(
        JSONB(none_as_null=True),
        nullable=True,
    )
    created_at: Mapped[datetime] = timestamptz_now()


class EventRegistrationCapacityReservation(Base):
    __tablename__ = "event_registration_capacity_reservations"
    __table_args__ = (
        CheckConstraint(
            "quantity > 0",
            name="event_registration_capacity_reservations_quantity_check",
        ),
        CheckConstraint(
            "seats_per_quantity > 0",
            name="event_reg_capacity_reservations_seats_per_qty_check",
        ),
        CheckConstraint(
            "seats_count > 0",
            name="event_registration_capacity_reservations_seats_count_check",
        ),
        CheckConstraint(
            "btrim(capacity_unit_key_snapshot) <> ''",
            name="event_registration_capacity_reservations_unit_key_not_empty",
        ),
        CheckConstraint(
            "btrim(capacity_unit_title_snapshot) <> ''",
            name="event_registration_capacity_reservations_unit_title_not_empty",
        ),
        Index(
            "event_registration_capacity_reservations_registration_id_idx",
            "registration_id",
        ),
        Index(
            "event_registration_capacity_reservations_event_occurrence_idx",
            "event_id",
            "occurrence_id",
        ),
        Index(
            "event_registration_capacity_reservations_capacity_unit_idx",
            "capacity_unit_id",
        ),
        Index(
            "event_reg_capacity_reservations_event_unit_occ_idx",
            "event_id",
            "capacity_unit_id",
            "occurrence_id",
        ),
    )

    id: Mapped[UUID] = uuid_pk()
    registration_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("event_registrations.id", ondelete="CASCADE"),
        nullable=False,
    )
    event_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("events.id", ondelete="CASCADE"),
        nullable=False,
    )
    occurrence_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("event_occurrences.id", ondelete="CASCADE"),
    )
    capacity_unit_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("event_capacity_units.id", ondelete="RESTRICT"),
        nullable=False,
    )
    option_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("event_participation_options.id", ondelete="SET NULL"),
    )
    capacity_unit_key_snapshot: Mapped[str] = mapped_column(Text, nullable=False)
    capacity_unit_title_snapshot: Mapped[str] = mapped_column(Text, nullable=False)
    option_title_snapshot: Mapped[str | None] = mapped_column(Text)
    quantity: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        server_default=text("1"),
    )
    seats_per_quantity: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        server_default=text("1"),
    )
    seats_count: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = timestamptz_now()


class AdminFeedback(Base):
    __tablename__ = "admin_feedback"
    __table_args__ = (
        CheckConstraint(
            "severity IN ('note', 'issue', 'blocker', 'idea')",
            name="admin_feedback_severity_check",
        ),
        CheckConstraint(
            "status IN ('open', 'reviewed', 'resolved', 'closed')",
            name="admin_feedback_status_check",
        ),
        CheckConstraint(
            "btrim(section) <> ''",
            name="admin_feedback_section_not_blank_check",
        ),
        CheckConstraint(
            "btrim(message) <> ''",
            name="admin_feedback_message_not_blank_check",
        ),
        CheckConstraint(
            "char_length(section) <= 80",
            name="admin_feedback_section_length_check",
        ),
        CheckConstraint(
            "entity_type IS NULL OR char_length(entity_type) <= 80",
            name="admin_feedback_entity_type_length_check",
        ),
        CheckConstraint(
            "char_length(message) <= 4000",
            name="admin_feedback_message_length_check",
        ),
        CheckConstraint(
            "user_agent IS NULL OR char_length(user_agent) <= 500",
            name="admin_feedback_user_agent_length_check",
        ),
        CheckConstraint(
            "url IS NULL OR char_length(url) <= 1000",
            name="admin_feedback_url_length_check",
        ),
        Index(
            "admin_feedback_community_created_idx",
            "community_id",
            text("created_at DESC"),
        ),
        Index("admin_feedback_status_created_idx", "status", text("created_at DESC")),
        Index("admin_feedback_user_created_idx", "user_id", text("created_at DESC")),
    )

    id: Mapped[UUID] = uuid_pk()
    community_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("communities.id", ondelete="CASCADE"),
        nullable=False,
    )
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("app_users.id", ondelete="CASCADE"),
        nullable=False,
    )
    section: Mapped[str] = mapped_column(Text, nullable=False)
    entity_type: Mapped[str | None] = mapped_column(Text)
    entity_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True))
    severity: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        server_default=text("'note'"),
    )
    message: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        server_default=text("'open'"),
    )
    user_agent: Mapped[str | None] = mapped_column(Text)
    url: Mapped[str | None] = mapped_column(Text)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    resolved_by: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("app_users.id", ondelete="SET NULL"),
    )
    created_at: Mapped[datetime] = timestamptz_now()
    updated_at: Mapped[datetime] = timestamptz_now()


class CommunityContact(Base):
    __tablename__ = "community_contacts"
    __table_args__ = (
        CheckConstraint(
            "btrim(full_name) <> ''",
            name="community_contacts_full_name_not_empty_check",
        ),
        Index("community_contacts_community_id_idx", "community_id"),
    )

    id: Mapped[UUID] = uuid_pk()
    community_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("communities.id", ondelete="CASCADE"),
        nullable=False,
    )
    full_name: Mapped[str] = mapped_column(Text, nullable=False)
    hebrew_name: Mapped[str | None] = mapped_column(Text)
    role: Mapped[str | None] = mapped_column(Text)
    city: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = timestamptz_now()


class DeviceToken(Base):
    __tablename__ = "device_tokens"
    __table_args__ = (
        CheckConstraint(
            "platform IN ('ios', 'android', 'web', 'unknown')",
            name="device_tokens_platform_check",
        ),
        CheckConstraint(
            "push_provider IN ('expo')",
            name="device_tokens_push_provider_check",
        ),
        CheckConstraint(
            "environment IN ('development', 'preview', 'production', 'unknown')",
            name="device_tokens_environment_check",
        ),
        CheckConstraint(
            "btrim(expo_push_token) <> ''",
            name="device_tokens_expo_push_token_not_empty_check",
        ),
        UniqueConstraint(
            "user_id",
            "expo_push_token",
            name="device_tokens_user_expo_push_token_key",
        ),
        Index("device_tokens_user_id_idx", "user_id"),
        Index(
            "device_tokens_active_user_idx",
            "user_id",
            postgresql_where=text("is_active = true"),
        ),
    )

    id: Mapped[UUID] = uuid_pk()
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("app_users.id", ondelete="CASCADE"),
        nullable=False,
    )
    platform: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        server_default=text("'unknown'"),
    )
    push_provider: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        server_default=text("'expo'"),
    )
    expo_push_token: Mapped[str] = mapped_column(Text, nullable=False)
    device_id: Mapped[str | None] = mapped_column(Text)
    app_version: Mapped[str | None] = mapped_column(Text)
    build_version: Mapped[str | None] = mapped_column(Text)
    environment: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        server_default=text("'development'"),
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        server_default=text("true"),
    )
    last_seen_at: Mapped[datetime] = timestamptz_now()
    created_at: Mapped[datetime] = timestamptz_now()
    updated_at: Mapped[datetime] = timestamptz_now()


class PrayerActivityLog(Base):
    __tablename__ = "prayer_activity_logs"
    __table_args__ = (
        CheckConstraint(
            (
                "activity_type IN ('shacharit', 'mincha', 'maariv', "
                "'shema_morning', 'shema_evening', 'omer_count')"
            ),
            name="prayer_activity_logs_activity_type_check",
        ),
        CheckConstraint(
            "started_at IS NOT NULL OR completed_at IS NOT NULL",
            name="prayer_activity_logs_has_activity_timestamp_check",
        ),
        UniqueConstraint(
            "user_id",
            "activity_date",
            "activity_type",
            name="prayer_activity_logs_user_date_type_key",
        ),
        Index(
            "prayer_activity_logs_user_activity_date_idx",
            "user_id",
            text("activity_date DESC"),
        ),
        Index("prayer_activity_logs_activity_type_idx", "activity_type"),
    )

    id: Mapped[UUID] = uuid_pk()
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("app_users.id", ondelete="CASCADE"),
        nullable=False,
    )
    activity_type: Mapped[str] = mapped_column(Text, nullable=False)
    activity_date: Mapped[date] = mapped_column(Date, nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    timezone: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        server_default=text("'Europe/Moscow'"),
    )
    city: Mapped[str | None] = mapped_column(Text)
    hebrew_date: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        server_default=text("'{}'::jsonb"),
    )
    metadata_json: Mapped[dict[str, Any]] = mapped_column(
        "metadata",
        JSONB,
        nullable=False,
        server_default=text("'{}'::jsonb"),
    )
    created_at: Mapped[datetime] = timestamptz_now()
    updated_at: Mapped[datetime] = timestamptz_now()


class PrivacyDestructionEvidence(Base):
    __tablename__ = "privacy_destruction_evidence"
    __table_args__ = (
        CheckConstraint(
            "btrim(subject_ref_hash) <> ''",
            name="privacy_destruction_evidence_subject_hash_not_empty",
        ),
        CheckConstraint(
            "btrim(execution_version) <> ''",
            name="privacy_destruction_evidence_execution_version_not_empty",
        ),
        CheckConstraint(
            "result_status IN ('completed', 'completed_with_retention')",
            name="privacy_destruction_evidence_result_status_check",
        ),
        CheckConstraint(
            "jsonb_typeof(categories_deleted) = 'array' "
            "AND categories_deleted <@ "
            "'[\"account\", \"profile\", \"contact\", \"membership\", "
            "\"registration\", \"credential\", \"session\", \"device\", "
            "\"synced_contact\", \"avatar\", \"privacy_request_content\", "
            "\"prayer_activity\", \"legal_acceptance\", \"feedback\", "
            "\"web_registration_intent\", \"questionnaire_answer\", "
            "\"lineage_declaration\"]'::jsonb",
            name="privacy_destruction_evidence_categories_deleted_check",
        ),
        CheckConstraint(
            "jsonb_typeof(categories_retained) = 'array' "
            "AND categories_retained <@ "
            "'[\"account\", \"profile\", \"contact\", \"membership\", "
            "\"registration\", \"credential\", \"session\", \"device\", "
            "\"synced_contact\", \"avatar\", \"privacy_request_content\", "
            "\"prayer_activity\", \"legal_acceptance\", \"feedback\", "
            "\"web_registration_intent\", \"questionnaire_answer\", "
            "\"financial_evidence\"]'::jsonb",
            name="privacy_destruction_evidence_categories_retained_check",
        ),
        CheckConstraint(
            "retention_until IS NULL OR retention_until >= completed_at",
            name="privacy_destruction_evidence_retention_after_completed_check",
        ),
        Index(
            "privacy_destruction_evidence_subject_ref_hash_idx",
            "subject_ref_hash",
        ),
        Index(
            "privacy_destruction_evidence_completed_at_idx",
            "completed_at",
        ),
    )

    id: Mapped[UUID] = uuid_pk()
    subject_ref_hash: Mapped[str] = mapped_column(Text, nullable=False)
    execution_version: Mapped[str] = mapped_column(Text, nullable=False)
    result_status: Mapped[str] = mapped_column(Text, nullable=False)
    completed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    categories_deleted: Mapped[list[str]] = mapped_column(
        JSONB,
        nullable=False,
        server_default=text("'[]'::jsonb"),
    )
    categories_retained: Mapped[list[str]] = mapped_column(
        JSONB,
        nullable=False,
        server_default=text("'[]'::jsonb"),
    )
    retention_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = timestamptz_now()


class PrivacyRetainedFinancialEvidence(Base):
    __tablename__ = "privacy_retained_financial_evidence"
    __table_args__ = (
        CheckConstraint(
            "btrim(subject_ref_hash) <> ''",
            name="privacy_retained_financial_evidence_subject_hash_not_empty",
        ),
        CheckConstraint(
            "financial_state IN ('succeeded', 'paid', 'refunded')",
            name="privacy_retained_financial_evidence_state_check",
        ),
        CheckConstraint(
            "amount > 0",
            name="privacy_retained_financial_evidence_amount_positive",
        ),
        CheckConstraint(
            "btrim(currency) <> ''",
            name="privacy_retained_financial_evidence_currency_not_empty",
        ),
        CheckConstraint(
            "retention_basis_code = 'finalized_event_registration_financial'",
            name="privacy_retained_financial_evidence_basis_check",
        ),
        CheckConstraint(
            "retention_until >= created_at",
            name="privacy_retained_financial_evidence_retention_after_created",
        ),
        UniqueConstraint(
            "source_registration_id",
            name="privacy_retained_financial_evidence_source_registration_key",
        ),
        Index(
            "privacy_retained_financial_evidence_subject_ref_hash_idx",
            "subject_ref_hash",
        ),
        Index(
            "privacy_retained_financial_evidence_retention_until_idx",
            "retention_until",
        ),
    )

    id: Mapped[UUID] = uuid_pk()
    subject_ref_hash: Mapped[str] = mapped_column(Text, nullable=False)
    source_registration_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        nullable=False,
    )
    source_event_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        nullable=False,
    )
    financial_state: Mapped[str] = mapped_column(Text, nullable=False)
    amount: Mapped[int] = mapped_column(Integer, nullable=False)
    currency: Mapped[str] = mapped_column(Text, nullable=False)
    retention_basis_code: Mapped[str] = mapped_column(Text, nullable=False)
    retention_until: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
    )
    created_at: Mapped[datetime] = timestamptz_now()


class PrivacyRequest(Base):
    __tablename__ = "privacy_requests"
    __table_args__ = (
        CheckConstraint(
            "request_type IN ('data_export', 'deletion', 'correction', 'other')",
            name="privacy_requests_request_type_check",
        ),
        CheckConstraint(
            "status IN ('open', 'reviewed', 'resolved', 'rejected', 'closed')",
            name="privacy_requests_status_check",
        ),
        CheckConstraint(
            "message IS NULL OR char_length(message) <= 4000",
            name="privacy_requests_message_length_check",
        ),
        CheckConstraint(
            "resolution_note IS NULL OR char_length(resolution_note) <= 4000",
            name="privacy_requests_resolution_note_length_check",
        ),
        CheckConstraint(
            "identity_verified_at IS NULL OR identity_verified_at >= created_at",
            name="privacy_requests_identity_verified_order_check",
        ),
        CheckConstraint(
            "origin IN ('self_service', 'admin')",
            name="privacy_requests_origin_check",
        ),
        CheckConstraint(
            "admin_authorized_at IS NULL OR origin = 'admin'",
            name="privacy_requests_admin_authorization_origin_check",
        ),
        CheckConstraint(
            "admin_authorized_at IS NULL OR admin_authorized_at >= created_at",
            name="privacy_requests_admin_authorized_order_check",
        ),
        CheckConstraint(
            "processing_stopped_at IS NULL OR "
            "((origin = 'self_service' "
            "AND identity_verified_at IS NOT NULL "
            "AND processing_stopped_at >= identity_verified_at) OR "
            "(origin = 'admin' "
            "AND admin_authorized_at IS NOT NULL "
            "AND initiated_by_user_id IS NOT NULL "
            "AND processing_stopped_at >= admin_authorized_at))",
            name="privacy_requests_processing_stopped_order_check",
        ),
        CheckConstraint(
            "execution_started_at IS NULL OR "
            "(processing_stopped_at IS NOT NULL "
            "AND execution_started_at >= processing_stopped_at)",
            name="privacy_requests_execution_started_order_check",
        ),
        CheckConstraint(
            "completed_at IS NULL OR "
            "(execution_started_at IS NOT NULL "
            "AND completed_at >= execution_started_at)",
            name="privacy_requests_completed_order_check",
        ),
        CheckConstraint(
            "due_at IS NULL OR due_at >= created_at",
            name="privacy_requests_due_after_created_check",
        ),
        CheckConstraint(
            "failure_code IS NULL OR btrim(failure_code) <> ''",
            name="privacy_requests_failure_code_not_empty",
        ),
        CheckConstraint(
            "completed_at IS NULL OR failure_code IS NULL",
            name="privacy_requests_completed_without_failure_check",
        ),
        CheckConstraint(
            "destruction_evidence_id IS NULL OR completed_at IS NOT NULL",
            name="privacy_requests_evidence_after_completed_check",
        ),
        CheckConstraint(
            "pre_deletion_user_status IS NULL OR "
            "btrim(pre_deletion_user_status) <> ''",
            name="privacy_requests_pre_deletion_status_not_empty",
        ),
        CheckConstraint(
            "pre_deletion_user_status IS NULL OR "
            "pre_deletion_user_status <> 'deletion_pending'",
            name="privacy_requests_pre_deletion_status_not_pending",
        ),
        CheckConstraint(
            "processing_stopped_at IS NULL OR "
            "(pre_deletion_user_status IS NOT NULL AND "
            "btrim(pre_deletion_user_status) <> '')",
            name="privacy_requests_processing_requires_pre_status",
        ),
        CheckConstraint(
            "cancelled_at IS NULL OR processing_stopped_at IS NOT NULL",
            name="privacy_requests_cancelled_requires_processing_stop",
        ),
        CheckConstraint(
            "cancelled_at IS NULL OR cancelled_at >= processing_stopped_at",
            name="privacy_requests_cancelled_after_processing_stop",
        ),
        CheckConstraint(
            "cancelled_at IS NULL OR completed_at IS NULL",
            name="privacy_requests_cancelled_without_completion",
        ),
        CheckConstraint(
            "cancelled_at IS NULL OR destruction_evidence_id IS NULL",
            name="privacy_requests_cancelled_without_evidence",
        ),
        CheckConstraint(
            "cancelled_at IS NULL OR execution_started_at IS NULL",
            name="privacy_requests_cancelled_before_execution",
        ),
        Index("privacy_requests_user_created_idx", "user_id", text("created_at DESC")),
        Index(
            "privacy_requests_community_created_idx",
            "community_id",
            text("created_at DESC"),
        ),
        Index("privacy_requests_status_created_idx", "status", text("created_at DESC")),
        Index(
            "privacy_requests_destruction_evidence_id_idx",
            "destruction_evidence_id",
        ),
        Index(
            "privacy_requests_deletion_queue_idx",
            "created_at",
            "id",
            postgresql_where=text(
                "request_type = 'deletion' "
                "AND processing_stopped_at IS NOT NULL "
                "AND cancelled_at IS NULL "
                "AND completed_at IS NULL"
            ),
        ),
    )

    id: Mapped[UUID] = uuid_pk()
    user_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("app_users.id", ondelete="SET NULL"),
    )
    community_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("communities.id", ondelete="SET NULL"),
    )
    request_type: Mapped[str] = mapped_column(Text, nullable=False)
    message: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        server_default=text("'open'"),
    )
    resolution_note: Mapped[str | None] = mapped_column(Text)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    resolved_by: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("app_users.id", ondelete="SET NULL"),
    )
    identity_verified_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
    )
    origin: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        server_default=text("'self_service'"),
    )
    initiated_by_user_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
    )
    admin_authorized_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
    )
    processing_stopped_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
    )
    execution_started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    failure_code: Mapped[str | None] = mapped_column(Text)
    pre_deletion_user_status: Mapped[str | None] = mapped_column(Text)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    destruction_evidence_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("privacy_destruction_evidence.id", ondelete="SET NULL"),
    )
    created_at: Mapped[datetime] = timestamptz_now()
    updated_at: Mapped[datetime] = timestamptz_now()


class PrivacyErasureNotificationOutbox(Base):
    __tablename__ = "privacy_erasure_notification_outbox"
    __table_args__ = (
        CheckConstraint(
            "notification_kind IN ('completed', 'completed_with_retention')",
            name="privacy_erasure_notification_outbox_kind_check",
        ),
        CheckConstraint(
            "status IN ('pending', 'failed', 'sent', 'expired')",
            name="privacy_erasure_notification_outbox_status_check",
        ),
        CheckConstraint(
            "attempt_count >= 0",
            name="privacy_erasure_notification_outbox_attempt_count_check",
        ),
        CheckConstraint(
            "expires_at > created_at",
            name="privacy_erasure_notification_outbox_expiry_check",
        ),
        CheckConstraint(
            "btrim(encryption_key_id) <> ''",
            name="privacy_erasure_notification_outbox_key_id_not_empty",
        ),
        CheckConstraint(
            "failure_code IS NULL OR btrim(failure_code) <> ''",
            name="privacy_erasure_notification_outbox_failure_code_not_empty",
        ),
        CheckConstraint(
            "((status IN ('pending', 'failed') "
            "AND recipient_ciphertext IS NOT NULL AND recipient_nonce IS NOT NULL) "
            "OR (status IN ('sent', 'expired') "
            "AND recipient_ciphertext IS NULL AND recipient_nonce IS NULL))",
            name="privacy_erasure_notification_outbox_recipient_lifecycle_check",
        ),
        CheckConstraint(
            "((status = 'sent' AND sent_at IS NOT NULL) "
            "OR (status <> 'sent' AND sent_at IS NULL))",
            name="privacy_erasure_notification_outbox_sent_at_status_check",
        ),
        CheckConstraint(
            "status <> 'sent' OR failure_code IS NULL",
            name="privacy_erasure_notification_outbox_sent_without_failure_check",
        ),
        CheckConstraint(
            "last_attempt_at IS NULL OR last_attempt_at >= created_at",
            name="privacy_erasure_notification_outbox_attempt_after_created_check",
        ),
        CheckConstraint(
            "sent_at IS NULL OR sent_at >= created_at",
            name="privacy_erasure_notification_outbox_sent_after_created_check",
        ),
        UniqueConstraint(
            "privacy_request_id",
            name="privacy_erasure_notification_outbox_privacy_request_id_key",
        ),
        UniqueConstraint(
            "destruction_evidence_id",
            name="privacy_erasure_notification_outbox_evidence_id_key",
        ),
        Index(
            "privacy_erasure_notification_outbox_status_created_idx",
            "status",
            "created_at",
        ),
        Index(
            "privacy_erasure_notification_outbox_expires_at_idx",
            "expires_at",
        ),
    )

    id: Mapped[UUID] = uuid_pk()
    privacy_request_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("privacy_requests.id", ondelete="CASCADE"),
        nullable=False,
    )
    destruction_evidence_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("privacy_destruction_evidence.id", ondelete="RESTRICT"),
        nullable=False,
    )
    notification_kind: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        server_default=text("'pending'"),
    )
    recipient_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary)
    recipient_nonce: Mapped[bytes | None] = mapped_column(LargeBinary)
    encryption_key_id: Mapped[str] = mapped_column(Text, nullable=False)
    attempt_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        server_default=text("0"),
    )
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    failure_code: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = timestamptz_now()
    updated_at: Mapped[datetime] = timestamptz_now()


class ProfileContactVisibility(Base):
    __tablename__ = "profile_contact_visibility"
    __table_args__ = (
        Index(
            "profile_contact_visibility_directory_user_idx",
            "user_id",
            postgresql_where=text("show_in_community_directory = true"),
        ),
    )

    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("app_users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    show_in_community_directory: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        server_default=text("false"),
    )
    share_phone: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        server_default=text("false"),
    )
    share_email: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        server_default=text("false"),
    )
    share_birth_date: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        server_default=text("false"),
    )
    share_hebrew_birth_date: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        server_default=text("false"),
    )
    share_city: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        server_default=text("false"),
    )
    share_hebrew_name: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        server_default=text("false"),
    )
    birthday_reminders_enabled: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        server_default=text("false"),
    )
    created_at: Mapped[datetime] = timestamptz_now()
    updated_at: Mapped[datetime] = timestamptz_now()


class SyncedContact(Base):
    __tablename__ = "synced_contacts"
    __table_args__ = (Index("synced_contacts_user_id_idx", "user_id"),)

    id: Mapped[UUID] = uuid_pk()
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("app_users.id", ondelete="CASCADE"),
        nullable=False,
    )
    name: Mapped[str | None] = mapped_column(Text)
    phone_hash: Mapped[str | None] = mapped_column(Text)
    email_hash: Mapped[str | None] = mapped_column(Text)
    birthday: Mapped[date | None] = mapped_column(Date)
    consented_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = timestamptz_now()


class PushNotificationJob(Base):
    __tablename__ = "push_notification_jobs"
    __table_args__ = (
        CheckConstraint(
            (
                "notification_kind IN ('event_created', 'event_updated', "
                "'event_cancelled', 'registration_confirmed', "
                "'registration_rejected', 'waitlist_available', 'news', 'manual')"
            ),
            name="push_notification_jobs_notification_kind_check",
        ),
        CheckConstraint(
            (
                "audience IN ('event_registrants', 'community_members', "
                "'single_user', 'manual_tokens')"
            ),
            name="push_notification_jobs_audience_check",
        ),
        CheckConstraint(
            (
                "status IN ('queued', 'processing', 'sent', 'partially_sent', "
                "'failed', 'cancelled')"
            ),
            name="push_notification_jobs_status_check",
        ),
        Index(
            "push_notification_jobs_community_created_at_idx",
            "community_id",
            text("created_at DESC"),
        ),
        Index("push_notification_jobs_event_id_idx", "event_id"),
        Index("push_notification_jobs_status_queued_at_idx", "status", "queued_at"),
        Index("push_notification_jobs_created_by_idx", "created_by"),
        Index(
            "push_notification_jobs_target_user_id_idx",
            "target_user_id",
            postgresql_where=text("target_user_id IS NOT NULL"),
        ),
    )

    id: Mapped[UUID] = uuid_pk()
    community_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("communities.id", ondelete="CASCADE"),
    )
    created_by: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("app_users.id", ondelete="SET NULL"),
    )
    notification_kind: Mapped[str] = mapped_column(Text, nullable=False)
    audience: Mapped[str] = mapped_column(Text, nullable=False)
    event_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("events.id", ondelete="CASCADE"),
    )
    occurrence_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("event_occurrences.id", ondelete="SET NULL"),
    )
    registration_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("event_registrations.id", ondelete="CASCADE"),
    )
    target_user_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("app_users.id", ondelete="CASCADE"),
    )
    title: Mapped[str] = mapped_column(Text, nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    data: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        server_default=text("'{}'::jsonb"),
    )
    status: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        server_default=text("'queued'"),
    )
    queued_at: Mapped[datetime] = timestamptz_now()
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error_message: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = timestamptz_now()
    updated_at: Mapped[datetime] = timestamptz_now()


class PushNotificationDelivery(Base):
    __tablename__ = "push_notification_deliveries"
    __table_args__ = (
        CheckConstraint(
            "status IN ('queued', 'sent', 'failed', 'skipped', 'receipt_checked')",
            name="push_notification_deliveries_status_check",
        ),
        Index("push_notification_deliveries_job_id_idx", "job_id"),
        Index(
            "push_notification_deliveries_status_created_at_idx",
            "status",
            "created_at",
        ),
        Index("push_notification_deliveries_user_id_idx", "user_id"),
        Index(
            "push_notification_deliveries_device_token_id_idx",
            "device_token_id",
            postgresql_where=text("device_token_id IS NOT NULL"),
        ),
        Index(
            "push_notification_deliveries_job_device_token_key",
            "job_id",
            "device_token_id",
            unique=True,
            postgresql_where=text("device_token_id IS NOT NULL"),
        ),
    )

    id: Mapped[UUID] = uuid_pk()
    job_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("push_notification_jobs.id", ondelete="CASCADE"),
        nullable=False,
    )
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("app_users.id", ondelete="CASCADE"),
        nullable=False,
    )
    device_token_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("device_tokens.id", ondelete="SET NULL"),
    )
    expo_push_token: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        server_default=text("'queued'"),
    )
    expo_ticket_id: Mapped[str | None] = mapped_column(Text)
    expo_receipt_id: Mapped[str | None] = mapped_column(Text)
    error_message: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = timestamptz_now()
    updated_at: Mapped[datetime] = timestamptz_now()
