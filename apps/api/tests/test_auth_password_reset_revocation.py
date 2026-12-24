from __future__ import annotations

import asyncio
import unittest
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
from fastapi import HTTPException
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.passwords import hash_password, verify_password
from app.core.tokens import create_refresh_token
from app.db.models.auth import (
    AuthEmailVerificationCode,
    AuthSession,
    AuthSetPasswordCode,
    PasswordResetCode,
)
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
OPERATION_TIMEOUT_SECONDS = 15.0
EXPIRY_MARGIN = timedelta(milliseconds=50)

AuthCodeModel = (
    type[AuthEmailVerificationCode]
    | type[AuthSetPasswordCode]
    | type[PasswordResetCode]
)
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


async def _wait_until_moment_passed(moment: datetime) -> None:
    """Wait until the wall clock has passed the given moment."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + BLOCK_TIMEOUT_SECONDS
    while datetime.now(UTC) < moment:
        if loop.time() >= deadline:
            raise AssertionError("the expiry moment was never reached")
        await asyncio.sleep(0.005)


async def _release(session: AsyncSession) -> None:
    """Release a finished operation's transaction and connection at once."""
    try:
        if session.in_transaction():
            await session.rollback()
    except Exception:
        pass
    try:
        await session.close()
    except Exception:
        pass


@asynccontextmanager
async def _account_lock_gate(user_id: UUID) -> AsyncIterator[AsyncSession]:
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


class _AuthHarness:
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

    async def _create_user(
        self,
        *,
        with_password: bool = True,
        email_verified: bool = True,
    ) -> AppUser:
        now = datetime.now(UTC)
        user = AppUser(
            id=uuid4(),
            email=f"reset-revoke-{uuid4().hex[:12]}@example.invalid",
            password_hash=hash_password(OLD_PASSWORD) if with_password else None,
            account_origin="password_signup",
            claim_state="claimed" if with_password else "unclaimed",
            email_verified_at=now if email_verified else None,
        )
        async with AsyncSessionLocal() as session:
            async with session.begin():
                session.add(user)
        self.created_user_ids.append(user.id)
        return user

    async def _add_email_code(
        self,
        model: AuthCodeModel,
        user_id: UUID,
        code: str,
    ) -> UUID:
        now = datetime.now(UTC)
        code_id = uuid4()
        async with AsyncSessionLocal() as session:
            async with session.begin():
                session.add(
                    model(
                        id=code_id,
                        user_id=user_id,
                        code_hash=auth_service._email_code_hash(
                            purpose=auth_service._purpose_for_model(model),
                            user_id=user_id,
                            code=code,
                        ),
                        expires_at=now + timedelta(hours=1),
                        created_at=now,
                        updated_at=now,
                    ),
                )
        return code_id

    async def _add_handoff_code(self, user_id: UUID, code: str) -> UUID:
        now = datetime.now(UTC)
        code_id = uuid4()
        async with AsyncSessionLocal() as session:
            async with session.begin():
                session.add(
                    AuthSetPasswordCode(
                        id=code_id,
                        user_id=user_id,
                        code_hash=hash_token(code),
                        expires_at=now + timedelta(hours=1),
                        created_at=now,
                        updated_at=now,
                    ),
                )
        return code_id

    async def _login(self, email: str, password: str) -> Any:
        async with AsyncSessionLocal() as session:
            return await auth_service.login_password_user(
                session,
                email=email,
                password=password,
            )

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

    async def _session_count(self, user_id: UUID) -> int:
        async with AsyncSessionLocal() as session:
            count = await session.scalar(
                select(func.count())
                .select_from(AuthSession)
                .where(AuthSession.user_id == user_id),
            )
        return int(count or 0)

    async def _assert_reset_applied(self, user_id: UUID, *, new_password: str) -> None:
        password_hash, token_version = await self._user_state(user_id)
        self.assertEqual(token_version, 1)
        self.assertTrue(verify_password(new_password, password_hash))
        self.assertFalse(verify_password(OLD_PASSWORD, password_hash))
        self.assertEqual(await self._active_session_count(user_id), 0)

    async def _assert_credentials_rejected(
        self,
        access_token: str,
        refresh_token: str,
    ) -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://testserver",
        ) as client:
            me = await client.get(
                "/auth/me",
                headers={"Authorization": f"Bearer {access_token}"},
            )
            refreshed = await client.post(
                "/auth/refresh",
                json={"refresh_token": refresh_token},
            )
        self.assertEqual(me.status_code, 401)
        self.assertEqual(refreshed.status_code, 401)

    async def _assert_access_token_accepted(self, access_token: str) -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://testserver",
        ) as client:
            me = await client.get(
                "/auth/me",
                headers={"Authorization": f"Bearer {access_token}"},
            )
        self.assertEqual(me.status_code, 200)

    async def _expire_soon(self, model: Any, row_id: UUID) -> datetime:
        expires_at = datetime.now(UTC) + EXPIRY_MARGIN
        async with AsyncSessionLocal() as session:
            async with session.begin():
                await session.execute(
                    update(model).where(model.id == row_id).values(expires_at=expires_at),
                )
        return expires_at


class AuthPasswordResetRevocationConcurrencyTests(
    _AuthHarness,
    unittest.IsolatedAsyncioTestCase,
):
    async def _create_user_with_reset_code(self) -> AppUser:
        user = await self._create_user()
        await self._add_email_code(PasswordResetCode, user.id, RESET_CODE)
        return user

    @staticmethod
    async def _run_operation(
        index: int,
        operation: AuthOperation,
        session: AsyncSession,
        order: list[int],
    ) -> Any:
        try:
            return await operation(session)
        finally:
            order.append(index)
            await _release(session)

    async def _run_queued(
        self,
        user_id: UUID,
        *operations: AuthOperation,
    ) -> tuple[list[Any], list[int]]:
        """Run each operation in its own transaction, queued behind the account lock."""
        sessions: list[AsyncSession] = []
        tasks: list[asyncio.Task[Any]] = []
        order: list[int] = []
        try:
            async with _account_lock_gate(user_id) as gate:
                for index, operation in enumerate(operations):
                    session = AsyncSessionLocal()
                    sessions.append(session)
                    pid = await _backend_pid(session)
                    tasks.append(
                        asyncio.create_task(
                            self._run_operation(index, operation, session, order),
                        ),
                    )
                    await _wait_until_blocked(gate, pid)
            results = await asyncio.wait_for(
                asyncio.gather(*tasks, return_exceptions=True),
                timeout=OPERATION_TIMEOUT_SECONDS,
            )
        except BaseException:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        finally:
            for session in sessions:
                await _release(session)
        return list(results), order

    @staticmethod
    def _reset_operation(
        user: AppUser,
        new_password: str = NEW_PASSWORD,
    ) -> AuthOperation:
        return lambda session: auth_service.confirm_password_reset(
            session,
            email=user.email,
            code=RESET_CODE,
            new_password=new_password,
        )

    @staticmethod
    def _refresh_operation(refresh_token: str) -> AuthOperation:
        return lambda session: auth_service.refresh_session(
            session,
            refresh_token=refresh_token,
        )

    @staticmethod
    def _login_operation(user: AppUser) -> AuthOperation:
        return lambda session: auth_service.login_password_user(
            session,
            email=user.email,
            password=OLD_PASSWORD,
        )

    async def test_reset_queued_before_refresh_rejects_the_pre_reset_session(self) -> None:
        user = await self._create_user_with_reset_code()
        tokens = await self._login(user.email, OLD_PASSWORD)
        await self._assert_access_token_accepted(tokens.access_token)

        results, order = await self._run_queued(
            user.id,
            self._reset_operation(user),
            self._refresh_operation(tokens.refresh_token),
        )
        reset_result, refresh_result = results

        self.assertEqual(order, [0, 1])
        self.assertNotIsInstance(reset_result, BaseException)
        self.assertIsInstance(refresh_result, HTTPException)
        self.assertEqual(refresh_result.status_code, 401)
        await self._assert_reset_applied(user.id, new_password=NEW_PASSWORD)
        await self._assert_credentials_rejected(
            tokens.access_token,
            tokens.refresh_token,
        )

    async def test_refresh_queued_before_reset_is_revoked_by_reset(self) -> None:
        user = await self._create_user_with_reset_code()
        tokens = await self._login(user.email, OLD_PASSWORD)
        await self._assert_access_token_accepted(tokens.access_token)

        results, order = await self._run_queued(
            user.id,
            self._refresh_operation(tokens.refresh_token),
            self._reset_operation(user),
        )
        refresh_result, reset_result = results

        self.assertEqual(order, [0, 1])
        self.assertNotIsInstance(refresh_result, BaseException)
        self.assertNotIsInstance(reset_result, BaseException)
        await self._assert_reset_applied(user.id, new_password=NEW_PASSWORD)
        await self._assert_credentials_rejected(
            tokens.access_token,
            tokens.refresh_token,
        )
        await self._assert_credentials_rejected(
            refresh_result.access_token,
            refresh_result.refresh_token,
        )

    async def test_reset_queued_before_old_password_login_leaves_no_session(self) -> None:
        user = await self._create_user_with_reset_code()

        results, order = await self._run_queued(
            user.id,
            self._reset_operation(user),
            self._login_operation(user),
        )
        reset_result, login_result = results

        self.assertEqual(order, [0, 1])
        self.assertNotIsInstance(reset_result, BaseException)
        self.assertIsInstance(login_result, HTTPException)
        self.assertEqual(login_result.status_code, 401)
        await self._assert_reset_applied(user.id, new_password=NEW_PASSWORD)

    async def test_old_password_login_queued_before_reset_is_revoked_by_reset(self) -> None:
        user = await self._create_user_with_reset_code()

        results, order = await self._run_queued(
            user.id,
            self._login_operation(user),
            self._reset_operation(user),
        )
        login_result, reset_result = results

        self.assertEqual(order, [0, 1])
        self.assertNotIsInstance(login_result, BaseException)
        self.assertNotIsInstance(reset_result, BaseException)
        await self._assert_reset_applied(user.id, new_password=NEW_PASSWORD)
        await self._assert_credentials_rejected(
            login_result.access_token,
            login_result.refresh_token,
        )

    async def test_concurrent_reset_confirmations_cannot_reuse_code(self) -> None:
        user = await self._create_user_with_reset_code()
        tokens = await self._login(user.email, OLD_PASSWORD)
        await self._assert_access_token_accepted(tokens.access_token)

        results, order = await self._run_queued(
            user.id,
            self._reset_operation(user, NEW_PASSWORD),
            self._reset_operation(user, ALTERNATE_NEW_PASSWORD),
        )
        first_result, second_result = results

        self.assertEqual(order, [0, 1])
        self.assertNotIsInstance(first_result, BaseException)
        self.assertIsInstance(second_result, HTTPException)
        self.assertEqual(second_result.status_code, 400)
        self.assertEqual(
            second_result.detail,
            "Invalid or expired password reset code",
        )
        password_hash, token_version = await self._user_state(user.id)
        self.assertEqual(token_version, 1)
        self.assertTrue(verify_password(NEW_PASSWORD, password_hash))
        self.assertEqual(await self._active_session_count(user.id), 0)
        await self._assert_credentials_rejected(
            tokens.access_token,
            tokens.refresh_token,
        )


class AuthRefreshProbeTests(_AuthHarness, unittest.IsolatedAsyncioTestCase):
    async def test_known_revoked_or_expired_refresh_token_does_not_lock_account(self) -> None:
        user = await self._create_user()
        tokens = await self._login(user.email, OLD_PASSWORD)
        async with AsyncSessionLocal() as session:
            await auth_service.logout_session(
                session,
                refresh_token=tokens.refresh_token,
            )
        expired_token = create_refresh_token()
        now = datetime.now(UTC)
        async with AsyncSessionLocal() as session:
            async with session.begin():
                session.add(
                    AuthSession(
                        user_id=user.id,
                        refresh_token_hash=hash_token(expired_token),
                        created_at=now - timedelta(hours=2),
                        updated_at=now - timedelta(hours=2),
                        expires_at=now - timedelta(hours=1),
                    ),
                )

        for refresh_token in (tokens.refresh_token, expired_token):
            session = AsyncSessionLocal()
            try:
                pid = await _backend_pid(session)
                async with _account_lock_gate(user.id) as gate:
                    with self.assertRaises(HTTPException) as raised:
                        await asyncio.wait_for(
                            auth_service.refresh_session(
                                session,
                                refresh_token=refresh_token,
                            ),
                            timeout=OPERATION_TIMEOUT_SECONDS,
                        )
                    self.assertEqual(raised.exception.status_code, 401)
                    holds_account_lock = await gate.scalar(
                        text(
                            "SELECT EXISTS ("
                            "SELECT 1 FROM pg_locks "
                            "WHERE pid = :pid "
                            "AND relation = to_regclass('app_users')::oid "
                            "AND granted"
                            ")",
                        ),
                        {"pid": pid},
                    )
                self.assertFalse(holds_account_lock)
            finally:
                await _release(session)


class AuthCredentialExpiryUnderLockTests(
    _AuthHarness,
    unittest.IsolatedAsyncioTestCase,
):
    async def _run_blocked_until_expired(
        self,
        user_id: UUID,
        operation: AuthOperation,
        expire: Callable[[], Coroutine[Any, Any, datetime]],
    ) -> Any:
        """Run the operation behind the account lock; expire its credential while it waits."""
        session = AsyncSessionLocal()
        task: asyncio.Task[Any] | None = None
        try:
            async with _account_lock_gate(user_id) as gate:
                pid = await _backend_pid(session)
                task = asyncio.create_task(operation(session))
                try:
                    await _wait_until_blocked(gate, pid)
                    expires_at = await expire()
                    await _wait_until_moment_passed(expires_at)
                except BaseException:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                    raise
            try:
                return await asyncio.wait_for(task, timeout=OPERATION_TIMEOUT_SECONDS)
            except asyncio.TimeoutError:
                raise
            except Exception as exc:  # the operation's own rejection is the result
                return exc
        finally:
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            await _release(session)

    async def test_reset_code_expiring_during_lock_wait_is_rejected(self) -> None:
        user = await self._create_user()
        code_id = await self._add_email_code(PasswordResetCode, user.id, RESET_CODE)
        tokens = await self._login(user.email, OLD_PASSWORD)
        before = await self._user_state(user.id)

        result = await self._run_blocked_until_expired(
            user.id,
            lambda session: auth_service.confirm_password_reset(
                session,
                email=user.email,
                code=RESET_CODE,
                new_password=NEW_PASSWORD,
            ),
            lambda: self._expire_soon(PasswordResetCode, code_id),
        )

        self.assertIsInstance(result, HTTPException)
        self.assertEqual(result.status_code, 400)
        self.assertEqual(result.detail, "Invalid or expired password reset code")
        self.assertEqual(await self._user_state(user.id), before)
        self.assertEqual(await self._active_session_count(user.id), 1)
        await self._assert_access_token_accepted(tokens.access_token)

    async def test_email_verification_code_expiring_during_lock_wait_is_rejected(self) -> None:
        user = await self._create_user(email_verified=False)
        code_id = await self._add_email_code(
            AuthEmailVerificationCode,
            user.id,
            RESET_CODE,
        )

        result = await self._run_blocked_until_expired(
            user.id,
            lambda session: auth_service.confirm_email_verification(
                session,
                email=user.email,
                code=RESET_CODE,
            ),
            lambda: self._expire_soon(AuthEmailVerificationCode, code_id),
        )

        self.assertIsInstance(result, HTTPException)
        self.assertEqual(result.status_code, 400)
        self.assertEqual(result.detail, "Invalid or expired email verification code")
        async with AsyncSessionLocal() as session:
            stored = await session.get(AppUser, user.id)
        assert stored is not None
        self.assertIsNone(stored.email_verified_at)

    async def test_emailed_set_password_code_expiring_during_lock_wait_is_rejected(self) -> None:
        user = await self._create_user(with_password=False)
        code_id = await self._add_email_code(AuthSetPasswordCode, user.id, RESET_CODE)

        result = await self._run_blocked_until_expired(
            user.id,
            lambda session: auth_service.confirm_set_password(
                session,
                email=user.email,
                code=RESET_CODE,
                new_password=NEW_PASSWORD,
            ),
            lambda: self._expire_soon(AuthSetPasswordCode, code_id),
        )

        self.assertIsInstance(result, HTTPException)
        self.assertEqual(result.status_code, 400)
        self.assertEqual(result.detail, "Invalid or expired set-password code")
        async with AsyncSessionLocal() as session:
            stored = await session.get(AppUser, user.id)
        assert stored is not None
        self.assertIsNone(stored.password_hash)
        self.assertEqual(stored.claim_state, "unclaimed")

    async def test_direct_set_password_handoff_expiring_during_lock_wait_is_rejected(self) -> None:
        user = await self._create_user(with_password=False)
        handoff_code = f"opaque-handoff-{uuid4().hex}"
        code_id = await self._add_handoff_code(user.id, handoff_code)

        result = await self._run_blocked_until_expired(
            user.id,
            lambda session: auth_service.confirm_set_password(
                session,
                code=handoff_code,
                new_password=NEW_PASSWORD,
            ),
            lambda: self._expire_soon(AuthSetPasswordCode, code_id),
        )

        self.assertIsInstance(result, HTTPException)
        self.assertEqual(result.status_code, 400)
        self.assertEqual(result.detail, "Invalid or expired set-password code")
        async with AsyncSessionLocal() as session:
            stored = await session.get(AppUser, user.id)
        assert stored is not None
        self.assertIsNone(stored.password_hash)
        self.assertEqual(stored.claim_state, "unclaimed")

    async def test_refresh_session_expiring_during_lock_wait_is_rejected(self) -> None:
        user = await self._create_user()
        tokens = await self._login(user.email, OLD_PASSWORD)
        async with AsyncSessionLocal() as session:
            session_id = await session.scalar(
                select(AuthSession.id).where(
                    AuthSession.refresh_token_hash == hash_token(tokens.refresh_token),
                ),
            )
        assert session_id is not None

        result = await self._run_blocked_until_expired(
            user.id,
            lambda session: auth_service.refresh_session(
                session,
                refresh_token=tokens.refresh_token,
            ),
            lambda: self._expire_soon(AuthSession, session_id),
        )

        self.assertIsInstance(result, HTTPException)
        self.assertEqual(result.status_code, 401)
        self.assertEqual(await self._session_count(user.id), 1)
        async with AsyncSessionLocal() as session:
            stored_session = await session.get(AuthSession, session_id)
        assert stored_session is not None
        self.assertIsNone(stored_session.revoked_at)


if __name__ == "__main__":
    unittest.main()
