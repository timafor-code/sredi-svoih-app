from __future__ import annotations

import asyncio
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from uuid import uuid4

import httpx
from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi import HTTPException
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.exc import IntegrityError

from app.core.config import Settings
from app.db.models.auth import (
    AuthSetPasswordCode,
    RateLimitAttempt,
    WebRegistrationVerificationCode,
)
from app.db.models.event_image import EventImage
from app.db.models.core import (
    AppUser,
    Community,
    CommunityMembership,
    Event,
    EventCategory,
    EventOccurrence,
    EventParticipationOption,
    EventRegistration,
    EventRegistrationAnswer,
    EventRegistrationCapacityReservation,
    EventRegistrationForm,
    EventRegistrationFormField,
    EventRegistrationOptionSelection,
    LegalAcceptance,
    LegalDocument,
    Profile,
    WebRegistrationIdentityConflict,
    WebRegistrationIntent,
    WebParticipantSession,
)
from app.db.session import AsyncSessionLocal, engine
from app.main import app
from app.schemas.web_registration import WebRegistrationIntentRequest
from app.services import auth as auth_service
from app.services import web_registration as service
from app.services.auth_tokens import verify_token_hash
from app.services.email_delivery import EmailSendResult
from app.services.web_registration_email_service import (
    WebRegistrationEmailDeliveryError,
    send_web_registration_verification_code,
)
from app.services.web_registration_email_templates import (
    render_verification_code_email,
)
from app.storage.event_images import (
    EventImageStorageError,
    build_event_image_object_key,
)


class WebRegistrationEmailFinalizeTests(unittest.IsolatedAsyncioTestCase):

    async def _clear_shared_rate_limits(self) -> None:
        """The shared limiter lives in the database, so its budget is reset here."""
        async with AsyncSessionLocal() as session:
            async with session.begin():
                await session.execute(delete(RateLimitAttempt))
    async def asyncSetUp(self) -> None:
        await self._clear_shared_rate_limits()
        self.community_id = uuid4()
        self.event_id = uuid4()
        self.document_id = uuid4()
        self.marker = uuid4().hex[:12]
        self.email = f"web-finalize-{self.marker}@example.invalid"
        self.phone = f"+7900{int(self.marker[:8], 16) % 10**7:07d}"
        self.now = datetime.now(UTC).replace(microsecond=0)
        self.verification_deliveries: list[tuple[str, str]] = []
        self.result_deliveries: list[tuple[str, str]] = []

        def capture_verification(**kwargs):
            self.verification_deliveries.append((kwargs["to_address"], kwargs["code"]))
            return EmailSendResult(sent=True, disabled=False)

        def capture_result(**kwargs):
            self.result_deliveries.append(
                (kwargs["context"].to_address, kwargs["context"].registration_status),
            )
            return EmailSendResult(sent=True, disabled=False)

        self.verification_patcher = patch(
            "app.services.web_registration.send_web_registration_verification_code",
            side_effect=capture_verification,
        )
        self.result_patcher = patch(
            "app.services.web_registration.send_web_registration_confirmation",
            side_effect=capture_result,
        )
        self.verification_patcher.start()
        self.result_patcher.start()

        async with AsyncSessionLocal() as session:
            async with session.begin():
                session.add(
                    Community(
                        id=self.community_id,
                        name="Web finalize tests",
                        city="Moscow",
                        slug=f"web-finalize-{self.marker}",
                    ),
                )
                await session.flush()
                session.add(
                    EventCategory(
                        community_id=self.community_id,
                        slug="community",
                        title="Community",
                        color="#123456",
                        icon="*",
                    ),
                )
                await session.flush()
                session.add(
                    Event(
                        id=self.event_id,
                        community_id=self.community_id,
                        title="Synthetic web finalize event",
                        starts_at=self.now + timedelta(days=2),
                        ends_at=self.now + timedelta(days=2, hours=3),
                        category="community",
                        registration_mode="internal_free",
                        status="published",
                        visibility="public",
                        web_visibility="unlisted",
                        capacity=2,
                    ),
                )
                session.add(
                    LegalDocument(
                        id=self.document_id,
                        document_type="event_registration_consent",
                        version=f"web-finalize-{self.marker}",
                        title="Synthetic consent",
                        content_hash=f"sha256:{self.marker}",
                        published_url="https://example.invalid/consent",
                        effective_at=self.now - timedelta(days=1),
                    ),
                )

    async def asyncTearDown(self) -> None:
        self.result_patcher.stop()
        self.verification_patcher.stop()
        async with AsyncSessionLocal() as session:
            async with session.begin():
                await session.execute(
                    delete(AppUser).where(
                        AppUser.email.like("web-finalize-%@example.invalid"),
                    ),
                )
                await session.execute(
                    delete(LegalDocument).where(
                        LegalDocument.version.like("web-finalize-%"),
                    ),
                )
                await session.execute(
                    delete(Community).where(Community.id == self.community_id),
                )
        await engine.dispose()

    def payload(self, **updates) -> WebRegistrationIntentRequest:
        data = {
            "event_id": self.event_id,
            "occurrence_id": None,
            "first_name": "Иван",
            "last_name": "Тестов",
            "phone": self.phone,
            "email": self.email,
            "seats_count": 1,
            "option_selections": [],
            "questionnaire_form_id": None,
            "answers": [],
            "legal_acceptances": [
                {
                    "document_id": self.document_id,
                    "content_hash": f"sha256:{self.marker}",
                },
            ],
            "account_choice": "without_password",
            "idempotency_key": f"web-finalize-{uuid4().hex}",
        }
        data.update(updates)
        return WebRegistrationIntentRequest.model_validate(data)

    async def create(self, payload: WebRegistrationIntentRequest | None = None):
        resolved = payload or self.payload()
        async with AsyncSessionLocal() as session:
            created = await service.create_intent(session, resolved, "192.0.2.1")
        return created, self.verification_deliveries[-1][1]

    async def _add_authenticated_user(self) -> AppUser:
        user = AppUser(
            email=self.email,
            phone=self.phone,
            password_hash="unchanged",
            account_origin="password_signup",
            claim_state="claimed",
            status="active",
            email_verified_at=self.now,
        )
        async with AsyncSessionLocal() as session:
            async with session.begin():
                session.add(user)
                await session.flush()
                session.add(
                    Profile(
                        user_id=user.id,
                        first_name="Каноническое",
                        last_name="Имя",
                        full_name="Каноническое Имя",
                        display_name="Каноническое Имя",
                        email=user.email,
                        phone=user.phone,
                    ),
                )
        return user

    async def backdate_latest_code(self, intent_id, *, seconds: int = 120) -> None:
        async with AsyncSessionLocal() as session:
            async with session.begin():
                latest = await session.scalar(
                    select(WebRegistrationVerificationCode)
                    .where(
                        WebRegistrationVerificationCode.registration_intent_id
                        == intent_id,
                    )
                    .order_by(WebRegistrationVerificationCode.created_at.desc()),
                )
                latest.created_at = self.now - timedelta(seconds=seconds)

    async def _publish_questionnaire(self, *, version: int, retention_days: int = 7):
        form = EventRegistrationForm(
            event_id=self.event_id,
            channel="web",
            version=version,
            purpose="Ordinary logistics",
            status="draft",
        )
        field = EventRegistrationFormField(
            form_id=form.id,
            field_key=f"arrival_{version}",
            field_type="short_text",
            label="Arrival note",
            required=True,
            purpose="Coordinate arrivals",
            retention_days=retention_days,
            options_payload=[],
            validation_payload={"min_length": 1, "max_length": 30},
            data_category="ordinary",
            sort_order=0,
        )
        async with AsyncSessionLocal() as session:
            async with session.begin():
                current = await session.scalar(
                    select(EventRegistrationForm).where(
                        EventRegistrationForm.event_id == self.event_id,
                        EventRegistrationForm.status == "published",
                    ),
                )
                if current is not None:
                    current.status = "retired"
                    await session.flush()
                session.add(form)
                await session.flush()
                field.form_id = form.id
                session.add(field)
                await session.flush()
                form.status = "published"
                form.published_at = self.now
            return form.id, field.id

    async def _add_occurrence(self) -> EventOccurrence:
        occurrence = EventOccurrence(
            event_id=self.event_id,
            starts_at=self.now + timedelta(days=3),
            ends_at=self.now + timedelta(days=3, hours=2),
            timezone="Europe/Moscow",
            status="active",
        )
        async with AsyncSessionLocal() as session:
            async with session.begin():
                session.add(occurrence)
                await session.flush()
        return occurrence

    async def test_first_verified_confirmation_issues_remembered_cookie(self) -> None:
        created, code = await self.create()
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.post(
                f"/web/registration-intents/{created.flow_id}/confirm-email",
                json={"code": code},
            )
        self.assertEqual(response.status_code, 200)
        self.assertIn("sredi_web_participant_session=", response.headers["set-cookie"])
        self.assertIn("HttpOnly", response.headers["set-cookie"])
        self.assertIn("SameSite=lax", response.headers["set-cookie"])
        async with AsyncSessionLocal() as session:
            rows = list(await session.scalars(select(WebParticipantSession)))
        self.assertEqual(len(rows), 1)
        self.assertNotIn("sredi_web_participant_session=", response.json().__repr__())

    async def test_confirmed_flow_replay_does_not_mint_another_remembered_session(self) -> None:
        created, code = await self.create()
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            first = await client.post(
                f"/web/registration-intents/{created.flow_id}/confirm-email",
                json={"code": code},
            )
            replay = await client.post(
                f"/web/registration-intents/{created.flow_id}/confirm-email",
                json={"code": code},
            )
        self.assertEqual(first.status_code, 200)
        self.assertEqual(replay.status_code, 200)
        self.assertNotIn("set-cookie", replay.headers)
        async with AsyncSessionLocal() as session:
            count = await session.scalar(select(func.count()).select_from(WebParticipantSession))
        self.assertEqual(count, 1)

    async def test_concurrent_confirmation_completes_the_intent_once(self) -> None:
        created, code = await self.create()

        async def confirm() -> tuple[bool, str]:
            async with AsyncSessionLocal() as session:
                try:
                    result = await service.confirm_email(
                        session,
                        created.flow_id,
                        code,
                        "192.0.2.30",
                    )
                except HTTPException as exc:
                    return False, str(exc.detail)
                return True, result.intent_status

        outcomes = await asyncio.gather(confirm(), confirm())
        confirmed = [item for item in outcomes if item[0]]
        rejected = [item for item in outcomes if not item[0]]

        # The completion happens once. A request that arrives after the
        # completion replays the confirmed outcome instead of creating a
        # second registration.
        self.assertGreaterEqual(len(confirmed), 1)
        self.assertEqual(len(confirmed) + len(rejected), 2)
        self.assertTrue(all(item[1] == "confirmed" for item in confirmed))

        async with AsyncSessionLocal() as session:
            registrations = await session.scalar(
                select(func.count(EventRegistration.id))
            )
            users = await session.scalar(
                select(func.count(AppUser.id)).where(
                    AppUser.email == self.email,
                )
            )
        self.assertEqual(registrations, 1)
        self.assertEqual(users, 1)
        self.assertEqual(len(self.result_deliveries), 1)

    async def test_schema_is_hash_only_constrained_and_cascades(self) -> None:
        created, plaintext = await self.create()
        async with AsyncSessionLocal() as session:
            intent = await session.scalar(
                select(WebRegistrationIntent).where(
                    WebRegistrationIntent.flow_token_hash
                    == service._flow_hash(created.flow_id),
                ),
            )
            code_row = await session.scalar(
                select(WebRegistrationVerificationCode).where(
                    WebRegistrationVerificationCode.registration_intent_id
                    == intent.id,
                ),
            )
            intent_id = intent.id
            self.assertNotEqual(code_row.code_hash, plaintext)
            self.assertTrue(
                service._verify_verification_code(
                    intent.id,
                    plaintext,
                    code_row.code_hash,
                ),
            )
            self.assertEqual(code_row.attempt_count, 0)
            columns = set(
                await session.scalars(
                    text(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_name='web_registration_verification_codes'",
                    ),
                ),
            )
            self.assertEqual(
                columns,
                {
                    "id",
                    "registration_intent_id",
                    "code_hash",
                    "expires_at",
                    "consumed_at",
                    "attempt_count",
                    "created_at",
                },
            )
            unique_constraints = dict(
                (
                    row.conname,
                    list(row.column_names),
                )
                for row in (
                    await session.execute(
                        text(
                            "SELECT con.conname, "
                            "array_agg(att.attname ORDER BY key_column.ordinality) "
                            "AS column_names "
                            "FROM pg_constraint AS con "
                            "JOIN pg_class AS rel ON rel.oid = con.conrelid "
                            "CROSS JOIN LATERAL unnest(con.conkey) WITH ORDINALITY "
                            "AS key_column(attnum, ordinality) "
                            "JOIN pg_attribute AS att "
                            "ON att.attrelid = rel.oid "
                            "AND att.attnum = key_column.attnum "
                            "WHERE rel.relname = "
                            "'web_registration_verification_codes' "
                            "AND con.contype = 'u' "
                            "GROUP BY con.conname",
                        ),
                    )
                ).all()
            )
            constraint_name = (
                "web_registration_verification_codes_intent_code_hash_key"
            )
            self.assertNotIn(
                "web_registration_verification_codes_hash_key",
                unique_constraints,
            )
            self.assertEqual(
                unique_constraints[constraint_name],
                ["registration_intent_id", "code_hash"],
            )
            index_definition = await session.scalar(
                text(
                    "SELECT indexdef FROM pg_indexes "
                    "WHERE tablename = 'web_registration_verification_codes' "
                    "AND indexname = :index_name",
                ),
                {"index_name": constraint_name},
            )
            self.assertIn("CREATE UNIQUE INDEX", index_definition)
            self.assertIn("(registration_intent_id, code_hash)", index_definition)
            code_row.attempt_count = -1
            with self.assertRaises(IntegrityError):
                await session.commit()
            await session.rollback()

        invalid_rows = (
            {
                "code_hash": "",
                "created_at": self.now,
                "expires_at": self.now + timedelta(minutes=1),
                "consumed_at": None,
            },
            {
                "code_hash": f"invalid-expiry-{uuid4().hex}",
                "created_at": self.now,
                "expires_at": self.now,
                "consumed_at": None,
            },
            {
                "code_hash": f"invalid-consumed-{uuid4().hex}",
                "created_at": self.now,
                "expires_at": self.now + timedelta(minutes=1),
                "consumed_at": self.now - timedelta(seconds=1),
            },
        )
        for values in invalid_rows:
            async with AsyncSessionLocal() as session:
                session.add(
                    WebRegistrationVerificationCode(
                        registration_intent_id=intent_id,
                        attempt_count=0,
                        **values,
                    ),
                )
                with self.assertRaises(IntegrityError):
                    await session.commit()
                await session.rollback()

        async with AsyncSessionLocal() as session:
            await session.execute(
                delete(WebRegistrationIntent).where(WebRegistrationIntent.id == intent_id),
            )
            await session.commit()
            self.assertEqual(
                await session.scalar(
                    select(func.count())
                    .select_from(WebRegistrationVerificationCode)
                    .where(
                        WebRegistrationVerificationCode.registration_intent_id
                        == intent_id,
                    ),
                ),
                0,
            )

    async def test_initial_delivery_idempotency_failure_and_recovery(self) -> None:
        payload = self.payload(idempotency_key="web-finalize-stable-delivery")
        created, first_code = await self.create(payload)
        async with AsyncSessionLocal() as session:
            again = await service.create_intent(session, payload, "192.0.2.1")
        self.assertEqual(created.flow_id, again.flow_id)
        self.assertEqual(len(self.verification_deliveries), 1)
        self.assertNotIn(first_code, repr(payload.model_dump()))

        recovery_payload = self.payload(
            email=f"web-finalize-recovery-{self.marker}@example.invalid",
            phone=f"+7901{int(self.marker[:8], 16) % 10**7:07d}",
            idempotency_key="web-finalize-delivery-recovery",
        )
        with patch(
            "app.services.web_registration.send_web_registration_verification_code",
            side_effect=WebRegistrationEmailDeliveryError("synthetic"),
        ):
            async with AsyncSessionLocal() as session:
                with self.assertRaises(HTTPException) as raised:
                    await service.create_intent(
                        session,
                        recovery_payload,
                        "192.0.2.2",
                    )
        self.assertEqual(raised.exception.status_code, 503)
        self.assertEqual(raised.exception.detail["code"], "email_delivery_unavailable")
        async with AsyncSessionLocal() as session:
            intent = await session.scalar(
                select(WebRegistrationIntent).where(
                    WebRegistrationIntent.idempotency_key_hash
                    == service._idempotency_hash("web-finalize-delivery-recovery"),
                ),
            )
            self.assertIsNotNone(intent)
            self.assertEqual(
                await session.scalar(
                    select(func.count())
                    .select_from(WebRegistrationVerificationCode)
                    .where(
                        WebRegistrationVerificationCode.registration_intent_id
                        == intent.id,
                    ),
                ),
                0,
            )
            recovered = await service.create_intent(
                session,
                recovery_payload,
                "192.0.2.2",
            )
        self.assertEqual(recovered.flow_id, service._flow_id(service._idempotency_hash("web-finalize-delivery-recovery")))

    async def test_same_plaintext_code_is_scoped_to_each_intent(self) -> None:
        second_payload = self.payload(
            email=f"web-finalize-second-{self.marker}@example.invalid",
            phone=f"+7902{int(self.marker[:8], 16) % 10**7:07d}",
            idempotency_key=f"web-finalize-second-{self.marker}",
        )
        with patch(
            "app.services.web_registration._new_verification_code",
            side_effect=["123456", "123456"],
        ):
            first, first_code = await self.create()
            second, second_code = await self.create(second_payload)

        self.assertEqual(first_code, "123456")
        self.assertEqual(second_code, "123456")
        self.assertEqual(len(self.verification_deliveries), 2)
        async with AsyncSessionLocal() as session:
            first_intent = await session.scalar(
                select(WebRegistrationIntent).where(
                    WebRegistrationIntent.flow_token_hash
                    == service._flow_hash(first.flow_id),
                ),
            )
            second_intent = await session.scalar(
                select(WebRegistrationIntent).where(
                    WebRegistrationIntent.flow_token_hash
                    == service._flow_hash(second.flow_id),
                ),
            )
            rows = list(
                await session.scalars(
                    select(WebRegistrationVerificationCode).where(
                        WebRegistrationVerificationCode.registration_intent_id.in_(
                            [first_intent.id, second_intent.id],
                        ),
                    ),
                ),
            )
        self.assertEqual(len(rows), 2)
        rows_by_intent = {row.registration_intent_id: row for row in rows}
        first_row = rows_by_intent[first_intent.id]
        second_row = rows_by_intent[second_intent.id]
        self.assertNotEqual(first_row.code_hash, second_row.code_hash)
        self.assertFalse(
            service._verify_verification_code(
                second_intent.id,
                first_code,
                first_row.code_hash,
            ),
        )
        self.assertFalse(
            service._verify_verification_code(
                first_intent.id,
                second_code,
                second_row.code_hash,
            ),
        )

        async with AsyncSessionLocal() as session:
            first_result = await service.confirm_email(
                session,
                first.flow_id,
                first_code,
                "192.0.2.21",
            )
        async with AsyncSessionLocal() as session:
            second_result = await service.confirm_email(
                session,
                second.flow_id,
                second_code,
                "192.0.2.22",
            )
        self.assertEqual(first_result.intent_status, "confirmed")
        self.assertEqual(second_result.intent_status, "confirmed")
        self.assertNotEqual(first_result.registration.id, second_result.registration.id)

    def test_disabled_email_is_not_success(self) -> None:
        with self.assertRaises(WebRegistrationEmailDeliveryError):
            send_web_registration_verification_code(
                to_address="disabled@example.invalid",
                code="123456",
                expiration_minutes=15,
                settings=Settings(api_email_enabled=False),
            )

    async def test_resend_is_atomic_and_old_code_stops_working(self) -> None:
        created, old_code = await self.create()
        async with AsyncSessionLocal() as session:
            intent = await session.scalar(
                select(WebRegistrationIntent).where(
                    WebRegistrationIntent.flow_token_hash
                    == service._flow_hash(created.flow_id),
                ),
            )
        await self.backdate_latest_code(intent.id)
        with patch(
            "app.services.web_registration.send_web_registration_verification_code",
            side_effect=WebRegistrationEmailDeliveryError("synthetic"),
        ):
            async with AsyncSessionLocal() as session:
                with self.assertRaises(HTTPException) as raised:
                    await service.resend_code(session, created.flow_id, "192.0.2.3")
        self.assertEqual(raised.exception.status_code, 503)
        async with AsyncSessionLocal() as session:
            old_row = await session.scalar(
                select(WebRegistrationVerificationCode).where(
                    WebRegistrationVerificationCode.registration_intent_id == intent.id,
                ),
            )
            self.assertIsNone(old_row.consumed_at)
            resent = await service.resend_code(session, created.flow_id, "192.0.2.3")
        new_code = self.verification_deliveries[-1][1]
        self.assertNotEqual(old_code, new_code)
        self.assertGreater(resent.expires_at, self.now)
        async with AsyncSessionLocal() as session:
            with self.assertRaises(HTTPException) as invalid:
                await service.confirm_email(
                    session,
                    created.flow_id,
                    old_code,
                    "192.0.2.3",
                )
        self.assertEqual(invalid.exception.detail, service.INVALID_CODE_DETAIL)
        async with AsyncSessionLocal() as session:
            result = await service.confirm_email(
                session,
                created.flow_id,
                new_code,
                "192.0.2.3",
            )
        self.assertEqual(result.intent_status, "confirmed")

    async def test_resend_retries_a_code_used_before_by_the_same_intent(self) -> None:
        with patch(
            "app.services.web_registration._new_verification_code",
            side_effect=["123456", "123456", "654321"],
        ):
            created, old_code = await self.create()
            async with AsyncSessionLocal() as session:
                intent = await session.scalar(
                    select(WebRegistrationIntent).where(
                        WebRegistrationIntent.flow_token_hash
                        == service._flow_hash(created.flow_id),
                    ),
                )
            await self.backdate_latest_code(intent.id)
            async with AsyncSessionLocal() as session:
                await service.resend_code(session, created.flow_id, "192.0.2.23")

        new_code = self.verification_deliveries[-1][1]
        self.assertEqual(old_code, "123456")
        self.assertEqual(new_code, "654321")
        async with AsyncSessionLocal() as session:
            rows = list(
                await session.scalars(
                    select(WebRegistrationVerificationCode)
                    .where(
                        WebRegistrationVerificationCode.registration_intent_id
                        == intent.id,
                    )
                    .order_by(WebRegistrationVerificationCode.created_at),
                ),
            )
        self.assertEqual(len(rows), 2)
        self.assertIsNotNone(rows[0].consumed_at)
        self.assertNotEqual(rows[0].code_hash, rows[1].code_hash)

        async with AsyncSessionLocal() as session:
            with self.assertRaises(HTTPException) as invalid:
                await service.confirm_email(
                    session,
                    created.flow_id,
                    old_code,
                    "192.0.2.23",
                )
        self.assertEqual(invalid.exception.detail, service.INVALID_CODE_DETAIL)
        async with AsyncSessionLocal() as session:
            result = await service.confirm_email(
                session,
                created.flow_id,
                new_code,
                "192.0.2.23",
            )
        self.assertEqual(result.intent_status, "confirmed")

    async def test_invalid_attempts_persist_and_consume_at_limit(self) -> None:
        created, _ = await self.create()
        for _ in range(Settings().api_web_registration_code_max_attempts):
            async with AsyncSessionLocal() as session:
                with self.assertRaises(HTTPException) as raised:
                    await service.confirm_email(
                        session,
                        created.flow_id,
                        "999999",
                        "192.0.2.4",
                    )
            self.assertEqual(raised.exception.detail, service.INVALID_CODE_DETAIL)
        async with AsyncSessionLocal() as session:
            code_row = await session.scalar(
                select(WebRegistrationVerificationCode)
                .order_by(WebRegistrationVerificationCode.created_at.desc()),
            )
            self.assertEqual(
                code_row.attempt_count,
                Settings().api_web_registration_code_max_attempts,
            )
            self.assertIsNotNone(code_row.consumed_at)

    async def test_confirmation_creates_user_profile_registration_and_legal_evidence(self) -> None:
        created, code = await self.create()
        async with AsyncSessionLocal() as session:
            before_memberships = await session.scalar(
                select(func.count()).select_from(CommunityMembership),
            )
            result = await service.confirm_email(
                session,
                created.flow_id,
                code,
                "192.0.2.5",
            )
        self.assertEqual(result.account_next_step, "set_password")
        self.assertIsNotNone(result.set_password_code)
        self.assertIsNotNone(result.set_password_expires_at)
        self.assertEqual(result.registration.status, "confirmed")
        self.assertEqual(result.registration.payment_status, "not_required")
        self.assertIsNone(result.registration.total_amount)
        self.assertIsNone(result.registration.total_currency)
        self.assertEqual(len(self.result_deliveries), 1)

        async with AsyncSessionLocal() as session:
            user = await session.scalar(
                select(AppUser).where(func.lower(AppUser.email) == self.email),
            )
            profile = await session.scalar(select(Profile).where(Profile.user_id == user.id))
            registration = await session.get(EventRegistration, result.registration.id)
            acceptance = await session.scalar(
                select(LegalAcceptance).where(
                    LegalAcceptance.registration_id == registration.id,
                ),
            )
            code_rows = list(
                await session.scalars(
                    select(WebRegistrationVerificationCode).where(
                        WebRegistrationVerificationCode.registration_intent_id
                        == (select(WebRegistrationIntent.id).where(
                            WebRegistrationIntent.flow_token_hash
                            == service._flow_hash(created.flow_id),
                        ).scalar_subquery()),
                    ),
                ),
            )
            self.assertEqual((user.account_origin, user.claim_state), ("web_guest", "unclaimed"))
            self.assertIsNone(user.password_hash)
            self.assertIsNotNone(user.email_verified_at)
            self.assertIsNone(user.phone_verified_at)
            self.assertEqual((profile.first_name, profile.last_name), ("Иван", "Тестов"))
            self.assertEqual(registration.source_channel, "public_web")
            self.assertEqual(
                (acceptance.acceptance_method, acceptance.source_channel, acceptance.evidence_version),
                (
                    "checkbox_plus_email_verification",
                    "public_web",
                    "web-registration-email-code-v1",
                ),
            )
            self.assertTrue(all(item.consumed_at is not None for item in code_rows))
            self.assertEqual(
                await session.scalar(select(func.count()).select_from(CommunityMembership)),
                before_memberships,
            )
            handoff = await session.scalar(
                select(AuthSetPasswordCode).where(AuthSetPasswordCode.user_id == user.id),
            )
            self.assertIsNotNone(handoff)
            self.assertTrue(verify_token_hash(result.set_password_code, handoff.code_hash))

        async with AsyncSessionLocal() as session:
            replay = await service.confirm_email(
                session,
                created.flow_id,
                code,
                "192.0.2.5",
            )
            status = await service.get_intent_status(session, created.flow_id)
        self.assertEqual(replay.registration.id, result.registration.id)
        self.assertEqual(replay.account_next_step, "request_set_password")
        self.assertIsNone(replay.set_password_code)
        self.assertEqual(status.account_next_step, "request_set_password")
        self.assertEqual(len(self.result_deliveries), 1)

    async def test_authenticated_verified_registration_sends_confirmation_context(self) -> None:
        user = await self._add_authenticated_user()
        deliveries: list[dict] = []

        def capture_confirmation(**kwargs):
            deliveries.append(kwargs)
            return EmailSendResult(sent=True, disabled=False)

        with patch(
            "app.services.web_registration.send_web_registration_confirmation",
            side_effect=capture_confirmation,
        ):
            async with AsyncSessionLocal() as session:
                result = await service.create_intent(
                    session,
                    self.payload(
                        first_name="Подмена",
                        last_name="Профиля",
                        email="spoofed@example.invalid",
                        phone="+79000000000",
                    ),
                    "192.0.2.5",
                    current_user=user,
                )

        self.assertEqual(result.next_step, "completed")
        self.assertEqual(self.verification_deliveries, [])
        self.assertEqual(len(deliveries), 1)
        context = deliveries[0]["context"]
        self.assertEqual(context.to_address, self.email)
        self.assertEqual(context.participant_name, "Каноническое Имя")
        self.assertEqual(context.event_title, "Synthetic web finalize event")
        self.assertEqual(context.registration_status, "confirmed")
        self.assertEqual(context.payment_status, "not_required")
        self.assertEqual(context.seats_count, 1)
        async with AsyncSessionLocal() as session:
            registration = await session.scalar(
                select(EventRegistration).where(
                    EventRegistration.event_id == self.event_id,
                    EventRegistration.user_id == user.id,
                ),
            )
        assert registration is not None
        self.assertEqual(registration.status, "confirmed")

    async def test_authenticated_duplicate_and_completed_retry_do_not_resend_confirmation(self) -> None:
        user = await self._add_authenticated_user()
        payload = self.payload(idempotency_key=f"authenticated-{self.marker}")
        async with AsyncSessionLocal() as session:
            first = await service.create_intent(
                session,
                payload,
                "192.0.2.5",
                current_user=user,
            )
        async with AsyncSessionLocal() as session:
            duplicate = await service.create_intent(
                session,
                self.payload(idempotency_key=f"authenticated-duplicate-{self.marker}"),
                "192.0.2.5",
                current_user=user,
            )
        async with AsyncSessionLocal() as session:
            replay = await service.create_intent(
                session,
                payload,
                "192.0.2.5",
                current_user=user,
            )
            registration_count = await session.scalar(
                select(func.count())
                .select_from(EventRegistration)
                .where(
                    EventRegistration.event_id == self.event_id,
                    EventRegistration.user_id == user.id,
                ),
            )

        self.assertEqual((first.next_step, duplicate.next_step, replay.next_step), ("completed", "completed", "completed"))
        self.assertEqual((first.outcome, duplicate.outcome, replay.outcome), ("created", "already_registered", "created"))
        self.assertEqual(duplicate.registration.id, first.registration.id)
        self.assertEqual(self.verification_deliveries, [])
        self.assertEqual(self.result_deliveries, [(self.email, "confirmed")])
        self.assertEqual(registration_count, 1)

    async def test_authenticated_paid_registration_sends_pending_confirmation(self) -> None:
        option = EventParticipationOption(
            event_id=self.event_id,
            title="Authenticated paid option",
            price_amount=1200,
            price_currency="RUB",
            option_type="participation",
            allow_quantity=True,
            min_quantity=1,
            max_quantity=1,
            counts_toward_capacity=True,
            is_active=True,
        )
        async with AsyncSessionLocal() as session:
            async with session.begin():
                event = await session.get(Event, self.event_id)
                assert event is not None
                event.registration_mode = "internal_paid"
                session.add(option)
                await session.flush()

        user = await self._add_authenticated_user()
        async with AsyncSessionLocal() as session:
            result = await service.create_intent(
                session,
                self.payload(
                    option_selections=[{"option_id": option.id, "quantity": 1}],
                ),
                "192.0.2.5",
                current_user=user,
            )

        self.assertEqual(result.next_step, "completed")
        self.assertEqual(self.verification_deliveries, [])
        self.assertEqual(self.result_deliveries, [(self.email, "confirmed")])
        async with AsyncSessionLocal() as session:
            registration = await session.scalar(
                select(EventRegistration).where(
                    EventRegistration.event_id == self.event_id,
                    EventRegistration.user_id == user.id,
                ),
            )
        assert registration is not None
        self.assertEqual(registration.status, "confirmed")
        self.assertEqual(registration.payment_status, "pending")
        self.assertIsNone(registration.payment_id)

    async def test_confirmation_sends_without_image_when_managed_read_fails(self) -> None:
        created, code = await self.create()
        object_key = build_event_image_object_key(
            community_id=self.community_id,
            event_id=self.event_id,
        )
        async with AsyncSessionLocal() as session:
            async with session.begin():
                session.add(
                    EventImage(
                        event_id=self.event_id,
                        community_id=self.community_id,
                        object_key=object_key,
                        size_bytes=128,
                        width=16,
                        height=8,
                        content_sha256="a" * 64,
                        version_token=uuid4(),
                        status="active",
                        activated_at=self.now,
                    ),
                )

        deliveries: list[dict] = []

        def capture_confirmation(**kwargs):
            deliveries.append(kwargs)
            return EmailSendResult(sent=True, disabled=False)

        class FailingImageStorage:
            async def read_image(self, *, object_key: str):
                raise EventImageStorageError(
                    "https://storage.example.invalid/private-image",
                )

        with (
            patch(
                "app.services.web_registration.get_event_image_storage",
                return_value=FailingImageStorage(),
            ),
            patch(
                "app.services.web_registration.send_web_registration_confirmation",
                side_effect=capture_confirmation,
            ),
            self.assertLogs("app.services.web_registration", level="WARNING") as logs,
        ):
            async with AsyncSessionLocal() as session:
                result = await service.confirm_email(
                    session,
                    created.flow_id,
                    code,
                    "192.0.2.5",
                )

        self.assertEqual(result.registration.status, "confirmed")
        self.assertEqual(len(deliveries), 1)
        self.assertEqual(deliveries[0]["context"].event_image_object_key, object_key)
        self.assertIsNone(deliveries[0]["event_image"])
        async with AsyncSessionLocal() as session:
            registration = await session.get(
                EventRegistration,
                result.registration.id,
            )
        assert registration is not None
        self.assertEqual(registration.status, "confirmed")
        warning = "\n".join(logs.output)
        for forbidden in (
            self.email,
            "Иван",
            object_key,
            "storage.example.invalid",
            created.flow_id,
            code,
        ):
            self.assertNotIn(forbidden, warning)
        self.assertIn("Web registration confirmation event image unavailable", warning)

    async def test_confirmation_context_filters_programme_to_selected_options(self) -> None:
        option = EventParticipationOption(
            event_id=self.event_id,
            title="Selected programme option",
            price_amount=1200,
            price_currency="RUB",
            option_type="participation",
            allow_quantity=True,
            min_quantity=1,
            max_quantity=1,
            counts_toward_capacity=True,
            is_active=True,
        )
        async with AsyncSessionLocal() as session:
            async with session.begin():
                event = await session.get(Event, self.event_id)
                assert event is not None
                event.registration_mode = "internal_paid"
                session.add(option)
                await session.flush()

        created, code = await self.create(
            self.payload(
                option_selections=[{"option_id": option.id, "quantity": 1}],
            ),
        )
        unselected_option_id = uuid4()
        projected_programme = {
            "days": [
                {
                    "date": "2026-09-20",
                    "label": "Воскресенье",
                    "items": [
                        {"time": "10:00", "title": "Общая встреча", "option_id": None},
                        {
                            "time": "11:00",
                            "title": "Выбранная программа",
                            "option_id": str(option.id),
                        },
                        {
                            "time": "12:00",
                            "title": "Чужая программа",
                            "option_id": str(unselected_option_id),
                        },
                    ],
                },
            ],
        }
        deliveries: list[dict] = []

        def capture_confirmation(**kwargs):
            deliveries.append(kwargs)
            return EmailSendResult(sent=True, disabled=False)

        with (
            patch(
                "app.services.web_registration.project_jewish_programme_for_occurrence",
                return_value=projected_programme,
            ),
            patch(
                "app.services.web_registration.send_web_registration_confirmation",
                side_effect=capture_confirmation,
            ),
        ):
            async with AsyncSessionLocal() as session:
                result = await service.confirm_email(
                    session,
                    created.flow_id,
                    code,
                    "192.0.2.5",
                )

        self.assertEqual(result.registration.status, "confirmed")
        self.assertEqual(len(deliveries), 1)
        context = deliveries[0]["context"]
        self.assertEqual(
            [(item.title, item.selected) for item in context.programme[0].items],
            [
                ("Общая встреча", False),
                ("Выбранная программа", True),
            ],
        )

    async def test_duplicate_free_confirmation_does_not_resend_result_email(self) -> None:
        first_intent, first_code = await self.create()
        async with AsyncSessionLocal() as session:
            first = await service.confirm_email(
                session,
                first_intent.flow_id,
                first_code,
                "192.0.2.5",
            )

        duplicate_intent, duplicate_code = await self.create(
            self.payload(idempotency_key=f"web-finalize-duplicate-{self.marker}"),
        )
        async with AsyncSessionLocal() as session:
            duplicate = await service.confirm_email(
                session,
                duplicate_intent.flow_id,
                duplicate_code,
                "192.0.2.5",
            )
            registration_count = await session.scalar(
                select(func.count())
                .select_from(EventRegistration)
                .where(EventRegistration.event_id == self.event_id),
            )

        self.assertEqual(duplicate.registration.id, first.registration.id)
        self.assertEqual(registration_count, 1)
        self.assertEqual(len(self.result_deliveries), 1)

    async def test_duplicate_free_confirmation_preserves_questionnaire_answers(self) -> None:
        form_id, field_id = await self._publish_questionnaire(version=1)
        occurrence = await self._add_occurrence()
        first_intent, first_code = await self.create(
            self.payload(
                occurrence_id=occurrence.id,
                questionnaire_form_id=form_id,
                answers=[{"field_id": field_id, "value": "first answer"}],
            ),
        )
        async with AsyncSessionLocal() as session:
            first = await service.confirm_email(
                session,
                first_intent.flow_id,
                first_code,
                "192.0.2.5",
            )

        duplicate_intent, duplicate_code = await self.create(
            self.payload(
                occurrence_id=occurrence.id,
                questionnaire_form_id=form_id,
                answers=[{"field_id": field_id, "value": "changed answer"}],
                idempotency_key=f"web-finalize-questionnaire-duplicate-{self.marker}",
            ),
        )
        async with AsyncSessionLocal() as session:
            with self.assertRaises(HTTPException) as caught:
                await service.confirm_email(
                    session,
                    duplicate_intent.flow_id,
                    duplicate_code,
                    "192.0.2.5",
                )
            registrations = list(
                await session.scalars(
                    select(EventRegistration).where(EventRegistration.event_id == self.event_id),
                ),
            )
            answers = list(
                await session.scalars(
                    select(EventRegistrationAnswer).where(
                        EventRegistrationAnswer.registration_id == first.registration.id,
                    ),
                ),
            )
            all_answer_count = await session.scalar(
                select(func.count()).select_from(EventRegistrationAnswer),
            )

        self.assertEqual(caught.exception.status_code, 409)
        self.assertEqual(caught.exception.detail["code"], "already_registered")
        self.assertEqual(caught.exception.detail["registration_id"], str(first.registration.id))
        self.assertEqual([registration.id for registration in registrations], [first.registration.id])
        self.assertEqual([(answer.field_id, answer.value_payload) for answer in answers], [(field_id, "first answer")])
        self.assertEqual(all_answer_count, 1)
        self.assertEqual(len(self.result_deliveries), 1)

    async def test_authenticated_duplicate_preserves_questionnaire_answers(self) -> None:
        form_id, field_id = await self._publish_questionnaire(version=1)
        occurrence = await self._add_occurrence()
        user = await self._add_authenticated_user()
        async with AsyncSessionLocal() as session:
            first = await service.create_intent(
                session,
                self.payload(
                    occurrence_id=occurrence.id,
                    questionnaire_form_id=form_id,
                    answers=[{"field_id": field_id, "value": "first answer"}],
                ),
                "192.0.2.5",
                current_user=user,
        )
        async with AsyncSessionLocal() as session:
            with self.assertRaises(HTTPException) as caught:
                await service.create_intent(
                    session,
                    self.payload(
                        occurrence_id=occurrence.id,
                        questionnaire_form_id=form_id,
                        answers=[{"field_id": field_id, "value": "changed answer"}],
                        idempotency_key=f"authenticated-questionnaire-duplicate-{self.marker}",
                    ),
                    "192.0.2.5",
                    current_user=user,
                )
        async with AsyncSessionLocal() as session:
            registrations = list(
                await session.scalars(
                    select(EventRegistration).where(
                        EventRegistration.event_id == self.event_id,
                        EventRegistration.user_id == user.id,
                    ),
                ),
            )
            answers = list(
                await session.scalars(
                    select(EventRegistrationAnswer).where(
                        EventRegistrationAnswer.registration_id == registrations[0].id,
                    ),
                ),
            )
            all_answer_count = await session.scalar(
                select(func.count()).select_from(EventRegistrationAnswer),
            )

        self.assertEqual(first.next_step, "completed")
        self.assertEqual(caught.exception.status_code, 409)
        self.assertEqual(caught.exception.detail["code"], "already_registered")
        self.assertEqual(len(registrations), 1)
        self.assertEqual([(answer.field_id, answer.value_payload) for answer in answers], [(field_id, "first answer")])
        self.assertEqual(all_answer_count, 1)
        self.assertEqual(len(self.result_deliveries), 1)

    async def test_paid_confirmation_uses_current_server_price_and_replays_one_pending_payment(self) -> None:
        option = EventParticipationOption(
            event_id=self.event_id,
            title="Canonical paid option",
            price_amount=1200,
            price_currency="RUB",
            option_type="participation",
            allow_quantity=True,
            min_quantity=1,
            max_quantity=4,
            counts_toward_capacity=True,
            is_active=True,
        )
        async with AsyncSessionLocal() as session:
            async with session.begin():
                event = await session.get(Event, self.event_id)
                assert event is not None
                event.registration_mode = "internal_paid"
                session.add(option)
                await session.flush()

        created, code = await self.create(
            self.payload(
                seats_count=2,
                option_selections=[{"option_id": option.id, "quantity": 2}],
                idempotency_key="web-finalize-paid-server-snapshot",
            ),
        )
        async with AsyncSessionLocal() as session:
            self.assertEqual(
                await session.scalar(
                    select(func.count())
                    .select_from(EventRegistration)
                    .where(EventRegistration.event_id == self.event_id),
                ),
                0,
            )
            self.assertEqual(
                await session.scalar(
                    select(func.count())
                    .select_from(EventRegistrationCapacityReservation)
                    .where(
                        EventRegistrationCapacityReservation.event_id
                        == self.event_id,
                    ),
                ),
                0,
            )
            stored_option = await session.get(EventParticipationOption, option.id)
            assert stored_option is not None
            stored_option.price_amount = 1750
            await session.commit()

        async with AsyncSessionLocal() as session:
            result = await service.confirm_email(
                session,
                created.flow_id,
                code,
                "192.0.2.52",
            )

        self.assertEqual(result.registration.status, "confirmed")
        self.assertEqual(result.registration.payment_status, "pending")
        self.assertEqual(result.registration.seats_count, 2)
        self.assertEqual(result.registration.total_amount, 3500)
        self.assertEqual(result.registration.total_currency, "RUB")
        async with AsyncSessionLocal() as session:
            snapshot = await session.scalar(
                select(EventRegistrationOptionSelection).where(
                    EventRegistrationOptionSelection.registration_id
                    == result.registration.id,
                ),
            )
            registration = await session.get(EventRegistration, result.registration.id)
            assert snapshot is not None
            assert registration is not None
            self.assertEqual(registration.status, "confirmed")
            self.assertIsNone(registration.payment_id)
            self.assertEqual(snapshot.option_id, option.id)
            self.assertEqual(snapshot.quantity, 2)
            self.assertEqual(snapshot.unit_price_amount, 1750)
            self.assertEqual(snapshot.total_amount, 3500)
            self.assertEqual(snapshot.currency, "RUB")
            self.assertEqual(snapshot.seats_count, 2)
            self.assertTrue(snapshot.counts_toward_capacity)
            self.assertFalse(snapshot.is_donation)
            stored_option = await session.get(EventParticipationOption, option.id)
            assert stored_option is not None
            stored_option.price_amount = 9999
            await session.commit()

        async with AsyncSessionLocal() as session:
            replay = await service.confirm_email(
                session,
                created.flow_id,
                code,
                "192.0.2.52",
            )
            status_result = await service.get_intent_status(session, created.flow_id)
            registration_count = await session.scalar(
                select(func.count())
                .select_from(EventRegistration)
                .where(EventRegistration.event_id == self.event_id),
            )
        self.assertEqual(replay.registration.id, result.registration.id)
        self.assertEqual(replay.registration.total_amount, 3500)
        assert status_result.registration is not None
        self.assertEqual(status_result.registration.id, result.registration.id)
        self.assertEqual(status_result.registration.payment_status, "pending")
        self.assertEqual(status_result.registration.total_amount, 3500)
        self.assertEqual(status_result.registration.total_currency, "RUB")
        self.assertEqual((result.outcome, replay.outcome, status_result.outcome), ("created", "created", "created"))
        self.assertEqual(registration_count, 1)

        async with AsyncSessionLocal() as session:
            event = await session.get(Event, self.event_id)
            assert event is not None
            event.capacity = 6
            await session.commit()
        second_created, second_code = await self.create(
            self.payload(
                seats_count=2,
                option_selections=[{"option_id": option.id, "quantity": 2}],
                idempotency_key="web-finalize-paid-exact-reference-b",
            ),
        )
        async with AsyncSessionLocal() as session:
            second = await service.confirm_email(session, second_created.flow_id, second_code, "192.0.2.52")
            first_status = await service.get_intent_status(session, created.flow_id)
            second_status = await service.get_intent_status(session, second_created.flow_id)
        self.assertNotEqual(second.registration.id, result.registration.id)
        self.assertEqual(first_status.registration.id, result.registration.id)
        self.assertEqual(second_status.registration.id, second.registration.id)
        self.assertEqual((second.outcome, first_status.outcome, second_status.outcome), ("created", "created", "created"))

    async def test_legacy_confirmed_intent_with_one_match_replays_without_backfill(self) -> None:
        created, code = await self.create(self.payload(idempotency_key="legacy-single-match"))
        async with AsyncSessionLocal() as session:
            confirmed = await service.confirm_email(session, created.flow_id, code, "192.0.2.52")
            intent = await session.scalar(select(WebRegistrationIntent).where(WebRegistrationIntent.flow_token_hash == service._flow_hash(created.flow_id)))
            assert intent is not None
            intent.registration_outcome = None
            intent.registration_id = None
            await session.commit()
        async with AsyncSessionLocal() as session:
            replay = await service.confirm_email(session, created.flow_id, code, "192.0.2.52")
            status_result = await service.get_intent_status(session, created.flow_id)
            legacy = await session.scalar(select(WebRegistrationIntent).where(WebRegistrationIntent.flow_token_hash == service._flow_hash(created.flow_id)))
        self.assertEqual(replay.registration.id, confirmed.registration.id)
        self.assertEqual(status_result.registration.id, confirmed.registration.id)
        self.assertIsNone(replay.outcome)
        self.assertIsNone(status_result.outcome)
        self.assertIsNone(legacy.registration_outcome)
        self.assertIsNone(legacy.registration_id)

    async def test_legacy_confirmed_intent_with_ambiguous_matches_fails_closed(self) -> None:
        created, code = await self.create(self.payload(idempotency_key="legacy-ambiguous-match"))
        async with AsyncSessionLocal() as session:
            confirmed = await service.confirm_email(session, created.flow_id, code, "192.0.2.52")
            intent = await session.scalar(select(WebRegistrationIntent).where(WebRegistrationIntent.flow_token_hash == service._flow_hash(created.flow_id)))
            assert intent is not None
            session.add(EventRegistration(event_id=self.event_id, user_id=intent.matched_user_id, status="confirmed", seats_count=1, payment_status="not_required", source_channel="mobile"))
            intent.registration_outcome = None
            intent.registration_id = None
            await session.commit()
        async with AsyncSessionLocal() as session:
            with self.assertRaises(HTTPException) as replay_error:
                await service.confirm_email(session, created.flow_id, code, "192.0.2.52")
            status_result = await service.get_intent_status(session, created.flow_id)
            legacy = await session.scalar(select(WebRegistrationIntent).where(WebRegistrationIntent.flow_token_hash == service._flow_hash(created.flow_id)))
        self.assertEqual(replay_error.exception.status_code, 409)
        self.assertEqual(status_result.state, "not_available")
        self.assertIsNone(legacy.registration_outcome)
        self.assertIsNone(legacy.registration_id)
        self.assertIsNotNone(confirmed.registration.id)

    async def test_questionnaire_answers_finalize_atomically_bind_version_and_clear_temporary_payload(self) -> None:
        form_id, field_id = await self._publish_questionnaire(version=1, retention_days=9)
        created, code = await self.create(
            self.payload(
                questionnaire_form_id=form_id,
                answers=[{"field_id": field_id, "value": "  north door  "}],
            ),
        )
        await self._publish_questionnaire(version=2, retention_days=30)

        async with AsyncSessionLocal() as session:
            with self.assertRaises(HTTPException):
                await service.confirm_email(session, created.flow_id, "000000", "192.0.2.50")
        async with AsyncSessionLocal() as session:
            self.assertEqual(
                await session.scalar(select(func.count()).select_from(EventRegistrationAnswer)),
                0,
            )

        async with AsyncSessionLocal() as session:
            result = await service.confirm_email(session, created.flow_id, code, "192.0.2.50")
        async with AsyncSessionLocal() as session:
            answer = await session.scalar(
                select(EventRegistrationAnswer).where(
                    EventRegistrationAnswer.registration_id == result.registration.id,
                ),
            )
            intent = await session.scalar(
                select(WebRegistrationIntent).where(
                    WebRegistrationIntent.flow_token_hash == service._flow_hash(created.flow_id),
                ),
            )
            self.assertEqual(answer.field_id, field_id)
            self.assertEqual(answer.value_payload, "north door")
            self.assertEqual(
                answer.purge_at,
                self.now + timedelta(days=11, hours=3),
            )
            self.assertEqual(intent.questionnaire_form_id, form_id)
            self.assertIsNone(intent.answer_payload)

        async with AsyncSessionLocal() as session:
            replay = await service.confirm_email(session, created.flow_id, code, "192.0.2.50")
            answer_count = await session.scalar(
                select(func.count()).select_from(EventRegistrationAnswer).where(
                    EventRegistrationAnswer.registration_id == result.registration.id,
                ),
            )
        self.assertEqual(replay.registration.id, result.registration.id)
        self.assertEqual(answer_count, 1)

    async def test_questionnaire_purge_uses_occurrence_end(self) -> None:
        occurrence = EventOccurrence(
            event_id=self.event_id,
            starts_at=self.now + timedelta(days=4),
            ends_at=self.now + timedelta(days=4, hours=2),
            timezone="Europe/Moscow",
            status="active",
        )
        async with AsyncSessionLocal() as session:
            async with session.begin():
                session.add(occurrence)
                await session.flush()
        form_id, field_id = await self._publish_questionnaire(version=1, retention_days=5)
        created, code = await self.create(
            self.payload(
                occurrence_id=occurrence.id,
                questionnaire_form_id=form_id,
                answers=[{"field_id": field_id, "value": "yes"}],
            ),
        )
        async with AsyncSessionLocal() as session:
            result = await service.confirm_email(session, created.flow_id, code, "192.0.2.51")
        async with AsyncSessionLocal() as session:
            answer = await session.scalar(
                select(EventRegistrationAnswer).where(
                    EventRegistrationAnswer.registration_id == result.registration.id,
                ),
            )
        self.assertEqual(answer.purge_at, self.now + timedelta(days=9, hours=2))

    async def test_capacity_recheck_rolls_back_and_allows_retry(self) -> None:
        form_id, field_id = await self._publish_questionnaire(version=1)
        created, code = await self.create(
            self.payload(
                seats_count=2,
                questionnaire_form_id=form_id,
                answers=[{"field_id": field_id, "value": "arrival"}],
            ),
        )
        blocker = AppUser(
            email=f"web-finalize-blocker-{self.marker}@example.invalid",
            phone=f"+7902{int(self.marker[:8], 16) % 10**7:07d}",
            password_hash="unchanged",
            account_origin="password_signup",
            claim_state="claimed",
            status="active",
        )
        async with AsyncSessionLocal() as session:
            async with session.begin():
                session.add(blocker)
                await session.flush()
                session.add(
                    EventRegistration(
                        event_id=self.event_id,
                        user_id=blocker.id,
                        status="confirmed",
                        source_channel="mobile",
                        seats_count=1,
                        guest_names=[],
                        registered_at=self.now,
                        confirmed_at=self.now,
                        payment_status="not_required",
                    ),
                )
        async with AsyncSessionLocal() as session:
            with self.assertRaises(HTTPException) as raised:
                await service.confirm_email(
                    session,
                    created.flow_id,
                    code,
                    "192.0.2.6",
                )
        self.assertEqual(raised.exception.detail["code"], "capacity_unavailable")
        async with AsyncSessionLocal() as session:
            intent = await session.scalar(
                select(WebRegistrationIntent).where(
                    WebRegistrationIntent.flow_token_hash
                    == service._flow_hash(created.flow_id),
                ),
            )
            code_row = await session.scalar(
                select(WebRegistrationVerificationCode).where(
                    WebRegistrationVerificationCode.registration_intent_id == intent.id,
                ),
            )
            self.assertEqual(intent.status, "email_verification_required")
            self.assertIsNone(code_row.consumed_at)
            self.assertEqual(
                await session.scalar(select(func.count()).select_from(EventRegistrationAnswer)),
                0,
            )
            await session.execute(
                delete(EventRegistration).where(EventRegistration.user_id == blocker.id),
            )
            await session.commit()
            result = await service.confirm_email(
                session,
                created.flow_id,
                code,
                "192.0.2.6",
            )
        self.assertEqual(result.registration.seats_count, 2)
        async with AsyncSessionLocal() as session:
            self.assertEqual(
                await session.scalar(select(func.count()).select_from(EventRegistrationAnswer)),
                1,
            )

    async def test_identity_is_re_resolved_and_claimed_profile_is_not_overwritten(self) -> None:
        claimed = AppUser(
            email=self.email,
            phone=None,
            password_hash="unchanged",
            account_origin="password_signup",
            claim_state="claimed",
            claimed_at=self.now,
            status="active",
        )
        async with AsyncSessionLocal() as session:
            async with session.begin():
                session.add(claimed)
                await session.flush()
                session.add(
                    Profile(
                        user_id=claimed.id,
                        first_name="Сохранённое",
                        last_name="Имя",
                        full_name="Сохранённое Имя",
                        display_name="Сохранённое Имя",
                        email=self.email,
                    ),
                )
                existing_registration = EventRegistration(
                    event_id=self.event_id,
                    user_id=claimed.id,
                    status="confirmed",
                    source_channel="mobile",
                    seats_count=1,
                    guest_names=[],
                    registered_at=self.now,
                    confirmed_at=self.now,
                    payment_status="not_required",
                )
                session.add(existing_registration)
        created, code = await self.create()
        async with AsyncSessionLocal() as session:
            result = await service.confirm_email(
                session,
                created.flow_id,
                code,
                "192.0.2.7",
            )
            refreshed = await session.get(AppUser, claimed.id)
            profile = await session.scalar(select(Profile).where(Profile.user_id == claimed.id))
        self.assertEqual(result.account_next_step, "sign_in")
        self.assertEqual(result.registration.id, existing_registration.id)
        self.assertIsNone(refreshed.phone)
        self.assertEqual(profile.first_name, "Сохранённое")
        async with AsyncSessionLocal() as session:
            self.assertEqual(
                await session.scalar(
                    select(func.count()).select_from(EventRegistration).where(
                        EventRegistration.event_id == self.event_id,
                        EventRegistration.user_id == claimed.id,
                    ),
                ),
                1,
            )

    async def test_password_account_confirmation_does_not_issue_remembered_cookie(self) -> None:
        claimed = AppUser(
            email=self.email,
            password_hash="stored-password-hash",
            account_origin="password_signup",
            claim_state="claimed",
            status="active",
            email_verified_at=self.now,
        )
        async with AsyncSessionLocal() as session:
            async with session.begin():
                session.add(claimed)
                await session.flush()
                session.add(Profile(user_id=claimed.id, first_name="Сохранённое", last_name="Имя"))
        created, code = await self.create()
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.post(
                f"/web/registration-intents/{created.flow_id}/confirm-email",
                json={"code": code},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["data"]["account_next_step"], "sign_in")
        self.assertNotIn("set-cookie", response.headers)
        async with AsyncSessionLocal() as session:
            self.assertEqual(
                await session.scalar(select(func.count()).select_from(WebParticipantSession)),
                0,
            )

    async def test_identity_race_phone_only_fails_without_duplicate(self) -> None:
        created, code = await self.create()
        phone_owner = AppUser(
            email=f"web-finalize-phone-owner-{self.marker}@example.invalid",
            phone=self.phone,
            password_hash="unchanged",
            account_origin="password_signup",
            claim_state="claimed",
            status="active",
        )
        async with AsyncSessionLocal() as session:
            async with session.begin():
                session.add(phone_owner)
        async with AsyncSessionLocal() as session:
            with self.assertRaises(HTTPException) as raised:
                await service.confirm_email(
                    session,
                    created.flow_id,
                    code,
                    "192.0.2.8",
                )
        self.assertEqual(raised.exception.detail, service.IDENTITY_UNAVAILABLE_DETAIL)
        async with AsyncSessionLocal() as session:
            self.assertIsNone(
                await session.scalar(select(AppUser).where(AppUser.email == self.email)),
            )
            self.assertEqual(
                await session.scalar(
                    select(func.count()).select_from(EventRegistration).where(
                        EventRegistration.event_id == self.event_id,
                    ),
                ),
                0,
            )

    async def test_unclaimed_email_owner_receives_free_phone_and_profile_update(self) -> None:
        user = AppUser(
            email=self.email,
            phone=None,
            password_hash=None,
            account_origin="web_guest",
            claim_state="unclaimed",
            status="active",
        )
        async with AsyncSessionLocal() as session:
            async with session.begin():
                session.add(user)
                await session.flush()
                session.add(
                    Profile(
                        user_id=user.id,
                        first_name="Старое",
                        last_name="Имя",
                        full_name="Старое Имя",
                        display_name="Старое Имя",
                        email=self.email,
                    ),
                )
        created, code = await self.create()
        async with AsyncSessionLocal() as session:
            await service.confirm_email(
                session,
                created.flow_id,
                code,
                "192.0.2.81",
            )
            refreshed = await session.get(AppUser, user.id)
            profile = await session.scalar(select(Profile).where(Profile.user_id == user.id))
        self.assertEqual(refreshed.phone, self.phone)
        self.assertEqual((profile.first_name, profile.last_name), ("Иван", "Тестов"))

    async def test_admin_phone_only_identity_claim_fails_closed_before_and_after_email_verification(self) -> None:
        admin_user = AppUser(
            phone=self.phone,
            password_hash=None,
            account_origin="admin",
            claim_state="unclaimed",
            status="active",
            email_verified_at=None,
        )
        async with AsyncSessionLocal() as session:
            async with session.begin():
                session.add(admin_user)
                await session.flush()
                session.add(
                    Profile(
                        user_id=admin_user.id,
                        full_name="Созданный Админом",
                        display_name="Созданный Админом",
                        phone=self.phone,
                        email=None,
                    ),
                )
                session.add(
                    EventRegistration(
                        event_id=self.event_id,
                        user_id=admin_user.id,
                        status="confirmed",
                        source_channel="admin",
                        seats_count=1,
                        guest_names=[],
                        registered_at=self.now,
                        confirmed_at=self.now,
                        payment_status="not_required",
                    ),
                )

        with self.assertRaises(HTTPException) as initial_error:
            await self.create()
        self.assertEqual(initial_error.exception.detail, service.IDENTITY_UNAVAILABLE_DETAIL)
        async with AsyncSessionLocal() as session:
            after_initial_rejection = await session.get(AppUser, admin_user.id)
            initial_profile = await session.scalar(
                select(Profile).where(Profile.user_id == admin_user.id),
            )
        self.assertIsNone(after_initial_rejection.email)
        self.assertIsNone(after_initial_rejection.email_verified_at)
        self.assertIsNone(initial_profile.email)

        legacy_idempotency_hash = service._idempotency_hash(
            f"legacy-phone-only-{uuid4().hex}",
        )
        legacy_flow_id = service._flow_id(legacy_idempotency_hash)
        legacy_code = "123456"
        async with AsyncSessionLocal() as session:
            async with session.begin():
                legacy_intent = WebRegistrationIntent(
                    flow_token_hash=service._flow_hash(legacy_flow_id),
                    event_id=self.event_id,
                    occurrence_id=None,
                    questionnaire_form_id=None,
                    matched_user_id=admin_user.id,
                    first_name="Иван",
                    last_name="Тестов",
                    email_normalized=self.email,
                    phone_normalized=self.phone,
                    seats_count=1,
                    option_payload=[],
                    answer_payload=[],
                    legal_acceptance_payload=[],
                    account_choice="without_password",
                    status=service.EMAIL_REQUIRED,
                    idempotency_key_hash=legacy_idempotency_hash,
                    request_fingerprint_hash=uuid4().hex,
                    created_at=self.now,
                    expires_at=self.now + timedelta(hours=1),
                )
                session.add(legacy_intent)
                await session.flush()
                session.add(
                    WebRegistrationVerificationCode(
                        registration_intent_id=legacy_intent.id,
                        code_hash=service._verification_code_hash(
                            legacy_intent.id,
                            legacy_code,
                        ),
                        expires_at=self.now + timedelta(minutes=10),
                        attempt_count=0,
                        created_at=self.now,
                    ),
                )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.post(
                f"/web/registration-intents/{legacy_flow_id}/confirm-email",
                json={"code": legacy_code},
            )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"], service.IDENTITY_UNAVAILABLE_DETAIL)
        self.assertNotIn("set-cookie", response.headers)

        async with AsyncSessionLocal() as session:
            completed = await session.get(AppUser, admin_user.id)
            profile = await session.scalar(select(Profile).where(Profile.user_id == admin_user.id))
            registrations = list(
                await session.scalars(
                    select(EventRegistration).where(EventRegistration.user_id == admin_user.id),
                ),
            )
            matching_user_count = await session.scalar(
                select(func.count())
                .select_from(AppUser)
                .where(
                    (AppUser.phone == self.phone)
                    | (func.lower(AppUser.email) == self.email),
                ),
            )
            participant_session_count = await session.scalar(
                select(func.count()).select_from(WebParticipantSession),
            )
            set_password_handoff_count = await session.scalar(
                select(func.count())
                .select_from(AuthSetPasswordCode)
                .where(AuthSetPasswordCode.user_id == admin_user.id),
            )
            legacy_status = await session.get(WebRegistrationIntent, legacy_intent.id)
        self.assertIsNone(completed.email)
        self.assertIsNone(completed.email_verified_at)
        self.assertEqual(completed.account_origin, "admin")
        self.assertEqual(completed.claim_state, "unclaimed")
        self.assertIsNone(completed.password_hash)
        self.assertIsNone(profile.email)
        self.assertEqual(profile.phone, self.phone)
        self.assertEqual(profile.full_name, "Созданный Админом")
        self.assertEqual(len(registrations), 1)
        self.assertEqual(registrations[0].user_id, admin_user.id)
        self.assertEqual(registrations[0].source_channel, "admin")
        self.assertEqual(matching_user_count, 1)
        self.assertEqual(participant_session_count, 0)
        self.assertEqual(set_password_handoff_count, 0)
        self.assertEqual(legacy_status.status, service.FAILED)

    async def test_different_user_and_deletion_races_stay_generic(self) -> None:
        different_payload = self.payload(
            email=f"web-finalize-different-email-{self.marker}@example.invalid",
            phone=f"+7903{int(self.marker[:8], 16) % 10**7:07d}",
            idempotency_key="web-finalize-different-race",
        )
        different_created, different_code = await self.create(different_payload)
        email_owner = AppUser(
            email=different_payload.email,
            phone=f"+7904{int(self.marker[:8], 16) % 10**7:07d}",
            password_hash="unchanged",
            account_origin="password_signup",
            claim_state="claimed",
            status="active",
        )
        phone_owner = AppUser(
            email=f"web-finalize-different-phone-{self.marker}@example.invalid",
            phone=different_payload.phone,
            password_hash="unchanged",
            account_origin="password_signup",
            claim_state="claimed",
            status="active",
        )
        async with AsyncSessionLocal() as session:
            async with session.begin():
                session.add_all((email_owner, phone_owner))
        async with AsyncSessionLocal() as session:
            with self.assertRaises(HTTPException) as different_error:
                await service.confirm_email(
                    session,
                    different_created.flow_id,
                    different_code,
                    "192.0.2.82",
                )
            conflict = await session.scalar(
                select(WebRegistrationIdentityConflict).where(
                    WebRegistrationIdentityConflict.email_user_id == email_owner.id,
                    WebRegistrationIdentityConflict.phone_user_id == phone_owner.id,
                ),
            )
        self.assertEqual(different_error.exception.detail, service.IDENTITY_UNAVAILABLE_DETAIL)
        self.assertIsNotNone(conflict)

        deletion_payload = self.payload(
            email=f"web-finalize-deleting-{self.marker}@example.invalid",
            phone=f"+7905{int(self.marker[:8], 16) % 10**7:07d}",
            idempotency_key="web-finalize-deletion-race",
        )
        deletion_created, deletion_code = await self.create(deletion_payload)
        deleting = AppUser(
            email=deletion_payload.email,
            phone=f"+7906{int(self.marker[:8], 16) % 10**7:07d}",
            password_hash=None,
            account_origin="web_guest",
            claim_state="unclaimed",
            status="deletion_pending",
            deletion_requested_at=self.now,
        )
        async with AsyncSessionLocal() as session:
            async with session.begin():
                session.add(deleting)
        async with AsyncSessionLocal() as session:
            with self.assertRaises(HTTPException) as deletion_error:
                await service.confirm_email(
                    session,
                    deletion_created.flow_id,
                    deletion_code,
                    "192.0.2.83",
                )
            self.assertIsNone(
                await session.scalar(
                    select(WebRegistrationIntent).where(
                        WebRegistrationIntent.flow_token_hash
                        == service._flow_hash(deletion_created.flow_id),
                    ),
                ),
            )
        self.assertEqual(deletion_error.exception.detail, service.IDENTITY_UNAVAILABLE_DETAIL)

    async def test_create_account_handoff_is_hash_only_single_use_and_replay_safe(self) -> None:
        created, code = await self.create(
            self.payload(account_choice="create_account"),
        )
        async with AsyncSessionLocal() as session:
            result = await service.confirm_email(
                session,
                created.flow_id,
                code,
                "192.0.2.9",
            )
        self.assertEqual(result.account_next_step, "set_password")
        self.assertIsNotNone(result.set_password_code)
        async with AsyncSessionLocal() as session:
            user = await session.scalar(select(AppUser).where(AppUser.email == self.email))
            handoff = await session.scalar(
                select(AuthSetPasswordCode).where(AuthSetPasswordCode.user_id == user.id),
            )
            self.assertNotEqual(handoff.code_hash, result.set_password_code)
            self.assertTrue(verify_token_hash(result.set_password_code, handoff.code_hash))
            replay = await service.confirm_email(
                session,
                created.flow_id,
                code,
                "192.0.2.9",
            )
            self.assertEqual(replay.account_next_step, "request_set_password")
            self.assertIsNone(replay.set_password_code)
            await auth_service.confirm_set_password(
                session,
                code=result.set_password_code,
                new_password="synthetic-password-123",
            )
            await session.refresh(user)
            self.assertEqual(user.claim_state, "claimed")
            self.assertIsNotNone(user.claimed_at)
            after_claim = await service.confirm_email(
                session,
                created.flow_id,
                code,
                "192.0.2.9",
            )
        self.assertEqual(after_claim.account_next_step, "sign_in")
        self.assertEqual(after_claim.registration.id, result.registration.id)

    async def test_templates_router_status_and_redacted_secondary_failure_log(self) -> None:
        rendered = render_verification_code_email(
            code="123456",
            expiration_minutes=15,
        )
        self.assertIn("123456", rendered.text_body)
        self.assertIn("15", rendered.text_body)
        self.assertIn("Никому", rendered.text_body)
        self.assertNotIn("http", rendered.text_body)

        payload = self.payload(idempotency_key="web-finalize-router-flow")
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            create_response = await client.post(
                "/web/registration-intents",
                json=payload.model_dump(mode="json"),
            )
            self.assertEqual(create_response.status_code, 201)
            flow_id = create_response.json()["data"]["flow_id"]
            code = self.verification_deliveries[-1][1]
            with patch(
                "app.services.web_registration.send_web_registration_confirmation",
                side_effect=WebRegistrationEmailDeliveryError("synthetic"),
            ), self.assertLogs("app.services.web_registration", level="WARNING") as logs:
                confirm_response = await client.post(
                    f"/web/registration-intents/{flow_id}/confirm-email",
                    json={"code": code},
                )
            self.assertEqual(confirm_response.status_code, 200)
            status_response = await client.get(
                f"/web/registration-intents/{flow_id}/status",
            )
        self.assertEqual(status_response.status_code, 200)
        status_data = status_response.json()["data"]
        self.assertEqual(status_data["state"], "confirmed")
        self.assertEqual(
            set(status_data),
            {"state", "expires_at", "registration", "account_next_step", "outcome"},
        )
        combined_logs = " ".join(logs.output)
        self.assertNotIn(self.email, combined_logs)
        self.assertNotIn(code, combined_logs)
        self.assertNotIn(flow_id, combined_logs)

    async def test_completed_intent_create_retry_has_no_side_effects(self) -> None:
        payload = self.payload(idempotency_key=f"web-finalize-completed-{self.marker}")
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            create_response = await client.post(
                "/web/registration-intents",
                json=payload.model_dump(mode="json"),
            )
            self.assertEqual(create_response.status_code, 201)
            created_data = create_response.json()["data"]
            self.assertEqual(created_data["next_step"], "confirm_email")
            flow_id = created_data["flow_id"]
            code = self.verification_deliveries[-1][1]
            confirm_response = await client.post(
                f"/web/registration-intents/{flow_id}/confirm-email",
                json={"code": code},
            )
            self.assertEqual(confirm_response.status_code, 200)

            async with AsyncSessionLocal() as session:
                intent = await session.scalar(
                    select(WebRegistrationIntent).where(
                        WebRegistrationIntent.flow_token_hash
                        == service._flow_hash(flow_id),
                    ),
                )
                registration_count = await session.scalar(
                    select(func.count())
                    .select_from(EventRegistration)
                    .where(EventRegistration.event_id == self.event_id),
                )
                code_count = await session.scalar(
                    select(func.count())
                    .select_from(WebRegistrationVerificationCode)
                    .where(
                        WebRegistrationVerificationCode.registration_intent_id
                        == intent.id,
                    ),
                )
                acceptance_count = await session.scalar(
                    select(func.count())
                    .select_from(LegalAcceptance)
                    .where(LegalAcceptance.registration_id.is_not(None)),
                )
            delivery_counts = (
                len(self.verification_deliveries),
                len(self.result_deliveries),
            )

            retry_response = await client.post(
                "/web/registration-intents",
                json=payload.model_dump(mode="json"),
            )
            self.assertEqual(retry_response.status_code, 201)

        retry_data = retry_response.json()["data"]
        self.assertEqual(retry_data["flow_id"], flow_id)
        self.assertEqual(retry_data["next_step"], "completed")
        self.assertEqual(
            set(retry_data),
            {"flow_id", "next_step", "expires_at", "outcome", "registration"},
        )
        self.assertEqual(retry_data["outcome"], "created")
        self.assertEqual(
            delivery_counts,
            (len(self.verification_deliveries), len(self.result_deliveries)),
        )
        async with AsyncSessionLocal() as session:
            self.assertEqual(
                await session.scalar(
                    select(func.count())
                    .select_from(EventRegistration)
                    .where(EventRegistration.event_id == self.event_id),
                ),
                registration_count,
            )
            self.assertEqual(
                await session.scalar(
                    select(func.count())
                    .select_from(WebRegistrationVerificationCode)
                    .where(
                        WebRegistrationVerificationCode.registration_intent_id
                        == intent.id,
                    ),
                ),
                code_count,
            )
            self.assertEqual(
                await session.scalar(
                    select(func.count())
                    .select_from(LegalAcceptance)
                    .where(LegalAcceptance.registration_id.is_not(None)),
                ),
                acceptance_count,
            )

    async def test_unknown_flow_is_generic_and_migration_is_head(self) -> None:
        async with AsyncSessionLocal() as session:
            with self.assertRaises(HTTPException) as resend_error:
                await service.resend_code(session, "x" * 43, "192.0.2.10")
            with self.assertRaises(HTTPException) as confirm_error:
                await service.confirm_email(
                    session,
                    "x" * 43,
                    "123456",
                    "192.0.2.10",
                )
            actual = await session.scalar(text("SELECT version_num FROM alembic_version"))
        self.assertEqual(resend_error.exception.detail, service.FLOW_UNAVAILABLE_DETAIL)
        self.assertEqual(confirm_error.exception.detail, service.INVALID_CODE_DETAIL)
        expected = ScriptDirectory.from_config(Config("alembic.ini")).get_current_head()
        self.assertEqual(actual, expected)


if __name__ == "__main__":
    unittest.main()
