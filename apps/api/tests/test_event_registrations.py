from __future__ import annotations

import unittest
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import httpx
from fastapi import HTTPException
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError

from app.core.tokens import create_access_token
from app.db.models.core import (
    AppUser,
    Community,
    Event,
    EventCategory,
    EventOccurrence,
    EventParticipationOption,
    EventRegistration,
    EventRegistrationOptionSelection,
    LegalAcceptance,
    LegalDocument,
)
from app.db.session import AsyncSessionLocal, engine
from app.main import app
from app.schemas.registrations import RegisterEventRequest
from app.services import registrations as registrations_service


class EventRegistrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.community_id = uuid4()
        self.user_id = uuid4()
        self.paid_event_id = uuid4()
        self.free_event_id = uuid4()
        self.paid_occurrence_id = uuid4()
        self.free_occurrence_id = uuid4()
        self.option_a_id = uuid4()
        self.option_b_id = uuid4()
        self.free_option_a_id = uuid4()
        self.free_option_b_id = uuid4()
        now = datetime.now(UTC).replace(microsecond=0)
        self.now = now

        async with AsyncSessionLocal() as session:
            async with session.begin():
                session.add_all(
                    [
                        Community(
                            id=self.community_id,
                            name="Event registration tests",
                            city="Moscow",
                            slug=f"event-registration-{self.community_id.hex[:12]}",
                        ),
                        AppUser(
                            id=self.user_id,
                            email=f"event-registration-{self.user_id.hex[:12]}@example.invalid",
                            account_origin="migration",
                            claim_state="legacy_external",
                            status="active",
                        ),
                    ],
                )
                await session.flush()
                account_consent = await session.scalar(
                    select(LegalDocument).where(
                        LegalDocument.document_type == "account_personal_data_consent",
                        LegalDocument.effective_at <= now,
                        LegalDocument.retired_at.is_(None),
                    ),
                )
                self.assertIsNotNone(account_consent)
                session.add(LegalAcceptance(
                    user_id=self.user_id,
                    legal_document_id=account_consent.id,
                    accepted_at=now,
                    acceptance_method="checkbox",
                    source_channel="mobile",
                    evidence_version="mobile-account-signup-v1",
                ))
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
                session.add_all(
                    [
                        Event(
                            id=self.paid_event_id,
                            community_id=self.community_id,
                            event_kind="shabbat",
                            title="Repeat paid registration",
                            starts_at=now + timedelta(days=2),
                            category="community",
                            registration_mode="internal_paid",
                            status="published",
                            visibility="public",
                            capacity=3,
                            waitlist_enabled=False,
                        ),
                        Event(
                            id=self.free_event_id,
                            community_id=self.community_id,
                            title="Duplicate-safe free registration",
                            starts_at=now + timedelta(days=3),
                            category="community",
                            registration_mode="internal_free",
                            status="published",
                            visibility="public",
                            capacity=10,
                        ),
                    ],
                )
                await session.flush()
                session.add_all(
                    [
                        EventOccurrence(
                            id=self.paid_occurrence_id,
                            event_id=self.paid_event_id,
                            starts_at=now + timedelta(days=2),
                            capacity=3,
                            waitlist_enabled=False,
                            status="active",
                        ),
                        EventOccurrence(
                            id=self.free_occurrence_id,
                            event_id=self.free_event_id,
                            starts_at=now + timedelta(days=3),
                            capacity=10,
                            status="active",
                        ),
                        EventParticipationOption(
                            id=self.option_a_id,
                            event_id=self.paid_event_id,
                            title="Option A",
                            description="First option snapshot",
                            option_type="package",
                            price_amount=1000,
                            price_currency="RUB",
                            seat_limit=3,
                            allow_quantity=True,
                            min_quantity=1,
                            max_quantity=3,
                        ),
                        EventParticipationOption(
                            id=self.free_option_a_id,
                            event_id=self.free_event_id,
                            title="Free option A",
                            option_type="participation",
                            allow_quantity=True,
                            min_quantity=1,
                            max_quantity=3,
                        ),
                        EventParticipationOption(
                            id=self.free_option_b_id,
                            event_id=self.free_event_id,
                            title="Free option B",
                            option_type="participation",
                        ),
                        EventParticipationOption(
                            id=self.option_b_id,
                            event_id=self.paid_event_id,
                            title="Option B",
                            description="Second option snapshot",
                            option_type="child",
                            price_amount=700,
                            price_currency="RUB",
                            seat_limit=3,
                            allow_quantity=True,
                            min_quantity=1,
                            max_quantity=3,
                        ),
                    ],
                )

        self.headers = {
            "Authorization": f"Bearer {create_access_token(self.user_id)}",
        }
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        )

    async def asyncTearDown(self) -> None:
        await self.client.aclose()
        try:
            async with AsyncSessionLocal() as session:
                async with session.begin():
                    await session.execute(
                        delete(Community).where(Community.id == self.community_id),
                    )
                    await session.execute(
                        delete(AppUser).where(AppUser.id == self.user_id),
                    )
        finally:
            await engine.dispose()

    async def _register_paid(
        self,
        option_id: UUID,
        quantity: int,
    ) -> httpx.Response:
        return await self.client.post(
            f"/events/{self.paid_event_id}/register",
            headers=self.headers,
            json={
                "occurrence_id": str(self.paid_occurrence_id),
                "option_selections": [
                    {"option_id": str(option_id), "quantity": quantity},
                ],
            },
        )

    async def _register_free(self) -> httpx.Response:
        return await self.client.post(
            f"/events/{self.free_event_id}/register",
            headers=self.headers,
            json={"occurrence_id": str(self.free_occurrence_id)},
        )

    async def test_repeat_paid_same_event_and_occurrence_creates_distinct_rows(
        self,
    ) -> None:
        first = await self._register_paid(self.option_a_id, 1)
        second = await self._register_paid(self.option_a_id, 1)

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        first_registration = first.json()["data"]
        second_registration = second.json()["data"]
        self.assertNotEqual(first_registration["id"], second_registration["id"])
        self.assertEqual(first_registration["status"], "confirmed")
        self.assertEqual(second_registration["status"], "confirmed")
        self.assertEqual(first_registration["payment_status"], "pending")
        self.assertEqual(second_registration["payment_status"], "pending")
        self.assertIsNone(first_registration["payment_id"])
        self.assertIsNone(second_registration["payment_id"])

        async with AsyncSessionLocal() as session:
            registrations = list(
                await session.scalars(
                    select(EventRegistration)
                    .where(EventRegistration.event_id == self.paid_event_id)
                    .order_by(EventRegistration.created_at, EventRegistration.id),
                ),
            )

        self.assertEqual(len(registrations), 2)
        self.assertEqual({item.user_id for item in registrations}, {self.user_id})
        self.assertEqual(
            {item.occurrence_id for item in registrations},
            {self.paid_occurrence_id},
        )

    async def test_repeat_paid_selections_are_independent_snapshots(self) -> None:
        first = await self._register_paid(self.option_a_id, 1)
        second = await self._register_paid(self.option_b_id, 2)

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.json()["data"]["total_amount"], 1400)
        self.assertEqual(second.json()["data"]["total_currency"], "RUB")
        first_id = UUID(first.json()["data"]["id"])
        second_id = UUID(second.json()["data"]["id"])

        async with AsyncSessionLocal() as session:
            selections = list(
                await session.scalars(
                    select(EventRegistrationOptionSelection)
                    .where(
                        EventRegistrationOptionSelection.registration_id.in_(
                            [first_id, second_id],
                        ),
                    )
                    .order_by(EventRegistrationOptionSelection.created_at),
                ),
            )

        selections_by_registration = {
            selection.registration_id: selection for selection in selections
        }
        self.assertEqual(len(selections), 2)
        first_snapshot = selections_by_registration[first_id]
        self.assertEqual(first_snapshot.option_id, self.option_a_id)
        self.assertEqual(first_snapshot.title_snapshot, "Option A")
        self.assertEqual(first_snapshot.description_snapshot, "First option snapshot")
        self.assertEqual(first_snapshot.option_type_snapshot, "package")
        self.assertEqual(first_snapshot.quantity, 1)
        self.assertEqual(first_snapshot.unit_price_amount, 1000)
        self.assertEqual(first_snapshot.total_amount, 1000)
        self.assertEqual(first_snapshot.currency, "RUB")
        self.assertEqual(first_snapshot.seats_count, 1)

        second_snapshot = selections_by_registration[second_id]
        self.assertEqual(second_snapshot.option_id, self.option_b_id)
        self.assertEqual(second_snapshot.title_snapshot, "Option B")
        self.assertEqual(second_snapshot.description_snapshot, "Second option snapshot")
        self.assertEqual(second_snapshot.option_type_snapshot, "child")
        self.assertEqual(second_snapshot.quantity, 2)
        self.assertEqual(second_snapshot.unit_price_amount, 700)
        self.assertEqual(second_snapshot.total_amount, 1400)
        self.assertEqual(second_snapshot.currency, "RUB")
        self.assertEqual(second_snapshot.seats_count, 2)

    async def test_a_paid_selection_without_a_capacity_unit_proves_a_legacy_hold(
        self,
    ) -> None:
        """The empty topology proves that the hold of the selection is a legacy hold."""
        response = await self._register_paid(self.option_a_id, 1)
        self.assertEqual(response.status_code, 200)
        registration_id = UUID(response.json()["data"]["id"])

        async with AsyncSessionLocal() as session:
            selection = await session.scalar(
                select(EventRegistrationOptionSelection).where(
                    EventRegistrationOptionSelection.registration_id
                    == registration_id
                ),
            )

        assert selection is not None
        self.assertEqual(selection.seats_count, 1)
        self.assertEqual(selection.capacity_topology_snapshot, [])

    async def _insert_selection(self, registration_id: UUID, **values: Any) -> UUID:
        """Insert one selection row of a registration of this test."""
        selection_id = uuid4()
        row: dict[str, Any] = {
            "registration_id": registration_id,
            "option_id": self.option_a_id,
            "title_snapshot": "Option A",
            "option_type_snapshot": "package",
            "quantity": 1,
            "unit_price_amount": 1000,
            "total_amount": 1000,
            "currency": "RUB",
            "counts_toward_capacity": True,
            "seats_count": 1,
            "is_donation": False,
            "capacity_topology_snapshot": None,
        }
        row.update(values)
        async with AsyncSessionLocal() as session:
            async with session.begin():
                session.add(EventRegistrationOptionSelection(id=selection_id, **row))
        return selection_id

    async def _selection(self, selection_id: UUID) -> EventRegistrationOptionSelection:
        async with AsyncSessionLocal() as session:
            selection = await session.get(
                EventRegistrationOptionSelection,
                selection_id,
            )
        assert selection is not None
        return selection

    async def _paid_registration_id(self) -> UUID:
        response = await self._register_paid(self.option_a_id, 1)
        self.assertEqual(response.status_code, 200)
        return UUID(response.json()["data"]["id"])

    async def _update_selection(
        self,
        selection_id: UUID,
        **values: Any,
    ) -> None:
        """Change one stored selection row."""
        async with AsyncSessionLocal() as session:
            async with session.begin():
                await session.execute(
                    update(EventRegistrationOptionSelection)
                    .where(EventRegistrationOptionSelection.id == selection_id)
                    .values(**values)
                )

    async def test_a_malformed_topology_snapshot_is_refused_at_insert(
        self,
    ) -> None:
        """The database refuses a snapshot that cannot be read.

        The check of the shape is independent of the immutability
        trigger, so a malformed snapshot is refused when it is written
        and not only when it is changed.
        """
        registration_id = await self._paid_registration_id()
        unit_id = str(uuid4())
        malformed = (
            [{"capacity_unit_id": "not-a-uuid", "seats_per_quantity": 1}],
            [{"capacity_unit_id": unit_id.upper(), "seats_per_quantity": 1}],
            [{"capacity_unit_id": 5, "seats_per_quantity": 1}],
            [{"seats_per_quantity": 1}],
            [{"capacity_unit_id": unit_id, "seats_per_quantity": "one"}],
            [{"capacity_unit_id": unit_id, "seats_per_quantity": None}],
            [{"capacity_unit_id": unit_id, "seats_per_quantity": True}],
            [{"capacity_unit_id": unit_id}],
            [
                {
                    "capacity_unit_id": unit_id,
                    "seats_per_quantity": 1,
                    "unexpected": 1,
                },
            ],
            ["not-an-object"],
            {"capacity_unit_id": unit_id, "seats_per_quantity": 1},
        )
        for snapshot in malformed:
            with self.subTest(snapshot=snapshot):
                with self.assertRaises(IntegrityError):
                    await self._insert_selection(
                        registration_id,
                        capacity_topology_snapshot=snapshot,
                    )

    async def test_a_duplicate_capacity_unit_is_refused_at_insert(self) -> None:
        """A capacity unit cannot be stored twice in one topology."""
        registration_id = await self._paid_registration_id()
        unit_id = str(uuid4())
        duplicate = [
            {"capacity_unit_id": unit_id, "seats_per_quantity": 1},
            {"capacity_unit_id": unit_id, "seats_per_quantity": 2},
        ]

        with self.assertRaises(IntegrityError):
            await self._insert_selection(
                registration_id,
                capacity_topology_snapshot=duplicate,
            )

    async def test_a_fractional_seat_quantity_is_refused_at_insert(self) -> None:
        """The seats of a capacity unit are a strictly positive integer."""
        registration_id = await self._paid_registration_id()
        fractional = [
            {"capacity_unit_id": str(uuid4()), "seats_per_quantity": 1.5},
        ]
        whole_float = [
            {"capacity_unit_id": str(uuid4()), "seats_per_quantity": 1.0},
        ]
        zero = [
            {"capacity_unit_id": str(uuid4()), "seats_per_quantity": 0},
        ]

        for snapshot in (fractional, whole_float, zero):
            with self.subTest(snapshot=snapshot):
                with self.assertRaises(IntegrityError):
                    await self._insert_selection(
                        registration_id,
                        capacity_topology_snapshot=snapshot,
                    )

    async def test_a_topology_of_a_selection_without_a_seat_is_refused(
        self,
    ) -> None:
        """A topology belongs to a capacity counting, non-donation selection."""
        registration_id = await self._paid_registration_id()
        topology = [{"capacity_unit_id": str(uuid4()), "seats_per_quantity": 1}]

        refused = (
            {"is_donation": True},
            {"counts_toward_capacity": False},
            {"seats_count": 0},
        )
        for values in refused:
            with self.subTest(values=values):
                with self.assertRaises(IntegrityError):
                    await self._insert_selection(
                        registration_id,
                        capacity_topology_snapshot=topology,
                        **values,
                    )

    async def test_the_stored_topology_cannot_be_changed(self) -> None:
        """The stored topology is written once and never changed."""
        registration_id = await self._paid_registration_id()
        mapped = [{"capacity_unit_id": str(uuid4()), "seats_per_quantity": 1}]
        another = [{"capacity_unit_id": str(uuid4()), "seats_per_quantity": 2}]
        mapped_id = await self._insert_selection(
            registration_id,
            capacity_topology_snapshot=mapped,
        )
        legacy_id = await self._insert_selection(
            registration_id,
            capacity_topology_snapshot=[],
        )
        null_id = await self._insert_selection(registration_id)

        prohibited = (
            (mapped_id, []),
            (mapped_id, None),
            (mapped_id, another),
            (legacy_id, mapped),
            (legacy_id, None),
            (null_id, mapped),
        )
        for selection_id, snapshot in prohibited:
            with self.subTest(selection_id=selection_id, snapshot=snapshot):
                with self.assertRaises(IntegrityError) as context:
                    await self._update_selection(
                        selection_id,
                        capacity_topology_snapshot=snapshot,
                    )
                self.assertIn("write-once", str(context.exception))

    async def test_an_unchanged_and_an_unrelated_update_remain_possible(
        self,
    ) -> None:
        """The protection of the evidence does not block a legitimate update."""
        registration_id = await self._paid_registration_id()
        mapped = [{"capacity_unit_id": str(uuid4()), "seats_per_quantity": 1}]
        selection_id = await self._insert_selection(
            registration_id,
            capacity_topology_snapshot=mapped,
        )

        await self._update_selection(
            selection_id,
            capacity_topology_snapshot=mapped,
        )
        await self._update_selection(
            selection_id,
            title_snapshot="Option A renamed",
        )

        selection = await self._selection(selection_id)
        self.assertEqual(selection.capacity_topology_snapshot, mapped)
        self.assertEqual(selection.title_snapshot, "Option A renamed")

    async def test_the_fields_that_interpret_the_evidence_are_frozen(
        self,
    ) -> None:
        """The evidence cannot be reinterpreted by a later update."""
        registration_id = await self._paid_registration_id()
        other_registration_id = await self._paid_registration_id()
        mapped = [{"capacity_unit_id": str(uuid4()), "seats_per_quantity": 1}]
        selection_id = await self._insert_selection(
            registration_id,
            capacity_topology_snapshot=mapped,
        )

        frozen = (
            {"registration_id": other_registration_id},
            {"quantity": 2},
            {"seats_count": 2},
            {"counts_toward_capacity": False},
            {"is_donation": True},
        )
        for values in frozen:
            with self.subTest(values=values):
                with self.assertRaises(IntegrityError) as context:
                    await self._update_selection(selection_id, **values)
                self.assertIn("immutable", str(context.exception))

    async def test_the_option_of_the_evidence_may_stay_the_same(self) -> None:
        """The option of a selection that carries evidence stays bound."""
        registration_id = await self._paid_registration_id()
        mapped = [{"capacity_unit_id": str(uuid4()), "seats_per_quantity": 1}]
        selection_id = await self._insert_selection(
            registration_id,
            capacity_topology_snapshot=mapped,
        )

        await self._update_selection(
            selection_id,
            option_id=self.option_a_id,
            title_snapshot="Option A renamed",
        )

        selection = await self._selection(selection_id)
        self.assertEqual(selection.option_id, self.option_a_id)
        self.assertEqual(selection.capacity_topology_snapshot, mapped)

    async def test_the_option_of_the_evidence_may_be_cleared(self) -> None:
        """The option of a selection that carries evidence may be cleared."""
        registration_id = await self._paid_registration_id()
        mapped = [{"capacity_unit_id": str(uuid4()), "seats_per_quantity": 1}]
        selection_id = await self._insert_selection(
            registration_id,
            capacity_topology_snapshot=mapped,
        )

        await self._update_selection(selection_id, option_id=None)

        selection = await self._selection(selection_id)
        self.assertIsNone(selection.option_id)
        self.assertEqual(selection.capacity_topology_snapshot, mapped)

    async def test_the_option_of_the_evidence_cannot_be_rebound(self) -> None:
        """The evidence of a selection cannot be moved to another option."""
        registration_id = await self._paid_registration_id()
        mapped = [{"capacity_unit_id": str(uuid4()), "seats_per_quantity": 1}]
        selection_id = await self._insert_selection(
            registration_id,
            capacity_topology_snapshot=mapped,
        )

        with self.assertRaises(IntegrityError) as context:
            await self._update_selection(selection_id, option_id=self.option_b_id)
        self.assertIn("rebound", str(context.exception))

        selection = await self._selection(selection_id)
        self.assertEqual(selection.option_id, self.option_a_id)

    async def test_a_cleared_option_of_the_evidence_cannot_be_rebound(
        self,
    ) -> None:
        """A selection whose option is gone cannot be bound to an option."""
        registration_id = await self._paid_registration_id()
        mapped = [{"capacity_unit_id": str(uuid4()), "seats_per_quantity": 1}]
        selection_id = await self._insert_selection(
            registration_id,
            option_id=None,
            capacity_topology_snapshot=mapped,
        )

        with self.assertRaises(IntegrityError) as context:
            await self._update_selection(selection_id, option_id=self.option_b_id)
        self.assertIn("rebound", str(context.exception))

        selection = await self._selection(selection_id)
        self.assertIsNone(selection.option_id)

    async def test_a_selection_without_evidence_keeps_its_option(self) -> None:
        """A selection that carries no evidence is not bound to its option."""
        registration_id = await self._paid_registration_id()
        selection_id = await self._insert_selection(registration_id)

        await self._update_selection(selection_id, option_id=self.option_b_id)

        selection = await self._selection(selection_id)
        self.assertEqual(selection.option_id, self.option_b_id)

    async def test_the_deletion_of_the_option_keeps_the_evidence(self) -> None:
        """The foreign key of the option clears it, the evidence survives."""
        registration_id = await self._paid_registration_id()
        option_id = uuid4()
        mapped = [{"capacity_unit_id": str(uuid4()), "seats_per_quantity": 1}]
        async with AsyncSessionLocal() as session:
            async with session.begin():
                session.add(
                    EventParticipationOption(
                        id=option_id,
                        event_id=self.paid_event_id,
                        title="Disposable option",
                        option_type="participation",
                        allow_quantity=True,
                        min_quantity=1,
                        max_quantity=3,
                    ),
                )
        selection_id = await self._insert_selection(
            registration_id,
            option_id=option_id,
            capacity_topology_snapshot=mapped,
        )

        async with AsyncSessionLocal() as session:
            async with session.begin():
                await session.execute(
                    delete(EventParticipationOption).where(
                        EventParticipationOption.id == option_id,
                    ),
                )

        selection = await self._selection(selection_id)
        self.assertIsNone(selection.option_id)
        self.assertEqual(selection.capacity_topology_snapshot, mapped)

    async def test_the_deletion_of_the_registration_removes_the_evidence(
        self,
    ) -> None:
        """The privacy path of a registration still removes its evidence."""
        registration_id = await self._paid_registration_id()
        mapped = [{"capacity_unit_id": str(uuid4()), "seats_per_quantity": 1}]
        selection_id = await self._insert_selection(
            registration_id,
            capacity_topology_snapshot=mapped,
        )

        async with AsyncSessionLocal() as session:
            async with session.begin():
                await session.execute(
                    delete(EventRegistration).where(
                        EventRegistration.id == registration_id,
                    ),
                )

        async with AsyncSessionLocal() as session:
            remaining = await session.scalar(
                select(EventRegistrationOptionSelection.id).where(
                    EventRegistrationOptionSelection.id == selection_id,
                ),
            )
        self.assertIsNone(remaining)

    async def test_me_registrations_returns_each_paid_registration(self) -> None:
        first = await self._register_paid(self.option_a_id, 1)
        second = await self._register_paid(self.option_b_id, 1)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)

        listed = await self.client.get(
            "/me/registrations",
            headers=self.headers,
        )

        self.assertEqual(listed.status_code, 200)
        paid_registrations = [
            item
            for item in listed.json()["data"]
            if item["event_id"] == str(self.paid_event_id)
        ]
        self.assertEqual(len(paid_registrations), 2)
        self.assertEqual(
            {item["id"] for item in paid_registrations},
            {first.json()["data"]["id"], second.json()["data"]["id"]},
        )

    async def test_capacity_counts_all_repeat_paid_registrations(self) -> None:
        first = await self._register_paid(self.option_a_id, 2)
        second = await self._register_paid(self.option_b_id, 1)
        third = await self._register_paid(self.option_a_id, 1)

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(third.status_code, 409)
        self.assertEqual(third.json()["error"]["code"], "capacity_unavailable")

        async with AsyncSessionLocal() as session:
            registration_count = await session.scalar(
                select(func.count())
                .select_from(EventRegistration)
                .where(EventRegistration.event_id == self.paid_event_id),
            )
            occupied_seats = await session.scalar(
                select(func.sum(EventRegistration.seats_count)).where(
                    EventRegistration.event_id == self.paid_event_id,
                    EventRegistration.status.in_(["pending", "confirmed"]),
                ),
            )

        self.assertEqual(registration_count, 2)
        self.assertEqual(occupied_seats, 3)

    async def test_internal_free_remains_duplicate_safe(self) -> None:
        first = await self._register_free()
        second = await self._register_free()

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(first.json()["data"]["id"], second.json()["data"]["id"])

        async with AsyncSessionLocal() as session:
            registration_count = await session.scalar(
                select(func.count())
                .select_from(EventRegistration)
                .where(
                    EventRegistration.event_id == self.free_event_id,
                    EventRegistration.user_id == self.user_id,
                    EventRegistration.occurrence_id == self.free_occurrence_id,
                    EventRegistration.status.in_(["pending", "confirmed", "waitlisted"]),
                ),
            )

        self.assertEqual(registration_count, 1)

    async def test_registration_write_result_tracks_free_and_paid_creation(self) -> None:
        async with AsyncSessionLocal() as session:
            async with session.begin():
                user = await session.get(AppUser, self.user_id)
                assert user is not None
                free_first = await registrations_service.register_user_for_event(
                    session,
                    user=user,
                    event_id=self.free_event_id,
                    payload=RegisterEventRequest(occurrence_id=self.free_occurrence_id),
                    source_channel="mobile",
                )
                free_duplicate = await registrations_service.register_user_for_event(
                    session,
                    user=user,
                    event_id=self.free_event_id,
                    payload=RegisterEventRequest(occurrence_id=self.free_occurrence_id),
                    source_channel="mobile",
                )
                with self.assertRaises(HTTPException) as changed_seats:
                    await registrations_service.register_user_for_event(
                        session,
                        user=user,
                        event_id=self.free_event_id,
                        payload=RegisterEventRequest(
                            occurrence_id=self.free_occurrence_id,
                            seats_count=2,
                        ),
                        source_channel="mobile",
                    )
                paid_first = await registrations_service.register_user_for_event(
                    session,
                    user=user,
                    event_id=self.paid_event_id,
                    payload=RegisterEventRequest(
                        occurrence_id=self.paid_occurrence_id,
                        option_selections=[{"option_id": self.option_a_id, "quantity": 1}],
                    ),
                    source_channel="mobile",
                )
                paid_repeat = await registrations_service.register_user_for_event(
                    session,
                    user=user,
                    event_id=self.paid_event_id,
                    payload=RegisterEventRequest(
                        occurrence_id=self.paid_occurrence_id,
                        option_selections=[{"option_id": self.option_b_id, "quantity": 1}],
                    ),
                    source_channel="mobile",
                )

        self.assertTrue(free_first.created)
        self.assertFalse(free_duplicate.created)
        self.assertEqual(free_duplicate.registration.id, free_first.registration.id)
        self.assertEqual(changed_seats.exception.status_code, 409)
        self.assertEqual(changed_seats.exception.detail["code"], "already_registered")
        self.assertEqual(changed_seats.exception.detail["registration_id"], str(free_first.registration.id))
        self.assertEqual(free_first.registration.seats_count, 1)
        self.assertEqual(free_first.registration.status, "confirmed")
        self.assertEqual(free_first.registration.payment_status, "not_required")
        self.assertTrue(paid_first.created)
        self.assertTrue(paid_repeat.created)
        self.assertNotEqual(paid_first.registration.id, paid_repeat.registration.id)
        self.assertEqual(paid_first.registration.status, "confirmed")
        self.assertEqual(paid_first.registration.payment_status, "pending")
        self.assertIsNone(paid_first.registration.payment_id)

    async def test_free_duplicate_rejects_changed_option_and_preserves_snapshot(self) -> None:
        async with AsyncSessionLocal() as session:
            async with session.begin():
                user = await session.get(AppUser, self.user_id)
                assert user is not None
                first = await registrations_service.register_user_for_event(
                    session, user=user, event_id=self.free_event_id,
                    payload=RegisterEventRequest(occurrence_id=self.free_occurrence_id, option_selections=[{"option_id": self.free_option_a_id, "quantity": 1}]),
                    source_channel="mobile",
                )
                with self.assertRaises(HTTPException) as changed:
                    await registrations_service.register_user_for_event(
                        session, user=user, event_id=self.free_event_id,
                        payload=RegisterEventRequest(occurrence_id=self.free_occurrence_id, option_selections=[{"option_id": self.free_option_b_id, "quantity": 1}]),
                        source_channel="mobile",
                    )
                selections = list(await session.scalars(select(EventRegistrationOptionSelection).where(EventRegistrationOptionSelection.registration_id == first.registration.id)))
        self.assertEqual(changed.exception.status_code, 409)
        self.assertEqual(changed.exception.detail["registration_id"], str(first.registration.id))
        self.assertEqual([(item.option_id, item.quantity) for item in selections], [(self.free_option_a_id, 1)])

    async def test_free_duplicate_rejects_changed_option_quantity_and_preserves_snapshot(self) -> None:
        async with AsyncSessionLocal() as session:
            async with session.begin():
                user = await session.get(AppUser, self.user_id)
                assert user is not None
                first = await registrations_service.register_user_for_event(
                    session, user=user, event_id=self.free_event_id,
                    payload=RegisterEventRequest(occurrence_id=self.free_occurrence_id, seats_count=1, option_selections=[{"option_id": self.free_option_a_id, "quantity": 1}]), source_channel="mobile",
                )
                with self.assertRaises(HTTPException) as changed:
                    await registrations_service.register_user_for_event(
                        session, user=user, event_id=self.free_event_id,
                        payload=RegisterEventRequest(occurrence_id=self.free_occurrence_id, seats_count=2, option_selections=[{"option_id": self.free_option_a_id, "quantity": 2}]), source_channel="mobile",
                    )
                selection = await session.scalar(select(EventRegistrationOptionSelection).where(EventRegistrationOptionSelection.registration_id == first.registration.id))
        self.assertEqual(changed.exception.status_code, 409)
        self.assertEqual(changed.exception.detail["registration_id"], str(first.registration.id))
        self.assertEqual((first.registration.seats_count, selection.quantity), (1, 1))

    async def test_requires_approval_does_not_delay_free_confirmation(self) -> None:
        second_occurrence_id = uuid4()
        async with AsyncSessionLocal() as session:
            async with session.begin():
                user = await session.get(AppUser, self.user_id)
                event = await session.get(Event, self.free_event_id)
                occurrence = await session.get(EventOccurrence, self.free_occurrence_id)
                assert user is not None
                assert event is not None
                assert occurrence is not None
                event.requires_approval = True
                event_confirmed = await registrations_service.register_user_for_event(
                    session,
                    user=user,
                    event_id=event.id,
                    payload=RegisterEventRequest(occurrence_id=occurrence.id),
                    source_channel="mobile",
                )
                event.requires_approval = False
                session.add(EventOccurrence(
                    id=second_occurrence_id,
                    event_id=event.id,
                    starts_at=self.now + timedelta(days=4),
                    capacity=10,
                    requires_approval=True,
                    status="active",
                ))
                await session.flush()
                occurrence_confirmed = await registrations_service.register_user_for_event(
                    session,
                    user=user,
                    event_id=event.id,
                    payload=RegisterEventRequest(occurrence_id=second_occurrence_id),
                    source_channel="mobile",
                )

        for write_result in (event_confirmed, occurrence_confirmed):
            self.assertTrue(write_result.created)
            self.assertEqual(write_result.registration.status, "confirmed")
            self.assertEqual(write_result.registration.payment_status, "not_required")

    async def test_confirmation_transition_is_idempotent_and_write_once(self) -> None:
        registration = EventRegistration(status="pending", confirmed_at=None)
        first_confirmed_at = self.now

        self.assertTrue(
            registrations_service.confirm_registration(
                registration,
                now=first_confirmed_at,
            ),
        )
        self.assertEqual(registration.status, "confirmed")
        self.assertEqual(registration.confirmed_at, first_confirmed_at)
        self.assertFalse(
            registrations_service.confirm_registration(
                registration,
                now=first_confirmed_at + timedelta(minutes=1),
            ),
        )
        self.assertEqual(registration.confirmed_at, first_confirmed_at)

    async def test_cancellation_isolated_to_selected_registration(self) -> None:
        first = await self._register_paid(self.option_a_id, 1)
        second = await self._register_paid(self.option_b_id, 1)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        first_id = UUID(first.json()["data"]["id"])
        second_id = UUID(second.json()["data"]["id"])

        cancelled = await self.client.post(
            f"/registrations/{second_id}/cancel",
            headers=self.headers,
        )

        self.assertEqual(cancelled.status_code, 200)
        self.assertEqual(cancelled.json()["data"]["id"], str(second_id))
        self.assertEqual(cancelled.json()["data"]["status"], "cancelled")
        async with AsyncSessionLocal() as session:
            first_registration = await session.get(EventRegistration, first_id)
            second_registration = await session.get(EventRegistration, second_id)

        assert first_registration is not None
        assert second_registration is not None
        self.assertEqual(first_registration.status, "confirmed")
        self.assertEqual(second_registration.status, "cancelled")


if __name__ == "__main__":
    unittest.main()
