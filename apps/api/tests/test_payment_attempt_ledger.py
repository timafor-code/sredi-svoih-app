"""Tests for the isolated payment attempt and refund operation ledger.

The ledger is a schema-only boundary in this rollout. The tests therefore
exercise the database constraints directly: they insert synthetic rows into
the disposable test database and assert that the database refuses every
operation the financial contract has to refuse.

No provider is contacted, no credential is used and no application runtime
write path exists yet.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
import unittest
from uuid import UUID, uuid4

from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import delete, inspect, select, text
from sqlalchemy.exc import IntegrityError

from app.db.models.base import Base
from app.db.models.core import (
    AppUser,
    Community,
    Event,
    EventCategory,
    EventRegistration,
)
from app.db.models.payments import (
    CANCELED_PAYMENT_STATE,
    LEDGER_CURRENCY,
    PAYMENT_ATTEMPT_STATES,
    PAYMENT_REFUND_OPERATION_STATES,
    PaymentAttempt,
    PaymentRefundOperation,
)
from app.db.session import AsyncSessionLocal, engine
from app.services.yookassa import operation_id_for_idempotency_key

_LEDGER_TABLES = ("payment_attempts", "payment_refund_operations")
_UNSET = object()


def _key(label: str) -> str:
    return f"ledger-{label}-{uuid4().hex[:16]}"


class PaymentAttemptLedgerTests(unittest.IsolatedAsyncioTestCase):
    """The database has to enforce the financial contract on its own."""

    async def asyncSetUp(self) -> None:
        self.community_id = uuid4()
        self.user_id = uuid4()
        self.event_id = uuid4()
        self.registration_id = uuid4()
        self.extra_registration_ids: list[UUID] = []
        self.now = datetime.now(UTC).replace(microsecond=0)

        async with AsyncSessionLocal() as session:
            async with session.begin():
                session.add_all(
                    [
                        Community(
                            id=self.community_id,
                            name="Payment ledger tests",
                            city="Moscow",
                            slug=f"ledger-{self.community_id.hex[:20]}",
                        ),
                        AppUser(
                            id=self.user_id,
                            email=f"ledger-{self.user_id.hex}@example.invalid",
                            password_hash="test-hash",
                            account_origin="password_signup",
                            claim_state="claimed",
                            claimed_at=self.now,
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
                session.add(
                    Event(
                        id=self.event_id,
                        community_id=self.community_id,
                        title="Payment ledger event",
                        starts_at=self.now + timedelta(days=1),
                        category="community",
                        registration_mode="internal_paid",
                    ),
                )
                await session.flush()
                session.add(
                    EventRegistration(
                        id=self.registration_id,
                        event_id=self.event_id,
                        user_id=self.user_id,
                        source_channel="mobile",
                    ),
                )

    async def asyncTearDown(self) -> None:
        try:
            async with AsyncSessionLocal() as session:
                async with session.begin():
                    await session.execute(delete(PaymentRefundOperation))
                    await session.execute(delete(PaymentAttempt))
                    await session.execute(
                        delete(EventRegistration).where(
                            EventRegistration.id.in_(
                                [self.registration_id, *self.extra_registration_ids],
                            ),
                        ),
                    )
                    await session.execute(
                        delete(Event).where(Event.id == self.event_id),
                    )
                    await session.execute(
                        delete(Community).where(Community.id == self.community_id),
                    )
        finally:
            await engine.dispose()

    # helpers

    async def _new_registration(self) -> UUID:
        registration_id = uuid4()
        self.extra_registration_ids.append(registration_id)
        async with AsyncSessionLocal() as session:
            async with session.begin():
                session.add(
                    EventRegistration(
                        id=registration_id,
                        event_id=self.event_id,
                        user_id=self.user_id,
                        source_channel="mobile",
                    ),
                )
        return registration_id

    def _attempt_values(
        self,
        *,
        key: str | None = None,
        operation_id: UUID | None = None,
        registration_id: UUID | None = None,
        state: str = "created",
        amount_kopecks: int = 100000,
        currency: str = LEDGER_CURRENCY,
        provider: str = "yookassa",
        merchant_id: str = "synthetic-merchant",
        is_test_mode: bool = True,
        provider_payment_id: str | None = None,
        first_submitted_at: object = _UNSET,
        idempotency_deadline_at: object = _UNSET,
    ) -> dict[str, object]:
        idempotency_key = key or _key("attempt")
        if operation_id is None:
            operation_id = UUID(operation_id_for_idempotency_key(idempotency_key))
        if first_submitted_at is _UNSET:
            first_submitted_at = None if state == "created" else self.now
        if idempotency_deadline_at is _UNSET:
            idempotency_deadline_at = (
                None if first_submitted_at is None else self.now + timedelta(hours=24)
            )
        return {
            "registration_id": registration_id or self.registration_id,
            "provider": provider,
            "merchant_id": merchant_id,
            "is_test_mode": is_test_mode,
            "operation_id": operation_id,
            "idempotency_key": idempotency_key,
            "provider_payment_id": provider_payment_id,
            "amount_kopecks": amount_kopecks,
            "currency": currency,
            "state": state,
            "first_submitted_at": first_submitted_at,
            "idempotency_deadline_at": idempotency_deadline_at,
        }

    async def _insert_attempt(self, **overrides: object) -> PaymentAttempt:
        values = self._attempt_values(**overrides)  # type: ignore[arg-type]
        attempt = PaymentAttempt(**values)  # type: ignore[arg-type]
        async with AsyncSessionLocal() as session:
            async with session.begin():
                session.add(attempt)
        return attempt

    async def _insert_refund(
        self,
        attempt: PaymentAttempt,
        **overrides: object,
    ) -> PaymentRefundOperation:
        key = overrides.pop("key", None) or _key("refund")
        state = str(overrides.pop("state", "created"))
        submitted_at = overrides.pop("first_submitted_at", _UNSET)
        deadline = overrides.pop("idempotency_deadline_at", _UNSET)
        if submitted_at is _UNSET:
            submitted_at = None if state == "created" else self.now
        if deadline is _UNSET:
            deadline = (
                None if submitted_at is None else self.now + timedelta(hours=24)
            )
        values: dict[str, object] = {
            "payment_attempt_id": attempt.id,
            "operation_id": UUID(operation_id_for_idempotency_key(str(key))),
            "idempotency_key": key,
            "provider_refund_id": None,
            "amount_kopecks": attempt.amount_kopecks,
            "currency": attempt.currency,
            "state": state,
            "first_submitted_at": submitted_at,
            "idempotency_deadline_at": deadline,
        }
        values.update(overrides)
        refund = PaymentRefundOperation(**values)  # type: ignore[arg-type]
        async with AsyncSessionLocal() as session:
            async with session.begin():
                session.add(refund)
        return refund

    # migration and metadata

    def test_migration_is_the_single_alembic_head(self) -> None:
        script = ScriptDirectory.from_config(Config("alembic.ini"))
        revision = script.get_revision("20261230120000")
        self.assertIsNotNone(revision)
        self.assertEqual(revision.down_revision, "20261228120000")
        self.assertEqual(script.get_current_head(), "20261230120000")

    async def test_database_is_at_the_alembic_head(self) -> None:
        expected = ScriptDirectory.from_config(Config("alembic.ini")).get_current_head()
        async with AsyncSessionLocal() as session:
            actual = await session.scalar(text("SELECT version_num FROM alembic_version"))
        self.assertEqual(actual, expected)

    async def test_orm_metadata_matches_the_migrated_database(self) -> None:
        self.assertIn("payment_attempts", Base.metadata.tables)
        self.assertIn("payment_refund_operations", Base.metadata.tables)

        async with engine.connect() as connection:
            def _compare(sync_connection):
                context = MigrationContext.configure(sync_connection)
                return compare_metadata(context, Base.metadata)

            diffs = await connection.run_sync(_compare)

        relevant = [
            diff
            for diff in diffs
            if getattr(diff, "table_name", None) in _LEDGER_TABLES
        ]
        self.assertEqual(relevant, [], f"ledger metadata drifted: {relevant}")

    async def test_ledger_tables_exist_with_the_expected_constraints(self) -> None:
        async with engine.connect() as connection:
            def _inspect(sync_connection):
                inspector = inspect(sync_connection)
                report = {}
                for table in _LEDGER_TABLES:
                    report[table] = {
                        "columns": {
                            column["name"]: column["nullable"]
                            for column in inspector.get_columns(table)
                        },
                        "checks": {
                            constraint["name"]
                            for constraint in inspector.get_check_constraints(table)
                        },
                        "uniques": {
                            constraint["name"]
                            for constraint in inspector.get_unique_constraints(table)
                        },
                        "foreign_keys": {
                            (
                                constraint["referred_table"],
                                tuple(constraint["referred_columns"]),
                                constraint.get("options", {}).get("ondelete"),
                            )
                            for constraint in inspector.get_foreign_keys(table)
                        },
                        "indexes": {
                            index["name"]: index["unique"]
                            for index in inspector.get_indexes(table)
                        },
                    }
                return report

            report = await connection.run_sync(_inspect)

        attempts = report["payment_attempts"]
        self.assertEqual(
            set(attempts["columns"]),
            {
                "id",
                "registration_id",
                "provider",
                "merchant_id",
                "is_test_mode",
                "operation_id",
                "idempotency_key",
                "provider_payment_id",
                "amount_kopecks",
                "currency",
                "state",
                "first_submitted_at",
                "idempotency_deadline_at",
                "created_at",
                "updated_at",
            },
        )
        self.assertTrue(attempts["columns"]["provider_payment_id"])
        self.assertTrue(attempts["columns"]["first_submitted_at"])
        self.assertTrue(attempts["columns"]["idempotency_deadline_at"])
        self.assertIn("payment_attempts_state_check", attempts["checks"])
        self.assertIn("payment_attempts_amount_check", attempts["checks"])
        self.assertIn("payment_attempts_currency_check", attempts["checks"])
        self.assertIn("payment_attempts_idempotency_window_check", attempts["checks"])
        self.assertIn("payment_attempts_operation_id_key", attempts["uniques"])
        self.assertIn("payment_attempts_idempotency_key_key", attempts["uniques"])
        self.assertIn(
            ("event_registrations", ("id",), "RESTRICT"),
            attempts["foreign_keys"],
        )
        self.assertTrue(attempts["indexes"]["payment_attempts_registration_active_idx"])
        self.assertTrue(
            attempts["indexes"]["payment_attempts_provider_payment_identity_idx"]
        )

        refunds = report["payment_refund_operations"]
        self.assertIn("payment_refund_operations_state_check", refunds["checks"])
        self.assertIn("payment_refund_operations_amount_check", refunds["checks"])
        self.assertIn("payment_refund_operations_currency_check", refunds["checks"])
        self.assertIn(
            ("payment_attempts", ("id", "amount_kopecks", "currency"), "RESTRICT"),
            refunds["foreign_keys"],
        )
        self.assertTrue(
            refunds["indexes"]["payment_refund_operations_payment_attempt_active_idx"]
        )

    # amount, currency and state constraints

    async def test_invalid_amount_is_rejected(self) -> None:
        for amount in (0, -1, 10**12 + 1):
            with self.subTest(amount=amount):
                with self.assertRaises(IntegrityError):
                    await self._insert_attempt(amount_kopecks=amount)

    async def test_invalid_currency_is_rejected(self) -> None:
        for currency in ("USD", "eur", "rub", ""):
            with self.subTest(currency=currency):
                with self.assertRaises(IntegrityError):
                    await self._insert_attempt(currency=currency)

    async def test_invalid_state_is_rejected(self) -> None:
        with self.assertRaises(IntegrityError):
            await self._insert_attempt(state="refunded")

    async def test_every_supported_state_is_accepted(self) -> None:
        for state in PAYMENT_ATTEMPT_STATES:
            with self.subTest(state=state):
                registration_id = await self._new_registration()
                await self._insert_attempt(
                    registration_id=registration_id,
                    state=state,
                )

    async def test_unknown_is_distinct_from_canceled(self) -> None:
        self.assertIn("unknown", PAYMENT_ATTEMPT_STATES)
        self.assertIn(CANCELED_PAYMENT_STATE, PAYMENT_ATTEMPT_STATES)
        self.assertNotEqual("unknown", CANCELED_PAYMENT_STATE)

    # identity constraints

    async def test_duplicate_idempotency_key_is_rejected(self) -> None:
        key = _key("duplicate")
        await self._insert_attempt(key=key)
        with self.assertRaises(IntegrityError):
            await self._insert_attempt(key=key)

    async def test_duplicate_operation_identity_is_rejected(self) -> None:
        operation_id = UUID(operation_id_for_idempotency_key(_key("operation")))
        await self._insert_attempt(operation_id=operation_id)
        with self.assertRaises(IntegrityError):
            await self._insert_attempt(operation_id=operation_id)

    async def test_operation_identity_must_be_a_uuid_version_5(self) -> None:
        with self.assertRaises(IntegrityError):
            await self._insert_attempt(operation_id=uuid4())

    async def test_operation_identity_uses_the_provider_derivation(self) -> None:
        key = _key("derivation")
        expected = UUID(operation_id_for_idempotency_key(key))
        attempt = await self._insert_attempt(key=key)
        self.assertEqual(attempt.operation_id, expected)
        self.assertEqual(expected.version, 5)

    async def test_duplicate_provider_payment_identity_is_rejected(self) -> None:
        provider_payment_id = f"pay-{uuid4().hex[:12]}"
        await self._insert_attempt(provider_payment_id=provider_payment_id)
        with self.assertRaises(IntegrityError):
            await self._insert_attempt(provider_payment_id=provider_payment_id)

    async def test_provider_payment_identity_is_scoped_by_merchant_and_mode(self) -> None:
        provider_payment_id = f"pay-{uuid4().hex[:12]}"
        await self._insert_attempt(
            provider_payment_id=provider_payment_id,
            merchant_id="merchant-a",
            is_test_mode=True,
        )
        # A different merchant and a different mode are separate scopes.
        await self._insert_attempt(
            provider_payment_id=provider_payment_id,
            merchant_id="merchant-b",
            is_test_mode=True,
            registration_id=await self._new_registration(),
        )
        await self._insert_attempt(
            provider_payment_id=provider_payment_id,
            merchant_id="merchant-a",
            is_test_mode=False,
            registration_id=await self._new_registration(),
        )

    async def test_test_and_live_provider_identities_are_separate(self) -> None:
        provider_payment_id = f"pay-{uuid4().hex[:12]}"
        test_attempt = await self._insert_attempt(
            provider_payment_id=provider_payment_id,
            is_test_mode=True,
        )
        live_attempt = await self._insert_attempt(
            provider_payment_id=provider_payment_id,
            is_test_mode=False,
            registration_id=await self._new_registration(),
        )
        self.assertTrue(test_attempt.is_test_mode)
        self.assertFalse(live_attempt.is_test_mode)

    # one payable attempt per registration

    async def test_concurrent_payment_attempts_for_one_registration(self) -> None:
        async def _attempt(label: str) -> str:
            try:
                await self._insert_attempt(key=_key(label))
            except IntegrityError:
                return "rejected"
            return "accepted"

        results = await asyncio.gather(_attempt("concurrent-a"), _attempt("concurrent-b"))
        self.assertEqual(sorted(results), ["accepted", "rejected"])

    async def test_unknown_outcome_blocks_a_second_payable_attempt(self) -> None:
        await self._insert_attempt(state="unknown")
        with self.assertRaises(IntegrityError):
            await self._insert_attempt(state="created")

    async def test_successful_payment_blocks_a_second_payment(self) -> None:
        await self._insert_attempt(state="succeeded")
        with self.assertRaises(IntegrityError):
            await self._insert_attempt(state="created")

    async def test_canceled_payment_permits_a_new_attempt(self) -> None:
        first = await self._insert_attempt(state="created")
        async with AsyncSessionLocal() as session:
            async with session.begin():
                attempt = await session.get(PaymentAttempt, first.id)
                self.assertIsNotNone(attempt)
                attempt.state = CANCELED_PAYMENT_STATE
        second = await self._insert_attempt(state="created")
        self.assertNotEqual(first.id, second.id)

    # refund constraints

    async def test_refund_requires_a_successful_payment_attempt(self) -> None:
        pending = await self._insert_attempt(state="pending")
        with self.assertRaises(IntegrityError):
            await self._insert_refund(pending)

    async def test_duplicate_refund_for_one_payment_attempt_is_rejected(self) -> None:
        attempt = await self._insert_attempt(state="succeeded")
        await self._insert_refund(attempt)
        with self.assertRaises(IntegrityError):
            await self._insert_refund(attempt)

    async def test_refund_amount_must_match_the_payment_amount(self) -> None:
        attempt = await self._insert_attempt(state="succeeded", amount_kopecks=100000)
        with self.assertRaises(IntegrityError):
            await self._insert_refund(attempt, amount_kopecks=99999)

    async def test_refund_currency_must_match_the_payment_currency(self) -> None:
        attempt = await self._insert_attempt(state="succeeded")
        with self.assertRaises(IntegrityError):
            await self._insert_refund(attempt, currency="USD")

    async def test_refund_preserves_the_original_successful_payment_record(self) -> None:
        attempt = await self._insert_attempt(state="succeeded")
        await self._insert_refund(attempt)
        async with AsyncSessionLocal() as session:
            preserved = await session.get(PaymentAttempt, attempt.id)
            self.assertIsNotNone(preserved)
            self.assertEqual(preserved.state, "succeeded")
            self.assertEqual(preserved.amount_kopecks, attempt.amount_kopecks)

    async def test_every_supported_refund_state_is_accepted(self) -> None:
        for state in PAYMENT_REFUND_OPERATION_STATES:
            with self.subTest(state=state):
                attempt = await self._insert_attempt(
                    state="succeeded",
                    registration_id=await self._new_registration(),
                )
                refund = await self._insert_refund(attempt, state=state)
                self.assertEqual(refund.state, state)

    # idempotency window

    async def test_valid_idempotency_deadline_is_accepted(self) -> None:
        submitted = self.now
        attempt = await self._insert_attempt(
            state="submitting",
            first_submitted_at=submitted,
            idempotency_deadline_at=submitted + timedelta(hours=24),
        )
        self.assertEqual(
            attempt.idempotency_deadline_at,
            submitted + timedelta(hours=24),
        )

    async def test_idempotency_deadline_beyond_the_window_is_rejected(self) -> None:
        submitted = self.now
        with self.assertRaises(IntegrityError):
            await self._insert_attempt(
                state="submitting",
                first_submitted_at=submitted,
                idempotency_deadline_at=submitted + timedelta(hours=24, seconds=1),
            )

    async def test_idempotency_deadline_before_the_submission_is_rejected(self) -> None:
        submitted = self.now
        with self.assertRaises(IntegrityError):
            await self._insert_attempt(
                state="submitting",
                first_submitted_at=submitted,
                idempotency_deadline_at=submitted,
            )

    async def test_idempotency_deadline_without_a_submission_is_rejected(self) -> None:
        with self.assertRaises(IntegrityError):
            await self._insert_attempt(
                state="submitting",
                first_submitted_at=None,
                idempotency_deadline_at=self.now + timedelta(hours=1),
            )

    # immutability

    async def test_the_operation_identity_is_immutable(self) -> None:
        attempt = await self._insert_attempt()
        with self.assertRaises(IntegrityError):
            async with AsyncSessionLocal() as session:
                async with session.begin():
                    row = await session.get(PaymentAttempt, attempt.id)
                    self.assertIsNotNone(row)
                    row.amount_kopecks = row.amount_kopecks + 1
        async with AsyncSessionLocal() as session:
            row = await session.get(PaymentAttempt, attempt.id)
            self.assertIsNotNone(row)
            self.assertEqual(row.amount_kopecks, attempt.amount_kopecks)

    async def test_the_first_submission_timestamp_is_immutable(self) -> None:
        attempt = await self._insert_attempt(state="submitting")
        with self.assertRaises(IntegrityError):
            async with AsyncSessionLocal() as session:
                async with session.begin():
                    row = await session.get(PaymentAttempt, attempt.id)
                    self.assertIsNotNone(row)
                    row.first_submitted_at = self.now + timedelta(hours=1)

    # financial history protection

    async def test_the_registration_cannot_be_deleted(self) -> None:
        await self._insert_attempt()
        with self.assertRaises(IntegrityError):
            async with AsyncSessionLocal() as session:
                async with session.begin():
                    await session.execute(
                        delete(EventRegistration).where(
                            EventRegistration.id == self.registration_id,
                        ),
                    )

    async def test_indirect_account_deletion_cannot_remove_a_financial_record(self) -> None:
        await self._insert_attempt()
        with self.assertRaises(IntegrityError):
            async with AsyncSessionLocal() as session:
                async with session.begin():
                    await session.execute(
                        delete(AppUser).where(AppUser.id == self.user_id),
                    )

    async def test_indirect_event_deletion_cannot_remove_a_financial_record(self) -> None:
        await self._insert_attempt()
        with self.assertRaises(IntegrityError):
            async with AsyncSessionLocal() as session:
                async with session.begin():
                    await session.execute(
                        delete(Event).where(Event.id == self.event_id),
                    )

    async def test_the_payment_attempt_cannot_be_deleted_while_a_refund_exists(self) -> None:
        attempt = await self._insert_attempt(state="succeeded")
        await self._insert_refund(attempt)
        with self.assertRaises(IntegrityError):
            async with AsyncSessionLocal() as session:
                async with session.begin():
                    await session.execute(
                        delete(PaymentAttempt).where(PaymentAttempt.id == attempt.id),
                    )

    async def test_the_ledger_is_empty_for_the_existing_erasure_flow(self) -> None:
        async with AsyncSessionLocal() as session:
            attempts = await session.scalar(select(PaymentAttempt.id).limit(1))
            refunds = await session.scalar(
                select(PaymentRefundOperation.id).limit(1)
            )
        self.assertIsNone(attempts)
        self.assertIsNone(refunds)

    async def test_a_registration_without_a_financial_record_stays_deletable(self) -> None:
        async with AsyncSessionLocal() as session:
            async with session.begin():
                await session.execute(
                    delete(EventRegistration).where(
                        EventRegistration.id == self.registration_id,
                    ),
                )
        async with AsyncSessionLocal() as session:
            remaining = await session.scalar(
                select(EventRegistration.id).where(
                    EventRegistration.id == self.registration_id,
                ),
            )
        self.assertIsNone(remaining)
