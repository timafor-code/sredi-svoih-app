"""Focused tests for the shared PostgreSQL rate limiter.

The module covers the authentication email, public web registration and
privacy access flows: the sliding-window semantics of the window, the budget
shared between sessions, the durability across a restart, the concurrency
guarantee, the bounded cleanup, the fail-closed behaviour, the storage
contract and the operation under the restricted runtime role.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import os
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

import httpx
from sqlalchemy import delete, func, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core import rate_limits
from app.core.config import get_settings
from app.db import privileges
from app.db.models.auth import (
    AuthLoginRateLimitBucket,
    PasswordResetCode,
    PrivacyAccessCode,
    RateLimitAttempt,
)
from app.db.models.core import AppUser
from app.db.privileges import ROLE_MIGRATOR, ROLE_RUNTIME
from app.db.session import AsyncSessionLocal, engine
from app.main import app
from app.services import privacy_access as privacy_service
from app.services.email_delivery import EmailSendResult
from app.services.privacy_email_service import PrivacyEmailDeliveryError

WINDOW_SECONDS = 900
MAX_ATTEMPTS = 5
AUTH_SCOPE = rate_limits.SHARED_RATE_LIMIT_SCOPE_AUTH_EMAIL
PRIVACY_SCOPE = rate_limits.SHARED_RATE_LIMIT_SCOPE_PRIVACY_EMAIL
_TEST_ROLE_PASSWORD = "synthetic-boundary-role-password"


class _FrozenClock:
    """Deterministic clock for the window arithmetic."""

    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: int) -> None:
        self.now = self.now + timedelta(seconds=seconds)


class _BrokenSessionFactory:
    """Session factory that always fails, like a lost database connection."""

    def __call__(self, *args, **kwargs):
        raise OperationalError(
            "INSERT INTO rate_limit_attempts",
            {},
            Exception("connection lost"),
        )


class SharedRateLimitTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.marker = uuid4().hex[:12]
        self.email = f"shared-{self.marker}@example.invalid"
        self.user_id = uuid4()
        self.reset_codes: list[str] = []
        await self._clear_attempts()
        async with AsyncSessionLocal() as session:
            async with session.begin():
                session.add(
                    AppUser(
                        id=self.user_id,
                        email=self.email,
                        password_hash="synthetic-hash",
                        account_origin="password_signup",
                        claim_state="claimed",
                        status="active",
                    )
                )
        self.reset_patcher = patch(
            "app.services.auth.send_password_reset_email",
            side_effect=self._capture_reset,
        )
        self.reset_patcher.start()
        self.addCleanup(self.reset_patcher.stop)

    async def asyncTearDown(self) -> None:
        await self._clear_attempts()
        async with AsyncSessionLocal() as session:
            async with session.begin():
                await session.execute(
                    delete(AppUser).where(AppUser.id == self.user_id)
                )
        await engine.dispose()

    def _capture_reset(self, **kwargs) -> EmailSendResult:
        self.reset_codes.append(kwargs["code"])
        return EmailSendResult(sent=True, disabled=False)

    async def _post(self, path: str, payload: dict) -> httpx.Response:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://testserver",
        ) as client:
            return await client.post(path, json=payload)

    async def _clear_attempts(self) -> None:
        async with AsyncSessionLocal() as session:
            async with session.begin():
                await session.execute(delete(RateLimitAttempt))

    async def _attempt_count(self, scope: str) -> int:
        async with AsyncSessionLocal() as session:
            return int(
                await session.scalar(
                    select(func.count(RateLimitAttempt.id)).where(
                        RateLimitAttempt.scope == scope,
                    )
                )
            )

    async def _consume(
        self,
        key: str,
        *,
        max_attempts: int = MAX_ATTEMPTS,
        window_seconds: int = WINDOW_SECONDS,
    ) -> rate_limits.RateLimitDecision:
        return await rate_limits.consume_shared_rate_limit(
            [
                rate_limits.SharedRateLimitDimension(
                    scope=AUTH_SCOPE,
                    bucket_key=key,
                    max_attempts=max_attempts,
                )
            ],
            window_seconds=window_seconds,
        )

    async def test_operations_below_the_limit_are_admitted_and_counted(self) -> None:
        key = f"below-{self.marker}"
        for index in range(MAX_ATTEMPTS):
            decision = await self._consume(key)
            self.assertTrue(decision.allowed)
            self.assertEqual(decision.remaining, MAX_ATTEMPTS - index - 1)

        self.assertEqual(await self._attempt_count(AUTH_SCOPE), MAX_ATTEMPTS)

    async def test_repeated_email_requests_beyond_the_limit_are_denied(
        self,
    ) -> None:
        for _ in range(MAX_ATTEMPTS):
            response = await self._post(
                "/auth/request-password-reset",
                {"email": self.email},
            )
            self.assertEqual(response.status_code, 200, response.text)

        self.assertEqual(len(self.reset_codes), MAX_ATTEMPTS)

        blocked = await self._post(
            "/auth/request-password-reset",
            {"email": self.email},
        )
        self.assertEqual(blocked.status_code, 429, blocked.text)
        self.assertEqual(blocked.json()["error"]["code"], "rate_limited")
        self.assertIn("Retry-After", blocked.headers)

        # The denied request sends no further email and creates no code.
        self.assertEqual(len(self.reset_codes), MAX_ATTEMPTS)
        async with AsyncSessionLocal() as session:
            active_codes = await session.scalar(
                select(func.count(PasswordResetCode.id)).where(
                    PasswordResetCode.user_id == self.user_id,
                    PasswordResetCode.consumed_at.is_(None),
                )
            )
        self.assertEqual(active_codes, 1)

    async def test_budget_is_shared_between_independent_sessions(self) -> None:
        key = f"shared-{self.marker}"
        for _ in range(MAX_ATTEMPTS):
            self.assertTrue((await self._consume(key)).allowed)

        other_engine = create_async_engine(
            get_settings().db_dsn,
            pool_pre_ping=True,
        )
        try:
            other_sessions = async_sessionmaker(
                other_engine,
                expire_on_commit=False,
            )
            with patch.object(rate_limits, "RateLimitSessionLocal", other_sessions):
                decision = await self._consume(key)
            self.assertFalse(decision.allowed)
        finally:
            await other_engine.dispose()

    async def test_budget_survives_an_api_restart(self) -> None:
        key = f"restart-{self.marker}"
        for _ in range(MAX_ATTEMPTS):
            self.assertTrue((await self._consume(key)).allowed)

        # A restart drops every pooled connection and every process-local
        # state; the budget itself lives in the database.
        await engine.dispose()
        restarted_engine = create_async_engine(
            get_settings().db_dsn,
            pool_pre_ping=True,
        )
        try:
            restarted_sessions = async_sessionmaker(
                restarted_engine,
                expire_on_commit=False,
            )
            with patch.object(rate_limits, "RateLimitSessionLocal", restarted_sessions):
                decision = await self._consume(key)
            self.assertFalse(decision.allowed)
        finally:
            await restarted_engine.dispose()

    async def test_window_expires_the_attempts_one_by_one(self) -> None:
        clock = _FrozenClock(datetime(2026, 12, 28, 12, 0, tzinfo=UTC))
        key = f"sliding-{self.marker}"
        with patch.object(rate_limits, "_utcnow", clock):
            self.assertTrue((await self._consume(key, max_attempts=2)).allowed)
            clock.advance(100)
            self.assertTrue((await self._consume(key, max_attempts=2)).allowed)

            denied = await self._consume(key, max_attempts=2)
            self.assertFalse(denied.allowed)
            # The window slides with the oldest active attempt instead of
            # resetting at a fixed boundary.
            self.assertEqual(
                denied.reset_at,
                clock.now + timedelta(seconds=WINDOW_SECONDS - 100),
            )
            self.assertEqual(
                denied.retry_after_seconds,
                WINDOW_SECONDS - 100,
            )

            clock.advance(WINDOW_SECONDS - 100)
            recovered = await self._consume(key, max_attempts=2)
            self.assertTrue(recovered.allowed)

    async def test_admission_timestamp_is_taken_after_the_locks(self) -> None:
        """The recorded attempt carries the timestamp of its admission.

        A request that waits for the lock of its key must not be recorded
        with the timestamp it had before the wait, otherwise the window is
        measured from the wrong moment.
        """
        clock = _FrozenClock(datetime(2026, 12, 28, 12, 0, tzinfo=UTC))
        original_lock = rate_limits._lock_shared_rate_limit_dimensions

        async def contended_lock(session, dimensions):
            clock.advance(300)
            await original_lock(session, dimensions)

        key = f"contended-{self.marker}"
        with (
            patch.object(rate_limits, "_utcnow", clock),
            patch.object(
                rate_limits,
                "_lock_shared_rate_limit_dimensions",
                contended_lock,
            ),
        ):
            decision = await self._consume(key)
        self.assertTrue(decision.allowed)

        async with AsyncSessionLocal() as session:
            row = await session.scalar(
                select(RateLimitAttempt).where(
                    RateLimitAttempt.scope == AUTH_SCOPE,
                )
            )
        assert row is not None
        self.assertEqual(row.attempted_at, clock.now)
        self.assertEqual(
            row.expires_at,
            clock.now + timedelta(seconds=WINDOW_SECONDS),
        )

    async def test_concurrent_requests_cannot_exceed_the_budget(self) -> None:
        key = f"concurrent-{self.marker}"
        results = await asyncio.gather(
            *[self._consume(key, max_attempts=MAX_ATTEMPTS) for _ in range(12)]
        )
        admitted = [item for item in results if item.allowed]
        denied = [item for item in results if not item.allowed]

        self.assertEqual(len(admitted), MAX_ATTEMPTS)
        self.assertEqual(len(denied), 12 - MAX_ATTEMPTS)
        self.assertEqual(await self._attempt_count(AUTH_SCOPE), MAX_ATTEMPTS)

    async def test_failed_business_transaction_keeps_the_consumed_budget(
        self,
    ) -> None:
        with patch(
            "app.services.privacy_access.send_privacy_access_code",
            side_effect=PrivacyEmailDeliveryError("Synthetic failure"),
        ):
            response = await self._post(
                "/privacy/access/request",
                {"email": self.email},
            )
        self.assertEqual(response.status_code, 202, response.text)

        async with AsyncSessionLocal() as session:
            codes = await session.scalar(
                select(func.count(PrivacyAccessCode.id)).where(
                    PrivacyAccessCode.user_id == self.user_id,
                )
            )
        self.assertEqual(codes, 0)

        # The business transaction rolled back, the abuse-control counter did
        # not.
        self.assertEqual(
            await self._attempt_count(PRIVACY_SCOPE),
            1,
        )

    async def test_verification_code_attempt_ceiling_is_unchanged(self) -> None:
        response = await self._post(
            "/auth/request-password-reset",
            {"email": self.email},
        )
        self.assertEqual(response.status_code, 200, response.text)
        code = self.reset_codes[-1]
        self.assertNotEqual(code, "999999")

        for expected_attempt_count in range(1, 6):
            wrong = await self._post(
                "/auth/confirm-password-reset",
                {
                    "email": self.email,
                    "code": "999999",
                    "new_password": "Synthetic-password-2",
                },
            )
            self.assertEqual(wrong.status_code, 400, wrong.text)

            async with AsyncSessionLocal() as session:
                row = await session.scalar(
                    select(PasswordResetCode).where(
                        PasswordResetCode.user_id == self.user_id,
                    )
                )
            assert row is not None
            self.assertEqual(row.attempt_count, expected_attempt_count)
            if expected_attempt_count < 5:
                self.assertIsNone(row.consumed_at)
            else:
                self.assertIsNotNone(row.consumed_at)

        exhausted = await self._post(
            "/auth/confirm-password-reset",
            {
                "email": self.email,
                "code": code,
                "new_password": "Synthetic-password-2",
            },
        )
        self.assertEqual(exhausted.status_code, 400, exhausted.text)

    async def test_responses_do_not_disclose_account_existence(self) -> None:
        unknown_email = f"unknown-{self.marker}@example.invalid"
        existing = await self._post(
            "/auth/request-password-reset",
            {"email": self.email},
        )
        unknown = await self._post(
            "/auth/request-password-reset",
            {"email": unknown_email},
        )

        self.assertEqual(existing.status_code, unknown.status_code)
        self.assertEqual(existing.json(), unknown.json())
        self.assertEqual(len(self.reset_codes), 1)

    async def test_limiter_storage_holds_no_plaintext_personal_data(self) -> None:
        await self._post(
            "/auth/request-password-reset",
            {"email": self.email},
        )

        async with AsyncSessionLocal() as session:
            rows = (
                await session.execute(
                    select(
                        RateLimitAttempt.scope,
                        RateLimitAttempt.bucket_key,
                    )
                )
            ).all()

        self.assertTrue(rows)
        for scope, bucket_key in rows:
            self.assertIn(scope, (AUTH_SCOPE, PRIVACY_SCOPE))
            self.assertNotIn(self.email, bucket_key)
            self.assertNotIn("shared-", bucket_key)
            self.assertRegex(bucket_key, r"^hmac-sha256-v1:[0-9a-f]{64}$")

    async def test_cleanup_runs_even_when_the_request_is_denied(self) -> None:
        """A denied request must not roll the cleanup back.

        The cleanup runs in its own transaction, so the expired rows of
        other keys disappear even when the request itself is denied.
        """
        key = f"denied-cleanup-{self.marker}"
        for _ in range(MAX_ATTEMPTS):
            self.assertTrue((await self._consume(key)).allowed)
        self.assertFalse((await self._consume(key)).allowed)

        now = datetime.now(UTC)
        expired_key = f"expired-{self.marker}"
        async with AsyncSessionLocal() as session:
            async with session.begin():
                session.add(
                    RateLimitAttempt(
                        scope=AUTH_SCOPE,
                        bucket_key=expired_key,
                        attempted_at=now - timedelta(seconds=1000),
                        expires_at=now - timedelta(seconds=100),
                    )
                )

        denied = await self._consume(key)
        self.assertFalse(denied.allowed)

        async with AsyncSessionLocal() as session:
            remaining = await session.scalar(
                select(func.count(RateLimitAttempt.id)).where(
                    RateLimitAttempt.bucket_key == expired_key,
                )
            )
        self.assertEqual(remaining, 0)

    async def test_expired_rows_are_removed_in_bounded_batches(self) -> None:
        now = datetime.now(UTC)
        async with AsyncSessionLocal() as session:
            async with session.begin():
                for index in range(300):
                    session.add(
                        RateLimitAttempt(
                            scope=AUTH_SCOPE,
                            bucket_key=f"expired-{self.marker}-{index}",
                            attempted_at=now - timedelta(seconds=1000),
                            expires_at=now - timedelta(seconds=100),
                        )
                    )

        await self._consume(f"cleanup-{self.marker}")

        async with AsyncSessionLocal() as session:
            remaining = await session.scalar(
                select(func.count(RateLimitAttempt.id)).where(
                    RateLimitAttempt.scope == AUTH_SCOPE,
                    RateLimitAttempt.expires_at <= now,
                )
            )
        self.assertEqual(
            remaining,
            300 - rate_limits._SHARED_RATE_LIMIT_CLEANUP_LIMIT,
        )

    async def test_storage_failure_fails_closed(self) -> None:
        with patch.object(
            rate_limits,
            "RateLimitSessionLocal",
            _BrokenSessionFactory(),
        ):
            blocked = await self._post(
                "/auth/request-password-reset",
                {"email": self.email},
            )
        self.assertEqual(blocked.status_code, 503, blocked.text)
        self.assertEqual(blocked.json()["error"]["code"], "service_unavailable")
        self.assertEqual(self.reset_codes, [])

    async def test_storage_failure_keeps_the_privacy_flow_silent(self) -> None:
        with patch.object(
            rate_limits,
            "RateLimitSessionLocal",
            _BrokenSessionFactory(),
        ):
            response = await self._post(
                "/privacy/access/request",
                {"email": self.email},
            )
        self.assertEqual(response.status_code, 202, response.text)
        self.assertTrue(response.json()["data"]["accepted"])

        async with AsyncSessionLocal() as session:
            codes = await session.scalar(
                select(func.count(PrivacyAccessCode.id)).where(
                    PrivacyAccessCode.user_id == self.user_id,
                )
            )
        self.assertEqual(codes, 0)

    async def test_limiter_runs_under_the_restricted_runtime_role(self) -> None:
        await self._prepare_database_roles()

        restricted_engine = create_async_engine(self._role_dsn(ROLE_RUNTIME))
        restricted = async_sessionmaker(
            restricted_engine,
            expire_on_commit=False,
        )
        try:
            with patch.object(rate_limits, "RateLimitSessionLocal", restricted):
                decision = await self._consume(f"runtime-{self.marker}")
            self.assertTrue(decision.allowed)
            self.assertEqual(await self._attempt_count(AUTH_SCOPE), 1)
        finally:
            await restricted_engine.dispose()

        async with self._role_connection(ROLE_RUNTIME) as connection:
            granted = await connection.scalar(
                text(
                    "SELECT has_table_privilege("
                    ":role, 'public.rate_limit_attempts', :verb)"
                ),
                {"role": ROLE_RUNTIME, "verb": "SELECT"},
            )
            self.assertTrue(granted)
            for verb in ("UPDATE", "TRUNCATE"):
                denied = await connection.scalar(
                    text(
                        "SELECT has_table_privilege("
                        ":role, 'public.rate_limit_attempts', :verb)"
                    ),
                    {"role": ROLE_RUNTIME, "verb": verb},
                )
                self.assertFalse(denied)

    async def test_login_limiter_and_shared_limiter_stay_independent(self) -> None:
        reservation = await rate_limits.admit_login_attempt(
            normalized_email=f"login-{self.marker}@example.invalid",
            client_address="203.0.113.51",
        )
        self.assertIsNotNone(reservation.pair_bucket_id)

        async with AsyncSessionLocal() as session:
            login_rows = await session.scalar(
                select(func.count(AuthLoginRateLimitBucket.id))
            )
        self.assertGreater(login_rows, 0)

        # The login budget lives in its own table and the shared budget in
        # another one, so neither flow consumes the other budget.
        self.assertEqual(await self._attempt_count(AUTH_SCOPE), 0)
        await self._consume(f"independent-{self.marker}")
        self.assertEqual(await self._attempt_count(AUTH_SCOPE), 1)

        async with AsyncSessionLocal() as session:
            login_rows = await session.scalar(
                select(func.count(AuthLoginRateLimitBucket.id))
            )
        self.assertGreater(login_rows, 0)

    def _ambient_dsn(self) -> str:
        return get_settings().db_dsn

    def _role_dsn(self, role: str) -> str:
        parsed = urlsplit(self._ambient_dsn())
        host = parsed.hostname or ""
        port = parsed.port or 5432
        target = parsed.path.removeprefix("/")
        return urlunsplit(
            (
                parsed.scheme,
                f"{role}:{_TEST_ROLE_PASSWORD}@{host}:{port}",
                f"/{target}",
                "",
                "",
            )
        )

    @asynccontextmanager
    async def _role_connection(self, role: str):
        role_engine = create_async_engine(self._role_dsn(role))
        try:
            async with role_engine.connect() as connection:
                yield connection
        finally:
            await role_engine.dispose()

    async def _prepare_database_roles(self) -> None:
        admin_engine = create_async_engine(self._ambient_dsn())
        try:
            async with admin_engine.connect() as connection:
                async with connection.begin():
                    with patch.dict(
                        os.environ,
                        {
                            "API_PRIVILEGES_MIGRATOR_PASSWORD": _TEST_ROLE_PASSWORD,
                            "API_PRIVILEGES_RUNTIME_PASSWORD": _TEST_ROLE_PASSWORD,
                            "API_PRIVILEGES_ERASURE_PASSWORD": _TEST_ROLE_PASSWORD,
                            "API_PRIVILEGES_BACKUP_PASSWORD": _TEST_ROLE_PASSWORD,
                        },
                    ):
                        await privileges.bootstrap_roles(connection)
        finally:
            await admin_engine.dispose()

        migrator_engine = create_async_engine(self._role_dsn(ROLE_MIGRATOR))
        try:
            async with migrator_engine.connect() as connection:
                async with connection.begin():
                    await privileges.apply_privilege_matrix(connection)
        finally:
            await migrator_engine.dispose()


if __name__ == "__main__":
    unittest.main()
