from __future__ import annotations

import unittest
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import httpx
from sqlalchemy import delete

from app.db.models.core import (
    AppUser, Community, Event, EventCategory, EventOccurrence,
    EventPublicSlug, EventRegistration,
)
from app.db.session import AsyncSessionLocal, engine
from app.main import app
from app.services import events as events_service


class WebEventCatalogTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.community_id = uuid4()
        self.user_id = uuid4()
        self.event_ids: list[UUID] = []
        self.now = datetime.now(UTC).replace(microsecond=0)
        self.marker = uuid4().hex[:12]
        async with AsyncSessionLocal() as session:
            async with session.begin():
                session.add(Community(
                    id=self.community_id, name="Catalog fixture", city="Moscow",
                    slug=f"catalog-{self.marker}",
                ))
                session.add(AppUser(
                    id=self.user_id, account_origin="password_signup",
                    claim_state="claimed", status="active",
                ))
                await session.flush()
                session.add(EventCategory(
                    community_id=self.community_id, slug="community",
                    title="Community", color="#123456", icon="*",
                ))

    async def asyncTearDown(self) -> None:
        try:
            async with AsyncSessionLocal() as session:
                async with session.begin():
                    await session.execute(delete(Community).where(Community.id == self.community_id))
                    await session.execute(delete(AppUser).where(AppUser.id == self.user_id))
        finally:
            await engine.dispose()

    async def _event(self, name: str, *, starts_at: datetime | None = None,
                     ends_at: datetime | None = None, slug: bool = True,
                     occurrences: list[dict] | None = None, **values: object) -> UUID:
        event_id = uuid4()
        self.event_ids.append(event_id)
        defaults = dict(
            id=event_id, community_id=self.community_id, title=name,
            short_description="Public summary", category="community",
            starts_at=starts_at or self.now + timedelta(days=2),
            ends_at=ends_at, status="published", visibility="public",
            web_visibility="listed", registration_mode="internal_free",
        )
        defaults.update(values)
        async with AsyncSessionLocal() as session:
            async with session.begin():
                session.add(Event(**defaults))
                await session.flush()
                if slug:
                    session.add(EventPublicSlug(
                        event_id=event_id, slug=f"catalog-{self.marker}-{len(self.event_ids)}",
                        is_canonical=True,
                    ))
                for occurrence in occurrences or []:
                    session.add(EventOccurrence(event_id=event_id, **occurrence))
        return event_id

    async def _get(self, period: str = "upcoming", **params: object) -> httpx.Response:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver",
        ) as client:
            return await client.get("/web/catalog/events", params={"period": period, **params})

    def _ours(self, response: httpx.Response) -> list[dict]:
        self.assertEqual(response.status_code, 200, response.text)
        return [item for item in response.json()["data"]
                if UUID(item["event_id"]) in self.event_ids]

    async def test_anonymous_visibility_and_minimal_payload(self) -> None:
        included = await self._event("Included")
        await self._event("Unlisted", web_visibility="unlisted")
        await self._event("Disabled", web_visibility="disabled")
        await self._event("Members", visibility="members_only")
        await self._event("Hidden", visibility="hidden")
        for status in ("draft", "cancelled", "archived"):
            await self._event(status, status=status)
        for mode in ("none", "external_link"):
            await self._event(mode, registration_mode=mode)
        await self._event("No slug", slug=False)
        response = await self._get()
        items = self._ours(response)
        self.assertEqual([item["event_id"] for item in items], [str(included)])
        self.assertEqual(set(items[0]), {
            "event_id", "title", "short_description", "image_url",
            "location_name", "category", "canonical_public_path",
            "occurrence_id", "starts_at", "ends_at", "timezone",
            "registration_state",
        })
        self.assertTrue(items[0]["canonical_public_path"].startswith("/events/catalog-"))
        self.assertEqual(response.json()["meta"]["pagination"]["limit"], 12)

    async def test_occurrence_lifecycle_and_parent_fallback(self) -> None:
        historical = self.now - timedelta(days=2)
        future = self.now + timedelta(days=3)
        recurring = await self._event(
            "Recurring", event_kind="shabbat", starts_at=historical,
            occurrences=[
                {"starts_at": historical, "status": "active"},
                {"starts_at": future + timedelta(days=2), "status": "active"},
                {"starts_at": future, "status": "active"},
                {"starts_at": future - timedelta(days=1), "status": "hidden"},
            ],
        )
        parent = await self._event("Parent only", starts_at=future)
        excluded = await self._event(
            "No eligible occurrence", starts_at=future,
            occurrences=[{"starts_at": future, "status": "cancelled"}],
        )
        await self._event("Archived occurrence", starts_at=future,
                          occurrences=[{"starts_at": future, "status": "archived"}])
        await self._event("Hidden occurrence", starts_at=future,
                          occurrences=[{"starts_at": future, "status": "hidden"}])
        upcoming = self._ours(await self._get())
        past = self._ours(await self._get("past"))
        self.assertEqual({item["event_id"] for item in upcoming}, {str(recurring), str(parent)})
        self.assertEqual({item["event_id"] for item in past}, {str(recurring)})
        self.assertNotIn(str(excluded), [item["event_id"] for item in upcoming])
        chosen = next(item for item in upcoming if item["event_id"] == str(recurring))
        self.assertEqual(datetime.fromisoformat(chosen["starts_at"]), future)
        self.assertIsNotNone(chosen["occurrence_id"])
        self.assertIsNone(next(item for item in upcoming if item["event_id"] == str(parent))["occurrence_id"])
        self.assertEqual(past[0]["registration_state"], "past")

    async def test_terminal_boundary_and_registration_states(self) -> None:
        now = self.now
        await self._event("Ended", starts_at=now - timedelta(hours=2), ends_at=now - timedelta(seconds=1))
        await self._event("Ongoing", starts_at=now - timedelta(hours=1), ends_at=now + timedelta(hours=1))
        await self._event("Not yet", occurrences=[{
            "starts_at": now + timedelta(days=1), "registration_opens_at": now + timedelta(hours=1),
        }])
        await self._event("Closed", occurrences=[{
            "starts_at": now + timedelta(days=1), "registration_closes_at": now - timedelta(hours=1),
        }])
        full_id = await self._event("Full", capacity=1)
        async with AsyncSessionLocal() as session:
            async with session.begin():
                session.add(EventRegistration(
                    event_id=full_id, user_id=self.user_id, source_channel="admin",
                    status="confirmed", seats_count=1,
                ))
        upcoming = {item["title"]: item for item in self._ours(await self._get())}
        past = {item["title"]: item for item in self._ours(await self._get("past"))}
        self.assertEqual(upcoming["Ongoing"]["registration_state"], "open")
        self.assertEqual(upcoming["Not yet"]["registration_state"], "not_yet_open")
        self.assertEqual(upcoming["Closed"]["registration_state"], "closed")
        self.assertEqual(upcoming["Full"]["registration_state"], "full")
        self.assertEqual(past["Ended"]["registration_state"], "past")

    async def test_order_pagination_and_invalid_cursors(self) -> None:
        now = self.now
        for offset in (4, 2, 3):
            await self._event(f"Future {offset}", starts_at=now + timedelta(days=offset))
            await self._event(f"Past {offset}", starts_at=now - timedelta(days=offset))
        for period, expected in (
            ("upcoming", ["Future 2", "Future 3", "Future 4"]),
            ("past", ["Past 2", "Past 3", "Past 4"]),
        ):
            first = await self._get(period, limit=2)
            self.assertEqual([x["title"] for x in self._ours(first)], expected[:2])
            cursor = first.json()["meta"]["pagination"]["next_cursor"]
            self.assertTrue(cursor)
            second = await self._get(period, limit=2, cursor=cursor)
            self.assertEqual([x["title"] for x in self._ours(second)], expected[2:])
            other_period = "past" if period == "upcoming" else "upcoming"
            self.assertEqual((await self._get(other_period, cursor=cursor)).status_code, 422)
        self.assertEqual((await self._get(cursor="not-base64!")).status_code, 422)
        self.assertEqual((await self._get(limit=101)).status_code, 422)

    async def test_empty_catalog(self) -> None:
        response = await self._get()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self._ours(response), [])
        self.assertFalse(response.json()["meta"]["pagination"]["has_more"])

    async def test_exact_terminal_boundary_is_past(self) -> None:
        boundary = self.now + timedelta(hours=2)
        event_id = await self._event("Boundary", starts_at=boundary)
        class FrozenDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return boundary
        original = events_service.datetime
        events_service.datetime = FrozenDateTime
        try:
            self.assertNotIn(str(event_id), [x["event_id"] for x in self._ours(await self._get())])
            self.assertIn(str(event_id), [x["event_id"] for x in self._ours(await self._get("past"))])
        finally:
            events_service.datetime = original
