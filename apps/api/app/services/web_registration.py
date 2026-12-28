from __future__ import annotations

import base64
import asyncio
import hashlib
import hmac
import json
import logging
import secrets
import unicodedata
from datetime import UTC, datetime, timedelta
from uuid import UUID

from fastapi import HTTPException, status
from pydantic import ValidationError
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from app.db.models.event_image import EventImage

from app.core.config import get_settings
from app.core.hashids import hash_ip_optional
from app.core.rate_limits import (
    SHARED_RATE_LIMIT_SCOPE_WEB_REGISTRATION,
    SharedRateLimitDimension,
    SharedRateLimitUnavailable,
    consume_shared_rate_limit,
)
from app.db.models.auth import WebRegistrationVerificationCode
from app.db.models.core import (
    AppUser,
    Event,
    EventOccurrence,
    EventRegistration,
    EventRegistrationAnswer,
    EventRegistrationForm,
    EventRegistrationFormField,
    EventRegistrationOptionSelection,
    LegalAcceptance,
    LegalDocument,
    Profile,
    WebRegistrationIdentityConflict,
    WebRegistrationIntent,
)
from app.schemas.registrations import RegisterEventRequest
from app.schemas.web_registration import (
    WebLegalAcceptance,
    WebQuestionnaireAnswer,
    WebRegistrationConfirmResult,
    WebRegistrationIntentCreated,
    WebRegistrationIntentRequest,
    WebRegistrationIntentStatus,
    WebRegistrationResendResult,
    WebRegistrationResult,
)
from app.services import auth as auth_service
from app.services import events as events_service
from app.services import registrations as registrations_service
from app.services.auth_tokens import hash_token
from app.services import web_participant_sessions
from app.services.event_public_slugs import get_canonical_public_slug
from app.services.jewish_programme_projection import project_jewish_programme_for_occurrence
from app.storage.event_images import EventImageStorageError, get_event_image_storage
from app.services.web_registration_email_service import (
    WebRegistrationEmailDeliveryError,
    send_web_registration_confirmation,
    send_web_registration_verification_code,
)
from app.services.web_registration_email_templates import (
    RegistrationConfirmationEmailContext,
    RegistrationConfirmationOption,
    RegistrationConfirmationProgrammeDay,
    RegistrationConfirmationProgrammeItem,
)

logger = logging.getLogger(__name__)

EMAIL_REQUIRED = "email_verification_required"
CONFIRMED = "confirmed"
FAILED = "failed"
VERIFICATION_CODE_GENERATION_MAX_ATTEMPTS = 10
IDENTITY_UNAVAILABLE_DETAIL = {
    "code": "identity_confirmation_unavailable",
    "message": "Не удалось автоматически подтвердить данные. Используйте восстановление доступа или обратитесь в поддержку.",
}
INVALID_CODE_DETAIL = {
    "code": "invalid_verification_code",
    "message": "Код недействителен или истёк",
}
FLOW_UNAVAILABLE_DETAIL = {
    "code": "registration_intent_not_available",
    "message": "Registration intent is not available",
}


def _now() -> datetime:
    return datetime.now(UTC)


def _error(code: int, error_code: str, message: str) -> HTTPException:
    return HTTPException(status_code=code, detail={"code": error_code, "message": message})


def _identity_unavailable() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail=IDENTITY_UNAVAILABLE_DETAIL,
    )


def _invalid_code() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail=INVALID_CODE_DETAIL,
    )


def _flow_unavailable() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail=FLOW_UNAVAILABLE_DETAIL,
    )


def _email_unavailable() -> HTTPException:
    return _error(
        status.HTTP_503_SERVICE_UNAVAILABLE,
        "email_delivery_unavailable",
        "Email delivery is temporarily unavailable",
    )


def _hash_dimension(purpose: str, value: str) -> str:
    return hash_token(f"web-registration:{purpose}:{value}")


def _rate_limit_unavailable() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail={
            "code": "service_unavailable",
            "message": "Registration is temporarily unavailable",
        },
    )


async def _consume_rate_limit(
    purpose: str,
    values: list[tuple[str, str | None]],
) -> None:
    """Consume one registration attempt in every present dimension.

    Every dimension of the request is consumed in one transaction, so a
    denied request never consumes a budget in another dimension and a
    concurrent request can never exceed a budget. The attempt is committed
    before the business work starts, so a rolled back intent never restores
    the budget and a denied request never sends a verification code.
    """
    settings = get_settings()
    dimensions = [
        SharedRateLimitDimension(
            scope=SHARED_RATE_LIMIT_SCOPE_WEB_REGISTRATION,
            bucket_key=_hash_dimension(f"{purpose}:{name}", value),
            max_attempts=settings.api_web_registration_rate_limit_max_attempts,
        )
        for name, value in values
        if value
    ]
    if not dimensions:
        return
    try:
        decision = await consume_shared_rate_limit(
            dimensions,
            window_seconds=settings.api_web_registration_rate_limit_window_seconds,
        )
    except SharedRateLimitUnavailable:
        raise _rate_limit_unavailable() from None
    if not decision.allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail={"code": "rate_limited", "message": "Too many requests"},
            headers={"Retry-After": str(decision.retry_after_seconds)},
        )


def _ip_signal(ip: str | None) -> str | None:
    return hash_ip_optional(ip)


async def _apply_submit_rate_limit(
    payload: WebRegistrationIntentRequest,
    ip: str | None,
) -> None:
    await _consume_rate_limit(
        "submit",
        [
            ("email", payload.email),
            ("phone", payload.phone),
            ("ip", _ip_signal(ip)),
        ],
    )


async def _apply_intent_rate_limit(
    purpose: str,
    intent: WebRegistrationIntent,
    ip: str | None,
) -> None:
    await _consume_rate_limit(
        purpose,
        [
            ("flow", intent.flow_token_hash),
            ("email", intent.email_normalized),
            ("phone", intent.phone_normalized),
            ("ip", _ip_signal(ip)),
        ],
    )


def _idempotency_hash(key: str) -> str:
    return _hash_dimension("idempotency", key)


def _flow_id(idempotency_hash: str) -> str:
    secret = get_settings().api_token_hash_secret.encode("utf-8")
    digest = hmac.new(
        secret,
        f"web-flow:{idempotency_hash}".encode(),
        hashlib.sha256,
    ).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def _flow_hash(flow_id: str) -> str | None:
    if len(flow_id) < 32 or len(flow_id) > 128:
        return None
    try:
        return hash_token(flow_id)
    except ValueError:
        return None


def _fingerprint(payload: WebRegistrationIntentRequest) -> str:
    value = payload.model_dump(mode="json", exclude={"idempotency_key"})
    canonical = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _questionnaire_changed() -> HTTPException:
    return _error(
        status.HTTP_409_CONFLICT,
        "questionnaire_changed",
        "Questionnaire changed",
    )


def _questionnaire_validation_error(message: str) -> HTTPException:
    return _error(
        status.HTTP_422_UNPROCESSABLE_ENTITY,
        "validation_error",
        message,
    )


def _normalize_questionnaire_answers(
    fields: list[EventRegistrationFormField],
    answers: list[WebQuestionnaireAnswer],
) -> list[dict[str, object]]:
    by_id = {field.id: field for field in fields}
    answer_ids = [answer.field_id for answer in answers]
    if len(answer_ids) != len(set(answer_ids)):
        raise _questionnaire_validation_error("Duplicate questionnaire field")
    if any(field_id not in by_id for field_id in answer_ids):
        raise _questionnaire_validation_error("Questionnaire field is not available")

    submitted = {answer.field_id: answer for answer in answers}
    if any(field.required and field.id not in submitted for field in fields):
        raise _questionnaire_validation_error("Required questionnaire answer is missing")

    normalized: list[dict[str, object]] = []
    for answer in answers:
        field = by_id[answer.field_id]
        value = answer.value
        validation = field.validation_payload

        if field.field_type in {"short_text", "long_text"}:
            if not isinstance(value, str):
                raise _questionnaire_validation_error("Questionnaire answer type is invalid")
            if field.field_type == "long_text":
                normalized_value = value.replace("\r\n", "\n").replace("\r", "\n").strip()
                if any(
                    unicodedata.category(character).startswith("C")
                    and character != "\n"
                    for character in normalized_value
                ):
                    raise _questionnaire_validation_error("Questionnaire text is invalid")
            else:
                normalized_value = value.strip()
                if any(
                    unicodedata.category(character).startswith("C")
                    for character in normalized_value
                ):
                    raise _questionnaire_validation_error("Questionnaire text is invalid")
            if field.required and not normalized_value:
                raise _questionnaire_validation_error("Required questionnaire text is empty")
            minimum = validation.get("min_length")
            maximum = validation.get("max_length")
            if minimum is not None and len(normalized_value) < minimum:
                raise _questionnaire_validation_error("Questionnaire text is too short")
            if maximum is not None and len(normalized_value) > maximum:
                raise _questionnaire_validation_error("Questionnaire text is too long")
            stored_value: object = normalized_value
        elif field.field_type == "single_select":
            if not isinstance(value, str):
                raise _questionnaire_validation_error("Questionnaire answer type is invalid")
            allowed = {option["value"] for option in field.options_payload}
            if value not in allowed:
                raise _questionnaire_validation_error("Questionnaire option is invalid")
            stored_value = value
        elif field.field_type == "multi_select":
            if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
                raise _questionnaire_validation_error("Questionnaire answer type is invalid")
            if len(value) != len(set(value)):
                raise _questionnaire_validation_error("Duplicate questionnaire option")
            allowed = {option["value"] for option in field.options_payload}
            if any(item not in allowed for item in value):
                raise _questionnaire_validation_error("Questionnaire option is invalid")
            minimum = validation.get("min_selections")
            maximum = validation.get("max_selections")
            if field.required and not value:
                raise _questionnaire_validation_error("Required questionnaire answer is empty")
            if minimum is not None and len(value) < minimum:
                raise _questionnaire_validation_error("Too few questionnaire options")
            if maximum is not None and len(value) > maximum:
                raise _questionnaire_validation_error("Too many questionnaire options")
            stored_value = value
        elif field.field_type == "boolean":
            if not isinstance(value, bool):
                raise _questionnaire_validation_error("Questionnaire answer type is invalid")
            stored_value = value
        else:  # Database definitions are allowlisted, but fail closed if corrupted.
            raise _questionnaire_validation_error("Questionnaire field type is invalid")

        normalized.append({"field_id": str(field.id), "value": stored_value})
    return normalized


async def _validate_current_questionnaire(
    session: AsyncSession,
    payload: WebRegistrationIntentRequest,
) -> tuple[UUID | None, list[dict[str, object]] | None]:
    form = await session.scalar(
        select(EventRegistrationForm).where(
            EventRegistrationForm.event_id == payload.event_id,
            EventRegistrationForm.channel == "web",
            EventRegistrationForm.status == "published",
        ),
    )
    if form is None:
        if payload.questionnaire_form_id is not None or payload.answers:
            raise _questionnaire_changed()
        return None, None
    if payload.questionnaire_form_id != form.id:
        raise _questionnaire_changed()

    fields = list(
        await session.scalars(
            select(EventRegistrationFormField)
            .where(
                EventRegistrationFormField.form_id == form.id,
                EventRegistrationFormField.data_category == "ordinary",
            )
            .order_by(
                EventRegistrationFormField.sort_order,
                EventRegistrationFormField.id,
            ),
        ),
    )
    return form.id, _normalize_questionnaire_answers(fields, payload.answers)


async def _bound_questionnaire_answers(
    session: AsyncSession,
    intent: WebRegistrationIntent,
) -> tuple[list[EventRegistrationFormField], list[dict[str, object]]]:
    if intent.questionnaire_form_id is None:
        if intent.answer_payload:
            raise _flow_unavailable()
        return [], []
    form = await session.scalar(
        select(EventRegistrationForm).where(
            EventRegistrationForm.id == intent.questionnaire_form_id,
            EventRegistrationForm.event_id == intent.event_id,
            EventRegistrationForm.channel == "web",
            EventRegistrationForm.status.in_(("published", "retired")),
        ),
    )
    if form is None:
        raise _flow_unavailable()
    fields = list(
        await session.scalars(
            select(EventRegistrationFormField)
            .where(
                EventRegistrationFormField.form_id == form.id,
                EventRegistrationFormField.data_category == "ordinary",
            )
            .order_by(
                EventRegistrationFormField.sort_order,
                EventRegistrationFormField.id,
            ),
        ),
    )
    try:
        answers = [
            WebQuestionnaireAnswer.model_validate(item)
            for item in (intent.answer_payload or [])
        ]
    except ValueError:
        raise _flow_unavailable() from None
    return fields, _normalize_questionnaire_answers(fields, answers)


def _new_verification_code() -> str:
    return f"{secrets.randbelow(1_000_000):06d}"


def _verification_code_hash(intent_id: UUID, code: str) -> str:
    return hash_token(f"web-registration-code:{intent_id}:{code}")


def _verify_verification_code(
    intent_id: UUID,
    code: str,
    code_hash: str,
) -> bool:
    try:
        submitted_hash = _verification_code_hash(intent_id, code)
    except ValueError:
        return False
    return hmac.compare_digest(submitted_hash, code_hash)


async def _new_unique_verification_code(
    session: AsyncSession,
    intent_id: UUID,
) -> tuple[str, str]:
    for _ in range(VERIFICATION_CODE_GENERATION_MAX_ATTEMPTS):
        code = _new_verification_code()
        code_hash = _verification_code_hash(intent_id, code)
        existing_id = await session.scalar(
            select(WebRegistrationVerificationCode.id)
            .where(
                WebRegistrationVerificationCode.registration_intent_id == intent_id,
                WebRegistrationVerificationCode.code_hash == code_hash,
            )
            .limit(1),
        )
        if existing_id is None:
            return code, code_hash
    raise _error(
        status.HTTP_500_INTERNAL_SERVER_ERROR,
        "verification_code_generation_unavailable",
        "Unable to generate verification code",
    )


def _code_expiry(now: datetime) -> datetime:
    return now + timedelta(
        minutes=get_settings().api_web_registration_code_ttl_minutes,
    )


async def _validate_references(
    session: AsyncSession,
    payload: WebRegistrationIntentRequest,
    *,
    free_only: bool,
) -> tuple[int, UUID | None, list[dict[str, object]] | None]:
    questionnaire_form_id, answers = await _validate_current_questionnaire(
        session,
        payload,
    )

    preflight = await registrations_service.preflight_registration(
        session,
        payload.event_id,
        RegisterEventRequest(
            occurrence_id=payload.occurrence_id,
            seats_count=payload.seats_count,
            option_selections=[item.model_dump() for item in payload.option_selections],
        ),
        free_only=free_only,
    )
    await _validated_legal_documents(
        session,
        [item.model_dump(mode="json") for item in payload.legal_acceptances],
        lock=False,
    )
    return preflight.seats_count, questionnaire_form_id, answers


async def _validated_legal_documents(
    session: AsyncSession,
    acceptance_payload: list[dict],
    *,
    lock: bool,
) -> list[LegalDocument]:
    acceptances = [WebLegalAcceptance.model_validate(item) for item in acceptance_payload]
    document_ids = [item.document_id for item in acceptances]
    if len(document_ids) != len(set(document_ids)):
        raise _error(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "validation_error",
            "Duplicate legal acceptance",
        )
    query = select(LegalDocument).where(LegalDocument.id.in_(document_ids))
    if lock:
        query = query.with_for_update()
    documents = list(await session.scalars(query))
    by_id = {item.id: item for item in documents}
    now = _now()
    document_types: list[str] = []
    ordered: list[LegalDocument] = []
    for acceptance in acceptances:
        document = by_id.get(acceptance.document_id)
        if document is None or document.content_hash != acceptance.content_hash:
            raise _error(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                "validation_error",
                "Legal document is not available",
            )
        if document.effective_at > now or (
            document.retired_at is not None and document.retired_at <= now
        ):
            raise _error(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                "validation_error",
                "Legal document is not available",
            )
        if document.document_type not in (
            "event_registration_consent",
            "privacy_policy",
        ):
            raise _error(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                "validation_error",
                "Legal document is not available",
            )
        document_types.append(document.document_type)
        ordered.append(document)
    if len(document_types) != len(set(document_types)):
        raise _error(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "validation_error",
            "Duplicate legal document type",
        )
    if document_types.count("event_registration_consent") != 1:
        raise _error(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "validation_error",
            "Event registration consent is required",
        )
    return ordered


async def _identity_state(
    session: AsyncSession,
    payload: WebRegistrationIntentRequest,
):
    email_user = await session.scalar(
        select(AppUser).where(func.lower(AppUser.email) == payload.email),
    )
    phone_user = await session.scalar(select(AppUser).where(AppUser.phone == payload.phone))
    deletion = any(
        user
        and (
            user.deletion_requested_at is not None
            or user.erased_at is not None
            or user.status == "deletion_pending"
        )
        for user in (email_user, phone_user)
    )
    if deletion:
        return "deletion_pending", None, None
    if email_user and phone_user and email_user.id != phone_user.id:
        return FAILED, None, (email_user.id, phone_user.id)
    if phone_user and not email_user:
        return FAILED, None, None
    matched = (
        email_user
        if email_user and (phone_user is None or phone_user.id == email_user.id)
        else None
    )
    return EMAIL_REQUIRED, matched.id if matched else None, None


async def _active_code(
    session: AsyncSession,
    intent_id: UUID,
    *,
    now: datetime,
    lock: bool,
) -> WebRegistrationVerificationCode | None:
    query = (
        select(WebRegistrationVerificationCode)
        .where(
            WebRegistrationVerificationCode.registration_intent_id == intent_id,
            WebRegistrationVerificationCode.consumed_at.is_(None),
            WebRegistrationVerificationCode.expires_at > now,
        )
        .order_by(
            WebRegistrationVerificationCode.created_at.desc(),
            WebRegistrationVerificationCode.id.desc(),
        )
        .limit(1)
    )
    if lock:
        query = query.with_for_update()
    return await session.scalar(query)


async def _issue_initial_code(
    session: AsyncSession,
    intent_id: UUID,
    ip: str | None,
) -> None:
    now = _now()
    intent = await session.scalar(
        select(WebRegistrationIntent)
        .where(WebRegistrationIntent.id == intent_id)
        .with_for_update(),
    )
    if (
        intent is None
        or intent.status != EMAIL_REQUIRED
        or intent.expires_at <= now
    ):
        await session.rollback()
        raise _flow_unavailable()
    if await _active_code(session, intent.id, now=now, lock=True) is not None:
        await session.commit()
        return

    await _apply_intent_rate_limit("issue", intent, ip)
    code, code_hash = await _new_unique_verification_code(session, intent.id)
    code_row = WebRegistrationVerificationCode(
        registration_intent_id=intent.id,
        code_hash=code_hash,
        expires_at=_code_expiry(now),
        attempt_count=0,
        created_at=now,
    )
    session.add(code_row)
    await session.flush()
    try:
        send_web_registration_verification_code(
            to_address=intent.email_normalized,
            code=code,
            expiration_minutes=get_settings().api_web_registration_code_ttl_minutes,
        )
    except WebRegistrationEmailDeliveryError:
        await session.rollback()
        raise _email_unavailable() from None
    await session.commit()


async def create_intent(
    session: AsyncSession,
    payload: WebRegistrationIntentRequest,
    ip: str | None,
    *,
    current_user: AppUser | None = None,
) -> WebRegistrationIntentCreated:
    profile_name_completion: tuple[Profile, str, str] | None = None
    if current_user is not None:
        current_user_id = current_user.id
        current_user = await session.scalar(
            select(AppUser)
            .where(AppUser.id == current_user_id)
            .with_for_update(),
        )
        if current_user is None:
            raise _error(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                "incomplete_account_profile",
                "Account profile is incomplete",
            )
        profile = await session.scalar(
            select(Profile).where(Profile.user_id == current_user.id).with_for_update(),
        )
        if (
            current_user.status != "active"
            or current_user.deletion_requested_at is not None
            or current_user.erased_at is not None
            or profile is None
            or not current_user.email
            or not profile.phone
        ):
            raise _error(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                "incomplete_account_profile",
                "Account profile is incomplete",
            )
        first_name = profile.first_name or payload.first_name
        last_name = profile.last_name or payload.last_name
        if not profile.first_name or not profile.last_name:
            profile_name_completion = (profile, first_name, last_name)
        try:
            payload = WebRegistrationIntentRequest.model_validate(
                {
                    **payload.model_dump(mode="json"),
                    "first_name": first_name,
                    "last_name": last_name,
                    "phone": profile.phone,
                    "email": current_user.email,
                    "account_choice": "without_password",
                },
            )
        except ValidationError:
            raise _error(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                "incomplete_account_profile",
                "Account profile is incomplete",
            ) from None

    key_hash = _idempotency_hash(payload.idempotency_key)
    fingerprint = _fingerprint(payload)
    flow_id = _flow_id(key_hash)
    existing = await session.scalar(
        select(WebRegistrationIntent).where(
            WebRegistrationIntent.idempotency_key_hash == key_hash,
        ),
    )
    if existing is not None:
        if current_user is not None and existing.matched_user_id != current_user.id:
            raise _error(
                status.HTTP_409_CONFLICT,
                "idempotency_conflict",
                "Idempotency key cannot be reused",
            )
        if existing.request_fingerprint_hash != fingerprint:
            raise _error(
                status.HTTP_409_CONFLICT,
                "idempotency_conflict",
                "Idempotency key cannot be reused",
            )
        if existing.status == CONFIRMED:
            registration = (
                await _find_final_registration(session, existing, existing.matched_user_id)
                if existing.matched_user_id is not None
                else None
            )
            response = WebRegistrationIntentCreated(
                flow_id=flow_id,
                next_step="completed",
                expires_at=existing.expires_at,
                outcome=existing.registration_outcome,
                registration=(
                    await _registration_result(session, registration)
                    if registration is not None
                    else None
                ),
            )
            await session.rollback()
            return response
        await events_service.require_web_registration_event(
            session,
            payload.event_id,
            for_update=True,
        )
        if existing.expires_at <= _now():
            raise _flow_unavailable()
        if existing.status == FAILED:
            raise _identity_unavailable()
        if existing.status != EMAIL_REQUIRED:
            raise _flow_unavailable()
        intent_id = existing.id
        intent_expires_at = existing.expires_at
        await session.rollback()
    else:
        event = await events_service.require_web_registration_event(
            session,
            payload.event_id,
            for_update=True,
        )
        await _apply_submit_rate_limit(payload, ip)
        seats_count, questionnaire_form_id, normalized_answers = (
            await _validate_references(
                session,
                payload,
                free_only=(
                    event.registration_mode
                    == events_service.FREE_WEB_REGISTRATION_MODE
                ),
            )
        )
        early_duplicate = None
        if current_user is not None:
            early_duplicate = await registrations_service.find_free_registration_duplicate(
                session,
                user=current_user,
                event_id=payload.event_id,
                payload=RegisterEventRequest(
                    occurrence_id=payload.occurrence_id,
                    seats_count=payload.seats_count,
                    option_selections=[item.model_dump() for item in payload.option_selections],
                ),
            )
            intent_status = (
                CONFIRMED
                if early_duplicate is not None or current_user.email_verified_at is not None
                else EMAIL_REQUIRED
            )
            matched_user_id = current_user.id
            conflict_users = None
        else:
            intent_status, matched_user_id, conflict_users = await _identity_state(
                session,
                payload,
            )
        if intent_status == "deletion_pending":
            await session.rollback()
            raise _identity_unavailable()
        now = _now()
        intent = WebRegistrationIntent(
            flow_token_hash=hash_token(flow_id),
            event_id=payload.event_id,
            occurrence_id=payload.occurrence_id,
            questionnaire_form_id=questionnaire_form_id,
            matched_user_id=matched_user_id,
            first_name=payload.first_name,
            last_name=payload.last_name,
            email_normalized=payload.email,
            phone_normalized=payload.phone,
            seats_count=seats_count,
            option_payload=[
                item.model_dump(mode="json") for item in payload.option_selections
            ],
            answer_payload=(
                normalized_answers
                if intent_status in {EMAIL_REQUIRED, CONFIRMED}
                else None
            ),
            legal_acceptance_payload=[
                item.model_dump(mode="json") for item in payload.legal_acceptances
            ],
            account_choice=payload.account_choice,
            status=intent_status,
            idempotency_key_hash=key_hash,
            request_fingerprint_hash=fingerprint,
            created_at=now,
            expires_at=now
            + timedelta(hours=get_settings().api_web_registration_intent_ttl_hours),
        )
        session.add(intent)
        confirmation_context: RegistrationConfirmationEmailContext | None = None
        try:
            await session.flush()
        except IntegrityError:
            await session.rollback()
            existing = await session.scalar(
                select(WebRegistrationIntent).where(
                    WebRegistrationIntent.idempotency_key_hash == key_hash,
                ),
            )
            if existing is None:
                raise
            if existing.request_fingerprint_hash != fingerprint:
                raise _error(
                    status.HTTP_409_CONFLICT,
                    "idempotency_conflict",
                    "Idempotency key cannot be reused",
                )
            if existing.expires_at <= _now():
                raise _flow_unavailable()
            resolved_status = existing.status
            intent_id = existing.id
            intent_expires_at = existing.expires_at
            await session.rollback()
        else:
            if current_user is not None and intent_status == CONFIRMED:
                if early_duplicate is not None:
                    registration = early_duplicate
                    registration_created = False
                    try:
                        await _validate_duplicate_questionnaire(
                            session,
                            intent=intent,
                            registration=registration,
                        )
                    except HTTPException:
                        await session.rollback()
                        raise
                else:
                    registration_write = await registrations_service.register_user_for_event(
                        session,
                        user=current_user,
                        event_id=intent.event_id,
                        payload=_registration_payload(intent),
                        source_channel="public_web",
                        member_community_ids=(),
                    )
                    registration = registration_write.registration
                    registration_created = registration_write.created
                    if not registration_created:
                        try:
                            await _validate_duplicate_questionnaire(
                                session,
                                intent=intent,
                                registration=registration,
                            )
                        except HTTPException:
                            await session.rollback()
                            raise
                if registration_created:
                    await _create_legal_acceptances(
                        session,
                        intent=intent,
                        user=current_user,
                        registration=registration,
                        now=now,
                    )
                    await _create_questionnaire_answers(
                        session,
                        intent=intent,
                        event=event,
                        registration=registration,
                        now=now,
                    )
                intent.confirmed_at = now
                intent.answer_payload = None
                intent.registration_outcome = (
                    "created" if registration_created else "already_registered"
                )
                intent.registration_id = registration.id
                if registration_created and registration.status == CONFIRMED:
                    confirmation_context = await _confirmation_email_context(
                        session,
                        event=event,
                        registration=registration,
                        user=current_user,
                    )
            if conflict_users:
                session.add(
                    WebRegistrationIdentityConflict(
                        registration_intent_id=intent.id,
                        category="email_phone_different_users",
                        email_user_id=conflict_users[0],
                        phone_user_id=conflict_users[1],
                        status="open",
                    ),
                )
            if profile_name_completion is not None:
                profile, first_name, last_name = profile_name_completion
                if not profile.first_name:
                    profile.first_name = first_name
                if not profile.last_name:
                    profile.last_name = last_name
                profile.updated_at = now
            await session.commit()
            resolved_status = intent.status
            intent_id = intent.id
            intent_expires_at = intent.expires_at
        if resolved_status == FAILED:
            raise _identity_unavailable()
        if resolved_status == CONFIRMED:
            if confirmation_context is not None:
                await _deliver_confirmation_email(confirmation_context)
            completed_intent = await session.get(WebRegistrationIntent, intent_id)
            if completed_intent is None or completed_intent.matched_user_id is None:
                raise _flow_unavailable()
            registration = await _find_final_registration(
                session,
                completed_intent,
                completed_intent.matched_user_id,
            )
            if registration is None:
                raise _flow_unavailable()
            return WebRegistrationIntentCreated(
                flow_id=flow_id,
                next_step="completed",
                expires_at=intent_expires_at,
                outcome=completed_intent.registration_outcome,
                registration=await _registration_result(session, registration),
            )

    await _issue_initial_code(session, intent_id, ip)
    return WebRegistrationIntentCreated(
        flow_id=flow_id,
        expires_at=intent_expires_at,
    )


async def resend_code(
    session: AsyncSession,
    flow_id: str,
    ip: str | None,
) -> WebRegistrationResendResult:
    token_hash = _flow_hash(flow_id)
    if token_hash is None:
        raise _flow_unavailable()
    now = _now()
    intent = await session.scalar(
        select(WebRegistrationIntent)
        .where(WebRegistrationIntent.flow_token_hash == token_hash)
        .with_for_update(),
    )
    if (
        intent is None
        or intent.status != EMAIL_REQUIRED
        or intent.expires_at <= now
    ):
        await session.rollback()
        raise _flow_unavailable()

    await _apply_intent_rate_limit("resend", intent, ip)
    latest = await session.scalar(
        select(WebRegistrationVerificationCode)
        .where(WebRegistrationVerificationCode.registration_intent_id == intent.id)
        .order_by(
            WebRegistrationVerificationCode.created_at.desc(),
            WebRegistrationVerificationCode.id.desc(),
        )
        .limit(1)
        .with_for_update(),
    )
    cooldown = get_settings().api_web_registration_resend_cooldown_seconds
    if latest is not None:
        retry_after = int((latest.created_at + timedelta(seconds=cooldown) - now).total_seconds())
        if retry_after > 0:
            await session.rollback()
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail={"code": "resend_cooldown", "message": "Try again later"},
                headers={"Retry-After": str(retry_after)},
            )

    code, code_hash = await _new_unique_verification_code(session, intent.id)
    code_row = WebRegistrationVerificationCode(
        registration_intent_id=intent.id,
        code_hash=code_hash,
        expires_at=_code_expiry(now),
        attempt_count=0,
        created_at=now,
    )
    session.add(code_row)
    await session.flush()
    try:
        send_web_registration_verification_code(
            to_address=intent.email_normalized,
            code=code,
            expiration_minutes=get_settings().api_web_registration_code_ttl_minutes,
        )
    except WebRegistrationEmailDeliveryError:
        await session.rollback()
        raise _email_unavailable() from None

    await session.execute(
        update(WebRegistrationVerificationCode)
        .where(
            WebRegistrationVerificationCode.registration_intent_id == intent.id,
            WebRegistrationVerificationCode.id != code_row.id,
            WebRegistrationVerificationCode.consumed_at.is_(None),
        )
        .values(consumed_at=now)
        .execution_options(synchronize_session=False),
    )
    await session.commit()
    return WebRegistrationResendResult(expires_at=code_row.expires_at)


async def _record_invalid_attempt(
    session: AsyncSession,
    intent_id: UUID,
    now: datetime,
) -> None:
    code_row = await _active_code(session, intent_id, now=now, lock=True)
    if code_row is not None:
        code_row.attempt_count += 1
        if code_row.attempt_count >= get_settings().api_web_registration_code_max_attempts:
            code_row.consumed_at = now
    await session.commit()


def _is_deletion_blocked(user: AppUser | None) -> bool:
    return bool(
        user
        and (
            user.deletion_requested_at is not None
            or user.erased_at is not None
            or user.status == "deletion_pending"
        )
    )


async def _resolve_identity(
    session: AsyncSession,
    intent: WebRegistrationIntent,
    now: datetime,
) -> tuple[AppUser | None, tuple[AppUser, AppUser] | None, bool]:
    email_user = await session.scalar(
        select(AppUser)
        .where(func.lower(AppUser.email) == intent.email_normalized)
        .with_for_update(),
    )
    phone_user = await session.scalar(
        select(AppUser)
        .where(AppUser.phone == intent.phone_normalized)
        .with_for_update(),
    )
    if _is_deletion_blocked(email_user) or _is_deletion_blocked(phone_user):
        return None, None, True
    if any(user and user.status != "active" for user in (email_user, phone_user)):
        return None, None, False
    if email_user and phone_user and email_user.id != phone_user.id:
        return None, (email_user, phone_user), False
    if phone_user and email_user is None:
        return None, None, False

    if email_user is None:
        user = AppUser(
            email=intent.email_normalized,
            phone=intent.phone_normalized,
            password_hash=None,
            account_origin="web_guest",
            claim_state="unclaimed",
            claimed_at=None,
            status="active",
            email_verified_at=now,
            phone_verified_at=None,
        )
        session.add(user)
        await session.flush()
        session.add(_minimal_profile(user.id, intent))
        return user, None, False

    user = email_user
    if user.email_verified_at is None:
        user.email_verified_at = now
    user.updated_at = now
    if user.claim_state == "unclaimed" and phone_user is None:
        user.phone = intent.phone_normalized

    profile = await session.scalar(
        select(Profile).where(Profile.user_id == user.id).with_for_update(),
    )
    if profile is None:
        session.add(_minimal_profile(user.id, intent))
    elif user.claim_state == "unclaimed":
        _update_unclaimed_profile(profile, intent, now)
    return user, None, False


def _minimal_profile(
    user_id: UUID,
    intent: WebRegistrationIntent,
) -> Profile:
    full_name = f"{intent.first_name} {intent.last_name}"
    return Profile(
        user_id=user_id,
        first_name=intent.first_name,
        last_name=intent.last_name,
        full_name=full_name,
        display_name=full_name,
        email=intent.email_normalized,
        phone=intent.phone_normalized,
    )


def _update_unclaimed_profile(
    profile: Profile,
    intent: WebRegistrationIntent,
    now: datetime,
) -> None:
    full_name = f"{intent.first_name} {intent.last_name}"
    profile.first_name = intent.first_name
    profile.last_name = intent.last_name
    profile.full_name = full_name
    profile.display_name = full_name
    profile.email = intent.email_normalized
    profile.phone = intent.phone_normalized
    profile.updated_at = now


async def _mark_identity_failure(
    session: AsyncSession,
    intent: WebRegistrationIntent,
    conflict_users: tuple[AppUser, AppUser] | None,
    now: datetime,
) -> None:
    intent.status = FAILED
    intent.answer_payload = None
    if conflict_users is not None:
        existing = await session.scalar(
            select(WebRegistrationIdentityConflict).where(
                WebRegistrationIdentityConflict.registration_intent_id == intent.id,
            ),
        )
        if existing is None:
            session.add(
                WebRegistrationIdentityConflict(
                    registration_intent_id=intent.id,
                    category="email_phone_different_users",
                    email_user_id=conflict_users[0].id,
                    phone_user_id=conflict_users[1].id,
                    status="open",
                ),
            )
    await session.execute(
        update(WebRegistrationVerificationCode)
        .where(
            WebRegistrationVerificationCode.registration_intent_id == intent.id,
            WebRegistrationVerificationCode.consumed_at.is_(None),
        )
        .values(consumed_at=now)
        .execution_options(synchronize_session=False),
    )
    await session.commit()


async def _create_legal_acceptances(
    session: AsyncSession,
    *,
    intent: WebRegistrationIntent,
    user: AppUser,
    registration: EventRegistration,
    now: datetime,
) -> None:
    documents = await _validated_legal_documents(
        session,
        intent.legal_acceptance_payload,
        lock=True,
    )
    document_ids = [document.id for document in documents]
    existing_ids = set(
        await session.scalars(
            select(LegalAcceptance.legal_document_id).where(
                LegalAcceptance.registration_id == registration.id,
                LegalAcceptance.legal_document_id.in_(document_ids),
            ),
        ),
    )
    for document in documents:
        if document.id in existing_ids:
            continue
        session.add(
            LegalAcceptance(
                user_id=user.id,
                registration_id=registration.id,
                legal_document_id=document.id,
                accepted_at=now,
                acceptance_method=(
                    "authenticated_action"
                    if intent.status == CONFIRMED
                    else "checkbox_plus_email_verification"
                ),
                source_channel="public_web",
                evidence_version=(
                    "web-registration-authenticated-v1"
                    if intent.status == CONFIRMED
                    else "web-registration-email-code-v1"
                ),
            ),
        )


async def _create_questionnaire_answers(
    session: AsyncSession,
    *,
    intent: WebRegistrationIntent,
    event: Event,
    registration: EventRegistration,
    now: datetime,
) -> None:
    fields, answers = await _bound_questionnaire_answers(session, intent)
    if not answers:
        return
    by_id = {field.id: field for field in fields}
    if registration.occurrence_id is not None:
        occurrence = await session.get(EventOccurrence, registration.occurrence_id)
        if occurrence is None:
            raise _flow_unavailable()
        retention_anchor = occurrence.ends_at or occurrence.starts_at
    else:
        retention_anchor = event.ends_at or event.starts_at
    for answer in answers:
        field_id = UUID(str(answer["field_id"]))
        field = by_id[field_id]
        session.add(
            EventRegistrationAnswer(
                registration_id=registration.id,
                field_id=field.id,
                value_payload=answer["value"],
                created_at=now,
                purge_at=retention_anchor + timedelta(days=field.retention_days),
            ),
        )


async def _same_questionnaire_answers(
    session: AsyncSession,
    *,
    intent: WebRegistrationIntent,
    registration: EventRegistration,
) -> bool:
    _, submitted = await _bound_questionnaire_answers(session, intent)
    existing = list(
        await session.scalars(
            select(EventRegistrationAnswer).where(
                EventRegistrationAnswer.registration_id == registration.id,
            ),
        ),
    )
    submitted_by_field = {UUID(str(item["field_id"])): item["value"] for item in submitted}
    existing_by_field = {item.field_id: item.value_payload for item in existing}
    return (
        len(submitted_by_field) == len(submitted)
        and len(existing_by_field) == len(existing)
        and submitted_by_field == existing_by_field
    )


async def _validate_duplicate_questionnaire(
    session: AsyncSession,
    *,
    intent: WebRegistrationIntent,
    registration: EventRegistration,
) -> None:
    if not await _same_questionnaire_answers(
        session,
        intent=intent,
        registration=registration,
    ):
        raise registrations_service.already_registered_error(registration.id)


def _registration_payload(intent: WebRegistrationIntent) -> RegisterEventRequest:
    return RegisterEventRequest(
        occurrence_id=intent.occurrence_id,
        seats_count=intent.seats_count,
        option_selections=intent.option_payload,
    )


async def _registration_result(
    session: AsyncSession,
    registration: EventRegistration,
) -> WebRegistrationResult:
    selected_options = list(
        await session.scalars(
            select(EventRegistrationOptionSelection)
            .where(
                EventRegistrationOptionSelection.registration_id == registration.id,
            )
            .order_by(
                EventRegistrationOptionSelection.created_at,
                EventRegistrationOptionSelection.id,
            ),
        ),
    )
    selected_currencies = {option.currency for option in selected_options}
    if len(selected_currencies) > 1:
        raise _flow_unavailable()
    total_amount = (
        sum(option.total_amount for option in selected_options)
        if selected_options
        else None
    )
    total_currency = selected_options[0].currency if selected_options else None
    return WebRegistrationResult(
        id=registration.id,
        event_id=registration.event_id,
        occurrence_id=registration.occurrence_id,
        status=registration.status,
        seats_count=registration.seats_count,
        payment_status=registration.payment_status,
        total_amount=total_amount,
        total_currency=total_currency,
    )


def _replay_account_next_step(intent: WebRegistrationIntent, user: AppUser) -> str:
    if user.password_hash is not None:
        return "sign_in"
    return "request_set_password"


async def _find_final_registration(
    session: AsyncSession,
    intent: WebRegistrationIntent,
    user_id: UUID,
) -> EventRegistration | None:
    if intent.registration_id is not None:
        registration = await session.get(EventRegistration, intent.registration_id)
        if (
            registration is None
            or registration.event_id != intent.event_id
            or registration.user_id != user_id
            or registration.occurrence_id != intent.occurrence_id
            or registration.status
            not in registrations_service.DUPLICATE_BLOCKING_REGISTRATION_STATUSES
        ):
            return None
        return registration

    occurrence_condition = (
        EventRegistration.occurrence_id.is_(None)
        if intent.occurrence_id is None
        else EventRegistration.occurrence_id == intent.occurrence_id
    )
    registrations = list(
        await session.scalars(
        select(EventRegistration)
        .where(
            EventRegistration.event_id == intent.event_id,
            EventRegistration.user_id == user_id,
            occurrence_condition,
            EventRegistration.status.in_(
                registrations_service.DUPLICATE_BLOCKING_REGISTRATION_STATUSES,
            ),
        )
        )
    )
    return registrations[0] if len(registrations) == 1 else None


async def _confirmed_replay(
    session: AsyncSession,
    intent: WebRegistrationIntent,
) -> WebRegistrationConfirmResult:
    if intent.matched_user_id is None:
        await session.rollback()
        raise _flow_unavailable()
    user = await session.get(AppUser, intent.matched_user_id)
    registration = await _find_final_registration(session, intent, intent.matched_user_id)
    if user is None or registration is None:
        await session.rollback()
        raise _flow_unavailable()
    result = WebRegistrationConfirmResult(
        registration=await _registration_result(session, registration),
        account_next_step=_replay_account_next_step(intent, user),
        outcome=intent.registration_outcome,
    )
    await session.rollback()
    return result


def _safe_absolute_url(value: str | None) -> str | None:
    from urllib.parse import urlsplit
    if not value:
        return None
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc or parsed.username or parsed.password:
        return None
    return value


async def _confirmation_email_context(
    session: AsyncSession, *, event: Event, registration: EventRegistration, user: AppUser,
) -> RegistrationConfirmationEmailContext:
    profile = await session.scalar(select(Profile).where(Profile.user_id == user.id))
    participant_name = " ".join(part for part in ((profile.first_name if profile else None), (profile.last_name if profile else None)) if part) or (profile.display_name if profile else None) or "Участник"
    occurrence = None
    if registration.occurrence_id:
        occurrence = await session.scalar(select(EventOccurrence).where(EventOccurrence.id == registration.occurrence_id, EventOccurrence.event_id == event.id))
        if occurrence is None:
            raise _flow_unavailable()
    selections = list(await session.scalars(select(EventRegistrationOptionSelection).where(EventRegistrationOptionSelection.registration_id == registration.id).order_by(EventRegistrationOptionSelection.created_at, EventRegistrationOptionSelection.id)))
    options = tuple(RegistrationConfirmationOption(str(item.title_snapshot), item.description_snapshot, str(item.option_type_snapshot), item.quantity, item.unit_price_amount, item.total_amount, str(item.currency), item.is_donation, str(item.option_id) if item.option_id else None) for item in selections)
    currencies = {item.currency for item in options}
    total_amount = sum(item.total_amount for item in options) if len(currencies) <= 1 else None
    total_currency = next(iter(currencies)) if len(currencies) == 1 else None
    projected = project_jewish_programme_for_occurrence(event_kind=event.event_kind, event_starts_at=event.starts_at, occurrence_starts_at=occurrence.starts_at if occurrence else None, schedule=event.schedule)
    selected_ids = {item.option_id for item in options if item.option_id}
    programme_days: list[RegistrationConfirmationProgrammeDay] = []
    for raw_day in (projected or {}).get("days", []):
        if not isinstance(raw_day, dict): continue
        items = tuple(RegistrationConfirmationProgrammeItem(item.get("time") if isinstance(item.get("time"), str) else None, str(item.get("title") or ""), item.get("note") if isinstance(item.get("note"), str) else None, str(item.get("option_id")) in selected_ids) for item in raw_day.get("items", []) if isinstance(item, dict) and (item.get("option_id") is None or str(item.get("option_id")) in selected_ids) and item.get("title"))
        if items: programme_days.append(RegistrationConfirmationProgrammeDay(raw_day.get("date") if isinstance(raw_day.get("date"), str) else None, raw_day.get("label") if isinstance(raw_day.get("label"), str) else None, raw_day.get("note") if isinstance(raw_day.get("note"), str) else None, items))
    image = await session.scalar(select(EventImage).where(EventImage.event_id == event.id, EventImage.community_id == event.community_id, EventImage.status == "active", EventImage.deleted_at.is_(None)))
    privacy = await session.scalar(select(LegalDocument).where(LegalDocument.document_type == "privacy_policy", LegalDocument.effective_at <= _now(), (LegalDocument.retired_at.is_(None)) | (LegalDocument.retired_at > _now())).order_by(LegalDocument.effective_at.desc()).limit(1))
    slug = await get_canonical_public_slug(session, event.id)
    public_url = events_service.build_public_event_url(get_settings().public_web_base_url, slug.slug, registration.occurrence_id) if slug else None
    return RegistrationConfirmationEmailContext(to_address=user.email or "", participant_name=participant_name, event_title=event.title, occurrence_title=occurrence.title if occurrence else None, event_kind=event.event_kind, starts_at=occurrence.starts_at if occurrence else event.starts_at, ends_at=occurrence.ends_at if occurrence else event.ends_at, timezone=occurrence.timezone if occurrence else (event.timezone or "Europe/Moscow"), location_name=event.location_name, address=event.address, registration_status=registration.status, payment_status=registration.payment_status, seats_count=registration.seats_count, options=options, total_amount=total_amount, total_currency=total_currency, programme=tuple(programme_days), public_event_url=_safe_absolute_url(public_url), privacy_url=_safe_absolute_url(privacy.published_url if privacy else None), privacy_title=privacy.title if privacy else None, event_image_object_key=image.object_key if image else None)


async def _deliver_confirmation_email(
    context: RegistrationConfirmationEmailContext,
) -> None:
    try:
        event_image = None
        if context.event_image_object_key:
            try:
                event_image = (
                    await get_event_image_storage().read_image(
                        object_key=context.event_image_object_key,
                    )
                ).content
            except EventImageStorageError:
                logger.warning("Web registration confirmation event image unavailable")
        await asyncio.to_thread(
            send_web_registration_confirmation,
            context=context,
            event_image=event_image,
        )
    except WebRegistrationEmailDeliveryError:
        logger.warning("Web registration confirmation email delivery failed")


async def _confirm_once(
    session: AsyncSession,
    flow_id: str,
    code: str,
    ip: str | None,
    *,
    issue_participant_session: bool,
) -> tuple[
    WebRegistrationConfirmResult,
    RegistrationConfirmationEmailContext | None,
    web_participant_sessions.IssuedWebParticipantSession | None,
]:
    token_hash = _flow_hash(flow_id)
    if token_hash is None:
        raise _invalid_code()
    now = _now()
    intent = await session.scalar(
        select(WebRegistrationIntent)
        .where(WebRegistrationIntent.flow_token_hash == token_hash)
        .with_for_update(),
    )
    if intent is None:
        await session.rollback()
        raise _invalid_code()
    if intent.status == CONFIRMED:
        return await _confirmed_replay(session, intent), None, None
    if intent.status != EMAIL_REQUIRED or intent.expires_at <= now:
        await session.rollback()
        raise _invalid_code()

    try:
        event = await events_service.require_web_registration_event(
            session,
            intent.event_id,
            for_update=True,
        )
    except events_service.WebRegistrationUnavailableError:
        await session.rollback()
        raise

    await _apply_intent_rate_limit("confirm", intent, ip)
    submitted_hash = _verification_code_hash(intent.id, code)
    code_row = await session.scalar(
        select(WebRegistrationVerificationCode)
        .where(
            WebRegistrationVerificationCode.registration_intent_id == intent.id,
            WebRegistrationVerificationCode.code_hash == submitted_hash,
        )
        .with_for_update(),
    )
    if (
        code_row is None
        or code_row.consumed_at is not None
        or code_row.expires_at <= now
        or not _verify_verification_code(intent.id, code, code_row.code_hash)
    ):
        await _record_invalid_attempt(session, intent.id, now)
        raise _invalid_code()

    user, conflict_users, deletion_blocked = await _resolve_identity(
        session,
        intent,
        now,
    )
    if deletion_blocked:
        await session.delete(intent)
        await session.commit()
        raise _identity_unavailable()
    if user is None:
        await _mark_identity_failure(session, intent, conflict_users, now)
        raise _identity_unavailable()

    registration_write = await registrations_service.register_user_for_event(
        session,
        user=user,
        event_id=intent.event_id,
        payload=_registration_payload(intent),
        source_channel="public_web",
        member_community_ids=(),
    )
    registration = registration_write.registration
    if registration_write.created:
        await _create_legal_acceptances(
            session,
            intent=intent,
            user=user,
            registration=registration,
            now=now,
        )
        await _create_questionnaire_answers(
            session,
            intent=intent,
            event=event,
            registration=registration,
            now=now,
        )
    else:
        try:
            await _validate_duplicate_questionnaire(
                session,
                intent=intent,
                registration=registration,
            )
        except HTTPException:
            await session.rollback()
            raise

    set_password_code: str | None = None
    set_password_expires_at: datetime | None = None
    if user.password_hash is not None:
        account_next_step = "sign_in"
    else:
        account_next_step = "set_password"
        set_password_code, set_password_expires_at = (
            await auth_service.issue_set_password_handoff(session, user=user)
        )

    intent.status = CONFIRMED
    intent.confirmed_at = now
    intent.matched_user_id = user.id
    intent.answer_payload = None
    intent.registration_outcome = (
        "created" if registration_write.created else "already_registered"
    )
    intent.registration_id = registration.id
    await session.execute(
        update(WebRegistrationVerificationCode)
        .where(
            WebRegistrationVerificationCode.registration_intent_id == intent.id,
            WebRegistrationVerificationCode.consumed_at.is_(None),
        )
        .values(consumed_at=now)
        .execution_options(synchronize_session=False),
    )
    await session.flush()
    result = WebRegistrationConfirmResult(
        registration=await _registration_result(session, registration),
        account_next_step=account_next_step,
        set_password_code=set_password_code,
        set_password_expires_at=set_password_expires_at,
        outcome=intent.registration_outcome,
    )
    confirmation_context = (
        await _confirmation_email_context(session, event=event, registration=registration, user=user)
        if registration_write.created and registration.status == "confirmed" else None
    )
    issued = (
        await web_participant_sessions.issue(session, user=user, now=now)
        if issue_participant_session and user.password_hash is None
        else None
    )
    await session.commit()
    return result, confirmation_context, issued


async def confirm_email(
    session: AsyncSession,
    flow_id: str,
    code: str,
    ip: str | None,
) -> WebRegistrationConfirmResult:
    result, _ = await _confirm_email(
        session,
        flow_id,
        code,
        ip,
        issue_participant_session=False,
    )
    return result


async def confirm_email_with_participant_session(
    session: AsyncSession,
    flow_id: str,
    code: str,
    ip: str | None,
) -> tuple[
    WebRegistrationConfirmResult,
    web_participant_sessions.IssuedWebParticipantSession | None,
]:
    result, issued = await _confirm_email(
        session,
        flow_id,
        code,
        ip,
        issue_participant_session=True,
    )
    return result, issued


async def _confirm_email(
    session: AsyncSession,
    flow_id: str,
    code: str,
    ip: str | None,
    *,
    issue_participant_session: bool,
) -> tuple[
    WebRegistrationConfirmResult,
    web_participant_sessions.IssuedWebParticipantSession | None,
]:
    for attempt in range(2):
        try:
            result, confirmation_context, issued = await _confirm_once(
                session,
                flow_id,
                code,
                ip,
                issue_participant_session=issue_participant_session,
            )
            break
        except IntegrityError:
            await session.rollback()
            if attempt == 1:
                raise
    else:  # pragma: no cover - the loop always returns or raises.
        raise RuntimeError("unreachable confirmation state")

    if confirmation_context is not None:
        await _deliver_confirmation_email(confirmation_context)
    return result, issued


async def get_intent_status(
    session: AsyncSession,
    flow_id: str,
) -> WebRegistrationIntentStatus:
    token_hash = _flow_hash(flow_id)
    if token_hash is None:
        return WebRegistrationIntentStatus(state="not_available")
    intent = await session.scalar(
        select(WebRegistrationIntent).where(
            WebRegistrationIntent.flow_token_hash == token_hash,
        ),
    )
    if intent is None or intent.expires_at <= _now():
        return WebRegistrationIntentStatus(state="not_available")
    if intent.status == EMAIL_REQUIRED:
        return WebRegistrationIntentStatus(
            state=EMAIL_REQUIRED,
            expires_at=intent.expires_at,
        )
    if intent.status != CONFIRMED or intent.matched_user_id is None:
        return WebRegistrationIntentStatus(state="not_available")

    user = await session.get(AppUser, intent.matched_user_id)
    registration = await _find_final_registration(
        session,
        intent,
        intent.matched_user_id,
    )
    if user is None or registration is None:
        return WebRegistrationIntentStatus(state="not_available")
    return WebRegistrationIntentStatus(
        state=CONFIRMED,
        registration=await _registration_result(session, registration),
        account_next_step=_replay_account_next_step(intent, user),
        outcome=intent.registration_outcome,
    )
