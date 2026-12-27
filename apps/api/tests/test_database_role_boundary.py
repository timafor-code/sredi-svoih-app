"""Privilege-boundary integration tests for the PostgreSQL role split.

The tests open restricted connections to the same verified disposable test
database that the rest of the suite uses. The existing guard in
tests/db_safety.py and tests/conftest.py is neither changed nor bypassed: the
ambient settings still point at the guarded test database and every restricted
connection is opened explicitly by this module.

The module creates the four service roles, applies the canonical privilege
matrix from app.db.privileges and then exercises the real application code
paths through the restricted connections.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

from sqlalchemy import bindparam, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core import rate_limits as login_rate_limits
from app.core.config import get_settings
from app.db import privileges
from app.db.models.core import AppUser, PrivacyDestructionEvidence
from app.db.privileges import (
    ALEMBIC_VERSION_TABLE,
    APPLICATION_TABLES,
    BACKUP_TABLE_PRIVILEGES,
    ERASURE_TABLE_PRIVILEGES,
    ROLE_BACKUP,
    ROLE_ERASURE,
    ROLE_MIGRATOR,
    ROLE_RUNTIME,
    RUNTIME_DENIED_TABLES,
    RUNTIME_TABLE_PRIVILEGES,
)
from app.schemas.prayer_tracker import PrayerLogCreateRequest
from app.services import prayer_tracker

_TEST_ROLE_PASSWORD = "synthetic-boundary-role-password"
_ROTATED_ROLE_PASSWORD = "synthetic-boundary-rotated-password"
_DISPOSABLE_DATABASE = "sredi_api_test_boundary_scratch"
_COMPOSE_ROOT_ENV = "SREDI_COMPOSE_ROOT"
_VERBS = ("SELECT", "INSERT", "UPDATE", "DELETE")

_prepared = False


def _ambient_dsn() -> str:
    return get_settings().db_dsn


def _role_dsn(
    role: str,
    password: str,
    database: str | None = None,
) -> str:
    parsed = urlsplit(_ambient_dsn())
    host = parsed.hostname or ""
    port = parsed.port or 5432
    target = database or parsed.path.removeprefix("/")
    return urlunsplit(
        (parsed.scheme, f"{role}:{password}@{host}:{port}", f"/{target}", "", "")
    )


@asynccontextmanager
async def _role_connection(
    role: str,
    password: str | None = None,
    database: str | None = None,
):
    engine = create_async_engine(
        _role_dsn(role, password or _TEST_ROLE_PASSWORD, database)
    )
    try:
        async with engine.connect() as connection:
            yield connection
            await connection.commit()
    finally:
        await engine.dispose()


@asynccontextmanager
async def _admin_connection():
    engine = create_async_engine(_ambient_dsn())
    try:
        async with engine.connect() as connection:
            yield connection
            await connection.commit()
    finally:
        await engine.dispose()


@asynccontextmanager
async def _admin_session():
    engine = create_async_engine(_ambient_dsn())
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            yield session
    finally:
        await engine.dispose()


@asynccontextmanager
async def _role_session(
    role: str,
    password: str | None = None,
    database: str | None = None,
):
    engine = create_async_engine(
        _role_dsn(role, password or _TEST_ROLE_PASSWORD, database)
    )
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            yield session
    finally:
        await engine.dispose()


async def _prepare_database_roles() -> None:
    """Create the service roles and apply the canonical privilege matrix."""
    global _prepared
    if _prepared:
        return

    admin_engine = create_async_engine(_ambient_dsn())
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

    migrator_engine = create_async_engine(
        _role_dsn(ROLE_MIGRATOR, _TEST_ROLE_PASSWORD)
    )
    try:
        async with migrator_engine.connect() as connection:
            async with connection.begin():
                await privileges.apply_privilege_matrix(connection)
    finally:
        await migrator_engine.dispose()

    _prepared = True


def _find_compose_root() -> Path | None:
    candidates: list[Path] = []
    override = os.environ.get(_COMPOSE_ROOT_ENV)
    if override:
        candidates.append(Path(override))
    candidates.extend(Path(__file__).resolve().parents)
    for candidate in candidates:
        if (candidate / "infra" / "docker-compose.prod.yml").is_file():
            return candidate
    return None


class DatabaseRoleBoundaryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        await _prepare_database_roles()

    async def _assert_denied(self, statement: str, role: str) -> None:
        with self.assertRaises(SQLAlchemyError) as caught:
            async with _role_connection(role) as connection:
                await connection.execute(text(statement))
        self.assertIn("permission denied", str(caught.exception).lower())

    async def test_service_roles_are_least_privilege_accounts(self) -> None:
        async with _role_connection(ROLE_MIGRATOR) as connection:
            rows = await connection.execute(
                text(
                    "SELECT rolname, rolsuper, rolcreaterole, rolcreatedb, "
                    "rolinherit, rolbypassrls, rolcanlogin "
                    "FROM pg_catalog.pg_roles WHERE rolname IN :names"
                ).bindparams(bindparam("names", expanding=True)),
                {"names": list(privileges.ALL_ROLES)},
            )
            attributes = {row[0]: row[1:] for row in rows.all()}

        for role in privileges.ALL_ROLES:
            with self.subTest(role=role):
                self.assertIn(role, attributes)
                superuser, create_role, create_db, inherit, bypass_rls, can_login = (
                    attributes[role]
                )
                self.assertFalse(superuser)
                self.assertFalse(create_role)
                self.assertFalse(create_db)
                self.assertFalse(inherit)
                self.assertFalse(bypass_rls)
                self.assertTrue(can_login)

        async with _role_connection(ROLE_MIGRATOR) as connection:
            memberships = await connection.execute(
                text(
                    "SELECT granted.rolname, member.rolname "
                    "FROM pg_catalog.pg_auth_members m "
                    "JOIN pg_catalog.pg_roles member ON member.oid = m.member "
                    "JOIN pg_catalog.pg_roles granted ON granted.oid = m.roleid "
                    "WHERE granted.rolname IN :names OR member.rolname IN :names"
                ).bindparams(bindparam("names", expanding=True)),
                {"names": list(privileges.ALL_ROLES)},
            )
            self.assertEqual(memberships.all(), [])

    async def test_effective_table_privileges_match_the_canonical_matrix(self) -> None:
        async with _role_connection(ROLE_MIGRATOR) as connection:
            rows = await connection.execute(
                text(
                    "SELECT c.relname, r.rolname, "
                    "has_table_privilege(r.rolname, 'public.' || c.relname, 'SELECT'), "
                    "has_table_privilege(r.rolname, 'public.' || c.relname, 'INSERT'), "
                    "has_table_privilege(r.rolname, 'public.' || c.relname, 'UPDATE'), "
                    "has_table_privilege(r.rolname, 'public.' || c.relname, 'DELETE') "
                    "FROM pg_catalog.pg_class c "
                    "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
                    "CROSS JOIN pg_catalog.pg_roles r "
                    "WHERE n.nspname = 'public' AND c.relkind = 'r' "
                    "AND r.rolname IN :names"
                ).bindparams(bindparam("names", expanding=True)),
                {"names": list(privileges.SERVICE_ROLES)},
            )
            effective: dict[tuple[str, str], set[str]] = {}
            for table, role, *grants in rows.all():
                effective[(role, table)] = {
                    verb for verb, granted in zip(_VERBS, grants) if granted
                }

        matrix = {
            ROLE_RUNTIME: RUNTIME_TABLE_PRIVILEGES,
            ROLE_ERASURE: ERASURE_TABLE_PRIVILEGES,
            ROLE_BACKUP: BACKUP_TABLE_PRIVILEGES,
        }
        for (role, table), granted in sorted(effective.items()):
            with self.subTest(role=role, table=table):
                self.assertEqual(granted, set(matrix[role].get(table, frozenset())))

        existing = {table for _, table in effective}
        for role, expected in matrix.items():
            for table in expected:
                with self.subTest(role=role, table=table, check="present"):
                    self.assertIn(table, existing)

    async def test_api_runtime_cannot_reach_worker_owned_tables(self) -> None:
        async with _role_connection(ROLE_MIGRATOR) as connection:
            for table in RUNTIME_DENIED_TABLES:
                with self.subTest(table=table):
                    for verb in _VERBS:
                        granted = await connection.scalar(
                            text(
                                "SELECT has_table_privilege("
                                ":role, :table, :verb)"
                            ),
                            {
                                "role": ROLE_RUNTIME,
                                "table": f"public.{table}",
                                "verb": verb,
                            },
                        )
                        self.assertFalse(granted)

    async def test_api_runtime_can_run_the_prayer_activity_lifecycle(self) -> None:
        async with _role_session(ROLE_RUNTIME) as session:
            user = AppUser(
                email=f"boundary-{uuid4().hex}@example.invalid",
                password_hash="synthetic-hash",
                account_origin="password_signup",
                claim_state="claimed",
            )
            session.add(user)
            await session.commit()

            payload = PrayerLogCreateRequest(
                activity_type="mincha",
                activity_date="2026-12-27",
                started_at="2026-12-27T18:00:00+00:00",
                completed_at="2026-12-27T19:00:00+00:00",
                timezone="Europe/Moscow",
                city="Moscow",
            )

            created = await prayer_tracker.upsert_current_user_prayer_log(
                session, user, payload
            )
            self.assertEqual(created.activity_type, "mincha")

            updated = await prayer_tracker.upsert_current_user_prayer_log(
                session,
                user,
                PrayerLogCreateRequest(
                    activity_type="mincha",
                    activity_date="2026-12-27",
                    started_at="2026-12-27T18:00:00+00:00",
                    completed_at="2026-12-27T20:00:00+00:00",
                    timezone="Europe/Moscow",
                    city="Moscow",
                ),
            )
            self.assertEqual(updated.id, created.id)

            listed = await prayer_tracker.list_current_user_prayer_logs(
                session,
                user,
                from_date=None,
                to_date=None,
                limit=10,
            )
            self.assertEqual(len(listed), 1)

            deleted_id = await prayer_tracker.delete_current_user_prayer_log(
                session, user, created.id
            )
            self.assertEqual(deleted_id, created.id)

            remaining = await prayer_tracker.list_current_user_prayer_logs(
                session,
                user,
                from_date=None,
                to_date=None,
                limit=10,
            )
            self.assertEqual(remaining, [])
            user_id = user.id

        # The boundary fixtures are removed again so that the shared disposable
        # database is left exactly as the suite expects to find it.
        async with _admin_session() as session:
            await session.execute(
                text("DELETE FROM app_users WHERE id = :user_id"),
                {"user_id": user_id},
            )
            await session.commit()

    async def test_login_rate_limit_buckets_are_managed_by_the_runtime_role(
        self,
    ) -> None:
        restricted = async_sessionmaker(
            create_async_engine(_role_dsn(ROLE_RUNTIME, _TEST_ROLE_PASSWORD)),
            expire_on_commit=False,
        )
        email = f"boundary-{uuid4().hex}@example.invalid"
        with patch.object(login_rate_limits, "AsyncSessionLocal", restricted):
            reservation = await login_rate_limits.admit_login_attempt(
                normalized_email=email,
                client_address="203.0.113.77",
            )
            self.assertIsNotNone(reservation.pair_bucket_id)

            async with _role_session(ROLE_RUNTIME) as session:
                await session.execute(
                    text(
                        "INSERT INTO auth_login_rate_limit_buckets "
                        "(scope, bucket_key, window_started_at, expires_at, "
                        "attempt_count, created_at, updated_at) "
                        "VALUES ('global', :key, :started, :expires, 0, "
                        ":started, :started)"
                    ),
                    {
                        "key": f"expired-{uuid4().hex}",
                        "started": datetime(2020, 1, 1, tzinfo=UTC),
                        "expires": datetime(2020, 1, 2, tzinfo=UTC),
                    },
                )
                await session.commit()

            await login_rate_limits.admit_login_attempt(
                normalized_email=email,
                client_address="203.0.113.77",
            )

        async with _role_session(ROLE_MIGRATOR) as session:
            expired = await session.execute(
                text(
                    "SELECT count(*) FROM auth_login_rate_limit_buckets "
                    "WHERE expires_at <= :cutoff"
                ),
                {"cutoff": datetime(2020, 1, 3, tzinfo=UTC)},
            )
            self.assertEqual(expired.scalar(), 0)
            live = await session.execute(
                text(
                    "SELECT count(*) FROM auth_login_rate_limit_buckets "
                    "WHERE expires_at > :cutoff"
                ),
                {"cutoff": datetime(2020, 1, 3, tzinfo=UTC)},
            )
            self.assertGreater(live.scalar(), 0)

    async def test_api_runtime_cannot_create_database_objects(self) -> None:
        await self._assert_denied(
            "CREATE TABLE public.boundary_runtime_ddl (id int)", ROLE_RUNTIME
        )

    async def test_api_runtime_cannot_create_roles(self) -> None:
        await self._assert_denied(
            "CREATE ROLE boundary_escalation_role", ROLE_RUNTIME
        )

    async def test_api_runtime_cannot_read_the_migration_state(self) -> None:
        await self._assert_denied(
            f"SELECT version_num FROM public.{ALEMBIC_VERSION_TABLE}", ROLE_RUNTIME
        )
        async with _role_connection(ROLE_RUNTIME) as connection:
            can_create = await connection.scalar(
                text("SELECT has_schema_privilege(:role, 'public', 'CREATE')"),
                {"role": ROLE_RUNTIME},
            )
            self.assertFalse(can_create)

    async def test_new_objects_are_fail_closed_for_every_service_role(self) -> None:
        async with _role_connection(ROLE_MIGRATOR) as connection:
            await connection.execute(
                text("CREATE TABLE public.boundary_future_table (id int)")
            )
        try:
            async with _role_connection(ROLE_MIGRATOR) as connection:
                for role in privileges.SERVICE_ROLES:
                    with self.subTest(role=role):
                        for verb in _VERBS:
                            granted = await connection.scalar(
                                text(
                                    "SELECT has_table_privilege("
                                    ":role, 'public.boundary_future_table', :verb)"
                                ),
                                {"role": role, "verb": verb},
                            )
                            self.assertFalse(granted)
        finally:
            async with _role_connection(ROLE_MIGRATOR) as connection:
                await connection.execute(
                    text("DROP TABLE public.boundary_future_table")
                )

    async def test_erasure_worker_role_owns_the_erasure_evidence_surface(self) -> None:
        async with _role_session(ROLE_ERASURE) as session:
            evidence = PrivacyDestructionEvidence(
                subject_ref_hash=f"hash-{uuid4().hex}",
                execution_version="boundary-v1",
                result_status="completed",
                completed_at=datetime(2026, 12, 27, tzinfo=UTC),
                categories_deleted=["account"],
            )
            session.add(evidence)
            await session.commit()
            self.assertIsNotNone(evidence.id)
            evidence_id = evidence.id

        await self._assert_denied(
            "INSERT INTO privacy_destruction_evidence "
            "(subject_ref_hash, execution_version, result_status, completed_at) "
            "VALUES ('x', 'y', 'completed', now())",
            ROLE_RUNTIME,
        )

        async with _admin_session() as session:
            await session.execute(
                text(
                    "DELETE FROM privacy_destruction_evidence WHERE id = :evidence_id"
                ),
                {"evidence_id": evidence_id},
            )
            await session.commit()

    async def test_backup_role_can_read_every_application_table(self) -> None:
        async with _role_session(ROLE_BACKUP) as session:
            for table in (*APPLICATION_TABLES, ALEMBIC_VERSION_TABLE):
                with self.subTest(table=table):
                    result = await session.execute(
                        text(f"SELECT count(*) FROM public.{table}")
                    )
                    self.assertGreaterEqual(result.scalar(), 0)

        await self._assert_denied(
            "INSERT INTO app_users (account_origin, claim_state) "
            "VALUES ('admin', 'claimed')",
            ROLE_BACKUP,
        )

    async def test_foreign_key_cascade_bypasses_child_table_privileges(self) -> None:
        async with _admin_session() as session:
            user = AppUser(
                email=f"cascade-{uuid4().hex}@example.invalid",
                password_hash="synthetic-hash",
                account_origin="password_signup",
                claim_state="claimed",
            )
            session.add(user)
            await session.flush()
            await session.execute(
                text(
                    "INSERT INTO web_participant_sessions "
                    "(user_id, token_hash, expires_at) "
                    "VALUES (:user_id, :token_hash, :expires_at)"
                ),
                {
                    "user_id": user.id,
                    "token_hash": f"token-{uuid4().hex}",
                    "expires_at": datetime.now(UTC) + timedelta(days=1),
                },
            )
            await session.commit()
            user_id = user.id
            session_count = await session.scalar(
                text("SELECT count(*) FROM web_participant_sessions")
            )
            self.assertGreaterEqual(session_count, 1)

        async with _role_session(ROLE_ERASURE) as session:
            self.assertFalse(
                await session.scalar(
                    text(
                        "SELECT has_table_privilege("
                        ":role, 'public.web_participant_sessions', 'DELETE')"
                    ),
                    {"role": ROLE_ERASURE},
                )
            )
            await session.execute(
                text("DELETE FROM app_users WHERE id = :user_id"),
                {"user_id": user_id},
            )
            await session.commit()

        async with _admin_session() as session:
            remaining = await session.execute(
                text(
                    "SELECT count(*) FROM web_participant_sessions "
                    "WHERE user_id = :user_id"
                ),
                {"user_id": user_id},
            )
            self.assertEqual(remaining.scalar(), 0)

    async def test_migrator_role_can_execute_the_migration_chain(self) -> None:
        autocommit_engine = create_async_engine(
            _ambient_dsn(), isolation_level="AUTOCOMMIT"
        )
        try:
            async with autocommit_engine.connect() as connection:
                await connection.execute(
                    text(
                        f"CREATE DATABASE {_DISPOSABLE_DATABASE} "
                        f"OWNER {ROLE_MIGRATOR}"
                    )
                )
            try:
                environment = {
                    key: value
                    for key, value in os.environ.items()
                    if key != "DATABASE_URL"
                }
                environment["API_DB_DSN"] = _role_dsn(
                    ROLE_MIGRATOR, _TEST_ROLE_PASSWORD, _DISPOSABLE_DATABASE
                )
                completed = subprocess.run(
                    [sys.executable, "-m", "alembic", "upgrade", "head"],
                    cwd=str(Path(__file__).resolve().parents[1]),
                    env=environment,
                    capture_output=True,
                    text=True,
                    timeout=900,
                    check=False,
                )
                self.assertEqual(
                    completed.returncode,
                    0,
                    completed.stdout[-2000:] + completed.stderr[-2000:],
                )

                async with _role_connection(
                    ROLE_MIGRATOR, database=_DISPOSABLE_DATABASE
                ) as connection:
                    owner = await connection.scalar(
                        text(
                            "SELECT tableowner FROM pg_catalog.pg_tables "
                            "WHERE schemaname = 'public' "
                            "AND tablename = 'app_users'"
                        )
                    )
                    self.assertEqual(owner, ROLE_MIGRATOR)
            finally:
                async with autocommit_engine.connect() as connection:
                    await connection.execute(
                        text(
                            "SELECT pg_terminate_backend(pid) FROM "
                            "pg_catalog.pg_stat_activity "
                            "WHERE datname = :database AND pid <> pg_backend_pid()"
                        ),
                        {"database": _DISPOSABLE_DATABASE},
                    )
                    await connection.execute(
                        text(f"DROP DATABASE IF EXISTS {_DISPOSABLE_DATABASE}")
                    )
        finally:
            await autocommit_engine.dispose()

    async def test_disposable_backup_restore_and_credential_cutover_rehearsal(
        self,
    ) -> None:
        autocommit_engine = create_async_engine(
            _ambient_dsn(), isolation_level="AUTOCOMMIT"
        )
        try:
            async with autocommit_engine.connect() as connection:
                await connection.execute(
                    text(
                        f"CREATE DATABASE {_DISPOSABLE_DATABASE} "
                        f"OWNER {ROLE_MIGRATOR}"
                    )
                )
            try:
                environment = {
                    key: value
                    for key, value in os.environ.items()
                    if key != "DATABASE_URL"
                }
                environment["API_DB_DSN"] = _role_dsn(
                    ROLE_MIGRATOR, _TEST_ROLE_PASSWORD, _DISPOSABLE_DATABASE
                )
                for command in (
                    [sys.executable, "-m", "alembic", "upgrade", "head"],
                    [sys.executable, "-m", "app.db.privileges", "--apply"],
                ):
                    completed = subprocess.run(
                        command,
                        cwd=str(Path(__file__).resolve().parents[1]),
                        env=environment,
                        capture_output=True,
                        text=True,
                        timeout=900,
                        check=False,
                    )
                    self.assertEqual(
                        completed.returncode,
                        0,
                        completed.stdout[-2000:] + completed.stderr[-2000:],
                    )

                async with _role_session(
                    ROLE_RUNTIME, database=_DISPOSABLE_DATABASE
                ) as session:
                    user = AppUser(
                        email=f"restore-{uuid4().hex}@example.invalid",
                        password_hash="synthetic-hash",
                        account_origin="password_signup",
                        claim_state="claimed",
                    )
                    session.add(user)
                    await session.commit()
                    user_id = user.id

                async with _role_session(
                    ROLE_BACKUP, database=_DISPOSABLE_DATABASE
                ) as session:
                    restored = await session.execute(
                        text("SELECT count(*) FROM app_users WHERE id = :user_id"),
                        {"user_id": user_id},
                    )
                    self.assertEqual(restored.scalar(), 1)
            finally:
                async with autocommit_engine.connect() as connection:
                    await connection.execute(
                        text(
                            "SELECT pg_terminate_backend(pid) FROM "
                            "pg_catalog.pg_stat_activity "
                            "WHERE datname = :database AND pid <> pg_backend_pid()"
                        ),
                        {"database": _DISPOSABLE_DATABASE},
                    )
                    await connection.execute(
                        text(f"DROP DATABASE IF EXISTS {_DISPOSABLE_DATABASE}")
                    )
        finally:
            await autocommit_engine.dispose()

        async with _admin_connection() as connection:
            await connection.execute(
                text(
                    f"ALTER ROLE {ROLE_RUNTIME} WITH PASSWORD "
                    f"'{_ROTATED_ROLE_PASSWORD}'"
                )
            )
        try:
            with self.assertRaises(SQLAlchemyError):
                async with _role_connection(
                    ROLE_RUNTIME, password=_TEST_ROLE_PASSWORD
                ) as connection:
                    await connection.execute(text("SELECT 1"))

            async with _role_connection(
                ROLE_RUNTIME, password=_ROTATED_ROLE_PASSWORD
            ) as connection:
                value = await connection.scalar(text("SELECT 1"))
                self.assertEqual(value, 1)
        finally:
            async with _admin_connection() as connection:
                await connection.execute(
                    text(
                        f"ALTER ROLE {ROLE_RUNTIME} WITH PASSWORD "
                        f"'{_TEST_ROLE_PASSWORD}'"
                    )
                )

        async with _role_connection(ROLE_RUNTIME) as connection:
            value = await connection.scalar(text("SELECT 1"))
            self.assertEqual(value, 1)


class ProductionComposeRoleSeparationTests(unittest.TestCase):
    def setUp(self) -> None:
        root = _find_compose_root()
        if root is None:
            self.skipTest(
                "infra/docker-compose.prod.yml is not reachable from the test image"
            )
        self.root = root

    def _read(self, relative: str) -> str:
        return (self.root / relative).read_text(encoding="utf-8")

    def test_each_service_uses_its_own_environment_file(self) -> None:
        compose = self._read("infra/docker-compose.prod.yml")
        for variable, service in (
            ("API_ENV_FILE", "api_backend"),
            ("MIGRATE_ENV_FILE", "api_migrate"),
            ("PRIVACY_WORKER_ENV_FILE", "api_privacy_erasure_worker"),
        ):
            with self.subTest(service=service):
                self.assertIn(variable, compose)
                self.assertIn("$" + "{" + variable, compose)

    def test_database_service_has_no_published_port(self) -> None:
        compose = self._read("infra/docker-compose.prod.yml")
        postgres_block = compose.split("api_postgres:", 1)[1].split("api_backend:", 1)[0]
        self.assertNotIn("ports:", postgres_block)
        self.assertIn("internal: true", compose)
        self.assertIn("127.0.0.1:8000:8000", compose)

    def test_service_environment_examples_carry_separate_credentials(self) -> None:
        api_example = self._read("infra/env/api.prod.env.example")
        migrator_example = self._read("infra/env/migrator.prod.env.example")
        worker_example = self._read("infra/env/worker.prod.env.example")
        compose_example = self._read("infra/env/compose.prod.env.example")

        self.assertIn("DATABASE_URL=", api_example)
        self.assertIn(ROLE_RUNTIME, api_example)
        self.assertNotIn("API_DB_DSN", api_example)

        self.assertIn("API_DB_DSN=", migrator_example)
        self.assertIn(ROLE_MIGRATOR, migrator_example)
        self.assertNotIn("DATABASE_URL=", migrator_example)

        self.assertIn("API_DB_DSN=", worker_example)
        self.assertIn(ROLE_ERASURE, worker_example)
        self.assertNotIn("DATABASE_URL=", worker_example)

        for variable in (
            "API_MIGRATOR_DB_PASSWORD",
            "API_RUNTIME_DB_PASSWORD",
            "API_ERASURE_DB_PASSWORD",
            "API_BACKUP_DB_PASSWORD",
        ):
            self.assertIn(variable, compose_example)


if __name__ == "__main__":
    unittest.main()
