from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import logging
import secrets
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from app.core.config import get_settings
from app.core.hashids import hash_ip_optional, hash_user_agent_optional
from app.core.passwords import hash_password, verify_password
from app.core.rate_limits import (
    SHARED_RATE_LIMIT_SCOPE_AUTH_EMAIL,
    LoginRateLimitDenied,
    LoginRateLimitReservation,
    LoginRateLimitUnavailable,
    RateLimitDecision,
    SharedRateLimitDimension,
    SharedRateLimitUnavailable,
    admit_login_attempt,
    consume_shared_rate_limit,
    release_login_pair_reservation,
)
from app.core.tokens import create_access_token, create_refresh_token
from app.db.models.auth import (
    AuthEmailVerificationCode,
    AuthSession,
    AuthSetPasswordCode,
    PasswordResetCode,
)
from app.db.models.core import (
    AppUser,
    Community,
    CommunityMembership,
    Invite,
    LegalAcceptance,
    LegalDocument,
    Profile,
)
from app.schemas.auth import (
    AppUserSummary,
    AcceptInviteResponse,
    AuthCodeConfirmResponse,
    AuthCodeRequestResponse,
    AuthTokenResponse,
    CommunitySummary,
    CommunityMembershipSummary,
    LogoutResponse,
    MeResponse,
    ProfileSummary,
    RegisterResponse,
    SignupLegalAcceptances,
    SignupLegalDocumentsResponse,
    SignupPrivacyPolicyResponse,
    SignupRequiredLegalDocumentResponse,
    RegisterWithInviteProfileInput,
    RegisterWithInviteResponse,
    normalize_device_name,
    normalize_email,
)
from app.services import authorization as authorization_service
from app.services import current_user_profile as current_user_profile_service
from app.services import web_participant_sessions
from app.services.auth_email_service import (
    AuthEmailDeliveryError,
    send_account_created_email,
    send_email_verification_email,
    send_password_reset_email,
    send_set_password_email,
)
from app.services.auth_tokens import hash_token, verify_token_hash

logger = logging.getLogger(__name__)

_AUTH_CODE_BYTES = 32
_EMAIL_CODE_DIGITS = 6
_EMAIL_CODE_HASH_PREFIX = "auth-email-code-v1:"
_PASSWORD_RESET_PURPOSE = "password_reset"
_EMAIL_VERIFICATION_PURPOSE = "email_verification"
_SET_PASSWORD_PURPOSE = "set_password"
_INVITE_ACTIVE_STATUS = "active"
_INVITE_USED_STATUS = "used"
_MEMBERSHIP_PENDING_STATUS = "pending"
_MEMBERSHIP_SUSPENDED_STATUS = "suspended"
_MEMBERSHIP_LEFT_STATUS = "left"
_REQUIRED_SIGNUP_LEGAL_DOCUMENT_TYPES = (
    "account_personal_data_consent",
    "user_agreement",
)
_SIGNUP_LEGAL_DOCUMENT_TYPES = (*_REQUIRED_SIGNUP_LEGAL_DOCUMENT_TYPES, "privacy_policy")
_MOBILE_SIGNUP_EVIDENCE_VERSION = "mobile-account-signup-v1"


class _AuthEmailRateLimiter:
    """Shared PostgreSQL limiter for the authentication email flows.

    The seam keeps one key-based entry point for the three authentication
    email purposes and keeps the persistent storage behind it, so the
    counters are shared by every API process and survive a restart.
    """

    async def consume(self, key: str) -> RateLimitDecision:
        settings = get_settings()
        return await consume_shared_rate_limit(
            [
                SharedRateLimitDimension(
                    scope=SHARED_RATE_LIMIT_SCOPE_AUTH_EMAIL,
                    bucket_key=key,
                    max_attempts=settings.api_auth_email_rate_limit_max_attempts,
                )
            ],
            window_seconds=settings.api_auth_email_rate_limit_window_seconds,
        )


_auth_email_rate_limiter = _AuthEmailRateLimiter()

AuthCodeModel = (
    type[AuthEmailVerificationCode]
    | type[AuthSetPasswordCode]
    | type[PasswordResetCode]
)


class AuthConflictError(HTTPException):
    def __init__(self, detail: str = "Conflict") -> None:
        super().__init__(status_code=status.HTTP_409_CONFLICT, detail=detail)


def _authentication_error(detail: str = "Invalid credentials") -> HTTPException:
    return authorization_service.AuthenticationRequiredError(detail)


def _now() -> datetime:
    return datetime.now(UTC)


@asynccontextmanager
async def _transaction_scope(session: AsyncSession) -> AsyncIterator[None]:
    if session.in_transaction():
        try:
            yield
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        return

    async with session.begin():
        yield


def _access_token_ttl() -> timedelta:
    return timedelta(minutes=get_settings().api_access_token_ttl_minutes)


def _refresh_token_ttl() -> timedelta:
    return timedelta(days=get_settings().api_refresh_token_ttl_days)


def _auth_code_ttl() -> timedelta:
    return timedelta(minutes=get_settings().api_auth_code_ttl_minutes)


def _auth_code_expiration_minutes() -> int:
    return get_settings().api_auth_code_ttl_minutes


def _auth_code_max_attempts() -> int:
    return get_settings().api_auth_code_max_attempts


def _issue_access_token(user: AppUser) -> tuple[str, datetime]:
    ttl = _access_token_ttl()
    expires_at = _now() + ttl
    return (
        create_access_token(
            user.id,
            expires_delta=ttl,
            auth_token_version=user.auth_token_version,
        ),
        expires_at,
    )


def _user_summary(user: AppUser) -> AppUserSummary:
    return AppUserSummary(
        id=user.id,
        email=user.email,
        phone=user.phone,
        status=user.status,
        email_verified_at=user.email_verified_at,
        phone_verified_at=user.phone_verified_at,
        last_login_at=user.last_login_at,
        created_at=user.created_at,
        updated_at=user.updated_at,
    )


def _profile_summary(profile: Profile | None) -> ProfileSummary | None:
    if profile is None:
        return None

    return current_user_profile_service.serialize_current_user_profile(profile)


def _membership_summary(
    membership: CommunityMembership,
) -> CommunityMembershipSummary:
    return CommunityMembershipSummary(
        id=membership.id,
        community_id=membership.community_id,
        role=membership.role,
        status=membership.status,
        joined_at=membership.joined_at,
        created_at=membership.created_at,
    )


def _community_summary(community: Community) -> CommunitySummary:
    return CommunitySummary(
        id=community.id,
        name=community.name,
        city=community.city,
        slug=community.slug,
    )


def _token_response(user: AppUser, refresh_token: str) -> AuthTokenResponse:
    access_token, expires_at = _issue_access_token(user)
    return AuthTokenResponse(
        access_token=access_token,
        refresh_token=refresh_token,
        expires_at=expires_at,
        user=_user_summary(user),
    )


def _refresh_token_hash_or_auth_error(refresh_token: str) -> str:
    try:
        return hash_token(refresh_token)
    except ValueError as exc:
        raise _authentication_error("Invalid refresh token") from exc


def _new_auth_code() -> str:
    """Create an opaque credential for the direct set-password handoff."""
    return secrets.token_urlsafe(_AUTH_CODE_BYTES)


def _new_manual_email_code() -> str:
    return f"{secrets.randbelow(10**_EMAIL_CODE_DIGITS):0{_EMAIL_CODE_DIGITS}d}"


def _email_code_hash(
    *,
    purpose: str,
    user_id: UUID,
    code: str,
) -> str:
    scoped_credential = f"{purpose}:{user_id}:{code}"
    return f"{_EMAIL_CODE_HASH_PREFIX}{hash_token(scoped_credential)}"


def _auth_email_rate_limit_key(purpose: str, normalized_email: str) -> str:
    return hash_token(f"auth-email:{purpose}:{normalized_email}")


def _auth_email_rate_limit_unavailable_error() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail="Auth email requests are temporarily unavailable",
    )


async def _consume_auth_email_rate_limit(
    purpose: str,
    normalized_email: str,
) -> None:
    """Consume one authentication email attempt for the normalized address.

    The attempt is committed in its own transaction before the business work
    starts, so a failed delivery or a rolled back business transaction never
    restores the budget. An unavailable storage fails closed.
    """
    try:
        decision = await _auth_email_rate_limiter.consume(
            _auth_email_rate_limit_key(purpose, normalized_email),
        )
    except SharedRateLimitUnavailable:
        raise _auth_email_rate_limit_unavailable_error() from None
    if not decision.allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many auth email requests",
            headers={"Retry-After": str(decision.retry_after_seconds)},
        )


def _login_rate_limited_error(retry_after_seconds: int) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail={
            "code": "rate_limited",
            "message": "Too many login attempts. Please try again later.",
        },
        headers={"Retry-After": str(retry_after_seconds)},
    )


def _login_rate_limit_unavailable_error() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail={
            "code": "service_unavailable",
            "message": "Login is temporarily unavailable. Please try again later.",
        },
    )


async def _admit_login_attempt(
    *,
    normalized_email: str,
    ip_address: str | None,
) -> LoginRateLimitReservation:
    """Reserve login capacity before any expensive password work."""
    try:
        return await admit_login_attempt(
            normalized_email=normalized_email,
            client_address=ip_address,
        )
    except LoginRateLimitDenied as exc:
        raise _login_rate_limited_error(exc.retry_after_seconds) from None
    except LoginRateLimitUnavailable:
        raise _login_rate_limit_unavailable_error() from None


async def _finalize_login_reservation(
    session: AsyncSession,
    reservation: LoginRateLimitReservation,
) -> None:
    """Release this request's reservation and commit the authentication work.

    The release runs inside the authentication transaction, so a successful
    login never acquires a second pooled connection while it holds the account
    lock. A storage failure rolls the whole transaction back and fails closed
    with the safe service-unavailable response.
    """
    try:
        await release_login_pair_reservation(session, reservation)
        await session.commit()
    except (LoginRateLimitUnavailable, SQLAlchemyError, OSError, TimeoutError):
        try:
            await session.rollback()
        except (SQLAlchemyError, OSError, TimeoutError):
            pass
        raise _login_rate_limit_unavailable_error() from None


_DUMMY_PASSWORD_HASH: str | None = None


def _dummy_password_hash() -> str:
    """Return a fixed-cost hash that equalizes work for unknown accounts."""
    global _DUMMY_PASSWORD_HASH
    if _DUMMY_PASSWORD_HASH is None:
        _DUMMY_PASSWORD_HASH = hash_password(secrets.token_urlsafe(32))
    return _DUMMY_PASSWORD_HASH


def _verify_login_password(password: str, user: AppUser | None) -> bool:
    """Verify a password with equivalent work for known and unknown accounts."""
    if user is None or not user.password_hash:
        return verify_password(password, _dummy_password_hash())

    return verify_password(password, user.password_hash)


def _invalid_or_expired_code_error(purpose_label: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail=f"Invalid or expired {purpose_label} code",
    )


def _email_verification_required_error() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Email not confirmed",
    )


def _requires_email_verification(user: AppUser) -> bool:
    return user.account_origin == "password_signup" and user.email_verified_at is None


def _email_request_response() -> AuthCodeRequestResponse:
    return AuthCodeRequestResponse()


def _confirm_response() -> AuthCodeConfirmResponse:
    return AuthCodeConfirmResponse()


async def _find_user_by_normalized_email(
    session: AsyncSession,
    email: str,
    *,
    for_update: bool = False,
) -> AppUser | None:
    statement = select(AppUser).where(
        AppUser.email.is_not(None),
        func.lower(AppUser.email) == email,
    )
    if for_update:
        statement = statement.with_for_update().execution_options(
            populate_existing=True,
        )
    return await session.scalar(statement)


async def _lock_user(session: AsyncSession, user_id: UUID) -> AppUser | None:
    """Lock the account row and reload it over any stale identity-map state."""
    return await session.get(
        AppUser,
        user_id,
        populate_existing=True,
        with_for_update=True,
    )


async def _invalidate_user_auth_codes(
    session: AsyncSession,
    model: AuthCodeModel,
    *,
    user_id: UUID,
    now: datetime,
) -> None:
    await session.execute(
        update(model)
        .where(
            model.user_id == user_id,
            model.consumed_at.is_(None),
        )
        .values(
            consumed_at=now,
            updated_at=now,
        )
        .execution_options(synchronize_session=False),
    )


async def _revoke_user_auth_sessions(
    session: AsyncSession,
    *,
    user_id: UUID,
    now: datetime,
) -> None:
    await session.execute(
        update(AuthSession)
        .where(AuthSession.user_id == user_id, AuthSession.revoked_at.is_(None))
        .values(revoked_at=now, updated_at=now)
        .execution_options(synchronize_session=False),
    )


async def _stage_auth_code_for_user(
    session: AsyncSession,
    model: AuthCodeModel,
    *,
    user: AppUser,
) -> str:
    """Lock the user, replace prior codes, and add a new code without committing."""
    locked_user = await _lock_user(session, user.id)
    if locked_user is None:
        raise AuthConflictError("User no longer exists")

    now = _now()
    code = _new_manual_email_code()
    await _invalidate_user_auth_codes(session, model, user_id=locked_user.id, now=now)
    session.add(
        model(
            user_id=locked_user.id,
            code_hash=_email_code_hash(
                purpose=_purpose_for_model(model),
                user_id=locked_user.id,
                code=code,
            ),
            expires_at=now + _auth_code_ttl(),
        ),
    )
    await session.flush()
    return code


async def _create_auth_code_for_user(
    session: AsyncSession,
    model: AuthCodeModel,
    *,
    user: AppUser,
) -> str:
    code = await _stage_auth_code_for_user(session, model, user=user)
    await session.commit()
    return code


async def _usable_email_auth_code(
    session: AsyncSession,
    model: AuthCodeModel,
    *,
    email: str,
    code: str,
) -> AuthEmailVerificationCode | AuthSetPasswordCode | PasswordResetCode:
    purpose_label = _purpose_label_for_model(model)
    user = await _find_user_by_normalized_email(session, email, for_update=True)
    if user is None:
        raise _invalid_or_expired_code_error(purpose_label)
    code_row = await session.scalar(
        select(model)
        .where(
            model.user_id == user.id,
            model.consumed_at.is_(None),
            model.code_hash.like(f"{_EMAIL_CODE_HASH_PREFIX}%"),
        )
        .order_by(model.created_at.desc())
        .with_for_update(),
    )
    # Evaluate expiry only after the account and code locks are held.
    now = _now()
    if (
        code_row is None
        or code_row.expires_at <= now
        or code_row.attempt_count >= _auth_code_max_attempts()
    ):
        raise _invalid_or_expired_code_error(purpose_label)

    expected_hash = _email_code_hash(
        purpose=_purpose_for_model(model),
        user_id=user.id,
        code=code,
    )
    if secrets.compare_digest(expected_hash, code_row.code_hash):
        return code_row

    code_row.attempt_count += 1
    code_row.updated_at = now
    if code_row.attempt_count >= _auth_code_max_attempts():
        code_row.consumed_at = now
    await session.commit()
    raise _invalid_or_expired_code_error(purpose_label)


async def _usable_direct_set_password_handoff(
    session: AsyncSession,
    *,
    code: str,
) -> AuthSetPasswordCode:
    try:
        code_hash = hash_token(code)
    except ValueError as exc:
        raise _invalid_or_expired_code_error("set-password") from exc

    usable_code = (
        AuthSetPasswordCode.code_hash == code_hash,
        AuthSetPasswordCode.consumed_at.is_(None),
    )
    user_id = await session.scalar(
        select(AuthSetPasswordCode.user_id).where(
            *usable_code,
            AuthSetPasswordCode.expires_at > _now(),
        ),
    )
    if user_id is None or await _lock_user(session, user_id) is None:
        raise _invalid_or_expired_code_error("set-password")

    code_row = await session.scalar(
        select(AuthSetPasswordCode).where(*usable_code).with_for_update(),
    )
    # Evaluate expiry only after the account and code locks are held.
    now = _now()
    if (
        code_row is None
        or code_row.expires_at <= now
        or not verify_token_hash(code, code_row.code_hash)
    ):
        raise _invalid_or_expired_code_error("set-password")
    return code_row


def _purpose_for_model(model: AuthCodeModel) -> str:
    if model is PasswordResetCode:
        return _PASSWORD_RESET_PURPOSE
    if model is AuthEmailVerificationCode:
        return _EMAIL_VERIFICATION_PURPOSE
    return _SET_PASSWORD_PURPOSE


def _purpose_label_for_model(model: AuthCodeModel) -> str:
    if model is PasswordResetCode:
        return "password reset"
    if model is AuthEmailVerificationCode:
        return "email verification"
    return "set-password"


def _log_auth_email_delivery_failure(purpose: str) -> None:
    logger.warning("Auth email delivery failed for %s flow", purpose)


def _send_password_reset_code(to_address: str, code: str) -> None:
    try:
        send_password_reset_email(
            to_address=to_address,
            code=code,
            expiration_minutes=_auth_code_expiration_minutes(),
        )
    except AuthEmailDeliveryError:
        _log_auth_email_delivery_failure(_PASSWORD_RESET_PURPOSE)


def _send_email_verification_code(to_address: str, code: str) -> None:
    try:
        send_email_verification_email(
            to_address=to_address,
            code=code,
            expiration_minutes=_auth_code_expiration_minutes(),
        )
    except AuthEmailDeliveryError:
        _log_auth_email_delivery_failure(_EMAIL_VERIFICATION_PURPOSE)


def _send_required_email_verification_code(to_address: str, code: str) -> None:
    """Raise AuthEmailDeliveryError unless the code was actually sent."""
    try:
        result = send_email_verification_email(
            to_address=to_address,
            code=code,
            expiration_minutes=_auth_code_expiration_minutes(),
        )
    except AuthEmailDeliveryError:
        raise
    except Exception as exc:  # noqa: BLE001 - hide rendering/config details from callers.
        raise AuthEmailDeliveryError(
            "Email verification delivery unavailable",
        ) from exc
    if not result.sent:
        raise AuthEmailDeliveryError("Email verification delivery unavailable")


def _email_delivery_unavailable_error() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail={
            "code": "email_delivery_unavailable",
            "message": "Email delivery is temporarily unavailable",
        },
    )


def _legal_documents_unavailable_error() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail={
            "code": "legal_documents_unavailable",
            "message": "Required legal documents are temporarily unavailable",
        },
    )


def _legal_documents_changed_error() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail={
            "code": "legal_documents_changed",
            "message": "Required legal documents have changed",
        },
    )


async def _current_signup_legal_documents(
    session: AsyncSession,
    *,
    lock: bool,
) -> dict[str, LegalDocument]:
    query = select(LegalDocument).where(
        LegalDocument.document_type.in_(_SIGNUP_LEGAL_DOCUMENT_TYPES),
        LegalDocument.effective_at <= _now(),
        LegalDocument.retired_at.is_(None),
    )
    if lock:
        query = query.with_for_update(read=True)
    documents = list(await session.scalars(query))
    by_type = {document.document_type: document for document in documents}
    if len(documents) != len(_SIGNUP_LEGAL_DOCUMENT_TYPES) or set(by_type) != set(
        _SIGNUP_LEGAL_DOCUMENT_TYPES,
    ) or any(
        urlsplit(document.published_url).scheme != "https"
        or not urlsplit(document.published_url).netloc
        for document in documents
    ):
        raise _legal_documents_unavailable_error()
    return by_type


async def get_signup_legal_documents(
    session: AsyncSession,
) -> SignupLegalDocumentsResponse:
    documents = await _current_signup_legal_documents(session, lock=False)
    return SignupLegalDocumentsResponse(
        documents=[
            SignupRequiredLegalDocumentResponse(
                id=documents[document_type].id,
                document_type=documents[document_type].document_type,
                version=documents[document_type].version,
                title=documents[document_type].title,
                content_hash=documents[document_type].content_hash,
                published_url=documents[document_type].published_url,
            )
            for document_type in _REQUIRED_SIGNUP_LEGAL_DOCUMENT_TYPES
        ],
        privacy_policy=SignupPrivacyPolicyResponse(
            id=documents["privacy_policy"].id,
            document_type=documents["privacy_policy"].document_type,
            version=documents["privacy_policy"].version,
            title=documents["privacy_policy"].title,
            content_hash=documents["privacy_policy"].content_hash,
            published_url=documents["privacy_policy"].published_url,
        ),
    )


async def _validated_signup_legal_documents(
    session: AsyncSession,
    *,
    legal_acceptances: SignupLegalAcceptances,
) -> list[LegalDocument]:
    current_documents = await _current_signup_legal_documents(session, lock=True)
    submitted = {
        "account_personal_data_consent": legal_acceptances.account_personal_data_consent,
        "user_agreement": legal_acceptances.user_agreement,
    }
    for document_type, acceptance in submitted.items():
        document = current_documents[document_type]
        if (
            document.id != acceptance.document_id
            or document.content_hash != acceptance.content_hash
        ):
            raise _legal_documents_changed_error()
    return [
        current_documents[document_type]
        for document_type in _REQUIRED_SIGNUP_LEGAL_DOCUMENT_TYPES
    ]


def _create_mobile_signup_legal_acceptances(
    *,
    user: AppUser,
    documents: list[LegalDocument],
    now: datetime,
) -> list[LegalAcceptance]:
    return [
        LegalAcceptance(
            user_id=user.id,
            registration_id=None,
            legal_document_id=document.id,
            accepted_at=now,
            acceptance_method="checkbox",
            source_channel="mobile",
            evidence_version=_MOBILE_SIGNUP_EVIDENCE_VERSION,
        )
        for document in documents
    ]


def _send_set_password_code(to_address: str, code: str) -> None:
    try:
        send_set_password_email(
            to_address=to_address,
            code=code,
            expiration_minutes=_auth_code_expiration_minutes(),
        )
    except AuthEmailDeliveryError:
        _log_auth_email_delivery_failure(_SET_PASSWORD_PURPOSE)


async def _notify_account_created(
    to_address: str,
    first_name: str | None,
) -> None:
    try:
        await run_in_threadpool(
            send_account_created_email,
            to_address=to_address,
            first_name=first_name,
        )
    except AuthEmailDeliveryError:
        _log_auth_email_delivery_failure("account_created")


def _new_refresh_session(
    user_id: UUID,
    refresh_token: str,
    *,
    now: datetime,
    device_name: str | None,
    ip_address: str | None,
    user_agent: str | None,
) -> AuthSession:
    return AuthSession(
        user_id=user_id,
        refresh_token_hash=hash_token(refresh_token),
        device_name=normalize_device_name(device_name),
        ip_hash=hash_ip_optional(ip_address),
        user_agent_hash=hash_user_agent_optional(user_agent),
        expires_at=now + _refresh_token_ttl(),
    )


def _invalid_invite_error() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail="Invalid or expired invite code",
    )


def _profile_from_invite_registration_input(
    *,
    user_id: UUID,
    community_id: UUID,
    profile_input: RegisterWithInviteProfileInput | None,
) -> Profile:
    profile = Profile(user_id=user_id, community_id=community_id)
    if profile_input is None:
        return profile

    full_name = profile_input.full_name
    if full_name is None:
        name_parts = [
            part
            for part in (profile_input.first_name, profile_input.last_name)
            if part is not None
        ]
        full_name = " ".join(name_parts) or None

    profile.display_name = profile_input.display_name or full_name
    profile.first_name = profile_input.first_name
    profile.last_name = profile_input.last_name
    profile.full_name = full_name
    profile.city = profile_input.city
    return profile


async def _find_invite_for_update_by_hash(
    session: AsyncSession,
    *,
    invite_code_hash: str,
) -> Invite | None:
    return await session.scalar(
        select(Invite)
        .where(Invite.code_hash == invite_code_hash)
        .with_for_update(),
    )


async def _find_membership_for_update(
    session: AsyncSession,
    *,
    user_id: UUID,
    community_id: UUID,
) -> CommunityMembership | None:
    return await session.scalar(
        select(CommunityMembership)
        .where(
            CommunityMembership.user_id == user_id,
            CommunityMembership.community_id == community_id,
        )
        .with_for_update(),
    )


def _validate_invite_for_use(
    *,
    invite: Invite,
    community: Community | None,
    now: datetime,
) -> None:
    if invite.status != _INVITE_ACTIVE_STATUS:
        raise _invalid_invite_error()
    if invite.expires_at is not None and invite.expires_at <= now:
        raise _invalid_invite_error()
    if invite.max_uses <= 0 or invite.used_count >= invite.max_uses:
        raise _invalid_invite_error()
    if invite.role not in authorization_service.SUPPORTED_ROLES:
        raise _invalid_invite_error()
    if community is None or not community.is_active:
        raise _invalid_invite_error()


async def _usable_invite_context_for_update(
    session: AsyncSession,
    *,
    invite_code_hash: str,
    now: datetime,
) -> tuple[Invite, Community]:
    invite = await _find_invite_for_update_by_hash(
        session,
        invite_code_hash=invite_code_hash,
    )
    if invite is None:
        raise _invalid_invite_error()

    community = await session.get(Community, invite.community_id)
    _validate_invite_for_use(invite=invite, community=community, now=now)
    if community is None:
        raise _invalid_invite_error()

    return invite, community


def _consume_invite(invite: Invite, *, user_id: UUID, now: datetime) -> None:
    invite.used_count += 1
    if invite.accepted_by is None:
        invite.accepted_by = user_id
    if invite.accepted_at is None:
        invite.accepted_at = now
    if invite.used_count >= invite.max_uses:
        invite.status = _INVITE_USED_STATUS


async def _accept_invite_membership_for_user(
    session: AsyncSession,
    *,
    invite: Invite,
    user_id: UUID,
    now: datetime,
) -> tuple[CommunityMembership, bool, bool]:
    membership = await _find_membership_for_update(
        session,
        user_id=user_id,
        community_id=invite.community_id,
    )
    if membership is not None:
        if membership.status == authorization_service.ACTIVE_STATUS:
            return membership, True, False
        if membership.status == _MEMBERSHIP_PENDING_STATUS:
            membership.role = invite.role
            membership.status = authorization_service.ACTIVE_STATUS
            membership.invited_by = invite.created_by
            membership.joined_at = membership.joined_at or now
            return membership, False, True
        if membership.status in {
            _MEMBERSHIP_SUSPENDED_STATUS,
            _MEMBERSHIP_LEFT_STATUS,
        }:
            raise AuthConflictError("Membership cannot be accepted in its current state")

        raise AuthConflictError("Membership cannot be accepted in its current state")

    membership = CommunityMembership(
        community_id=invite.community_id,
        user_id=user_id,
        role=invite.role,
        status=authorization_service.ACTIVE_STATUS,
        invited_by=invite.created_by,
        joined_at=now,
    )
    session.add(membership)
    return membership, False, True


async def create_password_reset_code(
    session: AsyncSession,
    *,
    email: str,
) -> AuthCodeRequestResponse:
    normalized_email = normalize_email(email)
    await _consume_auth_email_rate_limit(_PASSWORD_RESET_PURPOSE, normalized_email)

    user = await _find_user_by_normalized_email(session, normalized_email)
    if (
        user is None
        or user.status != authorization_service.ACTIVE_STATUS
        or user.email is None
        or user.password_hash is None
    ):
        return _email_request_response()

    code = await _create_auth_code_for_user(session, PasswordResetCode, user=user)
    _send_password_reset_code(user.email, code)
    return _email_request_response()


async def confirm_password_reset(
    session: AsyncSession,
    *,
    email: str,
    code: str,
    new_password: str,
) -> AuthCodeConfirmResponse:
    code_row = await _usable_email_auth_code(
        session,
        PasswordResetCode,
        email=email,
        code=code,
    )
    user = await _lock_user(session, code_row.user_id)
    if (
        user is None
        or user.status != authorization_service.ACTIVE_STATUS
        or user.password_hash is None
    ):
        raise _invalid_or_expired_code_error("password reset")

    now = _now()
    user.password_hash = hash_password(new_password)
    user.auth_token_version += 1
    user.updated_at = now
    await _revoke_user_auth_sessions(session, user_id=user.id, now=now)
    await _invalidate_user_auth_codes(
        session,
        PasswordResetCode,
        user_id=user.id,
        now=now,
    )
    await _invalidate_user_auth_codes(
        session,
        AuthSetPasswordCode,
        user_id=user.id,
        now=now,
    )
    await session.commit()
    return _confirm_response()


async def create_email_verification_code(
    session: AsyncSession,
    *,
    email: str,
) -> AuthCodeRequestResponse:
    normalized_email = normalize_email(email)
    await _consume_auth_email_rate_limit(
        _EMAIL_VERIFICATION_PURPOSE,
        normalized_email,
    )

    user = await _find_user_by_normalized_email(session, normalized_email)
    if (
        user is None
        or user.status != authorization_service.ACTIVE_STATUS
        or user.email is None
        or user.email_verified_at is not None
    ):
        return _email_request_response()

    code = await _stage_auth_code_for_user(
        session,
        AuthEmailVerificationCode,
        user=user,
    )
    try:
        _send_required_email_verification_code(user.email, code)
    except AuthEmailDeliveryError:
        # Fail-open on the response to avoid leaking account existence via
        # delivery outages; the staged replacement code is still rolled back
        # so the previous valid code stays usable.
        _log_auth_email_delivery_failure(_EMAIL_VERIFICATION_PURPOSE)
        await session.rollback()
        return _email_request_response()

    await session.commit()
    return _email_request_response()


async def confirm_email_verification(
    session: AsyncSession,
    *,
    email: str,
    code: str,
) -> AuthCodeConfirmResponse:
    code_row = await _usable_email_auth_code(
        session,
        AuthEmailVerificationCode,
        email=email,
        code=code,
    )
    user = await _lock_user(session, code_row.user_id)
    if user is None or user.status != authorization_service.ACTIVE_STATUS:
        raise _invalid_or_expired_code_error("email verification")

    now = _now()
    if user.email_verified_at is None:
        user.email_verified_at = now
    user.updated_at = now
    await _invalidate_user_auth_codes(
        session,
        AuthEmailVerificationCode,
        user_id=user.id,
        now=now,
    )
    await session.commit()
    return _confirm_response()


async def create_set_password_code(
    session: AsyncSession,
    *,
    email: str,
) -> AuthCodeRequestResponse:
    normalized_email = normalize_email(email)
    await _consume_auth_email_rate_limit(_SET_PASSWORD_PURPOSE, normalized_email)

    user = await _find_user_by_normalized_email(session, normalized_email)
    if (
        user is None
        or user.status != authorization_service.ACTIVE_STATUS
        or user.email is None
        or user.password_hash is not None
    ):
        return _email_request_response()

    code = await _create_auth_code_for_user(session, AuthSetPasswordCode, user=user)
    _send_set_password_code(user.email, code)
    return _email_request_response()


async def issue_set_password_handoff(
    session: AsyncSession,
    *,
    user: AppUser,
) -> tuple[str, datetime]:
    """Issue a hash-only set-password credential in the caller's transaction."""
    if user.password_hash is not None:
        raise AuthConflictError("Password is already set")

    now = _now()
    expires_at = now + _auth_code_ttl()
    code = _new_auth_code()
    await _invalidate_user_auth_codes(
        session,
        AuthSetPasswordCode,
        user_id=user.id,
        now=now,
    )
    session.add(
        AuthSetPasswordCode(
            user_id=user.id,
            code_hash=hash_token(code),
            expires_at=expires_at,
        ),
    )
    await session.flush()
    return code, expires_at


async def confirm_set_password(
    session: AsyncSession,
    *,
    email: str | None = None,
    code: str,
    new_password: str,
) -> AuthCodeConfirmResponse:
    if email is None:
        code_row = await _usable_direct_set_password_handoff(session, code=code)
    else:
        code_row = await _usable_email_auth_code(
            session,
            AuthSetPasswordCode,
            email=email,
            code=code,
        )
    user = await _lock_user(session, code_row.user_id)
    if user is None or user.status != authorization_service.ACTIVE_STATUS:
        raise _invalid_or_expired_code_error("set-password")
    if user.password_hash is not None:
        raise AuthConflictError("Password is already set")

    account_created_recipient: str | None = None
    account_created_first_name: str | None = None
    if email is None:
        account_created_recipient = user.email
        profile = await session.scalar(
            select(Profile).where(Profile.user_id == user.id),
        )
        if profile is not None:
            account_created_first_name = profile.first_name

    now = _now()
    user.password_hash = hash_password(new_password)
    user.claim_state = "claimed"
    user.claimed_at = now
    user.updated_at = now
    await _invalidate_user_auth_codes(
        session,
        AuthSetPasswordCode,
        user_id=user.id,
        now=now,
    )
    await web_participant_sessions.revoke_all_for_user(
        session,
        user_id=user.id,
        now=now,
    )
    await session.commit()
    if email is None and account_created_recipient is not None:
        await _notify_account_created(
            account_created_recipient,
            account_created_first_name,
        )
    return _confirm_response()


async def register_password_user_with_invite(
    session: AsyncSession,
    *,
    invite_code_hash: str,
    email: str,
    password: str,
    profile: RegisterWithInviteProfileInput | None,
    legal_acceptances: SignupLegalAcceptances,
    ip_address: str | None = None,
    user_agent: str | None = None,
) -> RegisterWithInviteResponse:
    normalized_email = normalize_email(email)
    refresh_token = create_refresh_token()

    try:
        async with _transaction_scope(session):
            now = _now()
            legal_documents = await _validated_signup_legal_documents(
                session,
                legal_acceptances=legal_acceptances,
            )
            invite, community = await _usable_invite_context_for_update(
                session,
                invite_code_hash=invite_code_hash,
                now=now,
            )
            existing_user = await _find_user_by_normalized_email(
                session,
                normalized_email,
            )
            if existing_user is not None:
                raise AuthConflictError("Email is already registered")

            user = AppUser(
                email=normalized_email,
                password_hash=hash_password(password),
                account_origin="invite",
                claim_state="claimed",
                claimed_at=now,
                status=authorization_service.ACTIVE_STATUS,
                last_login_at=now,
                updated_at=now,
            )
            session.add(user)
            await session.flush()

            session.add_all(
                _create_mobile_signup_legal_acceptances(
                    user=user,
                    documents=legal_documents,
                    now=now,
                ),
            )

            user_profile = _profile_from_invite_registration_input(
                user_id=user.id,
                community_id=invite.community_id,
                profile_input=profile,
            )
            membership, _, should_consume_invite = (
                await _accept_invite_membership_for_user(
                    session,
                    invite=invite,
                    user_id=user.id,
                    now=now,
                )
            )
            session.add(user_profile)
            session.add(
                _new_refresh_session(
                    user.id,
                    refresh_token,
                    now=now,
                    device_name=None,
                    ip_address=ip_address,
                    user_agent=user_agent,
                ),
            )
            if should_consume_invite:
                _consume_invite(invite, user_id=user.id, now=now)

            await session.flush()
    except IntegrityError as exc:
        await session.rollback()
        raise AuthConflictError("Email is already registered") from exc

    await session.refresh(user)
    await session.refresh(user_profile)
    await session.refresh(membership)

    access_token, expires_at = _issue_access_token(user)
    profile_summary = _profile_summary(user_profile)
    if profile_summary is None:
        raise RuntimeError("invite registration profile was not created")

    return RegisterWithInviteResponse(
        access_token=access_token,
        refresh_token=refresh_token,
        expires_at=expires_at,
        user=_user_summary(user),
        profile=profile_summary,
        membership=_membership_summary(membership),
        community=_community_summary(community),
    )


async def accept_invite_for_current_user(
    session: AsyncSession,
    *,
    invite_code_hash: str,
    current_user: AppUser,
) -> AcceptInviteResponse:
    try:
        async with _transaction_scope(session):
            now = _now()
            invite, community = await _usable_invite_context_for_update(
                session,
                invite_code_hash=invite_code_hash,
                now=now,
            )
            membership, already_member, should_consume_invite = (
                await _accept_invite_membership_for_user(
                    session,
                    invite=invite,
                    user_id=current_user.id,
                    now=now,
                )
            )
            if should_consume_invite:
                _consume_invite(invite, user_id=current_user.id, now=now)

            await session.flush()
    except IntegrityError as exc:
        await session.rollback()
        raise AuthConflictError("Membership already exists") from exc

    await session.refresh(membership)

    return AcceptInviteResponse(
        membership=_membership_summary(membership),
        community=_community_summary(community),
        already_member=already_member,
    )


async def register_password_user(
    session: AsyncSession,
    *,
    email: str,
    password: str,
    legal_acceptances: SignupLegalAcceptances,
) -> RegisterResponse:
    normalized_email = normalize_email(email)
    await _consume_auth_email_rate_limit(
        _EMAIL_VERIFICATION_PURPOSE,
        normalized_email,
    )
    try:
        async with _transaction_scope(session):
            legal_documents = await _validated_signup_legal_documents(
                session,
                legal_acceptances=legal_acceptances,
            )
            existing_user = await _find_user_by_normalized_email(session, normalized_email)
            if existing_user is not None:
                raise AuthConflictError("Email is already registered")

            now = _now()
            user = AppUser(
                email=normalized_email,
                password_hash=hash_password(password),
                account_origin="password_signup",
                claim_state="claimed",
                claimed_at=now,
                status=authorization_service.ACTIVE_STATUS,
            )
            session.add(user)
            await session.flush()
            session.add_all(
                _create_mobile_signup_legal_acceptances(
                    user=user,
                    documents=legal_documents,
                    now=now,
                ),
            )
            profile = Profile(user_id=user.id)
            session.add(profile)
            code = await _stage_auth_code_for_user(
                session,
                AuthEmailVerificationCode,
                user=user,
            )
            _send_required_email_verification_code(user.email, code)
    except IntegrityError as exc:
        await session.rollback()
        raise AuthConflictError("Email is already registered") from exc
    except AuthEmailDeliveryError:
        _log_auth_email_delivery_failure(_EMAIL_VERIFICATION_PURPOSE)
        await session.rollback()
        raise _email_delivery_unavailable_error() from None
    await session.refresh(user)
    await session.refresh(profile)

    return RegisterResponse(
        user=_user_summary(user),
        profile=_profile_summary(profile),
    )


async def login_password_user(
    session: AsyncSession,
    *,
    email: str,
    password: str,
    device_name: str | None = None,
    ip_address: str | None = None,
    user_agent: str | None = None,
) -> AuthTokenResponse:
    normalized_email = normalize_email(email)
    # Reserve capacity in every dimension before any expensive password work.
    # Admission commits in its own transaction, so a failed login keeps its
    # reservation even when this authentication transaction rolls back.
    reservation = await _admit_login_attempt(
        normalized_email=normalized_email,
        ip_address=ip_address,
    )

    user = await _find_user_by_normalized_email(
        session,
        normalized_email,
        for_update=True,
    )
    password_verified = _verify_login_password(password, user)
    if (
        user is None
        or user.status != authorization_service.ACTIVE_STATUS
        or not password_verified
    ):
        raise _authentication_error("Invalid email or password")

    if _requires_email_verification(user):
        # A valid password releases only its own reservation. Commit it before
        # raising, so this response cannot roll the release back, and create no
        # authenticated session.
        await _finalize_login_reservation(session, reservation)
        raise _email_verification_required_error()

    now = _now()
    refresh_token = create_refresh_token()
    session.add(
        _new_refresh_session(
            user.id,
            refresh_token,
            now=now,
            device_name=device_name,
            ip_address=ip_address,
            user_agent=user_agent,
        ),
    )
    user.last_login_at = now
    user.updated_at = now

    # Issue the access token while the account lock is still held, so a
    # concurrent password reset can only invalidate it, never inherit it.
    response = _token_response(user, refresh_token)
    # A valid password releases only its own reservation; unrelated concurrent
    # failures in the same bucket are preserved. Finalizing inside this
    # transaction keeps the account lock and needs no second connection.
    await _finalize_login_reservation(session, reservation)

    return response


async def refresh_session(
    session: AsyncSession,
    *,
    refresh_token: str,
    ip_address: str | None = None,
    user_agent: str | None = None,
) -> AuthTokenResponse:
    refresh_token_hash = _refresh_token_hash_or_auth_error(refresh_token)
    # Reject revoked or expired sessions before taking the account lock.
    session_user_id = await session.scalar(
        select(AuthSession.user_id).where(
            AuthSession.refresh_token_hash == refresh_token_hash,
            AuthSession.revoked_at.is_(None),
            AuthSession.expires_at > _now(),
        ),
    )
    if session_user_id is None:
        raise _authentication_error("Invalid refresh token")

    # Lock the account before the session row, matching the password reset
    # order, and revalidate the session against the locked account state.
    user = await _lock_user(session, session_user_id)
    if user is None or user.status != authorization_service.ACTIVE_STATUS:
        raise _authentication_error("Invalid refresh token")

    auth_session = await session.scalar(
        select(AuthSession)
        .where(
            AuthSession.refresh_token_hash == refresh_token_hash,
            AuthSession.user_id == user.id,
            AuthSession.revoked_at.is_(None),
        )
        .with_for_update(),
    )
    # Evaluate expiry only after the account and session locks are held.
    now = _now()
    if (
        auth_session is None
        or auth_session.expires_at <= now
        or not verify_token_hash(refresh_token, auth_session.refresh_token_hash)
    ):
        raise _authentication_error("Invalid refresh token")

    if _requires_email_verification(user):
        raise _email_verification_required_error()

    new_refresh_token = create_refresh_token()
    auth_session.revoked_at = now
    auth_session.updated_at = now
    session.add(
        _new_refresh_session(
            user.id,
            new_refresh_token,
            now=now,
            device_name=auth_session.device_name,
            ip_address=ip_address,
            user_agent=user_agent,
        ),
    )

    # Issue the access token while the account lock is still held, so a
    # concurrent password reset can only invalidate it, never inherit it.
    response = _token_response(user, new_refresh_token)
    await session.commit()

    return response


async def logout_session(
    session: AsyncSession,
    *,
    refresh_token: str,
) -> LogoutResponse:
    try:
        refresh_token_hash = hash_token(refresh_token)
    except ValueError:
        return LogoutResponse()

    auth_session = await session.scalar(
        select(AuthSession)
        .where(
            AuthSession.refresh_token_hash == refresh_token_hash,
            AuthSession.revoked_at.is_(None),
        )
        .with_for_update(),
    )
    if auth_session is not None and verify_token_hash(
        refresh_token,
        auth_session.refresh_token_hash,
    ):
        now = _now()
        auth_session.revoked_at = now
        auth_session.updated_at = now
        await web_participant_sessions.revoke_all_for_user(
            session,
            user_id=auth_session.user_id,
            now=now,
        )
        await session.commit()

    return LogoutResponse()


async def change_password(
    session: AsyncSession,
    *,
    current_user: AppUser,
    current_password: str,
    new_password: str,
) -> AuthCodeConfirmResponse:
    await authorization_service.require_active_admin_membership(
        session,
        current_user.id,
    )
    user = await _lock_user(session, current_user.id)
    if user is None or user.status != authorization_service.ACTIVE_STATUS:
        raise _authentication_error()

    if not verify_password(current_password, user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Current password is incorrect",
        )

    now = _now()
    user.password_hash = hash_password(new_password)
    user.auth_token_version += 1
    user.updated_at = now
    await _revoke_user_auth_sessions(session, user_id=user.id, now=now)
    await _invalidate_user_auth_codes(
        session,
        PasswordResetCode,
        user_id=user.id,
        now=now,
    )
    await _invalidate_user_auth_codes(
        session,
        AuthSetPasswordCode,
        user_id=user.id,
        now=now,
    )
    await session.commit()
    return _confirm_response()


async def get_me_summary(
    session: AsyncSession,
    *,
    current_user: AppUser,
) -> MeResponse:
    profile = await session.scalar(
        select(Profile).where(Profile.user_id == current_user.id),
    )
    memberships = list(
        await session.scalars(
            select(CommunityMembership)
            .where(
                CommunityMembership.user_id == current_user.id,
                CommunityMembership.status == authorization_service.ACTIVE_STATUS,
            )
            .order_by(CommunityMembership.created_at),
        ),
    )

    return MeResponse(
        user=_user_summary(current_user),
        profile=_profile_summary(profile),
        memberships=[_membership_summary(membership) for membership in memberships],
    )
