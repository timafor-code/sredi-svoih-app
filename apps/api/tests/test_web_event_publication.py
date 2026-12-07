from __future__ import annotations

import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch
from uuid import UUID, uuid4

import httpx
from alembic.config import Config
from alembic.script import ScriptDirectory
from pydantic import ValidationError
from sqlalchemy import delete, func, inspect, select, text
from sqlalchemy.exc import IntegrityError

from app.core.config import Settings
from app.core.tokens import create_access_token
from app.db.models.audit import AdminEventAuditEntry
from app.db.models.auth import AuthSetPasswordCode, WebRegistrationVerificationCode
from app.db.models.core import (
    AppUser,
    Community,
    CommunityMembership,
    Event,
    EventCategory,
    EventOccurrence,
    EventParticipationOption,
    EventPublicSlug,
    EventRegistration,
    LegalAcceptance,
    LegalDocument,
    WebRegistrationIntent,
)
from app.db.session import AsyncSessionLocal, engine
from app.main import app
from app.schemas.admin_events import (
    AdminEventCreateRequest,
    AdminEventUpdateRequest,
    AdminEventWebRegistrationUpdateRequest,
)
from app.schemas.web_registration import WebRegistrationIntentRequest
from app.services import admin_audit, admin_events, events, web_registration
from app.services.email_delivery import EmailSendResult


class WebEventPublicationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        web_registration._rate_limiter = None
        self.community_id = uuid4()
        self.event_id = uuid4()
        self.actor_id = uuid4()
        self.non_admin_id = uuid4()
        self.active_occurrence_ids = [uuid4(), uuid4()]
        self.excluded_occurrence_ids = [uuid4(), uuid4(), uuid4()]
        self.free_option_id = uuid4()
        self.paid_option_id = uuid4()
        self.donation_option_id = uuid4()
        self.now = datetime.now(UTC).replace(microsecond=0)
        self.actor_token = create_access_token(self.actor_id)
        self.non_admin_token = create_access_token(self.non_admin_id)
        self.marker = uuid4().hex[:12]
        self.consent_id = uuid4()
        self.privacy_id = uuid4()
        self.marketing_id = uuid4()

        async with AsyncSessionLocal() as session:
            async with session.begin():
                session.add_all(
                    [
                        Community(
                            id=self.community_id,
                            name="Publication test community",
                            city="Moscow",
                            slug=f"publication-{self.marker}",
                        ),
                        AppUser(
                            id=self.actor_id,
                            email=f"publication-admin-{self.marker}@example.invalid",
                            password_hash="synthetic-hash",
                            account_origin="password_signup",
                            claim_state="claimed",
                            status="active",
                        ),
                        AppUser(
                            id=self.non_admin_id,
                            email=f"publication-user-{self.marker}@example.invalid",
                            password_hash="synthetic-hash",
                            account_origin="password_signup",
                            claim_state="claimed",
                            status="active",
                        ),
                    ],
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
                event = Event(
                    id=self.event_id,
                    community_id=self.community_id,
                    title="Publication fixture",
                    starts_at=self.now + timedelta(days=5),
                    category="community",
                    registration_mode="internal_free",
                    status="published",
                    visibility="public",
                    capacity=10,
                )
                session.add_all(
                    [
                        CommunityMembership(
                            community_id=self.community_id,
                            user_id=self.actor_id,
                            role="admin",
                            status="active",
                        ),
                        event,
                    ],
                )
                await session.flush()
                self.assertEqual(event.web_visibility, "disabled")
                session.add_all(
                    [
                        EventPublicSlug(
                            event_id=self.event_id,
                            slug=f"publication-{self.marker}",
                            is_canonical=True,
                            created_by=self.actor_id,
                        ),
                        EventOccurrence(
                            id=self.active_occurrence_ids[1],
                            event_id=self.event_id,
                            title="Later active occurrence",
                            starts_at=self.now + timedelta(days=7),
                            status="active",
                        ),
                        EventOccurrence(
                            id=self.active_occurrence_ids[0],
                            event_id=self.event_id,
                            title="Earlier active occurrence",
                            starts_at=self.now + timedelta(days=6),
                            status="active",
                        ),
                        EventOccurrence(
                            id=self.excluded_occurrence_ids[0],
                            event_id=self.event_id,
                            starts_at=self.now + timedelta(days=8),
                            status="hidden",
                        ),
                        EventOccurrence(
                            id=self.excluded_occurrence_ids[1],
                            event_id=self.event_id,
                            starts_at=self.now + timedelta(days=9),
                            status="cancelled",
                        ),
                        EventOccurrence(
                            id=self.excluded_occurrence_ids[2],
                            event_id=self.event_id,
                            starts_at=self.now + timedelta(days=10),
                            status="archived",
                        ),
                        EventParticipationOption(
                            id=self.free_option_id,
                            event_id=self.event_id,
                            title="Free option",
                            price_amount=0,
                            option_type="participation",
                            is_donation=False,
                            sort_order=1,
                            is_active=True,
                        ),
                        EventParticipationOption(
                            id=self.paid_option_id,
                            event_id=self.event_id,
                            title="Paid option",
                            price_amount=100,
                            price_currency="RUB",
                            option_type="participation",
                            allow_quantity=True,
                            min_quantity=1,
                            max_quantity=4,
                            counts_toward_capacity=True,
                            is_active=True,
                        ),
                        EventParticipationOption(
                            id=self.donation_option_id,
                            event_id=self.event_id,
                            title="Donation option",
                            price_amount=500,
                            price_currency="RUB",
                            option_type="donation",
                            is_donation=True,
                            counts_toward_capacity=False,
                            is_active=True,
                        ),
                        EventParticipationOption(
                            event_id=self.event_id,
                            title="Inactive free option",
                            price_amount=0,
                            option_type="participation",
                            is_active=False,
                        ),
                        LegalDocument(
                            id=self.consent_id,
                            document_type="event_registration_consent",
                            version=f"publication-consent-{self.marker}",
                            title="Synthetic consent",
                            content_hash=f"sha256:consent-{self.marker}",
                            published_url="https://example.invalid/consent",
                            effective_at=self.now - timedelta(hours=1),
                        ),
                        LegalDocument(
                            id=self.privacy_id,
                            document_type="privacy_policy",
                            version=f"publication-privacy-{self.marker}",
                            title="Synthetic privacy policy",
                            content_hash=f"sha256:privacy-{self.marker}",
                            published_url="https://example.invalid/privacy",
                            effective_at=self.now - timedelta(hours=1),
                        ),
                        LegalDocument(
                            id=self.marketing_id,
                            document_type="marketing_consent",
                            version=f"publication-marketing-{self.marker}",
                            title="Synthetic marketing consent",
                            content_hash=f"sha256:marketing-{self.marker}",
                            published_url="https://example.invalid/marketing",
                            effective_at=self.now - timedelta(hours=1),
                        ),
                    ],
                )

    async def asyncTearDown(self) -> None:
        try:
            async with AsyncSessionLocal() as session:
                async with session.begin():
                    await session.execute(
                        delete(AdminEventAuditEntry).where(
                            AdminEventAuditEntry.event_id == self.event_id,
                        ),
                    )
                    await session.execute(
                        delete(AppUser).where(
                            AppUser.email.like("publication-web-%@example.invalid"),
                        ),
                    )
                    await session.execute(
                        delete(Community).where(Community.id == self.community_id),
                    )
                    await session.execute(
                        delete(LegalDocument).where(
                            LegalDocument.version.like("publication-%"),
                        ),
                    )
                    await session.execute(
                        delete(AppUser).where(
                            AppUser.id.in_((self.actor_id, self.non_admin_id)),
                        ),
                    )
        finally:
            await engine.dispose()

    async def _request(
        self,
        method: str,
        path: str,
        *,
        token: str | None = None,
        json: dict[str, object] | None = None,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        request_headers = dict(headers or {})
        if token is not None:
            request_headers["Authorization"] = f"Bearer {token}"
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            return await client.request(
                method,
                path,
                headers=request_headers,
                json=json,
            )

    async def _set_event(self, **updates: object) -> None:
        async with AsyncSessionLocal() as session:
            event = await session.get(Event, self.event_id)
            assert event is not None
            for field_name, value in updates.items():
                setattr(event, field_name, value)
            await session.commit()

    async def _create_admin_event(self, registration_mode: str) -> UUID:
        payload = AdminEventCreateRequest(
            title=f"Created {registration_mode} {uuid4().hex}",
            starts_at=self.now + timedelta(days=20),
            category="community",
            registration_mode=registration_mode,
            registration_url=(
                "https://example.invalid/register"
                if registration_mode == "external_link" else None
            ),
        )
        async with AsyncSessionLocal() as session:
            actor = await session.get(AppUser, self.actor_id)
            assert actor is not None
            created = await admin_events.create_admin_event(session, actor, payload)
            return created.id

    async def _update_admin_event(self, **updates: object) -> None:
        async with AsyncSessionLocal() as session:
            actor = await session.get(AppUser, self.actor_id)
            assert actor is not None
            await admin_events.update_admin_event(
                session,
                actor,
                self.event_id,
                AdminEventUpdateRequest.model_validate(updates),
            )

    def _intent_payload(self, *, key: str | None = None) -> WebRegistrationIntentRequest:
        return WebRegistrationIntentRequest.model_validate(
            {
                "event_id": self.event_id,
                "occurrence_id": self.active_occurrence_ids[0],
                "first_name": "Synthetic",
                "last_name": "Participant",
                "phone": f"+7900{int(self.marker[:8], 16) % 10**7:07d}",
                "email": f"publication-web-{self.marker}@example.invalid",
                "seats_count": 1,
                "option_selections": [
                    {"option_id": self.free_option_id, "quantity": 1},
                ],
                "answers": [],
                "legal_acceptances": [
                    {
                        "document_id": self.consent_id,
                        "content_hash": f"sha256:consent-{self.marker}",
                    },
                ],
                "account_choice": "without_password",
                "idempotency_key": key or f"publication-{uuid4().hex}",
            },
        )

    async def test_migration_model_default_constraint_and_dynamic_head(self) -> None:
        script = ScriptDirectory.from_config(Config("alembic.ini"))
        revision = script.get_revision("20260805220000")
        self.assertIsNotNone(revision)
        assert revision is not None
        self.assertEqual(revision.down_revision, "20260805210000")
        expected_head = script.get_current_head()
        self.assertIsNotNone(expected_head)
        async with AsyncSessionLocal() as session:
            actual_head = await session.scalar(
                text("SELECT version_num FROM alembic_version"),
            )
        self.assertEqual(actual_head, expected_head)

        async with engine.connect() as connection:
            schema = await connection.run_sync(
                lambda sync_connection: {
                    "columns": inspect(sync_connection).get_columns("events"),
                    "constraints": inspect(sync_connection).get_check_constraints(
                        "events",
                    ),
                },
            )
        columns = {item["name"]: item for item in schema["columns"]}
        self.assertIn("web_visibility", columns)
        self.assertFalse(columns["web_visibility"]["nullable"])
        self.assertIn("disabled", str(columns["web_visibility"]["default"]))
        self.assertIn(
            "events_web_visibility_check",
            {item["name"] for item in schema["constraints"]},
        )
        self.assertFalse(
            any("public" in name and "url" in name for name in columns),
        )

        async with AsyncSessionLocal() as session:
            stored = await session.get(Event, self.event_id)
            assert stored is not None
            self.assertEqual(stored.web_visibility, "disabled")
            for value in ("disabled", "unlisted", "listed"):
                stored.web_visibility = value
                await session.flush()
            stored.web_visibility = "invalid"
            with self.assertRaises(IntegrityError):
                await session.flush()
            await session.rollback()

    def test_trusted_base_url_and_single_slug_builder(self) -> None:
        public_slug = "trusted-public-slug"
        occurrence_id = uuid4()
        settings = Settings(public_web_base_url="https://example.invalid/base/")
        self.assertEqual(settings.public_web_base_url, "https://example.invalid/base")
        self.assertEqual(
            events.build_public_event_url(settings.public_web_base_url, public_slug),
            "https://example.invalid/base/events/trusted-public-slug",
        )
        self.assertEqual(
            events.build_public_event_url(
                settings.public_web_base_url,
                public_slug,
                occurrence_id,
            ),
            f"https://example.invalid/base/events/trusted-public-slug?occurrence={occurrence_id}",
        )
        stable = events.build_public_event_url(settings.public_web_base_url, public_slug)
        self.assertEqual(
            stable,
            events.build_public_event_url(settings.public_web_base_url, public_slug),
        )
        self.assertNotIn("Synthetic", stable)
        self.assertNotIn("@", stable)
        for invalid in (
            "http://example.invalid",
            "https://user:pass@example.invalid",
            "https://example.invalid?from=client",
            "https://example.invalid#fragment",
        ):
            with self.assertRaises(ValidationError):
                Settings(public_web_base_url=invalid)
        self.assertEqual(
            Settings(public_web_base_url="http://127.0.0.1:5174/").public_web_base_url,
            "http://127.0.0.1:5174",
        )
    async def test_admin_get_is_authorized_stable_filtered_and_pii_free(self) -> None:
        path = f"/admin/events/{self.event_id}/web-registration"
        self.assertEqual((await self._request("GET", path)).status_code, 401)
        self.assertEqual(
            (await self._request("GET", path, token=self.non_admin_token)).status_code,
            403,
        )
        response = await self._request(
            "GET",
            path,
            token=self.actor_token,
            headers={"Host": "attacker.invalid", "Origin": "https://attacker.invalid"},
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()["data"]
        self.assertEqual(body["event_id"], str(self.event_id))
        self.assertEqual(body["web_visibility"], "disabled")
        self.assertEqual(body["public_slug"], f"publication-{self.marker}")
        self.assertEqual(
            body["public_registration_url"],
            f"http://localhost:5174/events/publication-{self.marker}",
        )
        self.assertNotIn("occurrence_urls", body)
        serialized = response.text.lower()
        for forbidden in ("registration", "participant", "email", "phone", "profile"):
            if forbidden == "registration":
                continue
            self.assertNotIn(forbidden, serialized)
        unknown = await self._request(
            "GET",
            f"/admin/events/{uuid4()}/web-registration",
            token=self.actor_token,
        )
        self.assertEqual(unknown.status_code, 404)

    async def test_admin_create_uses_registration_mode_aware_web_visibility_default(self) -> None:
        expected_visibility = {
            "internal_free": "unlisted",
            "internal_paid": "unlisted",
            "none": "disabled",
            "external_link": "disabled",
        }
        for registration_mode, expected in expected_visibility.items():
            created_id = await self._create_admin_event(registration_mode)
            async with AsyncSessionLocal() as session:
                created = await session.get(Event, created_id)
            assert created is not None
            self.assertEqual(created.web_visibility, expected)

    async def test_admin_registration_mode_transitions_are_server_owned_and_audited(self) -> None:
        async def transition(
            old_mode: str,
            old_visibility: str,
            new_mode: str,
            expected_visibility: str,
        ) -> None:
            await self._set_event(
                registration_mode=old_mode,
                web_visibility=old_visibility,
            )
            updates: dict[str, object] = {"registration_mode": new_mode}
            if new_mode == "external_link":
                updates["registration_url"] = "https://example.invalid/register"
            await self._update_admin_event(**updates)
            async with AsyncSessionLocal() as session:
                stored = await session.get(Event, self.event_id)
            assert stored is not None
            self.assertEqual(stored.web_visibility, expected_visibility)

        await transition("none", "disabled", "internal_free", "unlisted")
        await transition("external_link", "disabled", "internal_paid", "unlisted")
        await transition("internal_free", "unlisted", "internal_paid", "unlisted")
        await transition("internal_free", "disabled", "internal_paid", "disabled")
        await transition("internal_free", "listed", "internal_paid", "listed")
        await transition("internal_free", "unlisted", "none", "disabled")
        await transition("internal_paid", "listed", "external_link", "disabled")

        await self._set_event(
            registration_mode="internal_free",
            web_visibility="disabled",
        )
        await self._update_admin_event(title="Unrelated edit preserves disabled")
        async with AsyncSessionLocal() as session:
            stored = await session.get(Event, self.event_id)
            transitions = list(
                await session.scalars(
                    select(AdminEventAuditEntry).where(
                        AdminEventAuditEntry.event_id == self.event_id,
                        AdminEventAuditEntry.action == "event_web_visibility_changed",
                    ),
                ),
            )
        assert stored is not None
        self.assertEqual(stored.web_visibility, "disabled")
        self.assertTrue(transitions)
        self.assertTrue(
            any(
                entry.actor_user_id == self.actor_id
                and entry.old_state == "disabled"
                and entry.new_state == "unlisted"
                for entry in transitions
            ),
        )

    async def test_admin_patch_is_narrow_idempotent_and_audited(self) -> None:
        path = f"/admin/events/{self.event_id}/web-registration"
        enabled = await self._request(
            "PATCH",
            path,
            token=self.actor_token,
            json={"web_visibility": "unlisted"},
        )
        self.assertEqual(enabled.status_code, 200)
        self.assertEqual(enabled.json()["data"]["web_visibility"], "unlisted")
        self.assertEqual(
            enabled.json()["data"]["public_slug"],
            f"publication-{self.marker}",
        )
        repeated = await self._request(
            "PATCH",
            path,
            token=self.actor_token,
            json={"web_visibility": "unlisted"},
        )
        self.assertEqual(repeated.status_code, 200)

        async with AsyncSessionLocal() as session:
            entries = list(
                await session.scalars(
                    select(AdminEventAuditEntry).where(
                        AdminEventAuditEntry.event_id == self.event_id,
                    ),
                ),
            )
            event = await session.get(Event, self.event_id)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].actor_user_id, self.actor_id)
        self.assertEqual(entries[0].old_state, "disabled")
        self.assertEqual(entries[0].new_state, "unlisted")
        assert event is not None
        self.assertEqual(event.title, "Publication fixture")
        self.assertEqual(event.status, "published")

        for payload in (
            {"web_visibility": "disabled", "title": "No"},
            {
                "web_visibility": "disabled",
                "public_registration_url": "https://attacker.invalid/events/x",
            },
        ):
            response = await self._request(
                "PATCH",
                path,
                token=self.actor_token,
                json=payload,
            )
            self.assertEqual(response.status_code, 422)

        disabled = await self._request(
            "PATCH",
            path,
            token=self.actor_token,
            json={"web_visibility": "disabled"},
        )
        self.assertEqual(disabled.status_code, 200)
        self.assertEqual(disabled.json()["data"]["web_visibility"], "disabled")

    async def test_admin_patch_allows_paid_and_rejects_unsupported_registration_modes(self) -> None:
        path = f"/admin/events/{self.event_id}/web-registration"
        await self._set_event(registration_mode="internal_paid")
        paid = await self._request(
            "PATCH",
            path,
            token=self.actor_token,
            json={"web_visibility": "unlisted"},
        )
        self.assertEqual(paid.status_code, 200)
        self.assertEqual(paid.json()["data"]["web_visibility"], "unlisted")

        for mode in ("none", "external_link"):
            await self._set_event(registration_mode=mode, web_visibility="disabled")
            response = await self._request(
                "PATCH",
                path,
                token=self.actor_token,
                json={"web_visibility": "unlisted"},
            )
            self.assertEqual(response.status_code, 422)
            self.assertIn("internal_free or internal_paid", response.text)
        self.assertNotIn("web_visibility", AdminEventCreateRequest.model_fields)
        self.assertNotIn("web_visibility", AdminEventUpdateRequest.model_fields)
        self.assertEqual(
            AdminEventWebRegistrationUpdateRequest(web_visibility="listed").web_visibility,
            "listed",
        )

    async def test_catalog_visibility_transitions_preserve_slug_and_audit(self) -> None:
        path = f"/admin/events/{self.event_id}/web-registration"
        catalog_path = "/web/catalog/events"
        registration_path = f"/web/events/publication-{self.marker}/registration-form"

        async def catalog_contains_event() -> bool:
            response = await self._request("GET", catalog_path)
            self.assertEqual(response.status_code, 200)
            return any(item["event_id"] == str(self.event_id) for item in response.json()["data"])

        async def change(visibility: str) -> dict:
            response = await self._request(
                "PATCH", path, token=self.actor_token, json={"web_visibility": visibility},
            )
            self.assertEqual(response.status_code, 200, response.text)
            data = response.json()["data"]
            self.assertEqual(data["web_visibility"], visibility)
            self.assertEqual(data["public_slug"], f"publication-{self.marker}")
            return data

        self.assertFalse(await catalog_contains_event())
        self.assertEqual((await self._request("GET", registration_path)).status_code, 404)
        direct_list = await self._request(
            "PATCH", path, token=self.actor_token, json={"web_visibility": "listed"},
        )
        self.assertEqual(direct_list.status_code, 422)

        await change("unlisted")
        self.assertFalse(await catalog_contains_event())
        self.assertEqual((await self._request("GET", registration_path)).status_code, 200)
        await change("listed")
        await change("listed")
        self.assertTrue(await catalog_contains_event())
        await change("unlisted")
        self.assertFalse(await catalog_contains_event())
        self.assertEqual((await self._request("GET", registration_path)).status_code, 200)
        await change("listed")
        await change("disabled")
        self.assertFalse(await catalog_contains_event())
        self.assertEqual((await self._request("GET", registration_path)).status_code, 404)
        await change("disabled")

        async with AsyncSessionLocal() as session:
            entries = list(await session.scalars(
                select(AdminEventAuditEntry).where(
                    AdminEventAuditEntry.event_id == self.event_id,
                    AdminEventAuditEntry.action == "event_web_visibility_changed",
                ).order_by(AdminEventAuditEntry.created_at),
            ))
            slugs = list(await session.scalars(select(EventPublicSlug).where(
                EventPublicSlug.event_id == self.event_id,
            )))
        self.assertEqual(
            [(entry.old_state, entry.new_state) for entry in entries],
            [("disabled", "unlisted"), ("unlisted", "listed"),
             ("listed", "unlisted"), ("unlisted", "listed"),
             ("listed", "disabled")],
        )
        self.assertTrue(all(entry.actor_user_id == self.actor_id for entry in entries))
        self.assertEqual([(slug.slug, slug.is_canonical) for slug in slugs],
                         [(f"publication-{self.marker}", True)])

    async def test_catalog_listing_requires_eligible_event_and_canonical_slug(self) -> None:
        path = f"/admin/events/{self.event_id}/web-registration"
        await self._set_event(web_visibility="unlisted")
        for state in (
            {"status": "draft"},
            {"visibility": "hidden"},
            {"visibility": "members_only"},
            {"registration_mode": "none"},
            {"registration_mode": "external_link"},
        ):
            await self._set_event(**({"status": "published", "visibility": "public",
                                      "registration_mode": "internal_free"} | state))
            response = await self._request(
                "PATCH", path, token=self.actor_token, json={"web_visibility": "listed"},
            )
            self.assertEqual(response.status_code, 422, response.text)
            async with AsyncSessionLocal() as session:
                event = await session.get(Event, self.event_id)
            assert event is not None
            self.assertEqual(event.web_visibility, "unlisted")

        await self._set_event(status="published", visibility="public",
                              registration_mode="internal_free")
        async with AsyncSessionLocal() as session:
            async with session.begin():
                await session.execute(delete(EventPublicSlug).where(
                    EventPublicSlug.event_id == self.event_id,
                ))
        missing_slug = await self._request(
            "PATCH", path, token=self.actor_token, json={"web_visibility": "listed"},
        )
        self.assertEqual(missing_slug.status_code, 422)

    async def test_catalog_unlisting_and_disabling_allow_ineligible_event(self) -> None:
        path = f"/admin/events/{self.event_id}/web-registration"
        for visibility in ("unlisted", "disabled"):
            await self._set_event(web_visibility="listed", status="draft",
                                  registration_mode="none", visibility="hidden")
            response = await self._request(
                "PATCH", path, token=self.actor_token, json={"web_visibility": visibility},
            )
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["data"]["web_visibility"], visibility)

    async def test_event_manager_can_list_but_member_cannot(self) -> None:
        path = f"/admin/events/{self.event_id}/web-registration"
        await self._set_event(web_visibility="unlisted")
        rejected = await self._request(
            "PATCH", path, token=self.non_admin_token, json={"web_visibility": "listed"},
        )
        self.assertEqual(rejected.status_code, 403)
        self.assertEqual((await self._request(
            "PATCH", path, json={"web_visibility": "listed"},
        )).status_code, 401)
        async with AsyncSessionLocal() as session:
            async with session.begin():
                session.add(CommunityMembership(
                    community_id=self.community_id,
                    user_id=self.non_admin_id,
                    role="event_manager",
                    status="active",
                ))
        allowed = await self._request(
            "PATCH", path, token=self.non_admin_token, json={"web_visibility": "listed"},
        )
        self.assertEqual(allowed.status_code, 200, allowed.text)
        self.assertEqual(allowed.json()["data"]["web_visibility"], "listed")

    async def test_audit_failure_rolls_back_event_and_event_failure_rolls_back_audit(
        self,
    ) -> None:
        payload = AdminEventWebRegistrationUpdateRequest(web_visibility="unlisted")
        async with AsyncSessionLocal() as session:
            actor = await session.get(AppUser, self.actor_id)
            assert actor is not None
            with patch(
                "app.services.admin_events.record_event_web_visibility_change",
                side_effect=RuntimeError("synthetic audit failure"),
            ):
                with self.assertRaisesRegex(RuntimeError, "synthetic audit failure"):
                    await admin_events.update_admin_event_web_registration(
                        session,
                        actor,
                        self.event_id,
                        payload,
                    )

        async with AsyncSessionLocal() as session:
            event = await session.get(Event, self.event_id)
            count = await session.scalar(
                select(func.count())
                .select_from(AdminEventAuditEntry)
                .where(AdminEventAuditEntry.event_id == self.event_id),
            )
        assert event is not None
        self.assertEqual(event.web_visibility, "disabled")
        self.assertEqual(count, 0)

        async def audit_then_break_event(session, **kwargs):
            entry = await admin_audit.record_event_web_visibility_change(
                session,
                **kwargs,
            )
            locked_event = await session.get(Event, self.event_id)
            assert locked_event is not None
            locked_event.web_visibility = "invalid"
            return entry

        async with AsyncSessionLocal() as session:
            actor = await session.get(AppUser, self.actor_id)
            assert actor is not None
            with patch(
                "app.services.admin_events.record_event_web_visibility_change",
                side_effect=audit_then_break_event,
            ):
                with self.assertRaises(IntegrityError):
                    await admin_events.update_admin_event_web_registration(
                        session,
                        actor,
                        self.event_id,
                        payload,
                    )
        async with AsyncSessionLocal() as session:
            event = await session.get(Event, self.event_id)
            count = await session.scalar(
                select(func.count())
                .select_from(AdminEventAuditEntry)
                .where(AdminEventAuditEntry.event_id == self.event_id),
            )
        assert event is not None
        self.assertEqual(event.web_visibility, "disabled")
        self.assertEqual(count, 0)

    async def test_registration_mode_transition_audit_and_event_rollback_together(self) -> None:
        await self._set_event(registration_mode="none", web_visibility="disabled")
        payload = AdminEventUpdateRequest(registration_mode="internal_free")
        async with AsyncSessionLocal() as session:
            actor = await session.get(AppUser, self.actor_id)
            assert actor is not None
            with patch(
                "app.services.admin_events.record_event_web_visibility_change",
                side_effect=RuntimeError("synthetic transition audit failure"),
            ):
                with self.assertRaisesRegex(RuntimeError, "synthetic transition audit failure"):
                    await admin_events.update_admin_event(session, actor, self.event_id, payload)

        async with AsyncSessionLocal() as session:
            event = await session.get(Event, self.event_id)
            count = await session.scalar(
                select(func.count()).select_from(AdminEventAuditEntry).where(
                    AdminEventAuditEntry.event_id == self.event_id,
                ),
            )
        assert event is not None
        self.assertEqual(event.registration_mode, "none")
        self.assertEqual(event.web_visibility, "disabled")
        self.assertEqual(count, 0)

    def test_default_web_registration_migration_backfill_is_narrow_and_irreversible(self) -> None:
        script = ScriptDirectory.from_config(Config("alembic.ini"))
        revision = script.get_revision("20260907200000")
        self.assertIsNotNone(revision)
        assert revision is not None
        self.assertEqual(revision.down_revision, "20260907190000")

        migration_op = MagicMock()
        with patch.object(revision.module, "op", migration_op):
            revision.module.upgrade()
        statement = str(migration_op.execute.call_args.args[0])
        self.assertIn("registration_mode IN ('internal_free', 'internal_paid')", statement)
        self.assertIn("web_visibility = 'disabled'", statement)
        self.assertIn("SET web_visibility = 'unlisted'", statement)

        migration_op.reset_mock()
        with patch.object(revision.module, "op", migration_op):
            revision.module.downgrade()
        migration_op.execute.assert_not_called()

    async def test_default_web_registration_migration_backfills_only_eligible_disabled_rows(self) -> None:
        event_ids = {
            "free_disabled": uuid4(),
            "paid_disabled": uuid4(),
            "free_unlisted": uuid4(),
            "paid_listed": uuid4(),
            "none_disabled": uuid4(),
        }
        async with AsyncSessionLocal() as session:
            session.add_all(
                [
                    Event(
                        id=event_ids["free_disabled"],
                        community_id=self.community_id,
                        title="Migration free disabled",
                        starts_at=self.now + timedelta(days=30),
                        category="community",
                        registration_mode="internal_free",
                        web_visibility="disabled",
                    ),
                    Event(
                        id=event_ids["paid_disabled"],
                        community_id=self.community_id,
                        title="Migration paid disabled",
                        starts_at=self.now + timedelta(days=31),
                        category="community",
                        registration_mode="internal_paid",
                        web_visibility="disabled",
                    ),
                    Event(
                        id=event_ids["free_unlisted"],
                        community_id=self.community_id,
                        title="Migration free unlisted",
                        starts_at=self.now + timedelta(days=32),
                        category="community",
                        registration_mode="internal_free",
                        web_visibility="unlisted",
                    ),
                    Event(
                        id=event_ids["paid_listed"],
                        community_id=self.community_id,
                        title="Migration paid listed",
                        starts_at=self.now + timedelta(days=33),
                        category="community",
                        registration_mode="internal_paid",
                        web_visibility="listed",
                    ),
                    Event(
                        id=event_ids["none_disabled"],
                        community_id=self.community_id,
                        title="Migration none disabled",
                        starts_at=self.now + timedelta(days=34),
                        category="community",
                        registration_mode="none",
                        web_visibility="disabled",
                    ),
                ],
            )
            await session.commit()

        revision = ScriptDirectory.from_config(Config("alembic.ini")).get_revision(
            "20260907200000",
        )
        assert revision is not None

        class BoundMigrationOp:
            def __init__(self, connection) -> None:
                self.connection = connection

            def execute(self, statement: str) -> None:
                self.connection.execute(text(statement))

        def run_upgrade(sync_connection) -> None:
            with patch.object(revision.module, "op", BoundMigrationOp(sync_connection)):
                revision.module.upgrade()

        async with engine.begin() as connection:
            await connection.run_sync(run_upgrade)

        async with AsyncSessionLocal() as session:
            stored = {
                event.id: event.web_visibility
                for event in await session.scalars(
                    select(Event).where(Event.id.in_(tuple(event_ids.values()))),
                )
            }
        self.assertEqual(stored[event_ids["free_disabled"]], "unlisted")
        self.assertEqual(stored[event_ids["paid_disabled"]], "unlisted")
        self.assertEqual(stored[event_ids["free_unlisted"]], "unlisted")
        self.assertEqual(stored[event_ids["paid_listed"]], "listed")
        self.assertEqual(stored[event_ids["none_disabled"]], "disabled")

    async def test_public_form_filters_data_and_preserves_closed_and_full_pages(self) -> None:
        path = f"/events/{self.event_id}/registration-form?channel=web"
        self.assertEqual((await self._request("GET", path)).status_code, 404)
        await self._set_event(web_visibility="unlisted")
        response = await self._request("GET", path)
        self.assertEqual(response.status_code, 200)
        data = response.json()["data"]
        self.assertEqual(
            data["canonical_public_path"],
            f"/events/publication-{self.marker}",
        )
        self.assertFalse(data["resolved_from_alias"])
        self.assertEqual(data["event"]["registration_mode"], "internal_free")
        self.assertEqual(data["registration_state"], "open")
        self.assertEqual(data["occurrence_selection_mode"], "user_select")
        self.assertIsNone(data["default_occurrence_id"])
        self.assertIsNone(data["next_registration_state_check_at"])
        self.assertEqual(data["questions"], [])
        self.assertEqual(
            [item["id"] for item in data["occurrences"]],
            [str(item) for item in self.active_occurrence_ids],
        )
        self.assertEqual(
            [item["id"] for item in data["participation_options"]],
            [str(self.free_option_id)],
        )
        self.assertFalse(data["participation_options"][0]["is_donation"])
        self.assertEqual(
            [item["document_type"] for item in data["legal_documents"]],
            ["event_registration_consent", "privacy_policy"],
        )
        serialized = response.text.lower()
        for forbidden in (
            "email",
            "phone",
            "profile",
            "membership",
            "audit",
            "conflicts_with",
            "marketing_consent",
        ):
            self.assertNotIn(forbidden, serialized)

        async with AsyncSessionLocal() as session:
            occurrences = list(
                await session.scalars(
                    select(EventOccurrence).where(
                        EventOccurrence.id.in_(self.active_occurrence_ids),
                    ),
                ),
            )
            for occurrence in occurrences:
                occurrence.registration_closes_at = self.now - timedelta(minutes=1)
            await session.commit()
        closed = await self._request("GET", path)
        self.assertEqual(closed.status_code, 200)
        self.assertEqual(closed.json()["data"]["registration_state"], "closed")

        async with AsyncSessionLocal() as session:
            occurrences = list(
                await session.scalars(
                    select(EventOccurrence).where(
                        EventOccurrence.id.in_(self.active_occurrence_ids),
                    ),
                ),
            )
            for occurrence in occurrences:
                occurrence.registration_closes_at = None
                occurrence.capacity = 1
                session.add(
                    EventRegistration(
                        event_id=self.event_id,
                        user_id=self.actor_id,
                        occurrence_id=occurrence.id,
                        status="confirmed",
                        source_channel="mobile",
                    ),
                )
            await session.commit()
        before = await self._registration_count()
        full = await self._request("GET", path)
        self.assertEqual(full.status_code, 200)
        self.assertEqual(full.json()["data"]["registration_state"], "full")
        self.assertEqual(await self._registration_count(), before)

    async def test_public_form_includes_special_category_consent_when_available(
        self,
    ) -> None:
        path = f"/events/{self.event_id}/registration-form?channel=web"
        await self._set_event(web_visibility="unlisted")
        special_category_id = uuid4()
        async with AsyncSessionLocal() as session:
            async with session.begin():
                session.add(
                    LegalDocument(
                        id=special_category_id,
                        document_type="special_category_consent",
                        version=f"publication-special-{self.marker}",
                        title="Synthetic special category consent",
                        content_hash=f"sha256:special-{self.marker}",
                        published_url="https://example.invalid/special-category",
                        effective_at=self.now - timedelta(hours=1),
                    ),
                )
        try:
            response = await self._request("GET", path)
            self.assertEqual(response.status_code, 200)
            data = response.json()["data"]
            self.assertEqual(
                [item["document_type"] for item in data["legal_documents"]],
                [
                    "event_registration_consent",
                    "privacy_policy",
                    "special_category_consent",
                ],
            )
        finally:
            async with AsyncSessionLocal() as session:
                async with session.begin():
                    await session.execute(
                        delete(LegalDocument).where(LegalDocument.id == special_category_id),
                    )

    async def test_free_and_paid_forms_are_available_together_and_filter_options(self) -> None:
        path = f"/events/{self.event_id}/registration-form?channel=web"
        await self._set_event(
            web_visibility="unlisted",
            registration_mode="internal_paid",
        )
        paid_response = await self._request("GET", path)
        self.assertEqual(paid_response.status_code, 200)
        paid_data = paid_response.json()["data"]
        self.assertEqual(paid_data["event"]["registration_mode"], "internal_paid")
        options = {
            item["id"]: item for item in paid_data["participation_options"]
        }
        self.assertEqual(
            set(options),
            {
                str(self.free_option_id),
                str(self.paid_option_id),
                str(self.donation_option_id),
            },
        )
        paid = options[str(self.paid_option_id)]
        self.assertEqual((paid["price_amount"], paid["price_currency"]), (100, "RUB"))
        self.assertTrue(paid["allow_quantity"])
        self.assertEqual((paid["min_quantity"], paid["max_quantity"]), (1, 4))
        self.assertTrue(paid["counts_toward_capacity"])
        self.assertFalse(paid["is_donation"])
        donation = options[str(self.donation_option_id)]
        self.assertEqual((donation["price_amount"], donation["price_currency"]), (500, "RUB"))
        self.assertTrue(donation["is_donation"])
        self.assertFalse(donation["counts_toward_capacity"])

        await self._set_event(registration_mode="internal_free")
        free_response = await self._request("GET", path)
        self.assertEqual(free_response.status_code, 200)
        self.assertEqual(
            [item["id"] for item in free_response.json()["data"]["participation_options"]],
            [str(self.free_option_id)],
        )

    async def _registration_count(self) -> int:
        async with AsyncSessionLocal() as session:
            count = await session.scalar(
                select(func.count())
                .select_from(EventRegistration)
                .where(EventRegistration.event_id == self.event_id),
            )
        return int(count or 0)

    async def test_public_form_uses_one_safe_unavailable_boundary_and_listed_reads(self) -> None:
        path = f"/events/{self.event_id}/registration-form?channel=web"
        invalid_states = [
            {"web_visibility": "disabled"},
            {"web_visibility": "unlisted", "status": "draft"},
            {"web_visibility": "unlisted", "status": "cancelled"},
            {"web_visibility": "unlisted", "status": "archived"},
            {"web_visibility": "unlisted", "status": "published", "visibility": "hidden"},
            {"web_visibility": "unlisted", "visibility": "members_only"},
            {"web_visibility": "unlisted", "registration_mode": "external_link"},
            {"web_visibility": "unlisted", "registration_mode": "none"},
        ]
        unavailable_bodies = []
        for state in invalid_states:
            baseline = {
                "status": "published",
                "visibility": "public",
                "registration_mode": "internal_free",
                "web_visibility": "disabled",
            }
            baseline.update(state)
            await self._set_event(**baseline)
            response = await self._request("GET", path)
            self.assertEqual(response.status_code, 404)
            unavailable_bodies.append(response.json()["error"])
        self.assertTrue(all(body == unavailable_bodies[0] for body in unavailable_bodies))

        await self._set_event(
            status="published",
            visibility="public",
            registration_mode="internal_free",
            web_visibility="listed",
        )
        self.assertEqual((await self._request("GET", path)).status_code, 200)
        self.assertEqual(
            (
                await self._request(
                    "GET",
                    f"/events/{self.event_id}/registration-form?channel=mobile",
                )
            ).status_code,
            422,
        )
        self.assertEqual(
            (
                await self._request(
                    "GET",
                    f"/events/{self.event_id}/registration-form",
                )
            ).status_code,
            422,
        )

    async def test_intent_boundary_blocks_before_pii_and_allows_supported_visibility(
        self,
    ) -> None:
        deliveries: list[str] = []

        def capture(**kwargs):
            deliveries.append(kwargs["to_address"])
            return EmailSendResult(sent=True, disabled=False)

        with patch(
            "app.services.web_registration.send_web_registration_verification_code",
            side_effect=capture,
        ):
            async with AsyncSessionLocal() as session:
                with self.assertRaises(events.WebRegistrationUnavailableError):
                    await web_registration.create_intent(
                        session,
                        self._intent_payload(key="publication-disabled"),
                        None,
                    )
            async with AsyncSessionLocal() as session:
                count = await session.scalar(
                    select(func.count())
                    .select_from(WebRegistrationIntent)
                    .where(WebRegistrationIntent.event_id == self.event_id),
                )
            self.assertEqual(count, 0)
            self.assertEqual(deliveries, [])

            for visibility in ("unlisted", "listed"):
                await self._set_event(web_visibility=visibility)
                async with AsyncSessionLocal() as session:
                    created = await web_registration.create_intent(
                        session,
                        self._intent_payload(key=f"publication-{visibility}"),
                        None,
                    )
                self.assertEqual(created.next_step, "confirm_email")
        self.assertEqual(len(deliveries), 2)

    async def test_confirmation_rechecks_publication_without_consuming_code(self) -> None:
        deliveries: list[str] = []

        def capture(**kwargs):
            deliveries.append(kwargs["code"])
            return EmailSendResult(sent=True, disabled=False)

        await self._set_event(web_visibility="unlisted")
        with (
            patch(
                "app.services.web_registration.send_web_registration_verification_code",
                side_effect=capture,
            ),
            patch(
                "app.services.web_registration.send_web_registration_confirmation",
                return_value=EmailSendResult(sent=True, disabled=False),
            ),
        ):
            async with AsyncSessionLocal() as session:
                created = await web_registration.create_intent(
                    session,
                    self._intent_payload(key="publication-confirmation"),
                    None,
                )
            code = deliveries[-1]
            await self._set_event(web_visibility="disabled")
            async with AsyncSessionLocal() as session:
                with self.assertRaises(events.WebRegistrationUnavailableError):
                    await web_registration.confirm_email(
                        session,
                        created.flow_id,
                        code,
                        None,
                    )

            async with AsyncSessionLocal() as session:
                intent = await session.scalar(
                    select(WebRegistrationIntent).where(
                        WebRegistrationIntent.event_id == self.event_id,
                    ),
                )
                code_row = await session.scalar(
                    select(WebRegistrationVerificationCode).where(
                        WebRegistrationVerificationCode.registration_intent_id
                        == intent.id,
                    ),
                )
                registrations = await session.scalar(
                    select(func.count())
                    .select_from(EventRegistration)
                    .where(EventRegistration.event_id == self.event_id),
                )
                created_user = await session.scalar(
                    select(AppUser).where(
                        AppUser.email == f"publication-web-{self.marker}@example.invalid",
                    ),
                )
            assert intent is not None and code_row is not None
            self.assertEqual(intent.status, "email_verification_required")
            self.assertIsNone(intent.confirmed_at)
            self.assertIsNone(code_row.consumed_at)
            self.assertEqual(registrations, 0)
            self.assertIsNone(created_user)

            await self._set_event(web_visibility="unlisted")
            async with AsyncSessionLocal() as session:
                confirmed = await web_registration.confirm_email(
                    session,
                    created.flow_id,
                    code,
                    None,
                )
            self.assertEqual(confirmed.intent_status, "confirmed")
            await self._set_event(web_visibility="disabled")
            self.assertEqual(await self._registration_count(), 1)

    async def test_completed_retry_survives_publication_disable(self) -> None:
        verification_deliveries: list[str] = []
        result_deliveries: list[str] = []

        def capture_verification(**kwargs):
            verification_deliveries.append(kwargs["code"])
            return EmailSendResult(sent=True, disabled=False)

        def capture_result(**kwargs):
            result_deliveries.append(kwargs["context"].registration_status)
            return EmailSendResult(sent=True, disabled=False)

        completed_key = "publication-completed-retry"
        payload = self._intent_payload(key=completed_key)
        payload_json = payload.model_dump(mode="json")

        async def persisted_counts() -> dict[str, int]:
            async with AsyncSessionLocal() as session:
                intent = await session.scalar(
                    select(WebRegistrationIntent).where(
                        WebRegistrationIntent.idempotency_key_hash
                        == web_registration._idempotency_hash(completed_key),
                    ),
                )
                assert intent is not None
                verification_codes = await session.scalar(
                    select(func.count())
                    .select_from(WebRegistrationVerificationCode)
                    .where(
                        WebRegistrationVerificationCode.registration_intent_id
                        == intent.id,
                    ),
                )
                registrations = await session.scalar(
                    select(func.count())
                    .select_from(EventRegistration)
                    .where(EventRegistration.event_id == self.event_id),
                )
                legal_acceptances = await session.scalar(
                    select(func.count())
                    .select_from(LegalAcceptance)
                    .join(
                        EventRegistration,
                        LegalAcceptance.registration_id == EventRegistration.id,
                    )
                    .where(EventRegistration.event_id == self.event_id),
                )
                set_password_codes = await session.scalar(
                    select(func.count()).select_from(AuthSetPasswordCode),
                )
            return {
                "verification_codes": verification_codes or 0,
                "registrations": registrations or 0,
                "legal_acceptances": legal_acceptances or 0,
                "set_password_codes": set_password_codes or 0,
            }

        await self._set_event(web_visibility="unlisted")
        with (
            patch(
                "app.services.web_registration.send_web_registration_verification_code",
                side_effect=capture_verification,
            ),
            patch(
                "app.services.web_registration.send_web_registration_confirmation",
                side_effect=capture_result,
            ),
        ):
            created_response = await self._request(
                "POST",
                "/web/registration-intents",
                json=payload_json,
            )
            self.assertEqual(created_response.status_code, 201)
            flow_id = created_response.json()["data"]["flow_id"]
            confirmation_response = await self._request(
                "POST",
                f"/web/registration-intents/{flow_id}/confirm-email",
                json={"code": verification_deliveries[-1]},
            )
            self.assertEqual(confirmation_response.status_code, 200)
            self.assertEqual(
                confirmation_response.json()["data"]["intent_status"],
                "confirmed",
            )

            baseline_counts = await persisted_counts()
            baseline_verification_emails = len(verification_deliveries)
            baseline_result_emails = len(result_deliveries)

            await self._set_event(web_visibility="disabled")
            retry_response = await self._request(
                "POST",
                "/web/registration-intents",
                json=payload_json,
            )
            self.assertEqual(retry_response.status_code, 201)
            self.assertEqual(retry_response.json()["data"]["flow_id"], flow_id)
            self.assertEqual(retry_response.json()["data"]["next_step"], "completed")
            self.assertNotIn("set_password_code", retry_response.json()["data"])
            self.assertEqual(await persisted_counts(), baseline_counts)
            self.assertEqual(len(verification_deliveries), baseline_verification_emails)
            self.assertEqual(len(result_deliveries), baseline_result_emails)

            disabled_payload_json = dict(payload_json)
            disabled_email = f"publication-web-disabled-{self.marker}@example.invalid"
            disabled_payload_json.update(
                {
                    "email": disabled_email,
                    "phone": f"+7901{int(self.marker[:8], 16) % 10**7:07d}",
                    "idempotency_key": "publication-disabled-new",
                },
            )
            disabled_response = await self._request(
                "POST",
                "/web/registration-intents",
                json=disabled_payload_json,
            )
            self.assertEqual(disabled_response.status_code, 404)
            self.assertEqual(
                disabled_response.json()["error"]["code"],
                "registration_unavailable",
            )
            async with AsyncSessionLocal() as session:
                disabled_intent = await session.scalar(
                    select(WebRegistrationIntent).where(
                        WebRegistrationIntent.idempotency_key_hash
                        == web_registration._idempotency_hash(
                            "publication-disabled-new",
                        ),
                    ),
                )
                disabled_user = await session.scalar(
                    select(AppUser).where(AppUser.email == disabled_email),
                )
            self.assertIsNone(disabled_intent)
            self.assertIsNone(disabled_user)
            self.assertEqual(len(verification_deliveries), baseline_verification_emails)
            self.assertEqual(len(result_deliveries), baseline_result_emails)

            await self._set_event(web_visibility="unlisted")
            unfinished_payload_json = dict(payload_json)
            unfinished_payload_json.update(
                {
                    "email": f"publication-web-unfinished-{self.marker}@example.invalid",
                    "phone": f"+7902{int(self.marker[:8], 16) % 10**7:07d}",
                    "idempotency_key": "publication-unfinished-disable",
                },
            )
            unfinished_response = await self._request(
                "POST",
                "/web/registration-intents",
                json=unfinished_payload_json,
            )
            self.assertEqual(unfinished_response.status_code, 201)
            unfinished_flow_id = unfinished_response.json()["data"]["flow_id"]
            unfinished_code = verification_deliveries[-1]
            await self._set_event(web_visibility="disabled")
            blocked_confirmation = await self._request(
                "POST",
                f"/web/registration-intents/{unfinished_flow_id}/confirm-email",
                json={"code": unfinished_code},
            )
            self.assertEqual(blocked_confirmation.status_code, 404)
            self.assertEqual(
                blocked_confirmation.json()["error"]["code"],
                "registration_unavailable",
            )
            async with AsyncSessionLocal() as session:
                unfinished_intent = await session.scalar(
                    select(WebRegistrationIntent).where(
                        WebRegistrationIntent.idempotency_key_hash
                        == web_registration._idempotency_hash(
                            "publication-unfinished-disable",
                        ),
                    ),
                )
                assert unfinished_intent is not None
                unfinished_code_row = await session.scalar(
                    select(WebRegistrationVerificationCode).where(
                        WebRegistrationVerificationCode.registration_intent_id
                        == unfinished_intent.id,
                    ),
                )
            assert unfinished_code_row is not None
            self.assertEqual(unfinished_intent.status, "email_verification_required")
            self.assertIsNone(unfinished_intent.confirmed_at)
            self.assertIsNone(unfinished_code_row.consumed_at)
            self.assertEqual(await self._registration_count(), 1)
            self.assertEqual(len(result_deliveries), baseline_result_emails)


if __name__ == "__main__":
    unittest.main()
