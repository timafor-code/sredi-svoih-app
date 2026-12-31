"""Tests for the isolated payment attempt and refund operation ledger.

The ledger is a schema-only boundary in this rollout. The tests therefore
exercise the database constraints directly: they insert synthetic rows into
the disposable test database and assert that the database refuses every
operation the financial contract has to refuse.

Every refusal is asserted by its SQLSTATE and, where the database names the
constraint, by the name of that constraint or index. A test that expects a
unique identity violation therefore fails when the row is refused for
another reason, for example by the partial unique index that keeps one
payable attempt per registration.

No provider is contacted, no credential is used and no application runtime
write path exists yet.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
import hashlib
import json
import os
import shutil
import subprocess
import unittest
from urllib.parse import urlsplit, urlunsplit
from uuid import UUID, uuid4

from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import delete, inspect, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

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
    PAYMENT_ATTEMPT_STATE_TRANSITIONS,
    PAYMENT_ATTEMPT_STATES,
    PAYMENT_REFUND_OPERATION_STATE_TRANSITIONS,
    PAYMENT_REFUND_OPERATION_STATES,
    RETURN_TARGET_KINDS,
    RETURN_TARGET_VERSION,
    TERMINAL_PAYMENT_REFUND_OPERATION_STATES,
    TERMINAL_PAYMENT_STATES,
    PaymentAttempt,
    PaymentRefundOperation,
)
from app.db.session import AsyncSessionLocal, engine
from app.services.yookassa import operation_id_for_idempotency_key

_LEDGER_TABLES = ("payment_attempts", "payment_refund_operations")
_UNSET = object()

#: The disposable test database of the Compose test profile. The scratch
#: database of the downgrade tests lives in the same container and is
#: derived from this DSN, so a downgrade can never run against a local
#: working or a production database.
_EXPECTED_TEST_HOST = "api_test_postgres"
_EXPECTED_TEST_USER = "sredi_api_test"
_EXPECTED_TEST_DATABASE = "sredi_api_test"
_SCRATCH_DATABASE = "sredi_api_test_ledger_downgrade"
#: The scratch database of the topology downgrade tests. It is separate
#: from the scratch database of the ledger, so the two downgrade tests
#: never share a revision.
_TOPOLOGY_SCRATCH_DATABASE = "sredi_api_test_topology_downgrade"

_SCRATCH_ROOT = "/app"

_DEFAULT_RETURN_TARGET_PATH = "/web/registration/payment-return"
_DEFAULT_RETURN_URL_DIGEST = hashlib.sha256(
    b"https://app.example.invalid/web/registration/payment-return"
).hexdigest()


def _key(label: str) -> str:
    return f"ledger-{label}-{uuid4().hex[:16]}"


def _provider_identifier(label: str = "pay") -> str:
    return f"{label}-{uuid4().hex[:16]}"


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
        provider_payment_id: object = _UNSET,
        first_submitted_at: object = _UNSET,
        idempotency_deadline_at: object = _UNSET,
        return_target_version: int = RETURN_TARGET_VERSION,
        return_target_kind: str = RETURN_TARGET_KINDS[0],
        return_target_path: str = _DEFAULT_RETURN_TARGET_PATH,
        return_url_sha256: str = _DEFAULT_RETURN_URL_DIGEST,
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
        if provider_payment_id is _UNSET:
            # A state that means the provider confirmed the operation always
            # carries the provider identifier of that operation.
            provider_payment_id = (
                _provider_identifier()
                if state in ("pending", "waiting_for_capture", "succeeded")
                else None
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
            "return_target_version": return_target_version,
            "return_target_kind": return_target_kind,
            "return_target_path": return_target_path,
            "return_url_sha256": return_url_sha256,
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
        provider_refund_id = overrides.pop("provider_refund_id", _UNSET)
        if submitted_at is _UNSET:
            submitted_at = None if state == "created" else self.now
        if deadline is _UNSET:
            deadline = (
                None if submitted_at is None else self.now + timedelta(hours=24)
            )
        if provider_refund_id is _UNSET:
            provider_refund_id = (
                _provider_identifier("ref")
                if state in ("pending", "succeeded")
                else None
            )
        values: dict[str, object] = {
            "payment_attempt_id": attempt.id,
            "provider": attempt.provider,
            "merchant_id": attempt.merchant_id,
            "is_test_mode": attempt.is_test_mode,
            "operation_id": UUID(operation_id_for_idempotency_key(str(key))),
            "idempotency_key": key,
            "provider_refund_id": provider_refund_id,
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

    async def _transition_attempt(
        self,
        attempt: PaymentAttempt,
        new_state: str,
        **changes: object,
    ) -> None:
        async with AsyncSessionLocal() as session:
            async with session.begin():
                row = await session.get(PaymentAttempt, attempt.id)
                assert row is not None
                row.state = new_state
                for name, value in changes.items():
                    setattr(row, name, value)
                if (
                    row.first_submitted_at is None
                    and new_state not in ("created", CANCELED_PAYMENT_STATE)
                ):
                    # A state that means the request was submitted always
                    # carries the first submission timestamp.
                    row.first_submitted_at = self.now
                    row.idempotency_deadline_at = self.now + timedelta(hours=24)
                if (
                    "provider_payment_id" not in changes
                    and row.provider_payment_id is None
                    and new_state in ("pending", "waiting_for_capture", "succeeded")
                ):
                    # A confirmed state needs the provider identity. An
                    # identity that is already bound is never replaced.
                    row.provider_payment_id = _provider_identifier()

    async def _transition_refund(
        self,
        refund: PaymentRefundOperation,
        new_state: str,
        **changes: object,
    ) -> None:
        async with AsyncSessionLocal() as session:
            async with session.begin():
                row = await session.get(PaymentRefundOperation, refund.id)
                assert row is not None
                row.state = new_state
                for name, value in changes.items():
                    setattr(row, name, value)
                if (
                    row.first_submitted_at is None
                    and new_state not in ("created", CANCELED_PAYMENT_STATE)
                ):
                    row.first_submitted_at = self.now
                    row.idempotency_deadline_at = self.now + timedelta(hours=24)
                if (
                    "provider_refund_id" not in changes
                    and row.provider_refund_id is None
                    and new_state in ("pending", "succeeded")
                ):
                    row.provider_refund_id = _provider_identifier("ref")

    def _assert_violation(
        self,
        error: IntegrityError,
        *,
        sqlstate: str,
        constraint: str | None = None,
        message: str | None = None,
    ) -> None:
        """Assert the exact reason the database refused the operation.

        The SQLSTATE names the class of the violation. The constraint name
        names the exact constraint or index, when the database reports one.
        A trigger raises a violation without a constraint name, so the
        message of the refusal is asserted instead.
        """
        origin = error.orig
        inner = getattr(origin, "orig", None)
        self.assertEqual(getattr(origin, "sqlstate", None), sqlstate)
        if constraint is not None:
            self.assertEqual(
                getattr(inner, "constraint_name", None),
                constraint,
            )
        if message is not None:
            self.assertIn(message, str(origin))

    # migration and metadata

    def test_migration_is_the_single_alembic_head(self) -> None:
        script = ScriptDirectory.from_config(Config("alembic.ini"))
        revision = script.get_revision("20261230120000")
        self.assertIsNotNone(revision)
        self.assertEqual(revision.down_revision, "20261228120000")
        topology = script.get_revision("20261231180000")
        self.assertIsNotNone(topology)
        self.assertEqual(topology.down_revision, "20261230120000")
        self.assertEqual(script.get_current_head(), "20261231180000")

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
                "return_target_version",
                "return_target_kind",
                "return_target_path",
                "return_url_sha256",
                "created_at",
                "updated_at",
            },
        )
        self.assertTrue(attempts["columns"]["provider_payment_id"])
        self.assertTrue(attempts["columns"]["first_submitted_at"])
        self.assertTrue(attempts["columns"]["idempotency_deadline_at"])
        self.assertFalse(attempts["columns"]["return_target_path"])
        self.assertFalse(attempts["columns"]["return_url_sha256"])
        self.assertIn("payment_attempts_state_check", attempts["checks"])
        self.assertIn("payment_attempts_amount_check", attempts["checks"])
        self.assertIn("payment_attempts_currency_check", attempts["checks"])
        self.assertIn("payment_attempts_idempotency_window_check", attempts["checks"])
        self.assertIn(
            "payment_attempts_provider_payment_id_format_check",
            attempts["checks"],
        )
        self.assertIn(
            "payment_attempts_provider_payment_id_required_check",
            attempts["checks"],
        )
        self.assertIn(
            "payment_attempts_return_target_version_check",
            attempts["checks"],
        )
        self.assertIn(
            "payment_attempts_return_target_kind_check",
            attempts["checks"],
        )
        self.assertIn(
            "payment_attempts_return_target_path_check",
            attempts["checks"],
        )
        self.assertIn(
            "payment_attempts_return_url_sha256_check",
            attempts["checks"],
        )
        self.assertIn("payment_attempts_operation_id_key", attempts["uniques"])
        self.assertIn("payment_attempts_idempotency_key_key", attempts["uniques"])
        self.assertIn(
            "payment_attempts_id_provider_merchant_mode_key",
            attempts["uniques"],
        )
        self.assertIn(
            ("event_registrations", ("id",), "RESTRICT"),
            attempts["foreign_keys"],
        )
        self.assertTrue(attempts["indexes"]["payment_attempts_registration_active_idx"])
        self.assertTrue(
            attempts["indexes"]["payment_attempts_provider_payment_identity_idx"]
        )

        refunds = report["payment_refund_operations"]
        self.assertEqual(
            set(refunds["columns"]),
            {
                "id",
                "payment_attempt_id",
                "provider",
                "merchant_id",
                "is_test_mode",
                "operation_id",
                "idempotency_key",
                "provider_refund_id",
                "amount_kopecks",
                "currency",
                "state",
                "first_submitted_at",
                "idempotency_deadline_at",
                "created_at",
                "updated_at",
            },
        )
        self.assertIn("payment_refund_operations_state_check", refunds["checks"])
        self.assertIn("payment_refund_operations_amount_check", refunds["checks"])
        self.assertIn("payment_refund_operations_currency_check", refunds["checks"])
        self.assertIn(
            "payment_refund_operations_provider_refund_id_format_check",
            refunds["checks"],
        )
        self.assertIn(
            "payment_refund_operations_provider_refund_id_required_check",
            refunds["checks"],
        )
        self.assertIn(
            "payment_refund_operations_operation_id_version_check",
            refunds["checks"],
        )
        self.assertIn(
            "payment_refund_operations_operation_id_variant_check",
            refunds["checks"],
        )
        self.assertIn(
            ("payment_attempts", ("id", "amount_kopecks", "currency"), "RESTRICT"),
            refunds["foreign_keys"],
        )
        self.assertIn(
            (
                "payment_attempts",
                ("id", "provider", "merchant_id", "is_test_mode"),
                "RESTRICT",
            ),
            refunds["foreign_keys"],
        )
        self.assertTrue(
            refunds["indexes"]["payment_refund_operations_payment_attempt_active_idx"]
        )
        self.assertTrue(
            refunds["indexes"][
                "payment_refund_operations_provider_refund_identity_idx"
            ]
        )

    # amount, currency and state constraints

    async def test_invalid_amount_is_rejected(self) -> None:
        for amount in (0, -1, 10**12 + 1):
            with self.subTest(amount=amount):
                with self.assertRaises(IntegrityError) as caught:
                    await self._insert_attempt(amount_kopecks=amount)
                self._assert_violation(
                    caught.exception,
                    sqlstate="23514",
                    constraint="payment_attempts_amount_check",
                )

    async def test_invalid_currency_is_rejected(self) -> None:
        for currency in ("USD", "eur", "rub", ""):
            with self.subTest(currency=currency):
                with self.assertRaises(IntegrityError) as caught:
                    await self._insert_attempt(currency=currency)
                self._assert_violation(
                    caught.exception,
                    sqlstate="23514",
                    constraint="payment_attempts_currency_check",
                )

    async def test_invalid_state_is_rejected(self) -> None:
        with self.assertRaises(IntegrityError) as caught:
            await self._insert_attempt(state="refunded")
        self._assert_violation(
            caught.exception,
            sqlstate="23514",
            constraint="payment_attempts_state_check",
        )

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

    # terminal states

    async def test_a_successful_payment_attempt_is_terminal(self) -> None:
        attempt = await self._insert_attempt(state="succeeded")
        for target in ("canceled", "unknown", "pending", "created", "submitting"):
            with self.subTest(target=target):
                with self.assertRaises(IntegrityError) as caught:
                    await self._transition_attempt(attempt, target)
                self._assert_violation(
                    caught.exception,
                    sqlstate="23514",
                    message="is terminal and cannot change",
                )

    async def test_a_canceled_payment_attempt_cannot_be_resurrected(self) -> None:
        attempt = await self._insert_attempt(state="created")
        await self._transition_attempt(attempt, CANCELED_PAYMENT_STATE)
        for target in ("created", "submitting", "unknown", "pending", "succeeded"):
            with self.subTest(target=target):
                with self.assertRaises(IntegrityError) as caught:
                    await self._transition_attempt(attempt, target)
                self._assert_violation(
                    caught.exception,
                    sqlstate="23514",
                    message="is terminal and cannot change",
                )

    async def test_the_reconciliation_transitions_stay_possible(self) -> None:
        """A nonterminal attempt may still move through its reconciliation."""
        for source, target in (
            ("created", "submitting"),
            ("submitting", "unknown"),
            ("unknown", "pending"),
            ("pending", "waiting_for_capture"),
            ("waiting_for_capture", "succeeded"),
            ("submitting", "succeeded"),
        ):
            with self.subTest(source=source, target=target):
                registration_id = await self._new_registration()
                attempt = await self._insert_attempt(
                    registration_id=registration_id,
                    state=source,
                )
                await self._transition_attempt(attempt, target)

    async def test_an_illegal_transition_is_rejected(self) -> None:
        attempt = await self._insert_attempt(state="created")
        with self.assertRaises(IntegrityError) as caught:
            await self._transition_attempt(attempt, "succeeded")
        self._assert_violation(
            caught.exception,
            sqlstate="23514",
            message="cannot move from state",
        )

    async def test_the_declared_transition_map_matches_the_database(self) -> None:
        """The database accepts exactly the transitions the model declares."""
        for source, targets in PAYMENT_ATTEMPT_STATE_TRANSITIONS.items():
            for target in PAYMENT_ATTEMPT_STATES:
                with self.subTest(source=source, target=target):
                    registration_id = await self._new_registration()
                    attempt = await self._insert_attempt(
                        registration_id=registration_id,
                        state=source,
                    )
                    if target == source:
                        continue
                    if target in targets:
                        await self._transition_attempt(attempt, target)
                    else:
                        with self.assertRaises(IntegrityError) as caught:
                            await self._transition_attempt(attempt, target)
                        if source in TERMINAL_PAYMENT_STATES:
                            self._assert_violation(
                                caught.exception,
                                sqlstate="23514",
                                message="is terminal and cannot change",
                            )
                        else:
                            self._assert_violation(
                                caught.exception,
                                sqlstate="23514",
                                message="cannot move from state",
                            )

    async def test_a_successful_refund_operation_is_terminal(self) -> None:
        attempt = await self._insert_attempt(state="succeeded")
        refund = await self._insert_refund(attempt, state="succeeded")
        for target in ("canceled", "unknown", "pending", "created"):
            with self.subTest(target=target):
                with self.assertRaises(IntegrityError) as caught:
                    await self._transition_refund(refund, target)
                self._assert_violation(
                    caught.exception,
                    sqlstate="23514",
                    message="is terminal and cannot change",
                )

    async def test_a_canceled_refund_operation_cannot_be_resurrected(self) -> None:
        attempt = await self._insert_attempt(state="succeeded")
        refund = await self._insert_refund(attempt, state="created")
        await self._transition_refund(refund, CANCELED_PAYMENT_STATE)
        for target in ("created", "submitting", "pending", "succeeded"):
            with self.subTest(target=target):
                with self.assertRaises(IntegrityError) as caught:
                    await self._transition_refund(refund, target)
                self._assert_violation(
                    caught.exception,
                    sqlstate="23514",
                    message="is terminal and cannot change",
                )

    async def test_the_declared_refund_transition_map_matches_the_database(self) -> None:
        for source, targets in PAYMENT_REFUND_OPERATION_STATE_TRANSITIONS.items():
            for target in PAYMENT_REFUND_OPERATION_STATES:
                with self.subTest(source=source, target=target):
                    attempt = await self._insert_attempt(
                        registration_id=await self._new_registration(),
                        state="succeeded",
                    )
                    refund = await self._insert_refund(
                        attempt,
                        state=source,
                    )
                    if target == source:
                        continue
                    if target in targets:
                        await self._transition_refund(refund, target)
                    else:
                        with self.assertRaises(IntegrityError) as caught:
                            await self._transition_refund(refund, target)
                        if source in TERMINAL_PAYMENT_REFUND_OPERATION_STATES:
                            self._assert_violation(
                                caught.exception,
                                sqlstate="23514",
                                message="is terminal and cannot change",
                            )
                        else:
                            self._assert_violation(
                                caught.exception,
                                sqlstate="23514",
                                message="cannot move from state",
                            )

    async def test_a_successful_refund_never_changes_the_original_payment(self) -> None:
        attempt = await self._insert_attempt(state="succeeded")
        await self._insert_refund(attempt, state="succeeded")
        async with AsyncSessionLocal() as session:
            preserved = await session.get(PaymentAttempt, attempt.id)
            assert preserved is not None
            self.assertEqual(preserved.state, "succeeded")
            self.assertEqual(preserved.amount_kopecks, attempt.amount_kopecks)
        with self.assertRaises(IntegrityError) as caught:
            await self._transition_attempt(attempt, CANCELED_PAYMENT_STATE)
        self._assert_violation(
            caught.exception,
            sqlstate="23514",
            message="is terminal and cannot change",
        )

    # identity constraints

    async def test_duplicate_idempotency_key_is_rejected(self) -> None:
        """The idempotency key of a payment attempt is unique on its own.

        The second row carries a different operation identity, so only the
        uniqueness of the idempotency key itself can refuse the insert.
        """
        key = _key("duplicate")
        await self._insert_attempt(key=key, registration_id=await self._new_registration())
        with self.assertRaises(IntegrityError) as caught:
            await self._insert_attempt(
                key=key,
                operation_id=UUID(
                    operation_id_for_idempotency_key(_key("other-operation")),
                ),
                registration_id=await self._new_registration(),
            )
        self._assert_violation(
            caught.exception,
            sqlstate="23505",
            constraint="payment_attempts_idempotency_key_key",
        )

    async def test_duplicate_operation_identity_is_rejected(self) -> None:
        operation_id = UUID(operation_id_for_idempotency_key(_key("operation")))
        await self._insert_attempt(
            operation_id=operation_id,
            registration_id=await self._new_registration(),
        )
        with self.assertRaises(IntegrityError) as caught:
            await self._insert_attempt(
                operation_id=operation_id,
                registration_id=await self._new_registration(),
            )
        self._assert_violation(
            caught.exception,
            sqlstate="23505",
            constraint="payment_attempts_operation_id_key",
        )

    async def test_operation_identity_must_be_a_uuid_version_5(self) -> None:
        with self.assertRaises(IntegrityError) as caught:
            await self._insert_attempt(operation_id=uuid4())
        self._assert_violation(
            caught.exception,
            sqlstate="23514",
            constraint="payment_attempts_operation_id_version_check",
        )

    async def test_operation_identity_must_use_the_standard_variant(self) -> None:
        # The version nibble stays valid, only the variant nibble is
        # changed, so the refusal can only come from the variant.
        canonical = UUID(operation_id_for_idempotency_key(_key("variant")))
        wrong_variant = UUID(int=canonical.int | (0xC000 << 48))
        with self.assertRaises(IntegrityError) as caught:
            await self._insert_attempt(operation_id=wrong_variant)
        self._assert_violation(
            caught.exception,
            sqlstate="23514",
            constraint="payment_attempts_operation_id_variant_check",
        )

    async def test_the_canonical_derivation_satisfies_the_database(self) -> None:
        """The canonical provider derivation is accepted by the database.

        The database proves that the identity is a UUID version 5 with the
        standard variant. It cannot recompute the derivation of the
        idempotency key, because that would need a PostgreSQL extension
        this ledger does not depend on, so the derivation parity is a
        mandatory activation invariant of the future write service.
        """
        key = _key("derivation")
        expected = UUID(operation_id_for_idempotency_key(key))
        attempt = await self._insert_attempt(key=key)
        self.assertEqual(attempt.operation_id, expected)
        self.assertEqual(expected.version, 5)

    async def test_the_database_does_not_claim_the_derivation_parity(self) -> None:
        """The database guarantee is exactly the identity shape.

        A version 5 identity that was derived from another key is accepted
        by the database today. The write service has to derive the
        identity from the idempotency key of the same row, and this test
        fails as soon as the database starts to enforce that parity.
        """
        foreign_operation_id = UUID(operation_id_for_idempotency_key(_key("foreign")))
        attempt = await self._insert_attempt(operation_id=foreign_operation_id)
        self.assertEqual(attempt.operation_id, foreign_operation_id)

    async def test_a_refund_operation_identity_must_be_a_uuid_version_5(self) -> None:
        """A refund operation identity is a UUID version 5 as well."""
        attempt = await self._insert_attempt(state="succeeded")
        with self.assertRaises(IntegrityError) as caught:
            await self._insert_refund(attempt, operation_id=uuid4())
        self._assert_violation(
            caught.exception,
            sqlstate="23514",
            constraint="payment_refund_operations_operation_id_version_check",
        )

    async def test_a_refund_operation_identity_must_use_the_standard_variant(self) -> None:
        """A refund operation identity uses the standard variant as well.

        The version nibble stays valid, only the variant nibble is
        changed, so the refusal can only come from the variant.
        """
        attempt = await self._insert_attempt(state="succeeded")
        canonical = UUID(operation_id_for_idempotency_key(_key("refund-variant")))
        wrong_variant = UUID(int=canonical.int | (0xC000 << 48))
        with self.assertRaises(IntegrityError) as caught:
            await self._insert_refund(attempt, operation_id=wrong_variant)
        self._assert_violation(
            caught.exception,
            sqlstate="23514",
            constraint="payment_refund_operations_operation_id_variant_check",
        )

    async def test_duplicate_provider_payment_identity_is_rejected(self) -> None:
        provider_payment_id = _provider_identifier()
        await self._insert_attempt(
            provider_payment_id=provider_payment_id,
            registration_id=await self._new_registration(),
        )
        with self.assertRaises(IntegrityError) as caught:
            await self._insert_attempt(
                provider_payment_id=provider_payment_id,
                registration_id=await self._new_registration(),
            )
        self._assert_violation(
            caught.exception,
            sqlstate="23505",
            constraint="payment_attempts_provider_payment_identity_idx",
        )

    async def test_provider_payment_identity_is_scoped_by_merchant_and_mode(self) -> None:
        provider_payment_id = _provider_identifier()
        await self._insert_attempt(
            provider_payment_id=provider_payment_id,
            merchant_id="merchant-a",
            is_test_mode=True,
            registration_id=await self._new_registration(),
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
        provider_payment_id = _provider_identifier()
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

    # provider identity binding

    async def test_a_provider_payment_identity_can_be_bound_once(self) -> None:
        attempt = await self._insert_attempt(state="submitting")
        self.assertIsNone(attempt.provider_payment_id)
        provider_payment_id = _provider_identifier()
        await self._transition_attempt(
            attempt,
            "pending",
            provider_payment_id=provider_payment_id,
        )
        async with AsyncSessionLocal() as session:
            row = await session.get(PaymentAttempt, attempt.id)
            assert row is not None
            self.assertEqual(row.provider_payment_id, provider_payment_id)

    async def test_a_bound_provider_payment_identity_cannot_be_changed(self) -> None:
        attempt = await self._insert_attempt(state="pending")
        with self.assertRaises(IntegrityError) as caught:
            await self._transition_attempt(
                attempt,
                "pending",
                provider_payment_id=_provider_identifier(),
            )
        self._assert_violation(
            caught.exception,
            sqlstate="23514",
            message="is bound once and cannot be changed",
        )

    async def test_a_bound_provider_payment_identity_cannot_be_cleared(self) -> None:
        attempt = await self._insert_attempt(state="pending")
        with self.assertRaises(IntegrityError) as caught:
            await self._transition_attempt(
                attempt,
                "pending",
                provider_payment_id=None,
            )
        self._assert_violation(
            caught.exception,
            sqlstate="23514",
            message="is bound once and cannot be changed",
        )

    async def test_an_empty_provider_payment_identity_is_rejected(self) -> None:
        with self.assertRaises(IntegrityError) as caught:
            await self._insert_attempt(provider_payment_id="")
        self._assert_violation(
            caught.exception,
            sqlstate="23514",
            constraint="payment_attempts_provider_payment_id_format_check",
        )

    async def test_a_malformed_provider_payment_identity_is_rejected(self) -> None:
        for malformed in ("pay ment", "pay/ment", "pay_ment", "pay" * 65):
            with self.subTest(malformed=malformed):
                with self.assertRaises(IntegrityError) as caught:
                    await self._insert_attempt(provider_payment_id=malformed)
                self._assert_violation(
                    caught.exception,
                    sqlstate="23514",
                    constraint="payment_attempts_provider_payment_id_format_check",
                )

    async def test_a_confirmed_payment_state_requires_the_provider_identity(self) -> None:
        for state in ("pending", "waiting_for_capture", "succeeded"):
            with self.subTest(state=state):
                with self.assertRaises(IntegrityError) as caught:
                    await self._insert_attempt(
                        state=state,
                        provider_payment_id=None,
                        registration_id=await self._new_registration(),
                    )
                self._assert_violation(
                    caught.exception,
                    sqlstate="23514",
                    constraint="payment_attempts_provider_payment_id_required_check",
                )

    async def test_an_ambiguous_outcome_may_have_no_provider_identity(self) -> None:
        for state in ("created", "submitting", "unknown", CANCELED_PAYMENT_STATE):
            with self.subTest(state=state):
                await self._insert_attempt(
                    state=state,
                    provider_payment_id=None,
                    registration_id=await self._new_registration(),
                )

    async def test_a_provider_refund_identity_can_be_bound_once(self) -> None:
        attempt = await self._insert_attempt(state="succeeded")
        refund = await self._insert_refund(attempt, state="submitting")
        self.assertIsNone(refund.provider_refund_id)
        provider_refund_id = _provider_identifier("ref")
        await self._transition_refund(
            refund,
            "pending",
            provider_refund_id=provider_refund_id,
        )
        async with AsyncSessionLocal() as session:
            row = await session.get(PaymentRefundOperation, refund.id)
            assert row is not None
            self.assertEqual(row.provider_refund_id, provider_refund_id)

    async def test_a_bound_provider_refund_identity_cannot_be_changed(self) -> None:
        attempt = await self._insert_attempt(state="succeeded")
        refund = await self._insert_refund(attempt, state="pending")
        for replacement in (_provider_identifier("ref"), None):
            with self.subTest(replacement=replacement):
                with self.assertRaises(IntegrityError) as caught:
                    await self._transition_refund(
                        refund,
                        "pending",
                        provider_refund_id=replacement,
                    )
                self._assert_violation(
                    caught.exception,
                    sqlstate="23514",
                    message="is bound once and cannot be changed",
                )

    async def test_an_empty_provider_refund_identity_is_rejected(self) -> None:
        attempt = await self._insert_attempt(state="succeeded")
        with self.assertRaises(IntegrityError) as caught:
            await self._insert_refund(attempt, provider_refund_id="")
        self._assert_violation(
            caught.exception,
            sqlstate="23514",
            constraint="payment_refund_operations_provider_refund_id_format_check",
        )

    async def test_a_malformed_provider_refund_identity_is_rejected(self) -> None:
        for malformed in ("ref und", "ref/und", "ref_und", "ref" * 65):
            with self.subTest(malformed=malformed):
                attempt = await self._insert_attempt(
                    registration_id=await self._new_registration(),
                    state="succeeded",
                )
                with self.assertRaises(IntegrityError) as caught:
                    await self._insert_refund(attempt, provider_refund_id=malformed)
                self._assert_violation(
                    caught.exception,
                    sqlstate="23514",
                    constraint="payment_refund_operations_provider_refund_id_format_check",
                )

    async def test_a_confirmed_refund_state_requires_the_provider_identity(self) -> None:
        for state in ("pending", "succeeded"):
            with self.subTest(state=state):
                attempt = await self._insert_attempt(
                    registration_id=await self._new_registration(),
                    state="succeeded",
                )
                with self.assertRaises(IntegrityError) as caught:
                    await self._insert_refund(
                        attempt,
                        state=state,
                        provider_refund_id=None,
                    )
                self._assert_violation(
                    caught.exception,
                    sqlstate="23514",
                    constraint=(
                        "payment_refund_operations_provider_refund_id_required_check"
                    ),
                )

    async def test_an_ambiguous_refund_outcome_may_have_no_provider_identity(self) -> None:
        for state in ("created", "submitting", "unknown", CANCELED_PAYMENT_STATE):
            with self.subTest(state=state):
                attempt = await self._insert_attempt(
                    registration_id=await self._new_registration(),
                    state="succeeded",
                )
                await self._insert_refund(
                    attempt,
                    state=state,
                    provider_refund_id=None,
                )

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
        with self.assertRaises(IntegrityError) as caught:
            await self._insert_attempt(state="created")
        self._assert_violation(
            caught.exception,
            sqlstate="23505",
            constraint="payment_attempts_registration_active_idx",
        )

    async def test_successful_payment_blocks_a_second_payment(self) -> None:
        await self._insert_attempt(state="succeeded")
        with self.assertRaises(IntegrityError) as caught:
            await self._insert_attempt(state="created")
        self._assert_violation(
            caught.exception,
            sqlstate="23505",
            constraint="payment_attempts_registration_active_idx",
        )

    async def test_canceled_payment_permits_a_new_attempt(self) -> None:
        first = await self._insert_attempt(state="created")
        await self._transition_attempt(first, CANCELED_PAYMENT_STATE)
        second = await self._insert_attempt(state="created")
        self.assertNotEqual(first.id, second.id)

    # refund constraints

    async def test_refund_requires_a_successful_payment_attempt(self) -> None:
        pending = await self._insert_attempt(state="pending")
        with self.assertRaises(IntegrityError) as caught:
            await self._insert_refund(pending)
        self._assert_violation(
            caught.exception,
            sqlstate="23514",
            message="requires a successful payment attempt",
        )

    async def test_duplicate_refund_for_one_payment_attempt_is_rejected(self) -> None:
        attempt = await self._insert_attempt(state="succeeded")
        await self._insert_refund(attempt)
        with self.assertRaises(IntegrityError) as caught:
            await self._insert_refund(attempt)
        self._assert_violation(
            caught.exception,
            sqlstate="23505",
            constraint="payment_refund_operations_payment_attempt_active_idx",
        )

    async def test_refund_amount_must_match_the_payment_amount(self) -> None:
        attempt = await self._insert_attempt(state="succeeded", amount_kopecks=100000)
        with self.assertRaises(IntegrityError) as caught:
            await self._insert_refund(attempt, amount_kopecks=99999)
        self._assert_violation(
            caught.exception,
            sqlstate="23503",
            constraint="payment_refund_operations_payment_attempt_fkey",
        )

    async def test_a_refund_cannot_use_a_foreign_currency(self) -> None:
        """A refund cannot name a currency the ledger does not accept.

        The ledger only accepts RUB, so the currency of a refund is always
        the currency of its payment attempt. The composite foreign key
        binds the currency of the refund to the currency of the parent
        payment attempt as well.
        """
        attempt = await self._insert_attempt(state="succeeded")
        with self.assertRaises(IntegrityError) as caught:
            await self._insert_refund(attempt, currency="USD")
        self._assert_violation(
            caught.exception,
            sqlstate="23514",
            constraint="payment_refund_operations_currency_check",
        )

    async def test_the_refund_scope_must_match_the_parent_payment(self) -> None:
        """The identity scope of a refund is pinned to its parent payment."""
        attempt = await self._insert_attempt(state="succeeded")
        for changes in (
            {"merchant_id": "another-merchant"},
            {"provider": "another-provider"},
            {"is_test_mode": not attempt.is_test_mode},
        ):
            with self.subTest(changes=changes):
                with self.assertRaises(IntegrityError) as caught:
                    await self._insert_refund(attempt, **changes)
                self._assert_violation(
                    caught.exception,
                    sqlstate="23503",
                    constraint="payment_refund_operations_payment_attempt_scope_fkey",
                )

    async def test_the_same_provider_refund_identity_cannot_be_reused(self) -> None:
        """The provider refund identity is unique across payment attempts."""
        provider_refund_id = _provider_identifier("ref")
        first = await self._insert_attempt(
            registration_id=await self._new_registration(),
            state="succeeded",
        )
        await self._insert_refund(first, provider_refund_id=provider_refund_id)
        second = await self._insert_attempt(
            registration_id=await self._new_registration(),
            state="succeeded",
        )
        with self.assertRaises(IntegrityError) as caught:
            await self._insert_refund(second, provider_refund_id=provider_refund_id)
        self._assert_violation(
            caught.exception,
            sqlstate="23505",
            constraint="payment_refund_operations_provider_refund_identity_idx",
        )

    async def test_a_canceled_refund_keeps_its_provider_identity_reserved(self) -> None:
        """A canceled refund operation still holds its provider identity."""
        provider_refund_id = _provider_identifier("ref")
        first = await self._insert_attempt(
            registration_id=await self._new_registration(),
            state="succeeded",
        )
        refund = await self._insert_refund(first, provider_refund_id=provider_refund_id)
        await self._transition_refund(refund, CANCELED_PAYMENT_STATE)
        second = await self._insert_attempt(
            registration_id=await self._new_registration(),
            state="succeeded",
        )
        with self.assertRaises(IntegrityError) as caught:
            await self._insert_refund(second, provider_refund_id=provider_refund_id)
        self._assert_violation(
            caught.exception,
            sqlstate="23505",
            constraint="payment_refund_operations_provider_refund_identity_idx",
        )

    async def test_the_refund_identity_scope_keeps_the_merchant_boundaries(self) -> None:
        provider_refund_id = _provider_identifier("ref")
        first = await self._insert_attempt(
            registration_id=await self._new_registration(),
            state="succeeded",
            merchant_id="merchant-a",
            is_test_mode=True,
        )
        await self._insert_refund(first, provider_refund_id=provider_refund_id)
        live = await self._insert_attempt(
            registration_id=await self._new_registration(),
            state="succeeded",
            merchant_id="merchant-a",
            is_test_mode=False,
        )
        await self._insert_refund(live, provider_refund_id=provider_refund_id)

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
        with self.assertRaises(IntegrityError) as caught:
            await self._insert_attempt(
                state="submitting",
                first_submitted_at=submitted,
                idempotency_deadline_at=submitted + timedelta(hours=24, seconds=1),
            )
        self._assert_violation(
            caught.exception,
            sqlstate="23514",
            constraint="payment_attempts_idempotency_window_check",
        )

    async def test_idempotency_deadline_before_the_submission_is_rejected(self) -> None:
        submitted = self.now
        with self.assertRaises(IntegrityError) as caught:
            await self._insert_attempt(
                state="submitting",
                first_submitted_at=submitted,
                idempotency_deadline_at=submitted,
            )
        self._assert_violation(
            caught.exception,
            sqlstate="23514",
            constraint="payment_attempts_idempotency_window_check",
        )

    async def test_idempotency_deadline_without_a_submission_is_rejected(self) -> None:
        with self.assertRaises(IntegrityError) as caught:
            await self._insert_attempt(
                state="submitting",
                first_submitted_at=None,
                idempotency_deadline_at=self.now + timedelta(hours=1),
            )
        self._assert_violation(
            caught.exception,
            sqlstate="23514",
            constraint="payment_attempts_idempotency_window_check",
        )

    # immutability

    async def test_the_operation_identity_is_immutable(self) -> None:
        attempt = await self._insert_attempt()
        with self.assertRaises(IntegrityError) as caught:
            await self._transition_attempt(
                attempt,
                attempt.state,
                amount_kopecks=attempt.amount_kopecks + 1,
            )
        self._assert_violation(
            caught.exception,
            sqlstate="23514",
            message="identity and its request inputs are immutable",
        )
        async with AsyncSessionLocal() as session:
            row = await session.get(PaymentAttempt, attempt.id)
            assert row is not None
            self.assertEqual(row.amount_kopecks, attempt.amount_kopecks)

    async def test_the_first_submission_timestamp_is_immutable(self) -> None:
        attempt = await self._insert_attempt(state="submitting")
        with self.assertRaises(IntegrityError) as caught:
            await self._transition_attempt(
                attempt,
                attempt.state,
                first_submitted_at=self.now + timedelta(hours=1),
            )
        self._assert_violation(
            caught.exception,
            sqlstate="23514",
            message="first submission timestamp is immutable",
        )

    async def test_the_return_target_of_the_original_request_is_immutable(self) -> None:
        """The request of a repeated payment has to stay reconstructible.

        The path and the digest of the return URL are the fields of the
        return target that have more than one legal value, so they are the
        fields that could be rewritten silently. The kind and the version
        of the return target are pinned to a single legal value by their
        own check constraints.
        """
        attempt = await self._insert_attempt()
        for changes in (
            {"return_target_path": "/web/registration/other"},
            {"return_url_sha256": hashlib.sha256(b"other").hexdigest()},
        ):
            with self.subTest(changes=changes):
                with self.assertRaises(IntegrityError) as caught:
                    await self._transition_attempt(attempt, attempt.state, **changes)
                self._assert_violation(
                    caught.exception,
                    sqlstate="23514",
                    message="return target of the original request is immutable",
                )

    async def test_an_unknown_return_target_version_is_rejected(self) -> None:
        with self.assertRaises(IntegrityError) as caught:
            await self._insert_attempt(return_target_version=RETURN_TARGET_VERSION + 1)
        self._assert_violation(
            caught.exception,
            sqlstate="23514",
            constraint="payment_attempts_return_target_version_check",
        )

    async def test_an_unknown_return_target_kind_is_rejected(self) -> None:
        with self.assertRaises(IntegrityError) as caught:
            await self._insert_attempt(return_target_kind="user_supplied_destination")
        self._assert_violation(
            caught.exception,
            sqlstate="23514",
            constraint="payment_attempts_return_target_kind_check",
        )

    async def test_a_usable_return_target_path_is_required(self) -> None:
        """Only a canonical internal path is a usable return target."""
        for path in (
            "",
            "/",
            "web/registration/payment-return",
            "/web/registration/payment-return?next=https://evil.invalid",
            "/web/registration/payment-return#fragment",
            "https://evil.invalid/web/registration/payment-return",
            "/web/../admin/payment-return",
            "/web/registration/payment return",
            "/" + "a" * 512,
            # A network path reference leaves the internal route space.
            "//evil.invalid/payment-return",
            # An empty segment and a trailing slash are not canonical.
            "/web//registration/payment-return",
            "/web/registration/payment-return/",
            # A backslash is not a path separator of the internal routes.
            "/web\\registration\\payment-return",
            # A percent-encoded sequence can hide a traversal.
            "/web/registration/%2e%2e/payment-return",
            # A control character can hide a truncated path.
            "/web/registration/payment\x01return",
            # A relative segment is not canonical.
            "/web/./registration/payment-return",
            "/web/.hidden/payment-return",
        ):
            with self.subTest(path=path):
                with self.assertRaises(IntegrityError) as caught:
                    await self._insert_attempt(return_target_path=path)
                self._assert_violation(
                    caught.exception,
                    sqlstate="23514",
                    constraint="payment_attempts_return_target_path_check",
                )

    async def test_the_canonical_payment_return_path_is_accepted(self) -> None:
        """The intended server-owned payment return path stays usable."""
        attempt = await self._insert_attempt(
            return_target_path="/web/registration/payment-return",
        )
        self.assertEqual(
            attempt.return_target_path,
            "/web/registration/payment-return",
        )

    async def test_the_database_does_not_claim_the_origin_validation(self) -> None:
        """The ledger stores a digest, it does not verify the origin.

        The trusted origin of the return URL and the exact comparison of
        the return URL with the stored digest are runtime invariants. The
        database accepts any well formed digest, so this test fails as
        soon as the database starts to enforce the origin itself.
        """
        digest = hashlib.sha256(
            b"https://evil.invalid/web/registration/payment-return"
        ).hexdigest()
        attempt = await self._insert_attempt(return_url_sha256=digest)
        self.assertEqual(attempt.return_url_sha256, digest)

    async def test_a_return_url_digest_is_required(self) -> None:
        for digest in ("", "not-a-digest", hashlib.sha256(b"x").hexdigest().upper()):
            with self.subTest(digest=digest):
                with self.assertRaises(IntegrityError) as caught:
                    await self._insert_attempt(return_url_sha256=digest)
                self._assert_violation(
                    caught.exception,
                    sqlstate="23514",
                    constraint="payment_attempts_return_url_sha256_check",
                )

    # financial history protection

    async def test_the_registration_cannot_be_deleted(self) -> None:
        await self._insert_attempt()
        with self.assertRaises(IntegrityError) as caught:
            async with AsyncSessionLocal() as session:
                async with session.begin():
                    await session.execute(
                        delete(EventRegistration).where(
                            EventRegistration.id == self.registration_id,
                        ),
                    )
        self._assert_violation(
            caught.exception,
            sqlstate="23503",
            constraint="payment_attempts_registration_id_fkey",
        )

    async def test_indirect_account_deletion_cannot_remove_a_financial_record(self) -> None:
        await self._insert_attempt()
        with self.assertRaises(IntegrityError) as caught:
            async with AsyncSessionLocal() as session:
                async with session.begin():
                    await session.execute(
                        delete(AppUser).where(AppUser.id == self.user_id),
                    )
        self._assert_violation(
            caught.exception,
            sqlstate="23503",
            constraint="payment_attempts_registration_id_fkey",
        )

    async def test_indirect_event_deletion_cannot_remove_a_financial_record(self) -> None:
        await self._insert_attempt()
        with self.assertRaises(IntegrityError) as caught:
            async with AsyncSessionLocal() as session:
                async with session.begin():
                    await session.execute(
                        delete(Event).where(Event.id == self.event_id),
                    )
        self._assert_violation(
            caught.exception,
            sqlstate="23503",
            constraint="payment_attempts_registration_id_fkey",
        )

    async def test_the_payment_attempt_cannot_be_deleted_while_a_refund_exists(self) -> None:
        attempt = await self._insert_attempt(state="succeeded")
        await self._insert_refund(attempt)
        with self.assertRaises(IntegrityError) as caught:
            async with AsyncSessionLocal() as session:
                async with session.begin():
                    await session.execute(
                        delete(PaymentAttempt).where(PaymentAttempt.id == attempt.id),
                    )
        self._assert_violation(
            caught.exception,
            sqlstate="23503",
            constraint="payment_refund_operations_payment_attempt_fkey",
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


class _ScratchDatabaseCase:
    """A scratch database of the disposable test container.

    The migration tests run against a scratch database of the same
    disposable test container, so the shared test database of the suite
    keeps its schema and its revision. Every test case of this mixin
    owns its scratch database, so the revisions of two test cases never
    interfere.
    """

    #: The name of the scratch database of this test case.
    _SCRATCH_DATABASE_NAME = _SCRATCH_DATABASE

    @classmethod
    def setUpClass(cls) -> None:
        cls._scratch_dsn = cls._build_scratch_dsn()
        cls._drop_scratch_database()
        cls._create_scratch_database()
        cls._run_alembic("upgrade", "head")

    @classmethod
    def tearDownClass(cls) -> None:
        cls._drop_scratch_database()

    @classmethod
    def _build_scratch_dsn(cls) -> str:
        from app.core.config import get_settings

        dsn = get_settings().db_dsn
        parsed = urlsplit(dsn)
        if (
            parsed.hostname != _EXPECTED_TEST_HOST
            or parsed.username != _EXPECTED_TEST_USER
            or parsed.path.removeprefix("/") != _EXPECTED_TEST_DATABASE
        ):
            raise RuntimeError(
                "the downgrade tests may only run against the disposable "
                "test database of the Compose test profile"
            )
        return urlunsplit(
            (
                parsed.scheme,
                parsed.netloc,
                f"/{cls._SCRATCH_DATABASE_NAME}",
                parsed.query,
                parsed.fragment,
            )
        )

    @classmethod
    def _run_alembic(cls, *arguments: str) -> subprocess.CompletedProcess[str]:
        alembic = shutil.which("alembic")
        if alembic is None:
            raise RuntimeError("the alembic command line is not available")
        environment = dict(os.environ)
        environment["DATABASE_URL"] = cls._scratch_dsn
        environment["APP_ENV"] = "test"
        return subprocess.run(
            [alembic, *arguments],
            cwd=_SCRATCH_ROOT,
            env=environment,
            capture_output=True,
            text=True,
            check=False,
        )

    @classmethod
    def _create_scratch_database(cls) -> None:
        import asyncpg

        async def _create() -> None:
            connection = await asyncpg.connect(
                host=_EXPECTED_TEST_HOST,
                user=_EXPECTED_TEST_USER,
                password=_EXPECTED_TEST_USER,
                database="postgres",
            )
            try:
                await connection.execute(
                    f'CREATE DATABASE "{cls._SCRATCH_DATABASE_NAME}"'
                )
            finally:
                await connection.close()

        asyncio.run(_create())

    @classmethod
    def _drop_scratch_database(cls) -> None:
        import asyncpg

        async def _drop() -> None:
            connection = await asyncpg.connect(
                host=_EXPECTED_TEST_HOST,
                user=_EXPECTED_TEST_USER,
                password=_EXPECTED_TEST_USER,
                database="postgres",
            )
            try:
                await connection.execute(
                    f'DROP DATABASE IF EXISTS "{cls._SCRATCH_DATABASE_NAME}" '
                    "WITH (FORCE)"
                )
            finally:
                await connection.close()

        asyncio.run(_drop())

    async def _scratch_engine(self):
        return create_async_engine(self._scratch_dsn)

    async def _scratch_revision(self) -> str | None:
        scratch_engine = await self._scratch_engine()
        try:
            async with scratch_engine.connect() as connection:
                return await connection.scalar(
                    text("SELECT version_num FROM alembic_version")
                )
        finally:
            await scratch_engine.dispose()


class PaymentAttemptLedgerDowngradeTests(
    _ScratchDatabaseCase,
    unittest.IsolatedAsyncioTestCase,
):
    """The downgrade of the ledger revision may not destroy a record."""

    _SCRATCH_DATABASE_NAME = _SCRATCH_DATABASE

    async def _scratch_ledger_rows(self) -> int:
        scratch_engine = await self._scratch_engine()
        try:
            async with scratch_engine.connect() as connection:
                attempts = await connection.scalar(
                    text("SELECT count(*) FROM payment_attempts")
                )
                refunds = await connection.scalar(
                    text("SELECT count(*) FROM payment_refund_operations")
                )
        finally:
            await scratch_engine.dispose()
        return int(attempts) + int(refunds)

    async def _clear_scratch_ledger(self) -> None:
        """Remove every synthetic record of the scratch database."""
        scratch_engine = await self._scratch_engine()
        try:
            async with scratch_engine.begin() as connection:
                await connection.execute(text("DELETE FROM payment_refund_operations"))
                await connection.execute(text("DELETE FROM payment_attempts"))
        finally:
            await scratch_engine.dispose()

    async def _seed_scratch_ledger_row(self) -> None:
        scratch_engine = await self._scratch_engine()
        now = datetime.now(UTC).replace(microsecond=0)
        community_id = uuid4()
        user_id = uuid4()
        event_id = uuid4()
        try:
            async with scratch_engine.begin() as connection:
                await connection.execute(
                    text(
                        "INSERT INTO communities (id, name, city, slug, created_at) "
                        "VALUES (:id, :name, :city, :slug, now())"
                    ),
                    {
                        "id": community_id,
                        "name": "Downgrade tests",
                        "city": "Moscow",
                        "slug": f"downgrade-{community_id.hex[:20]}",
                    },
                )
                await connection.execute(
                    text(
                        "INSERT INTO app_users (id, email, password_hash, "
                        "account_origin, claim_state, claimed_at, status, "
                        "created_at, updated_at) "
                        "VALUES (:id, :email, :hash, 'password_signup', 'claimed', "
                        ":claimed_at, 'active', now(), now())"
                    ),
                    {
                        "id": user_id,
                        "email": f"downgrade-{user_id.hex}@example.invalid",
                        "hash": "test-hash",
                        "claimed_at": now,
                    },
                )
                await connection.execute(
                    text(
                        "INSERT INTO event_categories (community_id, slug, title, "
                        "color, icon, created_at, updated_at) "
                        "VALUES (:community_id, 'community', 'Community', "
                        "'#123456', '*', now(), now())"
                    ),
                    {"community_id": community_id},
                )
                await connection.execute(
                    text(
                        "INSERT INTO events (id, community_id, title, starts_at, "
                        "category, registration_mode, created_at, updated_at) "
                        "VALUES (:id, :community_id, 'Downgrade event', :starts_at, "
                        "'community', 'internal_paid', now(), now())"
                    ),
                    {
                        "id": event_id,
                        "community_id": community_id,
                        "starts_at": now + timedelta(days=1),
                    },
                )
                await connection.execute(
                    text(
                        "INSERT INTO event_registrations (id, event_id, user_id, "
                        "source_channel, status, created_at, updated_at) "
                        "VALUES (:id, :event_id, :user_id, 'mobile', "
                        "'pending', now(), now())"
                    ),
                    {
                        "id": uuid4(),
                        "event_id": event_id,
                        "user_id": user_id,
                    },
                )
                await connection.execute(
                    text(
                        "INSERT INTO payment_attempts (registration_id, provider, "
                        "merchant_id, is_test_mode, operation_id, idempotency_key, "
                        "amount_kopecks, currency, state, return_target_kind, "
                        "return_target_path, return_url_sha256) "
                        "VALUES ((SELECT id FROM event_registrations LIMIT 1), "
                        "'yookassa', 'synthetic-merchant', true, :operation_id, "
                        ":idempotency_key, 100000, 'RUB', 'created', "
                        "'event_registration_payment_return', "
                        "'/web/registration/payment-return', :digest)"
                    ),
                    {
                        "operation_id": UUID(
                            operation_id_for_idempotency_key("downgrade-attempt")
                        ),
                        "idempotency_key": "downgrade-attempt",
                        "digest": _DEFAULT_RETURN_URL_DIGEST,
                    },
                )
        finally:
            await scratch_engine.dispose()

    async def test_the_downgrade_succeeds_while_the_ledger_is_empty(self) -> None:
        await self._clear_scratch_ledger()
        self.assertEqual(await self._scratch_ledger_rows(), 0)
        # The newer revisions are left first, so the downgrade of the
        # ledger revision is the one that is exercised.
        self._run_alembic("downgrade", "20261230120000")
        result = self._run_alembic("downgrade", "-1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(await self._scratch_revision(), "20261228120000")
        result = self._run_alembic("upgrade", "head")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(await self._scratch_revision(), "20261231180000")

    async def test_the_downgrade_is_refused_while_the_ledger_holds_a_record(self) -> None:
        await self._clear_scratch_ledger()
        await self._seed_scratch_ledger_row()
        self.assertEqual(await self._scratch_ledger_rows(), 1)
        # The newer revisions are left first, so the downgrade of the
        # ledger revision is the one that is refused.
        self._run_alembic("downgrade", "20261230120000")
        result = self._run_alembic("downgrade", "-1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("the payment attempt ledger is not empty", result.stderr)
        # The refused downgrade preserves the schema, the revision and the
        # existing financial record.
        self.assertEqual(await self._scratch_revision(), "20261230120000")
        self.assertEqual(await self._scratch_ledger_rows(), 1)
        scratch_engine = await self._scratch_engine()
        try:
            async with scratch_engine.connect() as connection:
                columns = await connection.scalar(
                    text(
                        "SELECT count(*) FROM information_schema.columns "
                        "WHERE table_name = 'payment_attempts'"
                    )
                )
        finally:
            await scratch_engine.dispose()
        self.assertEqual(int(columns), 19)


class CapacityTopologyDowngradeTests(
    _ScratchDatabaseCase,
    unittest.IsolatedAsyncioTestCase,
):
    """The downgrade of the topology revision may not destroy evidence.

    The revision adds the durable capacity hold topology of a selection.
    The downgrade removes it again, but it is refused while the column
    holds evidence, because a rollback would destroy the proof of the
    holds of the registrations that were written in the meantime.
    """

    _SCRATCH_DATABASE_NAME = _TOPOLOGY_SCRATCH_DATABASE
    _TOPOLOGY_REVISION = "20261231180000"
    _PARENT_REVISION = "20261230120000"

    async def _ensure_head(self) -> None:
        """Bring the scratch database back to the current head."""
        if await self._scratch_revision() != self._TOPOLOGY_REVISION:
            result = self._run_alembic("upgrade", "head")
            self.assertEqual(result.returncode, 0, result.stderr)

    async def _scratch_evidence_rows(self) -> int:
        """Count the rows that carry a durable hold evidence."""
        scratch_engine = await self._scratch_engine()
        try:
            async with scratch_engine.connect() as connection:
                rows = await connection.scalar(
                    text(
                        "SELECT count(*) FROM event_registration_option_selections "
                        "WHERE capacity_topology_snapshot IS NOT NULL"
                    )
                )
        finally:
            await scratch_engine.dispose()
        return int(rows)

    async def _scratch_topology_column_count(self) -> int:
        scratch_engine = await self._scratch_engine()
        try:
            async with scratch_engine.connect() as connection:
                columns = await connection.scalar(
                    text(
                        "SELECT count(*) FROM information_schema.columns "
                        "WHERE table_name = 'event_registration_option_selections' "
                        "AND column_name = 'capacity_topology_snapshot'"
                    )
                )
        finally:
            await scratch_engine.dispose()
        return int(columns)

    async def _scratch_topology_constraint_count(self) -> int:
        scratch_engine = await self._scratch_engine()
        try:
            async with scratch_engine.connect() as connection:
                constraints = await connection.scalar(
                    text(
                        "SELECT count(*) FROM pg_constraint "
                        "WHERE conrelid = "
                        "'event_registration_option_selections'::regclass "
                        "AND conname = "
                        "'event_registration_option_selections_topology_selection_check'"
                    )
                )
        finally:
            await scratch_engine.dispose()
        return int(constraints)

    async def _scratch_stored_topology(self, selection_id: UUID) -> object:
        scratch_engine = await self._scratch_engine()
        try:
            async with scratch_engine.connect() as connection:
                stored = await connection.scalar(
                    text(
                        "SELECT capacity_topology_snapshot "
                        "FROM event_registration_option_selections WHERE id = :id"
                    ),
                    {"id": selection_id},
                )
        finally:
            await scratch_engine.dispose()
        if isinstance(stored, str):
            return json.loads(stored)
        return stored

    async def _clear_scratch_selections(self) -> None:
        """Remove every synthetic selection of the scratch database."""
        scratch_engine = await self._scratch_engine()
        try:
            async with scratch_engine.begin() as connection:
                await connection.execute(
                    text("DELETE FROM event_registration_option_selections")
                )
        finally:
            await scratch_engine.dispose()

    async def _seed_scratch_registration(self) -> UUID:
        """Insert a synthetic registration of a synthetic event."""
        scratch_engine = await self._scratch_engine()
        now = datetime.now(UTC).replace(microsecond=0)
        community_id = uuid4()
        user_id = uuid4()
        event_id = uuid4()
        registration_id = uuid4()
        try:
            async with scratch_engine.begin() as connection:
                await connection.execute(
                    text(
                        "INSERT INTO communities (id, name, city, slug, created_at) "
                        "VALUES (:id, :name, 'Moscow', :slug, now())"
                    ),
                    {
                        "id": community_id,
                        "name": "Topology downgrade tests",
                        "slug": f"topology-{community_id.hex[:20]}",
                    },
                )
                await connection.execute(
                    text(
                        "INSERT INTO app_users (id, email, password_hash, "
                        "account_origin, claim_state, claimed_at, status, "
                        "created_at, updated_at) "
                        "VALUES (:id, :email, 'test-hash', 'password_signup', "
                        "'claimed', :claimed_at, 'active', now(), now())"
                    ),
                    {
                        "id": user_id,
                        "email": f"topology-{user_id.hex}@example.invalid",
                        "claimed_at": now,
                    },
                )
                await connection.execute(
                    text(
                        "INSERT INTO event_categories (community_id, slug, title, "
                        "color, icon, created_at, updated_at) "
                        "VALUES (:community_id, 'community', 'Community', "
                        "'#123456', '*', now(), now())"
                    ),
                    {"community_id": community_id},
                )
                await connection.execute(
                    text(
                        "INSERT INTO events (id, community_id, title, starts_at, "
                        "category, registration_mode, created_at, updated_at) "
                        "VALUES (:id, :community_id, 'Topology event', "
                        ":starts_at, 'community', 'internal_paid', now(), now())"
                    ),
                    {
                        "id": event_id,
                        "community_id": community_id,
                        "starts_at": now + timedelta(days=1),
                    },
                )
                await connection.execute(
                    text(
                        "INSERT INTO event_registrations (id, event_id, user_id, "
                        "source_channel, status, created_at, updated_at) "
                        "VALUES (:id, :event_id, :user_id, 'mobile', 'pending', "
                        "now(), now())"
                    ),
                    {
                        "id": registration_id,
                        "event_id": event_id,
                        "user_id": user_id,
                    },
                )
        finally:
            await scratch_engine.dispose()
        return registration_id

    async def _seed_scratch_selection(
        self,
        registration_id: UUID,
        *,
        topology: str | None = None,
        with_topology_column: bool = True,
    ) -> UUID:
        """Insert one synthetic selection of a synthetic registration."""
        scratch_engine = await self._scratch_engine()
        selection_id = uuid4()
        columns = (
            "id, registration_id, title_snapshot, option_type_snapshot, "
            "quantity, unit_price_amount, total_amount, currency, "
            "counts_toward_capacity, seats_count, is_donation"
        )
        values = (
            ":id, :registration_id, 'Topology option', 'participation', "
            "1, 1000, 1000, 'RUB', true, 1, false"
        )
        if with_topology_column:
            columns += ", capacity_topology_snapshot"
            values += ", CAST(:topology AS jsonb)"
        try:
            async with scratch_engine.begin() as connection:
                await connection.execute(
                    text(
                        "INSERT INTO event_registration_option_selections "
                        f"({columns}) VALUES ({values})"
                    ),
                    {
                        "id": selection_id,
                        "registration_id": registration_id,
                        "topology": topology,
                    },
                )
        finally:
            await scratch_engine.dispose()
        return selection_id

    async def test_the_downgrade_succeeds_while_no_evidence_exists(self) -> None:
        await self._ensure_head()
        await self._clear_scratch_selections()
        self.assertEqual(await self._scratch_evidence_rows(), 0)

        result = self._run_alembic("downgrade", "-1")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(await self._scratch_revision(), self._PARENT_REVISION)
        self.assertEqual(await self._scratch_topology_column_count(), 0)
        result = self._run_alembic("upgrade", "head")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(await self._scratch_revision(), self._TOPOLOGY_REVISION)
        self.assertEqual(await self._scratch_topology_column_count(), 1)

    async def test_the_downgrade_is_refused_while_evidence_exists(self) -> None:
        await self._ensure_head()
        await self._clear_scratch_selections()
        registration_id = await self._seed_scratch_registration()
        unit_id = str(uuid4())
        topology = [{"capacity_unit_id": unit_id, "seats_per_quantity": 1}]
        selection_id = await self._seed_scratch_selection(
            registration_id,
            topology=json.dumps(topology),
        )
        self.assertEqual(await self._scratch_evidence_rows(), 1)

        result = self._run_alembic("downgrade", "-1")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn(
            "the capacity hold topology evidence is not empty",
            result.stderr,
        )
        # The refused downgrade preserves the revision, the column, the
        # constraints and the evidence of the registrations.
        self.assertEqual(await self._scratch_revision(), self._TOPOLOGY_REVISION)
        self.assertEqual(await self._scratch_topology_column_count(), 1)
        self.assertEqual(await self._scratch_topology_constraint_count(), 1)
        self.assertEqual(await self._scratch_evidence_rows(), 1)
        self.assertEqual(
            await self._scratch_stored_topology(selection_id),
            topology,
        )

    async def test_the_rows_of_the_previous_revision_stay_null(self) -> None:
        await self._ensure_head()
        await self._clear_scratch_selections()
        result = self._run_alembic("downgrade", self._PARENT_REVISION)
        self.assertEqual(result.returncode, 0, result.stderr)
        registration_id = await self._seed_scratch_registration()
        selection_id = await self._seed_scratch_selection(
            registration_id,
            with_topology_column=False,
        )

        result = self._run_alembic("upgrade", "head")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(await self._scratch_revision(), self._TOPOLOGY_REVISION)
        # A registration that was written before the revision keeps an
        # unknown topology, so it never proves a hold.
        self.assertIsNone(await self._scratch_stored_topology(selection_id))
        self.assertEqual(await self._scratch_evidence_rows(), 0)
