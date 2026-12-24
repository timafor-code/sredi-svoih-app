from __future__ import annotations

import asyncio
import unittest
from collections.abc import Callable, Coroutine
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
from fastapi import HTTPException
from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.passwords import hash_password, verify_password
from app.core.tokens import create_refresh_token
from app.db.models.auth import AuthSession, PasswordResetCode
from app.db.models.core import AppUser
from app.db.session import AsyncSessionLocal, engine
from app.main import app
from app.services import auth as auth_service
from app.services.auth_tokens import hash_token


OLD_PASSWORD = "Synthetic-old-password-1"
NEW_PASSWORD = "Synthetic-new-password-2"
ALTERNATE_NEW_PASSWORD = "Synthetic-new-password-3"
RESET_CODE = "012345"
BLOCK_TIMEOUT_SECONDS = 10.0

AuthOperation = Callable[[AsyncSession], Coroutine[Any, Any, Any]]


async def _backend_pid(session: AsyncSession) -> int:
    pid = await session.scalar(text("SELECT pg_backend_pid()"))
    assert pid is not None
    return int(pid)


async def _wait_until_blocked(session: AsyncSession, pid: int) -> None:
    """Wait until a backend is queued for a lock, as reported by pg_locks."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + BLOCK_TIMEOUT_SECONDS
    while True:
        blocked = await session.scalar(
            text("SELECT EXISTS (SELECT 1 FROM pg_locks WHERE pid = :pid AND NOT granted)"),
            {"pid": pid},
        )
        if blocked:
            return
        if loop.time() >= deadline:
            raise AssertionError(f"backend {pid} never queued for a lock")
        await asyncio.sleep(0.01)


@asynccontextmanager
async def _account_lock_gate(user_id: UUID):
    """Hold the account row lock so queued auth transactions run in order."""
    gate = AsyncSessionLocal()
    try:
        async with gate.begin():
            await gate.execute(
                select(AppUser.id).where(AppUser.id == user_id).with_for_update(),
            )
            yield gate
    finally:
        await gate.close()


class AuthPasswordResetRevocationConcurrencyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.created_user_ids: list[UUID] = []

    async def asyncTearDown(self) -> None:
        try:
            if self.created_user_ids:
                async with AsyncSessionLocal() as session:
                    async with session.begin():
                        await session.execute(
                            delete(AppUser).where(AppUser.id.in_(self.created_user_ids)),
                        )
        finally:
            await engine.dispose()

    async def _create_user_with_reset_code(self) -> AppUser:
        now = datetime.now(UTC)
        user = AppUser(
            id=uuid4(),
            email=f"reset-revoke-{uuid4().hex[:12]}@example.invalid",
            password_hash=hash_password(OLD_PASSWORD),
            account_origin="password_signup",
            claim_state="claimed",
            email_verified_at=now,
        )
        async with AsyncSessionLocal() as session:
            async with session.begin():
                session.add(user)
                await session.flush()
                session.add(
                    PasswordResetCode(
                        user_id=user.id,
                        code_hash=auth_service._email_code_hash(
                            purpose="password_reset",
                            user_id=user.id,
                            code=RESET_CODE,
                        ),
                        expires_at=now + timedelta(hours=1),
                    ),
                )
        self.created_user_ids.append(user.id)
        return user

    async def _add_session(self, user_id: UUID) -> str:
        refresh_token = create_refresh_token()
        now = datetime.now(UTC)
        async with AsyncSessionLocal() as session:
            async with session.begin():
                session.add(
                    AuthSession(
                        user_id=user_id,
                        refresh_token_hash=hash_token(refresh_token),
                        expires_at=now + timedelta(hours=1),
                        created_at=now,
                        updated_at=now,
                    ),
                )
        return refresh_token

    async def _run_queued(
        self,
        user_id: UUID,
        *operations: AuthOperation,
    ) -> list[Any]:
        """Run each operation in its own transaction, queued behind the account lock."""
        sessions: list[AsyncSession] = []
        tasks: list[asyncio.Task[Any]] = []
        try:
            async with _account_lock_gate(user_id) as gate:
                for operation in operations:
                    session = AsyncSessionLocal()
                    sessions.append(session)
                    pid = await _backend_pid(session)
                    tasks.append(asyncio.create_task(operation(session)))
                    await _wait_until_blocked(gate, pid)
        finally:
            results = await asyncio.gather(*tasks, return_exceptions=True)
            for session in sessions:
                await session.close()
        return list(results)

    async def _user_state(self, user_id: UUID) -> tuple[str | None, int]:
        async with AsyncSessionLocal() as session:
            stored = await session.get(AppUser, user_id)
        assert stored is not None
        return stored.password_hash, stored.auth_token_version

    async def _active_session_count(self, user_id: UUID) -> int:
        async with AsyncSessionLocal() as session:
            count = await session.scalar(
                select(func.count())
                .select_from(AuthSession)
                .where(
                    AuthSession.user_id == user_id,
                    AuthSession.revoked_at.is_(None),
                ),
            )
        return int(count or 0)

    async def _assert_reset_applied(self, user_id: UUID, *, new_password: str) -> None:
        password_hash, token_version = await self._user_state(user_id)
        self.assertEqual(token_version, 1)
        self.assertTrue(verify_password(new_password, password_hash))
        self.assertFalse(verify_password(OLD_PASSWORD, password_hash))
        self.assertEqual(await self._active_session_count(user_id), 0)

    async def _assert_no_surviving_credentials(self, result: Any) -> None:
        if isinstance(result, BaseException):
            self.assertIsInstance(result, HTTPException)
            self.assertEqual(result.status_code, 401)
            return
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://testserver",
        ) as client:
            me = await client.get(
                "/auth/me",
                headers={"Authorization": f"Bearer {result.access_token}"},
            )
            refreshed = await client.post(
                "/auth/refresh",
                json={"refresh_token": result.refresh_token},
            )
        self.assertEqual(me.status_code, 401)
        self.assertEqual(refreshed.status_code, 401)

    async def test_reset_queued_before_refresh_leaves_no_post_reset_credentials(self) -> None:
        user = await self._create_user_with_reset_code()
        refresh_token = await self._add_session(user.id)

        reset_result, refresh_result = await self._run_queued(
            user.id,
            lambda session: auth_service.confirm_password_reset(
                session,
                email=user.email,
                code=RESET_CODE,
                new_password=NEW_PASSWORD,
            ),
            lambda session: auth_service.refresh_session(
                session,
                refresh_token=refresh_token,
            ),
        )

        self.assertNotIsInstance(reset_result, BaseException)
        await self._assert_reset_applied(user.id, new_password=NEW_PASSWORD)
        await self._assert_no_surviving_credentials(refresh_result)

    async def test_refresh_queued_before_reset_is_revoked_by_reset(self) -> None:
        user = await self._create_user_with_reset_code()
        refresh_token = await self._add_session(user.id)

        refresh_result, reset_result = await self._run_queued(
            user.id,
            lambda session: auth_service.refresh_session(
                session,
                refresh_token=refresh_token,
            ),
            lambda session: auth_service.confirm_password_reset(
                session,
                email=user.email,
                code=RESET_CODE,
                new_password=NEW_PASSWORD,
            ),
        )

        self.assertNotIsInstance(reset_result, BaseException)
        await self._assert_reset_applied(user.id, new_password=NEW_PASSWORD)
        await self._assert_no_surviving_credentials(refresh_result)

    async def test_reset_queued_before_old_password_login_leaves_no_session(self) -> None:
        user = await self._create_user_with_reset_code()

        reset_result, login_result = await self._run_queued(
            user.id,
            lambda session: auth_service.confirm_password_reset(
                session,
                email=user.email,
                code=RESET_CODE,
                new_password=NEW_PASSWORD,
            ),
            lambda session: auth_service.login_password_user(
                session,
                email=user.email,
                password=OLD_PASSWORD,
            ),
        )

        self.assertNotIsInstance(reset_result, BaseException)
        await self._assert_reset_applied(user.id, new_password=NEW_PASSWORD)
        await self._assert_no_surviving_credentials(login_result)

    async def test_old_password_login_queued_before_reset_is_revoked_by_reset(self) -> None:
        user = await self._create_user_with_reset_code()

        login_result, reset_result = await self._run_queued(
            user.id,
            lambda session: auth_service.login_password_user(
                session,
                email=user.email,
                password=OLD_PASSWORD,
            ),
            lambda session: auth_service.confirm_password_reset(
                session,
                email=user.email,
                code=RESET_CODE,
                new_password=NEW_PASSWORD,
            ),
        )

        self.assertNotIsInstance(reset_result, BaseException)
        await self._assert_reset_applied(user.id, new_password=NEW_PASSWORD)
        await self._assert_no_surviving_credentials(login_result)

    async def test_concurrent_reset_confirmations_cannot_reuse_code(self) -> None:
        user = await self._create_user_with_reset_code()
        await self._add_session(user.id)

        results = await self._run_queued(
            user.id,
            lambda session: auth_service.confirm_password_reset(
                session,
                email=user.email,
                code=RESET_CODE,
                new_password=NEW_PASSWORD,
            ),
            lambda session: auth_service.confirm_password_reset(
                session,
                email=user.email,
                code=RESET_CODE,
                new_password=ALTERNATE_NEW_PASSWORD,
            ),
        )

        successes = [result for result in results if not isinstance(result, BaseException)]
        failures = [result for result in results if isinstance(result, HTTPException)]
        self.assertEqual(len(successes), 1)
        self.assertEqual(len(failures), 1)
        self.assertEqual(len(results), 2)
        self.assertEqual(failures[0].status_code, 400)
        self.assertEqual(failures[0].detail, "Invalid or expired password reset code")
        password_hash, token_version = await self._user_state(user.id)
        self.assertEqual(token_version, 1)
        self.assertTrue(
            verify_password(NEW_PASSWORD, password_hash)
            or verify_password(ALTERNATE_NEW_PASSWORD, password_hash),
        )
        self.assertEqual(await self._active_session_count(user.id), 0)


if __name__ == "__main__":
    unittest.main()
