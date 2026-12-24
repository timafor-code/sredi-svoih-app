from __future__ import annotations

import asyncio
import unittest
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import patch
from uuid import UUID, uuid4

import httpx
from fastapi import HTTPException
from sqlalchemy import delete, event, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.core import rate_limits as login_rate_limits
from app.core.config import get_settings
from app.core.passwords import hash_password, verify_password
from app.db import session as db_session
from app.db.models.auth import (
    AuthLoginRateLimitBucket,
    AuthSession,
    PasswordResetCode,
)
from app.db.models.core import AppUser
from app.db.session import AsyncSessionLocal, engine
from app.main import app
from app.services import auth as auth_service

TEST_PASSWORD = "Synthetic-login-password-1"
WRONG_PASSWORD = "Synthetic-login-password-2"
NEW_PASSWORD = "Synthetic-login-password-3"
PASSWORD_HASH = hash_password(TEST_PASSWORD)
RESET_CODE = "012345"

WINDOW_SECONDS = 900
PAIR_LIMIT = 5
IP_LIMIT = 60
GLOBAL_LIMIT = 600

CLIENT_IP = "203.0.113.10"
OTHER_CLIENT_IP = "203.0.113.11"
THIRD_CLIENT_IP = "203.0.113.12"

PAIR_SCOPE = login_rate_limits._LOGIN_SCOPE_ACCOUNT_IP
IP_SCOPE = login_rate_limits._LOGIN_SCOPE_IP
GLOBAL_SCOPE = login_rate_limits._LOGIN_SCOPE_GLOBAL

START = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)

RATE_LIMITED_MESSAGE = "Too many login attempts. Please try again later."
UNAVAILABLE_MESSAGE = "Login is temporarily unavailable. Please try again later."
INVALID_CREDENTIALS_MESSAGE = "Invalid email or password"
EMAIL_NOT_CONFIRMED_MESSAGE = "Email not confirmed"


class _FrozenClock:
    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: int) -> None:
        self.now = self.now + timedelta(seconds=seconds)


class _BrokenSessionFactory:
    """Session factory that always fails, as an unavailable database would."""

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        raise OperationalError("SELECT 1", {}, Exception("connection refused"))


class _ConstrainedPool:
    """A deliberately small pool that counts every connection checkout."""

    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine
        self.checkouts = 0
        event.listen(engine.pool, "checkout", self._count_checkout)

    def _count_checkout(self, *args: Any) -> None:
        self.checkouts += 1


class _ReleaseFailingSession:
    """Authentication session whose reservation release fails like a lost database."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    def __getattr__(self, name: str) -> Any:
        return getattr(self._session, name)

    async def execute(self, statement: Any, *args: Any, **kwargs: Any) -> Any:
        table = getattr(statement, "table", None)
        if table is not None and table.name == AuthLoginRateLimitBucket.__tablename__:
            raise OperationalError(
                "UPDATE auth_login_rate_limit_buckets",
                {},
                Exception("connection lost"),
            )
        return await self._session.execute(statement, *args, **kwargs)


class LoginRateLimitTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.clock = _FrozenClock(START)
        self.created_user_ids: list[UUID] = []
        clock_patcher = patch.object(login_rate_limits, "_utcnow", self.clock)
        clock_patcher.start()
        self.addCleanup(clock_patcher.stop)
        await self._clear_buckets()

    async def asyncTearDown(self) -> None:
        try:
            await self._clear_buckets()
            if self.created_user_ids:
                async with AsyncSessionLocal() as session:
                    async with session.begin():
                        await session.execute(
                            delete(AppUser).where(AppUser.id.in_(self.created_user_ids)),
                        )
        finally:
            await engine.dispose()

    # -- helpers ---------------------------------------------------------

    async def _clear_buckets(self) -> None:
        async with AsyncSessionLocal() as session:
            async with session.begin():
                await session.execute(delete(AuthLoginRateLimitBucket))

    @contextmanager
    def _limits(self, **overrides: int):
        settings = get_settings().model_copy(update=overrides)
        with patch.object(
            login_rate_limits,
            "get_settings",
            return_value=settings,
        ):
            yield

    async def _create_user(
        self,
        *,
        status: str = "active",
        email_verified: bool = True,
        password_hash: str | None = PASSWORD_HASH,
    ) -> AppUser:
        user = AppUser(
            id=uuid4(),
            email=f"login-limit-{uuid4().hex[:12]}@example.invalid",
            password_hash=password_hash,
            account_origin="password_signup",
            claim_state="claimed" if password_hash else "unclaimed",
            email_verified_at=datetime.now(UTC) if email_verified else None,
            status=status,
        )
        async with AsyncSessionLocal() as session:
            async with session.begin():
                session.add(user)
        self.created_user_ids.append(user.id)
        return user

    async def _post(
        self,
        path: str,
        payload: dict[str, object],
        *,
        client_ip: str = CLIENT_IP,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        transport = httpx.ASGITransport(app=app, client=(client_ip, 41234))
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://testserver",
        ) as client:
            return await client.post(path, json=payload, headers=headers)

    async def _login(
        self,
        email: str,
        password: str,
        *,
        client_ip: str = CLIENT_IP,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        return await self._post(
            "/auth/login",
            {"email": email, "password": password},
            client_ip=client_ip,
            headers=headers,
        )

    async def _exhaust_pair_budget(
        self,
        email: str,
        *,
        client_ip: str = CLIENT_IP,
        headers: dict[str, str] | None = None,
    ) -> None:
        for _ in range(PAIR_LIMIT):
            response = await self._login(
                email,
                WRONG_PASSWORD,
                client_ip=client_ip,
                headers=headers,
            )
            self.assertEqual(response.status_code, 401, response.text)

    async def _admit(
        self,
        email: str,
        client_address: str | None,
    ) -> login_rate_limits.LoginRateLimitReservation:
        return await login_rate_limits.admit_login_attempt(
            normalized_email=email,
            client_address=client_address,
        )

    async def _buckets(self) -> list[AuthLoginRateLimitBucket]:
        async with AsyncSessionLocal() as session:
            return list(
                await session.scalars(
                    select(AuthLoginRateLimitBucket).order_by(
                        AuthLoginRateLimitBucket.scope,
                        AuthLoginRateLimitBucket.bucket_key,
                    ),
                ),
            )

    async def _rows(self, scope: str) -> list[AuthLoginRateLimitBucket]:
        return [row for row in await self._buckets() if row.scope == scope]

    async def _single_row(self, scope: str) -> AuthLoginRateLimitBucket:
        rows = await self._rows(scope)
        self.assertEqual(len(rows), 1, f"expected exactly one {scope} bucket")
        return rows[0]

    async def _attempt_count(self, scope: str) -> int:
        return sum(row.attempt_count for row in await self._rows(scope))

    async def _ip_row(self, client_ip: str) -> AuthLoginRateLimitBucket:
        bucket_key = login_rate_limits._login_ip_bucket_key(client_ip)
        rows = [
            row for row in await self._rows(IP_SCOPE) if row.bucket_key == bucket_key
        ]
        self.assertEqual(len(rows), 1, f"expected one bucket for {client_ip}")
        return rows[0]

    async def _session_count(self, user_id: UUID) -> int:
        async with AsyncSessionLocal() as session:
            rows = list(
                await session.scalars(
                    select(AuthSession).where(AuthSession.user_id == user_id),
                ),
            )
        return len(rows)

    async def _active_session_count(self, user_id: UUID) -> int:
        async with AsyncSessionLocal() as session:
            rows = list(
                await session.scalars(
                    select(AuthSession).where(
                        AuthSession.user_id == user_id,
                        AuthSession.revoked_at.is_(None),
                    ),
                ),
            )
        return len(rows)

    async def _stored_user(self, user_id: UUID) -> AppUser:
        async with AsyncSessionLocal() as session:
            stored = await session.get(AppUser, user_id)
        assert stored is not None
        return stored

    async def _add_password_reset_code(self, user_id: UUID, code: str) -> None:
        now = datetime.now(UTC)
        async with AsyncSessionLocal() as session:
            async with session.begin():
                session.add(
                    PasswordResetCode(
                        id=uuid4(),
                        user_id=user_id,
                        code_hash=auth_service._email_code_hash(
                            purpose=auth_service._purpose_for_model(PasswordResetCode),
                            user_id=user_id,
                            code=code,
                        ),
                        expires_at=now + timedelta(hours=1),
                        created_at=now,
                        updated_at=now,
                    ),
                )

    async def _release_reservation(
        self,
        reservation: login_rate_limits.LoginRateLimitReservation,
    ) -> None:
        """Release inside a caller-owned transaction, as the login service does."""
        session = db_session.AsyncSessionLocal()
        try:
            await login_rate_limits.release_login_pair_reservation(session, reservation)
            await session.commit()
        finally:
            await session.close()

    @asynccontextmanager
    async def _constrained_pool(
        self,
        *,
        pool_size: int,
        max_overflow: int = 0,
        pool_timeout: float = 30.0,
    ) -> AsyncIterator[_ConstrainedPool]:
        """Route authentication and rate-limit work through one small pool."""
        constrained_engine = create_async_engine(
            get_settings().db_dsn,
            pool_pre_ping=True,
            pool_size=pool_size,
            max_overflow=max_overflow,
            pool_timeout=pool_timeout,
        )
        constrained_sessions = async_sessionmaker(
            constrained_engine,
            expire_on_commit=False,
        )
        pool = _ConstrainedPool(constrained_engine)
        try:
            with (
                patch.object(
                    login_rate_limits,
                    "AsyncSessionLocal",
                    constrained_sessions,
                ),
                patch.object(db_session, "AsyncSessionLocal", constrained_sessions),
            ):
                yield pool
        finally:
            await constrained_engine.dispose()

    # -- account/IP dimension -------------------------------------------

    async def test_first_five_failures_are_admitted_and_the_next_is_rejected(self) -> None:
        user = await self._create_user()

        await self._exhaust_pair_budget(user.email)

        blocked = await self._login(user.email, WRONG_PASSWORD)
        self.assertEqual(blocked.status_code, 429)
        body = blocked.json()
        self.assertEqual(body["data"], None)
        self.assertEqual(body["error"]["code"], "rate_limited")
        self.assertEqual(body["error"]["message"], RATE_LIMITED_MESSAGE)
        self.assertEqual(blocked.headers["Retry-After"], str(WINDOW_SECONDS))
        self.assertEqual(await self._attempt_count(PAIR_SCOPE), PAIR_LIMIT)

    async def test_restriction_expires_and_login_recovers(self) -> None:
        user = await self._create_user()
        await self._exhaust_pair_budget(user.email)
        self.assertEqual(
            (await self._login(user.email, TEST_PASSWORD)).status_code,
            429,
        )

        self.clock.advance(WINDOW_SECONDS)

        recovered = await self._login(user.email, TEST_PASSWORD)
        self.assertEqual(recovered.status_code, 200, recovered.text)
        self.assertEqual(await self._attempt_count(PAIR_SCOPE), 0)

    async def test_valid_login_below_threshold_succeeds_and_keeps_the_response_contract(
        self,
    ) -> None:
        user = await self._create_user()

        response = await self._login(user.email, TEST_PASSWORD)

        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(
            set(body),
            {"access_token", "refresh_token", "expires_at", "token_type", "user"},
        )
        self.assertEqual(await self._attempt_count(PAIR_SCOPE), 0)
        self.assertEqual(await self._attempt_count(IP_SCOPE), 1)
        self.assertEqual(await self._attempt_count(GLOBAL_SCOPE), 1)

    async def test_successful_password_releases_only_its_own_reservation(self) -> None:
        user = await self._create_user()
        for _ in range(2):
            response = await self._login(user.email, WRONG_PASSWORD)
            self.assertEqual(response.status_code, 401)

        success = await self._login(user.email, TEST_PASSWORD)

        self.assertEqual(success.status_code, 200, success.text)
        # The two failures stay consumed; only the valid attempt is released.
        self.assertEqual(await self._attempt_count(PAIR_SCOPE), 2)
        # A successful login never resets the per-IP or global budgets.
        self.assertEqual(await self._attempt_count(IP_SCOPE), 3)
        self.assertEqual(await self._attempt_count(GLOBAL_SCOPE), 3)

    async def test_denied_requests_do_not_extend_or_consume(self) -> None:
        user = await self._create_user()
        await self._exhaust_pair_budget(user.email)
        before = await self._single_row(PAIR_SCOPE)

        self.clock.advance(100)
        for _ in range(3):
            blocked = await self._login(user.email, WRONG_PASSWORD)
            self.assertEqual(blocked.status_code, 429)

        after = await self._single_row(PAIR_SCOPE)
        self.assertEqual(after.id, before.id)
        self.assertEqual(after.window_started_at, before.window_started_at)
        self.assertEqual(after.expires_at, before.expires_at)
        self.assertEqual(after.attempt_count, before.attempt_count)
        self.assertEqual(await self._attempt_count(IP_SCOPE), PAIR_LIMIT)
        self.assertEqual(await self._attempt_count(GLOBAL_SCOPE), PAIR_LIMIT)

    async def test_retry_after_reflects_the_remaining_window(self) -> None:
        user = await self._create_user()
        await self._exhaust_pair_budget(user.email)

        self.clock.advance(300)
        blocked = await self._login(user.email, WRONG_PASSWORD)
        self.assertEqual(blocked.status_code, 429)
        self.assertEqual(blocked.headers["Retry-After"], "600")

        self.clock.advance(599)
        almost = await self._login(user.email, WRONG_PASSWORD)
        self.assertEqual(almost.status_code, 429)
        self.assertEqual(almost.headers["Retry-After"], "1")

    async def test_rate_limited_request_skips_verification_and_creates_no_session(
        self,
    ) -> None:
        user = await self._create_user()
        await self._exhaust_pair_budget(user.email)
        sessions_before = await self._session_count(user.id)

        with patch.object(auth_service, "verify_password") as verify:
            blocked = await self._login(user.email, TEST_PASSWORD)

        self.assertEqual(blocked.status_code, 429)
        verify.assert_not_called()
        self.assertEqual(await self._session_count(user.id), sessions_before)

    async def test_failed_login_counter_survives_authentication_rollback(self) -> None:
        user = await self._create_user()
        session = AsyncSessionLocal()
        try:
            with self.assertRaises(HTTPException) as raised:
                await auth_service.login_password_user(
                    session,
                    email=user.email,
                    password=WRONG_PASSWORD,
                    ip_address=CLIENT_IP,
                )
            self.assertEqual(raised.exception.status_code, 401)
            await session.rollback()
        finally:
            await session.close()

        self.assertEqual(await self._attempt_count(PAIR_SCOPE), 1)
        self.assertEqual(await self._attempt_count(IP_SCOPE), 1)
        self.assertEqual(await self._attempt_count(GLOBAL_SCOPE), 1)

    async def test_limits_persist_across_independent_sessions_and_restarts(self) -> None:
        user = await self._create_user()
        await self._exhaust_pair_budget(user.email)

        # Drop every pooled connection, as a process restart would.
        await engine.dispose()

        blocked = await self._login(user.email, WRONG_PASSWORD)
        self.assertEqual(blocked.status_code, 429)
        self.assertEqual(await self._attempt_count(PAIR_SCOPE), PAIR_LIMIT)

    # -- per-IP and global dimensions -----------------------------------

    async def test_per_ip_budget_is_enforced_independently(self) -> None:
        first = await self._create_user()
        second = await self._create_user()
        third = await self._create_user()

        with self._limits(
            api_login_ip_rate_limit_max_attempts=2,
            api_login_global_rate_limit_max_attempts=100,
        ):
            self.assertEqual(
                (await self._login(first.email, WRONG_PASSWORD)).status_code,
                401,
            )
            self.assertEqual(
                (await self._login(second.email, WRONG_PASSWORD)).status_code,
                401,
            )
            blocked = await self._login(third.email, WRONG_PASSWORD)
            self.assertEqual(blocked.status_code, 429)
            self.assertEqual(blocked.json()["error"]["code"], "rate_limited")

            # The same account still has its own pair budget on another address.
            other = await self._login(
                third.email,
                WRONG_PASSWORD,
                client_ip=OTHER_CLIENT_IP,
            )
            self.assertEqual(other.status_code, 401)

        # Denied attempts created no account/IP bucket identity.
        self.assertEqual(len(await self._rows(PAIR_SCOPE)), 3)
        self.assertEqual(len(await self._rows(IP_SCOPE)), 2)
        self.assertEqual((await self._ip_row(CLIENT_IP)).attempt_count, 2)
        self.assertEqual((await self._ip_row(OTHER_CLIENT_IP)).attempt_count, 1)

    async def test_global_budget_is_enforced_independently(self) -> None:
        first = await self._create_user()
        second = await self._create_user()
        third = await self._create_user()

        with self._limits(
            api_login_global_rate_limit_max_attempts=2,
            api_login_ip_rate_limit_max_attempts=100,
        ):
            self.assertEqual(
                (await self._login(first.email, WRONG_PASSWORD)).status_code,
                401,
            )
            self.assertEqual(
                (
                    await self._login(
                        second.email,
                        WRONG_PASSWORD,
                        client_ip=OTHER_CLIENT_IP,
                    )
                ).status_code,
                401,
            )
            blocked = await self._login(
                third.email,
                WRONG_PASSWORD,
                client_ip=THIRD_CLIENT_IP,
            )
            self.assertEqual(blocked.status_code, 429)

        self.assertEqual(await self._attempt_count(GLOBAL_SCOPE), 2)
        # The denied attempt created no new per-IP identity.
        self.assertEqual(len(await self._rows(IP_SCOPE)), 2)

    async def test_shared_network_users_are_treated_fairly(self) -> None:
        first = await self._create_user()
        second = await self._create_user()

        await self._exhaust_pair_budget(first.email)
        blocked = await self._login(first.email, WRONG_PASSWORD)
        self.assertEqual(blocked.status_code, 429)

        # A different account behind the same address keeps its own budget.
        allowed = await self._login(second.email, TEST_PASSWORD)
        self.assertEqual(allowed.status_code, 200, allowed.text)
        self.assertEqual(await self._attempt_count(IP_SCOPE), PAIR_LIMIT + 1)

    # -- account enumeration and verification work ----------------------

    async def test_unknown_and_inactive_accounts_fail_generically(self) -> None:
        unknown_email = f"unknown-{uuid4().hex[:12]}@example.invalid"
        inactive = await self._create_user(status="suspended")

        with patch.object(
            auth_service,
            "verify_password",
            wraps=auth_service.verify_password,
        ) as verify:
            inactive_response = await self._login(inactive.email, TEST_PASSWORD)
            unknown_response = await self._login(unknown_email, TEST_PASSWORD)

        self.assertEqual(inactive_response.status_code, 401)
        self.assertEqual(unknown_response.status_code, 401)
        self.assertEqual(
            inactive_response.json()["error"],
            unknown_response.json()["error"],
        )
        self.assertEqual(
            unknown_response.json()["error"]["message"],
            INVALID_CREDENTIALS_MESSAGE,
        )
        # Both paths performed bounded password-verification work.
        self.assertEqual(verify.call_count, 2)

    async def test_unknown_account_receives_equivalent_protection(self) -> None:
        unknown_email = f"unknown-{uuid4().hex[:12]}@example.invalid"
        user = await self._create_user()

        await self._exhaust_pair_budget(user.email)
        await self._exhaust_pair_budget(unknown_email)

        blocked_known = await self._login(user.email, WRONG_PASSWORD)
        blocked_unknown = await self._login(unknown_email, WRONG_PASSWORD)

        self.assertEqual(blocked_known.status_code, 429)
        self.assertEqual(blocked_unknown.status_code, 429)
        self.assertEqual(
            blocked_known.json()["error"],
            blocked_unknown.json()["error"],
        )

    # -- concurrency and reservation safety -----------------------------

    async def test_concurrent_admissions_cannot_exceed_budgets(self) -> None:
        with self._limits(
            api_login_ip_rate_limit_max_attempts=100,
            api_login_global_rate_limit_max_attempts=100,
        ):
            pair_results = await asyncio.gather(
                *[
                    self._admit("pair@example.invalid", CLIENT_IP)
                    for _ in range(12)
                ],
                return_exceptions=True,
            )

        admitted = [
            item
            for item in pair_results
            if isinstance(item, login_rate_limits.LoginRateLimitReservation)
        ]
        denied = [
            item
            for item in pair_results
            if isinstance(item, login_rate_limits.LoginRateLimitDenied)
        ]
        self.assertEqual(len(admitted), PAIR_LIMIT)
        self.assertEqual(len(denied), 12 - PAIR_LIMIT)
        self.assertEqual(await self._attempt_count(PAIR_SCOPE), PAIR_LIMIT)

        await self._clear_buckets()
        with self._limits(
            api_login_ip_rate_limit_max_attempts=3,
            api_login_global_rate_limit_max_attempts=100,
        ):
            ip_results = await asyncio.gather(
                *[
                    self._admit(f"ip-{index}@example.invalid", CLIENT_IP)
                    for index in range(10)
                ],
                return_exceptions=True,
            )

        ip_admitted = [
            item
            for item in ip_results
            if isinstance(item, login_rate_limits.LoginRateLimitReservation)
        ]
        self.assertEqual(len(ip_admitted), 3)
        self.assertEqual(await self._attempt_count(IP_SCOPE), 3)

    async def test_concurrent_success_and_failure_preserve_unrelated_failures(
        self,
    ) -> None:
        user = await self._create_user()

        async def attempt(password: str) -> object:
            async with AsyncSessionLocal() as session:
                try:
                    await auth_service.login_password_user(
                        session,
                        email=user.email,
                        password=password,
                        ip_address=CLIENT_IP,
                    )
                except HTTPException as exc:
                    return exc.status_code
            return "ok"

        results = await asyncio.gather(
            *[attempt(WRONG_PASSWORD) for _ in range(3)],
            *[attempt(TEST_PASSWORD) for _ in range(2)],
        )

        self.assertEqual(sorted(results, key=str), sorted([401, 401, 401, "ok", "ok"], key=str))
        self.assertEqual(await self._attempt_count(PAIR_SCOPE), 3)
        self.assertEqual(await self._attempt_count(IP_SCOPE), 5)
        self.assertEqual(await self._session_count(user.id), 2)

    async def test_expired_reservation_cannot_modify_a_newer_bucket(self) -> None:
        async with self._constrained_pool(pool_size=1, pool_timeout=5.0):
            stale = await self._admit("expiry@example.invalid", CLIENT_IP)

            self.clock.advance(WINDOW_SECONDS + 1)
            fresh = await self._admit("expiry@example.invalid", CLIENT_IP)

            before = await self._single_row(PAIR_SCOPE)
            self.assertEqual(before.attempt_count, 1)
            self.assertEqual(before.id, stale.pair_bucket_id)
            self.assertNotEqual(before.window_started_at, stale.pair_window_started_at)

            await self._release_reservation(stale)

            after = await self._single_row(PAIR_SCOPE)
            self.assertEqual(after.attempt_count, 1)
            self.assertEqual(after.window_started_at, before.window_started_at)

            await self._release_reservation(fresh)

        self.assertEqual((await self._single_row(PAIR_SCOPE)).attempt_count, 0)

    # -- trusted network identity ---------------------------------------

    async def test_spoofed_forwarding_headers_cannot_change_network_identity(
        self,
    ) -> None:
        user = await self._create_user()
        spoofed = {
            "X-Forwarded-For": OTHER_CLIENT_IP,
            "X-Real-IP": OTHER_CLIENT_IP,
            "Forwarded": f"for={OTHER_CLIENT_IP}",
        }

        await self._exhaust_pair_budget(user.email, headers=spoofed)
        blocked = await self._login(user.email, WRONG_PASSWORD, headers=spoofed)
        self.assertEqual(blocked.status_code, 429)

        # The spoofed address never became a separate identity.
        other = await self._login(
            user.email,
            WRONG_PASSWORD,
            client_ip=OTHER_CLIENT_IP,
        )
        self.assertEqual(other.status_code, 401)
        self.assertEqual(len(await self._rows(IP_SCOPE)), 2)

    async def test_missing_trusted_client_address_cannot_bypass_protection(
        self,
    ) -> None:
        with self._limits(
            api_login_ip_rate_limit_max_attempts=2,
            api_login_global_rate_limit_max_attempts=100,
        ):
            await self._admit("first@example.invalid", None)
            await self._admit("second@example.invalid", None)
            with self.assertRaises(login_rate_limits.LoginRateLimitDenied):
                await self._admit("third@example.invalid", None)

        self.assertEqual(await self._attempt_count(IP_SCOPE), 2)

        # Unusable addresses share one bounded bucket instead of bypassing.
        self.assertIsNone(
            login_rate_limits.normalize_trusted_client_address("testclient"),
        )
        self.assertIsNone(login_rate_limits.normalize_trusted_client_address(""))
        self.assertEqual(
            login_rate_limits.normalize_trusted_client_address(CLIENT_IP),
            CLIENT_IP,
        )
        self.assertEqual(
            login_rate_limits.normalize_trusted_client_address(
                f"::ffff:{CLIENT_IP}",
            ),
            CLIENT_IP,
        )
        self.assertEqual(
            login_rate_limits.normalize_trusted_client_address("2001:db8::1"),
            "2001:db8::/64",
        )

    # -- failure modes, storage and privacy -----------------------------

    async def test_storage_failure_fails_closed(self) -> None:
        user = await self._create_user()

        with self.assertLogs(login_rate_limits.logger, level="WARNING") as logs:
            with patch.object(
                login_rate_limits,
                "AsyncSessionLocal",
                _BrokenSessionFactory(),
            ):
                response = await self._login(user.email, TEST_PASSWORD)

        self.assertEqual(response.status_code, 503)
        body = response.json()
        self.assertEqual(body["error"]["code"], "service_unavailable")
        self.assertEqual(body["error"]["message"], UNAVAILABLE_MESSAGE)
        self.assertNotIn("SELECT", response.text)
        self.assertNotIn(user.email, response.text)
        self.assertEqual(await self._session_count(user.id), 0)

        diagnostics = " ".join(logs.output)
        self.assertNotIn(user.email, diagnostics)
        self.assertNotIn(CLIENT_IP, diagnostics)
        self.assertNotIn("SELECT", diagnostics)

    async def test_expired_bucket_cleanup_is_bounded(self) -> None:
        expired_rows = 300
        expired_at = self.clock.now - timedelta(seconds=WINDOW_SECONDS * 2)
        async with AsyncSessionLocal() as session:
            async with session.begin():
                session.add_all(
                    [
                        AuthLoginRateLimitBucket(
                            scope=PAIR_SCOPE,
                            bucket_key=f"expired-{index}",
                            window_started_at=expired_at,
                            expires_at=expired_at + timedelta(seconds=WINDOW_SECONDS),
                            attempt_count=1,
                            created_at=expired_at,
                            updated_at=expired_at,
                        )
                        for index in range(expired_rows)
                    ],
                )

        await self._admit("cleanup@example.invalid", CLIENT_IP)

        remaining = [
            row
            for row in await self._buckets()
            if row.bucket_key.startswith("expired-")
        ]
        self.assertEqual(
            len(remaining),
            expired_rows - login_rate_limits._EXPIRED_BUCKET_CLEANUP_LIMIT,
        )

    async def test_no_raw_email_ip_or_secret_values_in_storage_or_responses(
        self,
    ) -> None:
        user = await self._create_user()

        failed = await self._login(user.email, WRONG_PASSWORD)
        for _ in range(PAIR_LIMIT - 1):
            response = await self._login(user.email, WRONG_PASSWORD)
            self.assertEqual(response.status_code, 401, response.text)
        blocked = await self._login(user.email, WRONG_PASSWORD)
        self.assertEqual(blocked.status_code, 429)

        rows = await self._buckets()
        self.assertTrue(rows)
        stored = " ".join(
            f"{row.scope}|{row.bucket_key}|{row.window_started_at}"
            f"|{row.expires_at}|{row.attempt_count}"
            for row in rows
        )
        for value in (user.email, CLIENT_IP, TEST_PASSWORD, WRONG_PASSWORD):
            self.assertNotIn(value, stored)
            self.assertNotIn(value, failed.text)
            self.assertNotIn(value, blocked.text)

        for row in rows:
            if row.scope == GLOBAL_SCOPE:
                self.assertEqual(row.bucket_key, "login-endpoint")
            else:
                self.assertTrue(row.bucket_key.startswith("hmac-sha256-v1:"))

    # -- constrained connection pool ------------------------------------

    async def test_successful_login_does_not_acquire_a_nested_connection(
        self,
    ) -> None:
        user = await self._create_user()

        async with self._constrained_pool(pool_size=1, pool_timeout=5.0) as pool:
            response = await self._login(user.email, TEST_PASSWORD)

        self.assertEqual(response.status_code, 200, response.text)
        # Admission, the bounded cleanup and the authentication transaction:
        # releasing on a connection of its own would need a fourth checkout,
        # which this pool cannot provide.
        self.assertEqual(pool.checkouts, 3)
        self.assertEqual(await self._attempt_count(PAIR_SCOPE), 0)
        self.assertEqual(await self._attempt_count(IP_SCOPE), 1)
        self.assertEqual(await self._attempt_count(GLOBAL_SCOPE), 1)
        self.assertEqual(await self._session_count(user.id), 1)

    async def test_concurrent_successful_logins_do_not_starve_a_constrained_pool(
        self,
    ) -> None:
        users = [await self._create_user() for _ in range(4)]

        async with self._constrained_pool(pool_size=2):
            responses = await asyncio.gather(
                *[self._login(user.email, TEST_PASSWORD) for user in users],
            )

        for response in responses:
            self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(await self._attempt_count(PAIR_SCOPE), 0)
        self.assertEqual(await self._attempt_count(IP_SCOPE), len(users))
        self.assertEqual(await self._attempt_count(GLOBAL_SCOPE), len(users))
        for user in users:
            self.assertEqual(await self._session_count(user.id), 1)

    async def test_concurrent_success_and_failure_keep_counters_under_a_small_pool(
        self,
    ) -> None:
        user = await self._create_user()

        async with self._constrained_pool(pool_size=2):
            responses = await asyncio.gather(
                *[self._login(user.email, WRONG_PASSWORD) for _ in range(3)],
                *[self._login(user.email, TEST_PASSWORD) for _ in range(2)],
            )

        self.assertEqual(
            sorted(response.status_code for response in responses),
            [200, 200, 401, 401, 401],
        )
        # The three failures stay consumed; only the valid attempts are released.
        self.assertEqual(await self._attempt_count(PAIR_SCOPE), 3)
        self.assertEqual(await self._attempt_count(IP_SCOPE), 5)
        self.assertEqual(await self._attempt_count(GLOBAL_SCOPE), 5)
        self.assertEqual(await self._session_count(user.id), 2)

    async def test_failed_login_admission_stays_committed_under_a_small_pool(
        self,
    ) -> None:
        user = await self._create_user()

        async with self._constrained_pool(pool_size=1, pool_timeout=5.0):
            session = db_session.AsyncSessionLocal()
            try:
                with self.assertRaises(HTTPException) as raised:
                    await auth_service.login_password_user(
                        session,
                        email=user.email,
                        password=WRONG_PASSWORD,
                        ip_address=CLIENT_IP,
                    )
                self.assertEqual(raised.exception.status_code, 401)
                await session.rollback()
            finally:
                await session.close()

        self.assertEqual(await self._attempt_count(PAIR_SCOPE), 1)
        self.assertEqual(await self._attempt_count(IP_SCOPE), 1)
        self.assertEqual(await self._attempt_count(GLOBAL_SCOPE), 1)

    async def test_valid_password_requiring_verification_releases_its_reservation(
        self,
    ) -> None:
        user = await self._create_user(email_verified=False)

        async with self._constrained_pool(pool_size=1, pool_timeout=5.0):
            response = await self._login(user.email, TEST_PASSWORD)

        self.assertEqual(response.status_code, 403, response.text)
        body = response.json()
        self.assertEqual(body["error"]["code"], "forbidden")
        self.assertEqual(body["error"]["message"], EMAIL_NOT_CONFIRMED_MESSAGE)
        # The release was committed before the response was raised, and no
        # authenticated session exists.
        self.assertEqual(await self._attempt_count(PAIR_SCOPE), 0)
        self.assertEqual(await self._attempt_count(IP_SCOPE), 1)
        self.assertEqual(await self._attempt_count(GLOBAL_SCOPE), 1)
        self.assertEqual(await self._session_count(user.id), 0)

    async def test_reservation_finalization_failure_fails_closed(self) -> None:
        user = await self._create_user()

        async with self._constrained_pool(pool_size=1, pool_timeout=5.0):
            session = _ReleaseFailingSession(db_session.AsyncSessionLocal())
            try:
                with self.assertLogs(login_rate_limits.logger, level="WARNING") as logs:
                    with self.assertRaises(HTTPException) as raised:
                        await auth_service.login_password_user(
                            session,
                            email=user.email,
                            password=TEST_PASSWORD,
                            ip_address=CLIENT_IP,
                        )
            finally:
                await session.close()

        self.assertEqual(raised.exception.status_code, 503)
        self.assertEqual(raised.exception.detail["code"], "service_unavailable")
        self.assertEqual(raised.exception.detail["message"], UNAVAILABLE_MESSAGE)
        self.assertNotIn("UPDATE", str(raised.exception.detail))
        # Admission stays committed, while the release and the incomplete
        # authentication work were rolled back together.
        self.assertEqual(await self._attempt_count(PAIR_SCOPE), 1)
        self.assertEqual(await self._attempt_count(IP_SCOPE), 1)
        self.assertEqual(await self._attempt_count(GLOBAL_SCOPE), 1)
        self.assertEqual(await self._session_count(user.id), 0)
        self.assertIsNone((await self._stored_user(user.id)).last_login_at)

        diagnostics = " ".join(logs.output)
        self.assertNotIn(user.email, diagnostics)
        self.assertNotIn(CLIENT_IP, diagnostics)
        self.assertNotIn("UPDATE", diagnostics)

    async def test_password_reset_serialization_holds_under_a_constrained_pool(
        self,
    ) -> None:
        user = await self._create_user()
        await self._add_password_reset_code(user.id, RESET_CODE)

        async with self._constrained_pool(pool_size=2):
            login_response, reset_response = await asyncio.gather(
                self._login(user.email, TEST_PASSWORD),
                self._post(
                    "/auth/confirm-password-reset",
                    {
                        "email": user.email,
                        "code": RESET_CODE,
                        "new_password": NEW_PASSWORD,
                    },
                ),
            )

        self.assertEqual(reset_response.status_code, 200, reset_response.text)
        stored = await self._stored_user(user.id)
        self.assertEqual(stored.auth_token_version, 1)
        self.assertTrue(verify_password(NEW_PASSWORD, stored.password_hash))
        self.assertFalse(verify_password(TEST_PASSWORD, stored.password_hash))
        self.assertEqual(await self._active_session_count(user.id), 0)

        if login_response.status_code == 200:
            # The reset revoked the session the login created; nothing survives.
            tokens = login_response.json()
            transport = httpx.ASGITransport(app=app, client=(CLIENT_IP, 41234))
            async with httpx.AsyncClient(
                transport=transport,
                base_url="http://testserver",
            ) as client:
                me = await client.get(
                    "/auth/me",
                    headers={"Authorization": f"Bearer {tokens['access_token']}"},
                )
                refreshed = await client.post(
                    "/auth/refresh",
                    json={"refresh_token": tokens["refresh_token"]},
                )
            self.assertEqual(me.status_code, 401)
            self.assertEqual(refreshed.status_code, 401)
        else:
            # The login lost the race and saw the password the reset applied.
            self.assertEqual(login_response.status_code, 401, login_response.text)
            self.assertEqual(await self._session_count(user.id), 0)
