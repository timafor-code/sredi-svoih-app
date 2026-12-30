"""Privilege-boundary integration tests for the PostgreSQL role split.

The tests open restricted connections to the same verified disposable test
database that the rest of the suite uses. The existing guard in
tests/db_safety.py and tests/conftest.py is neither changed nor bypassed: the
ambient settings still point at the guarded test database and every restricted
connection is opened explicitly by this module.

The module creates the four service roles, applies the canonical privilege
matrix from app.db.privileges and then exercises the real application service
workflows through the restricted connections: admin member deletion, synced
contact deletion, event import, event publication with its audit entry, event
registration and the full privacy-erasure lifecycle with its completion
notification.
"""

from __future__ import annotations

from contextlib import asynccontextmanager, redirect_stderr, redirect_stdout
from datetime import UTC, datetime, timedelta
import io
import json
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
from app.db.models.core import (
    AppUser,
    Community,
    CommunityMembership,
    Event,
    EventCategory,
    EventOccurrence,
    EventPublicSlug,
    LegalAcceptance,
    PrayerActivityLog,
    PrivacyDestructionEvidence,
    Profile,
    SyncedContact,
)
from app.db.privileges import (
    ROLE_BACKUP,
    ROLE_ERASURE,
    ROLE_MIGRATOR,
    ROLE_RUNTIME,
)
from app.importer.parser import (
    ParsedImportItem,
    ParsedImportItemResult,
    ParsedWebsiteResult,
)
from app.schemas.admin_events import AdminEventWebRegistrationUpdateRequest
from app.schemas.admin_import import AdminImportRunCreateRequest
from app.schemas.admin_members import AdminMemberDeletionRequest
from app.schemas.prayer_tracker import PrayerLogCreateRequest
from app.schemas.registrations import RegisterEventRequest
from app.services import (
    admin_events,
    admin_import,
    admin_members,
    community_contacts,
    prayer_tracker,
    registrations,
)
from app.services.privacy_erasure_completion_notification import (
    deliver_privacy_erasure_completion_notification,
)
from app.services.privacy_erasure_worker import execute_privacy_erasure_request

_TEST_ROLE_PASSWORD = "synthetic-boundary-role-password"
_ROTATED_ROLE_PASSWORD = "synthetic-boundary-rotated-password"
_LEGACY_ROLE = "sredi_api_boundary_legacy"
_DISPOSABLE_DATABASE = "sredi_api_test_boundary_scratch"
_RESTORE_DATABASE = "sredi_api_test_boundary_restore"
_DUMP_FILE_NAME = "sredi_api_boundary_backup.dump"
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


def _admin_dsn(database: str | None = None) -> str:
    if database is None:
        return _ambient_dsn()
    parsed = urlsplit(_ambient_dsn())
    host = parsed.hostname or ""
    port = parsed.port or 5432
    return urlunsplit(
        (parsed.scheme, parsed.netloc, f"/{database}", "", "")
    )


@asynccontextmanager
async def _admin_connection(database: str | None = None):
    engine = create_async_engine(_admin_dsn(database))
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


async def _seed_community(session: AsyncSession, label: str) -> Community:
    community = Community(
        name=f"Boundary {label}",
        city="Moscow",
        slug=f"boundary-{label}-{uuid4().hex[:12]}",
    )
    session.add(community)
    await session.flush()
    return community


async def _seed_user(
    session: AsyncSession,
    *,
    email: str | None = None,
    status: str = "active",
) -> AppUser:
    user = AppUser(
        email=email or f"boundary-{uuid4().hex[:12]}@example.invalid",
        password_hash="synthetic-hash",
        account_origin="password_signup",
        claim_state="claimed",
        status=status,
    )
    session.add(user)
    await session.flush()
    return user


async def _seed_membership(
    session: AsyncSession,
    *,
    user_id: object,
    community_id: object,
    role: str = "member",
    status: str = "active",
) -> CommunityMembership:
    membership = CommunityMembership(
        user_id=user_id,
        community_id=community_id,
        role=role,
        status=status,
    )
    session.add(membership)
    await session.flush()
    return membership


async def _seed_profile(session: AsyncSession, user_id: object) -> Profile:
    profile = Profile(user_id=user_id)
    session.add(profile)
    await session.flush()
    return profile


async def _seed_account_consent(
    session: AsyncSession,
    *,
    user_id: object,
    now: datetime,
) -> None:
    document = await session.scalar(
        text(
            "SELECT id FROM legal_documents "
            "WHERE document_type = 'account_personal_data_consent' "
            "AND effective_at <= :now AND retired_at IS NULL"
        ),
        {"now": now},
    )
    if document is None:
        raise AssertionError("the account consent document must exist")
    session.add(
        LegalAcceptance(
            user_id=user_id,
            legal_document_id=document,
            accepted_at=now,
            acceptance_method="checkbox",
            source_channel="mobile",
            evidence_version="boundary-test-v1",
        )
    )
    await session.flush()


class _FakeAvatarStorage:
    async def delete_avatar(self, *, object_key: str) -> None:
        del object_key


class _FakeRegisterStorage:
    async def put_object_if_absent(self, key: str, body: bytes) -> bool:
        del key, body
        return True

    async def get_object(self, key: str) -> bytes | None:
        del key
        return None

    async def list_object_keys(self, prefix: str) -> list[str]:
        del prefix
        return []


async def _run_server_program(connection, command: str) -> None:
    """Run a database client program on the PostgreSQL server.

    The disposable test cluster is a local container, so the real backup
    client is executed server side and the artifact stays next to the server.
    """
    if "'" in command:
        raise AssertionError("a server program command must not contain quotes")
    await connection.execute(
        text(f"COPY (SELECT 1) TO PROGRAM '{command}'")
    )


async def _schema_fingerprint(connection) -> dict[str, list[tuple]]:
    rows = await connection.execute(
        text(
            "SELECT c.relname, a.attname, "
            "format_type(a.atttypid, a.atttypmod), a.attnotnull "
            "FROM pg_catalog.pg_class c "
            "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
            "JOIN pg_catalog.pg_attribute a ON a.attrelid = c.oid "
            "WHERE n.nspname = 'public' AND c.relkind = 'r' "
            "AND a.attnum > 0 AND NOT a.attisdropped "
            "ORDER BY c.relname, a.attnum"
        )
    )
    fingerprint: dict[str, list[tuple]] = {}
    for table, column, column_type, not_null in rows.all():
        fingerprint.setdefault(table, []).append(
            (column, column_type, bool(not_null))
        )
    return fingerprint


def _alembic_environment(dsn: str) -> dict[str, str]:
    environment = {
        key: value for key, value in os.environ.items() if key != "DATABASE_URL"
    }
    environment["API_DB_DSN"] = dsn
    return environment


def _run_alembic(arguments: list[str], dsn: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "alembic", *arguments],
        cwd=str(Path(__file__).resolve().parents[1]),
        env=_alembic_environment(dsn),
        capture_output=True,
        text=True,
        timeout=900,
        check=False,
    )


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
                    "rolinherit, rolbypassrls, rolreplication, rolcanlogin "
                    "FROM pg_catalog.pg_roles WHERE rolname IN :names"
                ).bindparams(bindparam("names", expanding=True)),
                {"names": list(privileges.ALL_ROLES)},
            )
            attributes = {row[0]: row[1:] for row in rows.all()}

        for role in privileges.ALL_ROLES:
            with self.subTest(role=role):
                self.assertIn(role, attributes)
                (
                    superuser,
                    create_role,
                    create_db,
                    inherit,
                    bypass_rls,
                    replication,
                    can_login,
                ) = attributes[role]
                self.assertFalse(superuser)
                self.assertFalse(create_role)
                self.assertFalse(create_db)
                self.assertFalse(inherit)
                self.assertFalse(bypass_rls)
                self.assertFalse(replication)
                self.assertTrue(can_login)

        async with _role_connection(ROLE_MIGRATOR) as connection:
            memberships = await connection.execute(
                text(
                    "SELECT member.rolname, granted.rolname "
                    "FROM pg_catalog.pg_auth_members m "
                    "JOIN pg_catalog.pg_roles member ON member.oid = m.member "
                    "JOIN pg_catalog.pg_roles granted ON granted.oid = m.roleid "
                    "WHERE member.rolname IN :names OR granted.rolname IN :names"
                ).bindparams(bindparam("names", expanding=True)),
                {"names": list(privileges.ALL_ROLES)},
            )
            self.assertEqual(memberships.all(), [])

            owned = await connection.execute(
                text(
                    "SELECT c.relname, pg_catalog.pg_get_userbyid(c.relowner) "
                    "FROM pg_catalog.pg_class c "
                    "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE n.nspname = 'public' AND c.relkind = 'r' "
                    "AND pg_catalog.pg_get_userbyid(c.relowner) <> :owner"
                ),
                {"owner": ROLE_MIGRATOR},
            )
            self.assertEqual(owned.all(), [])

    async def test_effective_table_privileges_match_the_canonical_matrix(self) -> None:
        async with _role_connection(ROLE_MIGRATOR) as connection:
            rows = await connection.execute(
                text(
                    "SELECT c.relname, r.rolname, "
                    "has_table_privilege(r.rolname, 'public.' || c.relname, 'SELECT'), "
                    "has_table_privilege(r.rolname, 'public.' || c.relname, 'INSERT'), "
                    "has_table_privilege(r.rolname, 'public.' || c.relname, 'UPDATE'), "
                    "has_table_privilege(r.rolname, 'public.' || c.relname, 'DELETE'), "
                    "has_table_privilege(r.rolname, 'public.' || c.relname, 'TRUNCATE'), "
                    "has_table_privilege(r.rolname, 'public.' || c.relname, 'REFERENCES'), "
                    "has_table_privilege(r.rolname, 'public.' || c.relname, 'TRIGGER') "
                    "FROM pg_catalog.pg_class c "
                    "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
                    "CROSS JOIN pg_catalog.pg_roles r "
                    "WHERE n.nspname = 'public' AND c.relkind = 'r' "
                    "AND r.rolname IN :names"
                ).bindparams(bindparam("names", expanding=True)),
                {"names": list(privileges.SERVICE_ROLES)},
            )
            effective: dict[tuple[str, str], set[str]] = {}
            forbidden: list[tuple[str, str]] = []
            for row in rows.all():
                table, role = row[0], row[1]
                granted = row[2:6]
                effective[(role, table)] = {
                    verb for verb, value in zip(_VERBS, granted) if value
                }
                extra = row[6:]
                if any(extra):
                    forbidden.append((role, table))

        self.assertEqual(forbidden, [])

        matrix = {
            ROLE_RUNTIME: privileges.RUNTIME_TABLE_PRIVILEGES,
            ROLE_ERASURE: privileges.ERASURE_TABLE_PRIVILEGES,
            ROLE_BACKUP: privileges.BACKUP_TABLE_PRIVILEGES,
        }
        for (role, table), granted in sorted(effective.items()):
            with self.subTest(role=role, table=table):
                self.assertEqual(
                    granted, set(matrix[role].get(table, frozenset()))
                )

        existing = {table for _, table in effective}
        for role, expected in matrix.items():
            for table in expected:
                with self.subTest(role=role, table=table, check="present"):
                    self.assertIn(table, existing)

    async def test_effective_column_privileges_match_the_canonical_matrix(
        self,
    ) -> None:
        async with _role_connection(ROLE_MIGRATOR) as connection:
            rows = await connection.execute(
                text(
                    "SELECT c.relname, a.attname, x.privilege_type, g.rolname "
                    "FROM pg_catalog.pg_attribute a "
                    "JOIN pg_catalog.pg_class c ON c.oid = a.attrelid "
                    "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
                    "CROSS JOIN LATERAL aclexplode(a.attacl) AS x "
                    "JOIN pg_catalog.pg_roles g ON g.oid = x.grantee "
                    "WHERE n.nspname = 'public' AND c.relkind = 'r' "
                    "AND a.attnum > 0 AND NOT a.attisdropped "
                    "AND g.rolname IN :names"
                ).bindparams(bindparam("names", expanding=True)),
                {"names": list(privileges.SERVICE_ROLES)},
            )
            granted: dict[tuple[str, str, str], set[str]] = {}
            for table, column, privilege, role in rows.all():
                granted.setdefault((role, table, column), set()).add(privilege)

        expected: dict[tuple[str, str, str], set[str]] = {}
        for role, matrix in privileges.COLUMN_PRIVILEGES_BY_ROLE.items():
            for table, columns in matrix.items():
                for column, verbs in columns.items():
                    expected[(role, table, column)] = set(verbs)

        self.assertEqual(granted, expected)

    async def test_api_runtime_cannot_reach_worker_owned_tables(self) -> None:
        async with _role_connection(ROLE_MIGRATOR) as connection:
            for table in privileges.RUNTIME_DENIED_TABLES:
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

        async with _admin_session() as session:
            await session.execute(
                text("DELETE FROM app_users WHERE id = :user_id"),
                {"user_id": user_id},
            )
            await session.commit()

    async def test_worker_cannot_read_private_prayer_activity_content(self) -> None:
        async with _admin_session() as session:
            user = await _seed_user(session)
            session.add(
                PrayerActivityLog(
                    user_id=user.id,
                    activity_type="mincha",
                    activity_date=datetime(2026, 12, 27).date(),
                    started_at=datetime(2026, 12, 27, 18, 0, tzinfo=UTC),
                    completed_at=datetime(2026, 12, 27, 19, 0, tzinfo=UTC),
                    timezone="Europe/Moscow",
                    hebrew_date={},
                    metadata_json={},
                )
            )
            await session.commit()
            user_id = user.id

        async with _role_session(ROLE_ERASURE) as session:
            with self.assertRaises(SQLAlchemyError):
                await session.execute(
                    text("SELECT activity_type FROM prayer_activity_logs")
                )
            await session.rollback()
            with self.assertRaises(SQLAlchemyError):
                await session.execute(
                    text("SELECT metadata_json FROM prayer_activity_logs")
                )
            await session.rollback()
            owner_only = await session.execute(
                text("SELECT user_id FROM prayer_activity_logs WHERE user_id = :id"),
                {"id": user_id},
            )
            self.assertEqual(owner_only.scalar(), user_id)

            await session.execute(
                text("DELETE FROM prayer_activity_logs WHERE user_id = :id"),
                {"id": user_id},
            )
            await session.commit()

        async with _admin_session() as session:
            remaining = await session.execute(
                text("SELECT count(*) FROM prayer_activity_logs WHERE user_id = :id"),
                {"id": user_id},
            )
            self.assertEqual(remaining.scalar(), 0)
            await session.execute(
                text("DELETE FROM app_users WHERE id = :id"),
                {"id": user_id},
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
            "SELECT version_num FROM public.alembic_version", ROLE_RUNTIME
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
            for table in (*privileges.APPLICATION_TABLES, "alembic_version"):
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

    async def test_the_inert_payment_ledger_is_denied_to_service_roles(self) -> None:
        """The ledger stays unreachable for the runtime and the erasure worker.

        The ledger is an inert schema in this rollout. Only the backup role
        may read it, so a logical backup still covers the financial history
        while no application runtime can write it.
        """
        ledger_tables = ("payment_attempts", "payment_refund_operations")
        for table in ledger_tables:
            with self.subTest(table=table):
                self.assertIn(table, privileges.APPLICATION_TABLES)
                self.assertIn(table, privileges.RUNTIME_DENIED_TABLES)
                self.assertNotIn(table, privileges.RUNTIME_TABLE_PRIVILEGES)
                self.assertNotIn(table, privileges.ERASURE_TABLE_PRIVILEGES)

        async with _role_connection(ROLE_MIGRATOR) as connection:
            for role in (ROLE_RUNTIME, ROLE_ERASURE):
                for table in ledger_tables:
                    for verb in _VERBS:
                        with self.subTest(role=role, table=table, verb=verb):
                            granted = await connection.scalar(
                                text(
                                    "SELECT has_table_privilege("
                                    ":role, :table, :verb)"
                                ),
                                {
                                    "role": role,
                                    "table": f"public.{table}",
                                    "verb": verb,
                                },
                            )
                            self.assertFalse(granted)

        await self._assert_denied(
            "SELECT * FROM public.payment_attempts",
            ROLE_RUNTIME,
        )
        await self._assert_denied(
            "SELECT * FROM public.payment_refund_operations",
            ROLE_ERASURE,
        )

        async with _role_session(ROLE_BACKUP) as session:
            for table in ledger_tables:
                with self.subTest(table=table):
                    result = await session.execute(
                        text(f"SELECT count(*) FROM public.{table}")
                    )
                    self.assertGreaterEqual(result.scalar(), 0)

    async def test_admin_member_deletion_runs_under_the_runtime_role(self) -> None:
        async with _admin_session() as session:
            community = await _seed_community(session, "deletion")
            actor = await _seed_user(session)
            await _seed_membership(
                session,
                user_id=actor.id,
                community_id=community.id,
                role="admin",
            )
            second_admin = await _seed_user(session)
            await _seed_membership(
                session,
                user_id=second_admin.id,
                community_id=community.id,
                role="admin",
            )
            target = await _seed_user(session)
            await _seed_membership(
                session,
                user_id=target.id,
                community_id=community.id,
            )
            await _seed_profile(session, target.id)
            await session.commit()
            actor_id = actor.id
            target_id = target.id
            community_id = community.id

        payload = AdminMemberDeletionRequest(
            community_id=community_id,
            confirmation="DELETE",
        )
        async with _role_session(ROLE_RUNTIME) as session:
            actor_row = await session.get(AppUser, actor_id)
            self.assertIsNotNone(actor_row)
            with patch(
                "app.services.admin_members.privacy_erasure_service."
                "notify_erasure_started"
            ):
                response = await admin_members.start_admin_member_deletion(
                    session,
                    actor_row,
                    target_id,
                    payload,
                )
            self.assertEqual(response.state, "deletion_pending")
            self.assertEqual(response.user_id, target_id)

        async with _admin_session() as session:
            target_row = await session.get(AppUser, target_id)
            self.assertEqual(target_row.status, "deletion_pending")
            await session.execute(
                text("DELETE FROM privacy_requests WHERE user_id = :user_id"),
                {"user_id": target_id},
            )
            await session.execute(
                text("DELETE FROM app_users WHERE id = :user_id"),
                {"user_id": target_id},
            )
            await session.commit()

    async def test_synced_contact_deletion_runs_under_the_runtime_role(self) -> None:
        async with _admin_session() as session:
            user = await _seed_user(session)
            contact = SyncedContact(
                user_id=user.id,
                name="Boundary contact",
                phone_hash=f"hash-{uuid4().hex}",
            )
            session.add(contact)
            await session.commit()
            user_id = user.id
            contact_id = contact.id

        async with _role_session(ROLE_RUNTIME) as session:
            user_row = await session.get(AppUser, user_id)
            self.assertIsNotNone(user_row)
            deleted = await community_contacts.delete_current_user_synced_contact(
                session,
                user_row,
                contact_id,
            )
            self.assertEqual(deleted, contact_id)

        async with _admin_session() as session:
            remaining = await session.execute(
                text("SELECT count(*) FROM synced_contacts WHERE id = :id"),
                {"id": contact_id},
            )
            self.assertEqual(remaining.scalar(), 0)
            await session.execute(
                text("DELETE FROM app_users WHERE id = :id"),
                {"id": user_id},
            )
            await session.commit()

    async def test_event_import_writes_items_under_the_runtime_role(self) -> None:
        async with _admin_session() as session:
            community = await _seed_community(session, "import")
            actor = await _seed_user(session)
            await _seed_membership(
                session,
                user_id=actor.id,
                community_id=community.id,
                role="admin",
            )
            await session.commit()
            actor_id = actor.id
            community_id = community.id

        parsed_item = ParsedImportItem(
            external_id=f"external-{uuid4().hex}",
            source_url="https://sredisvoih.com/events/synthetic",
            title="Boundary imported event",
            image_url=None,
            description=None,
            short_description=None,
            starts_at=datetime(2027, 1, 5, 12, 0, tzinfo=UTC),
            parsed_location="Moscow",
            location_name="Moscow",
            address=None,
            registration_mode="internal_free",
            registration_url=None,
            category="community",
            audience=None,
            date_confidence="high",
            import_review=None,
            raw_payload={"synthetic": True},
        )
        parsed_result = ParsedWebsiteResult(
            found_on_list=1,
            items=[ParsedImportItemResult(item=parsed_item, error=None)],
        )

        async with _role_session(ROLE_RUNTIME) as session:
            actor_row = await session.get(AppUser, actor_id)
            self.assertIsNotNone(actor_row)
            created = await admin_import.create_admin_import_run(
                session,
                actor_row,
                AdminImportRunCreateRequest(
                    community_id=community_id,
                    source_url="https://sredisvoih.com/events",
                    source_key="boundary_import",
                    source_title="Boundary import",
                    limit=10,
                ),
            )
            with patch(
                "app.importer.runner.parse_website_events",
                return_value=parsed_result,
            ):
                run = await admin_import.execute_review_import(
                    session,
                    run_id=created.id,
                    source_id=created.source_id,
                    source_url="https://sredisvoih.com/events",
                    limit=10,
                    assume_year=None,
                )
            self.assertEqual(run.status, "success")

            items = await session.execute(
                text("SELECT count(*) FROM event_import_items WHERE run_id = :id"),
                {"id": created.id},
            )
            self.assertEqual(items.scalar(), 1)

        async with _admin_session() as session:
            await session.execute(
                text("DELETE FROM event_import_runs WHERE id = :id"),
                {"id": created.id},
            )
            await session.execute(
                text("DELETE FROM event_import_sources WHERE id = :id"),
                {"id": created.source_id},
            )
            await session.execute(
                text("DELETE FROM app_users WHERE id = :id"),
                {"id": actor_id},
            )
            await session.commit()

    async def test_event_publication_writes_the_audit_entry(self) -> None:
        now = datetime.now(UTC).replace(microsecond=0)
        async with _admin_session() as session:
            community = await _seed_community(session, "publication")
            actor = await _seed_user(session)
            await _seed_membership(
                session,
                user_id=actor.id,
                community_id=community.id,
                role="admin",
            )
            session.add(
                EventCategory(
                    community_id=community.id,
                    slug="community",
                    title="Community",
                    color="#123456",
                    icon="*",
                )
            )
            await session.flush()
            event = Event(
                community_id=community.id,
                title="Boundary publication event",
                starts_at=now + timedelta(days=5),
                category="community",
                registration_mode="internal_free",
                status="published",
                visibility="public",
                capacity=10,
            )
            session.add(event)
            await session.flush()
            session.add(
                EventPublicSlug(
                    event_id=event.id,
                    slug=f"boundary-{uuid4().hex[:12]}",
                    is_canonical=True,
                )
            )
            await session.commit()
            actor_id = actor.id
            event_id = event.id

        async with _role_session(ROLE_RUNTIME) as session:
            actor_row = await session.get(AppUser, actor_id)
            self.assertIsNotNone(actor_row)
            response = await admin_events.update_admin_event_web_registration(
                session,
                actor_row,
                event_id,
                AdminEventWebRegistrationUpdateRequest(web_visibility="unlisted"),
            )
            self.assertEqual(response.web_visibility, "unlisted")

            with self.assertRaises(SQLAlchemyError):
                await session.execute(
                    text(
                        "SELECT count(*) FROM admin_event_audit_entries "
                        "WHERE event_id = :event_id"
                    ),
                    {"event_id": event_id},
                )

        async with _admin_session() as session:
            entries = await session.execute(
                text(
                    "SELECT count(*) FROM admin_event_audit_entries "
                    "WHERE event_id = :event_id"
                ),
                {"event_id": event_id},
            )
            self.assertEqual(entries.scalar(), 1)
            await session.execute(
                text("DELETE FROM admin_event_audit_entries WHERE event_id = :id"),
                {"id": event_id},
            )
            await session.execute(
                text("DELETE FROM events WHERE id = :id"),
                {"id": event_id},
            )
            await session.execute(
                text("DELETE FROM app_users WHERE id = :id"),
                {"id": actor_id},
            )
            await session.commit()

    async def test_event_registration_runs_under_the_runtime_role(self) -> None:
        now = datetime.now(UTC).replace(microsecond=0)
        async with _admin_session() as session:
            community = await _seed_community(session, "registration")
            participant = await _seed_user(session)
            await _seed_membership(
                session,
                user_id=participant.id,
                community_id=community.id,
            )
            await _seed_account_consent(
                session,
                user_id=participant.id,
                now=now,
            )
            session.add(
                EventCategory(
                    community_id=community.id,
                    slug="community",
                    title="Community",
                    color="#123456",
                    icon="*",
                )
            )
            await session.flush()
            event = Event(
                community_id=community.id,
                title="Boundary registration event",
                starts_at=now + timedelta(days=7),
                category="community",
                registration_mode="internal_free",
                status="published",
                visibility="public",
                capacity=10,
            )
            session.add(event)
            await session.flush()
            session.add(
                EventOccurrence(
                    event_id=event.id,
                    starts_at=now + timedelta(days=7),
                    capacity=10,
                    status="active",
                )
            )
            await session.commit()
            participant_id = participant.id
            event_id = event.id

        async with _role_session(ROLE_RUNTIME) as session:
            participant_row = await session.get(AppUser, participant_id)
            self.assertIsNotNone(participant_row)
            response = await registrations.register_current_user_for_event(
                session,
                participant_row,
                event_id,
                RegisterEventRequest(seats_count=1),
            )
            self.assertIsNotNone(response.id)

            stored = await session.execute(
                text(
                    "SELECT count(*) FROM event_registrations "
                    "WHERE event_id = :event_id AND user_id = :user_id"
                ),
                {"event_id": event_id, "user_id": participant_id},
            )
            self.assertEqual(stored.scalar(), 1)

        async with _admin_session() as session:
            await session.execute(
                text("DELETE FROM event_registrations WHERE event_id = :id"),
                {"id": event_id},
            )
            await session.execute(
                text("DELETE FROM events WHERE id = :id"),
                {"id": event_id},
            )
            await session.execute(
                text("DELETE FROM app_users WHERE id = :id"),
                {"id": participant_id},
            )
            await session.commit()

    async def test_privacy_erasure_lifecycle_runs_under_the_worker_role(self) -> None:
        now = datetime.now(UTC).replace(microsecond=0)
        async with _admin_session() as session:
            subject = await _seed_user(session, email=f"erasure-{uuid4().hex}@example.invalid")
            subject.status = "deletion_pending"
            subject.deletion_requested_at = now
            await session.flush()
            request = await session.execute(
                text(
                    "INSERT INTO privacy_requests "
                    "(user_id, request_type, status, origin, identity_verified_at, "
                    "pre_deletion_user_status, processing_stopped_at, created_at, "
                    "updated_at) "
                    "VALUES (:user_id, 'deletion', 'open', 'self_service', :now, "
                    "'active', :now, :now, :now) RETURNING id"
                ),
                {"user_id": subject.id, "now": now},
            )
            request_id = request.scalar_one()
            await session.commit()
            subject_id = subject.id

        restricted_factory = async_sessionmaker(
            create_async_engine(_role_dsn(ROLE_ERASURE, _TEST_ROLE_PASSWORD)),
            expire_on_commit=False,
        )

        async def _notification(request_id, **kwargs):
            return await deliver_privacy_erasure_completion_notification(
                request_id,
                session_factory=restricted_factory,
                email_sender=lambda *args, **kwargs: _sent_email(),
            )

        result = await execute_privacy_erasure_request(
            request_id,
            session_factory=restricted_factory,
            storage_factory=_FakeAvatarStorage,
            register_storage_factory=_FakeRegisterStorage,
            notification_delivery=_notification,
            notification_email_sender=lambda *args, **kwargs: _sent_email(),
        )
        self.assertEqual(result.result, "completed", result.failure_code)

        async with _admin_session() as session:
            evidence = await session.execute(
                text("SELECT count(*) FROM privacy_destruction_evidence"),
            )
            self.assertGreaterEqual(evidence.scalar(), 1)
            outbox = await session.execute(
                text(
                    "SELECT count(*) FROM privacy_erasure_notification_outbox "
                    "WHERE privacy_request_id = :request_id"
                ),
                {"request_id": request_id},
            )
            self.assertEqual(outbox.scalar(), 1)
            user_row = await session.get(AppUser, subject_id)
            self.assertIsNone(user_row)
            evidence_ids = await session.execute(
                text(
                    "SELECT destruction_evidence_id FROM "
                    "privacy_erasure_notification_outbox "
                    "WHERE privacy_request_id = :id"
                ),
                {"id": request_id},
            )
            await session.execute(
                text(
                    "DELETE FROM privacy_erasure_notification_outbox "
                    "WHERE privacy_request_id = :id"
                ),
                {"id": request_id},
            )
            for row in evidence_ids.all():
                await session.execute(
                    text(
                        "DELETE FROM privacy_destruction_evidence "
                        "WHERE id = :id"
                    ),
                    {"id": row[0]},
                )
            await session.execute(
                text("DELETE FROM privacy_requests WHERE id = :id"),
                {"id": request_id},
            )
            await session.commit()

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
        await self._run_in_disposable_database(_DISPOSABLE_DATABASE)

    async def test_ownership_transfer_from_a_pre_pr04_schema(self) -> None:
        admin_engine = create_async_engine(_ambient_dsn())
        autocommit_engine = create_async_engine(
            _ambient_dsn(), isolation_level="AUTOCOMMIT"
        )
        try:
            await self._drop_disposable_database(_DISPOSABLE_DATABASE)
            async with autocommit_engine.connect() as connection:
                await connection.execute(
                    text(f"DROP ROLE IF EXISTS {_LEGACY_ROLE}")
                )
                await connection.execute(
                    text(
                        f"CREATE ROLE {_LEGACY_ROLE} LOGIN PASSWORD "
                        f"'{_TEST_ROLE_PASSWORD}' NOSUPERUSER NOCREATEDB "
                        f"NOCREATEROLE NOINHERIT"
                    )
                )
                await connection.execute(
                    text(
                        f"CREATE DATABASE {_DISPOSABLE_DATABASE} "
                        f"OWNER {_LEGACY_ROLE}"
                    )
                )
            try:
                migrated = _run_alembic(
                    ["upgrade", "head"],
                    _role_dsn(_LEGACY_ROLE, _TEST_ROLE_PASSWORD, _DISPOSABLE_DATABASE),
                )
                self.assertEqual(
                    migrated.returncode,
                    0,
                    migrated.stdout[-2000:] + migrated.stderr[-2000:],
                )

                async with _role_connection(
                    _LEGACY_ROLE,
                    _TEST_ROLE_PASSWORD,
                    _DISPOSABLE_DATABASE,
                ) as connection:
                    owner = await connection.scalar(
                        text(
                            "SELECT pg_catalog.pg_get_userbyid(c.relowner) "
                            "FROM pg_catalog.pg_class c "
                            "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
                            "WHERE n.nspname = 'public' AND c.relname = 'app_users'"
                        )
                    )
                    self.assertEqual(owner, _LEGACY_ROLE)

                async with _admin_connection(_DISPOSABLE_DATABASE) as connection:
                    with patch.dict(
                        os.environ,
                        {
                            "API_PRIVILEGES_MIGRATOR_PASSWORD": _TEST_ROLE_PASSWORD,
                            "API_PRIVILEGES_RUNTIME_PASSWORD": _TEST_ROLE_PASSWORD,
                            "API_PRIVILEGES_ERASURE_PASSWORD": _TEST_ROLE_PASSWORD,
                            "API_PRIVILEGES_BACKUP_PASSWORD": _TEST_ROLE_PASSWORD,
                        },
                    ):
                        summary = await privileges.bootstrap_roles(connection)
                    self.assertGreater(summary["relations"], 0)
                    self.assertGreater(summary["functions"], 0)

                async with _role_connection(
                    ROLE_MIGRATOR,
                    _TEST_ROLE_PASSWORD,
                    _DISPOSABLE_DATABASE,
                ) as connection:
                    owner = await connection.scalar(
                        text(
                            "SELECT pg_catalog.pg_get_userbyid(c.relowner) "
                            "FROM pg_catalog.pg_class c "
                            "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
                            "WHERE n.nspname = 'public' AND c.relname = 'app_users'"
                        )
                    )
                    self.assertEqual(owner, ROLE_MIGRATOR)
                    function_owner = await connection.scalar(
                        text(
                            "SELECT pg_catalog.pg_get_userbyid(p.proowner) "
                            "FROM pg_catalog.pg_proc p "
                            "JOIN pg_catalog.pg_namespace n "
                            "ON n.oid = p.pronamespace "
                            "WHERE n.nspname = 'public' "
                            "AND p.proname = 'protect_event_registration_form_versions'"
                        )
                    )
                    self.assertEqual(function_owner, ROLE_MIGRATOR)
            finally:
                await self._drop_disposable_database(_DISPOSABLE_DATABASE)
        finally:
            await admin_engine.dispose()
            await autocommit_engine.dispose()
            async with _admin_connection() as connection:
                await connection.execute(
                    text(f"DROP ROLE IF EXISTS {_LEGACY_ROLE}")
                )

    async def test_disposable_logical_dump_and_isolated_restore_rehearsal(
        self,
    ) -> None:
        """Dump the disposable database and restore it into an isolated one.

        The dump is a real PostgreSQL logical dump and the restore is a real
        pg_restore, both executed by the database server against disposable
        synthetic data. The restored database is then verified against the
        source: schema, representative data, Alembic revision and the
        reconstructed privilege matrix.
        """
        autocommit_engine = create_async_engine(
            _ambient_dsn(), isolation_level="AUTOCOMMIT"
        )
        dump_path = f"/tmp/{_DUMP_FILE_NAME}"
        try:
            async with autocommit_engine.connect() as connection:
                await connection.execute(
                    text(
                        f"CREATE DATABASE {_DISPOSABLE_DATABASE} "
                        f"OWNER {ROLE_MIGRATOR}"
                    )
                )
                await connection.execute(
                    text(
                        f"CREATE DATABASE {_RESTORE_DATABASE} "
                        f"OWNER {ROLE_MIGRATOR}"
                    )
                )
            try:
                migrated = _run_alembic(
                    ["upgrade", "head"],
                    _role_dsn(
                        ROLE_MIGRATOR, _TEST_ROLE_PASSWORD, _DISPOSABLE_DATABASE
                    ),
                )
                self.assertEqual(
                    migrated.returncode,
                    0,
                    migrated.stdout[-2000:] + migrated.stderr[-2000:],
                )

                async with _role_session(
                    ROLE_MIGRATOR, database=_DISPOSABLE_DATABASE
                ) as session:
                    community = await _seed_community(session, "dump")
                    user = await _seed_user(session)
                    session.add(
                        PrayerActivityLog(
                            user_id=user.id,
                            activity_type="mincha",
                            activity_date=datetime(2026, 12, 27).date(),
                            started_at=datetime(2026, 12, 27, 18, 0, tzinfo=UTC),
                            completed_at=datetime(2026, 12, 27, 19, 0, tzinfo=UTC),
                            timezone="Europe/Moscow",
                            hebrew_date={},
                            metadata_json={"synthetic": True},
                        )
                    )
                    await session.commit()
                    community_id = community.id
                    user_id = user.id

                async with _role_connection(
                    ROLE_MIGRATOR, database=_DISPOSABLE_DATABASE
                ) as connection:
                    fingerprint = await _schema_fingerprint(connection)
                    revision = await connection.scalar(
                        text("SELECT version_num FROM public.alembic_version")
                    )
                self.assertTrue(fingerprint)
                self.assertIsNotNone(revision)

                # The source database carries the privilege matrix before the
                # dump is taken, so the backup role reads it with exactly the
                # privileges a real backup identity would have.
                source_bootstrapped = _run_privilege_tool(
                    ["--bootstrap"],
                    _admin_dsn(_DISPOSABLE_DATABASE),
                )
                self.assertEqual(
                    source_bootstrapped.returncode,
                    0,
                    source_bootstrapped.stdout[-2000:]
                    + source_bootstrapped.stderr[-2000:],
                )
                source_applied = _run_privilege_tool(
                    ["--apply"],
                    _role_dsn(
                        ROLE_MIGRATOR, _TEST_ROLE_PASSWORD, _DISPOSABLE_DATABASE
                    ),
                )
                self.assertEqual(
                    source_applied.returncode,
                    0,
                    source_applied.stdout[-2000:] + source_applied.stderr[-2000:],
                )

                async with _admin_connection() as connection:
                    await _run_server_program(
                        connection,
                        f"PGUSER={ROLE_BACKUP} pg_dump --format=custom "
                        f"--no-owner --no-privileges --file={dump_path} "
                        f"--dbname={_DISPOSABLE_DATABASE}",
                    )

                async with _admin_connection() as connection:
                    await _run_server_program(
                        connection,
                        f"PGUSER={ROLE_MIGRATOR} pg_restore --exit-on-error "
                        f"--no-owner --no-privileges "
                        f"--dbname={_RESTORE_DATABASE} {dump_path}",
                    )

                bootstrapped = _run_privilege_tool(
                    ["--bootstrap"],
                    _admin_dsn(_RESTORE_DATABASE),
                )
                self.assertEqual(
                    bootstrapped.returncode,
                    0,
                    bootstrapped.stdout[-2000:] + bootstrapped.stderr[-2000:],
                )
                applied = _run_privilege_tool(
                    ["--apply"],
                    _role_dsn(
                        ROLE_MIGRATOR, _TEST_ROLE_PASSWORD, _RESTORE_DATABASE
                    ),
                )
                self.assertEqual(
                    applied.returncode,
                    0,
                    applied.stdout[-2000:] + applied.stderr[-2000:],
                )

                async with _role_connection(
                    ROLE_MIGRATOR, database=_RESTORE_DATABASE
                ) as connection:
                    restored_reports = await (
                        privileges.effective_privilege_report(connection)
                    )
                async with _role_connection(
                    ROLE_MIGRATOR, database=_DISPOSABLE_DATABASE
                ) as connection:
                    source_reports = await (
                        privileges.effective_privilege_report(connection)
                    )
                for role in privileges.ALL_ROLES:
                    with self.subTest(role=role):
                        self.assertEqual(
                            sorted(restored_reports[role].table_privileges.items()),
                            sorted(source_reports[role].table_privileges.items()),
                        )
                        self.assertEqual(
                            sorted(
                                restored_reports[role].column_privileges.items()
                            ),
                            sorted(source_reports[role].column_privileges.items()),
                        )

                async with _role_connection(
                    ROLE_MIGRATOR, database=_RESTORE_DATABASE
                ) as connection:
                    restored_fingerprint = await _schema_fingerprint(connection)
                    self.assertEqual(restored_fingerprint, fingerprint)
                    restored_revision = await connection.scalar(
                        text("SELECT version_num FROM public.alembic_version")
                    )
                    self.assertEqual(restored_revision, revision)
                    restored_rows = await connection.execute(
                        text(
                            "SELECT count(*) FROM public.prayer_activity_logs "
                            "WHERE user_id = :user_id"
                        ),
                        {"user_id": user_id},
                    )
                    self.assertEqual(restored_rows.scalar(), 1)
                    restored_community = await connection.execute(
                        text(
                            "SELECT count(*) FROM public.communities "
                            "WHERE id = :community_id"
                        ),
                        {"community_id": community_id},
                    )
                    self.assertEqual(restored_community.scalar(), 1)

                verified = _run_privilege_tool(
                    ["--verify"],
                    _role_dsn(
                        ROLE_MIGRATOR, _TEST_ROLE_PASSWORD, _RESTORE_DATABASE
                    ),
                )
                self.assertEqual(
                    verified.returncode,
                    0,
                    verified.stdout[-2000:] + verified.stderr[-2000:],
                )
            finally:
                await self._drop_disposable_database(_DISPOSABLE_DATABASE)
                await self._drop_disposable_database(_RESTORE_DATABASE)
                async with _admin_connection() as connection:
                    await _run_server_program(
                        connection,
                        f"rm -f {dump_path}",
                    )
        finally:
            await autocommit_engine.dispose()

    async def test_membership_violations_are_detected_and_fail_closed(self) -> None:
        async with _admin_connection() as connection:
            await connection.execute(
                text(f"GRANT {ROLE_RUNTIME} TO {ROLE_BACKUP}")
            )
        try:
            verified = _run_privilege_tool(
                ["--verify"],
                _role_dsn(ROLE_MIGRATOR, _TEST_ROLE_PASSWORD),
            )
            self.assertNotEqual(verified.returncode, 0)
            self.assertIn("is a member of", verified.stderr)

            applied = _run_privilege_tool(
                ["--apply"],
                _role_dsn(ROLE_MIGRATOR, _TEST_ROLE_PASSWORD),
            )
            self.assertNotEqual(applied.returncode, 0)
            self.assertIn("membership", applied.stderr)
        finally:
            async with _admin_connection() as connection:
                await connection.execute(
                    text(f"REVOKE {ROLE_RUNTIME} FROM {ROLE_BACKUP}")
                )

    async def test_verify_reports_a_missing_role(self) -> None:
        async with _admin_connection() as connection:
            await connection.execute(text(f"DROP OWNED BY {ROLE_BACKUP}"))
            await connection.execute(text(f"DROP ROLE {ROLE_BACKUP}"))
        try:
            verified = _run_privilege_tool(
                ["--verify"],
                _role_dsn(ROLE_MIGRATOR, _TEST_ROLE_PASSWORD),
            )
            self.assertNotEqual(verified.returncode, 0)
            self.assertIn("is missing", verified.stderr)
        finally:
            bootstrapped = _run_privilege_tool(
                ["--bootstrap"],
                _admin_dsn(),
                {
                    "API_PRIVILEGES_MIGRATOR_PASSWORD": _TEST_ROLE_PASSWORD,
                    "API_PRIVILEGES_RUNTIME_PASSWORD": _TEST_ROLE_PASSWORD,
                    "API_PRIVILEGES_ERASURE_PASSWORD": _TEST_ROLE_PASSWORD,
                    "API_PRIVILEGES_BACKUP_PASSWORD": _TEST_ROLE_PASSWORD,
                },
            )
            self.assertEqual(
                bootstrapped.returncode,
                0,
                bootstrapped.stdout[-2000:] + bootstrapped.stderr[-2000:],
            )
            applied = _run_privilege_tool(
                ["--apply"],
                _role_dsn(ROLE_MIGRATOR, _TEST_ROLE_PASSWORD),
            )
            self.assertEqual(
                applied.returncode,
                0,
                applied.stdout[-2000:] + applied.stderr[-2000:],
            )

    async def _restore_privilege_matrix(self) -> None:
        applied = _run_privilege_tool(
            ["--apply"],
            _role_dsn(ROLE_MIGRATOR, _TEST_ROLE_PASSWORD),
        )
        self.assertEqual(
            applied.returncode,
            0,
            applied.stdout[-2000:] + applied.stderr[-2000:],
        )

    async def test_verify_reports_a_missing_column_grant(self) -> None:
        async with _admin_connection() as connection:
            await connection.execute(
                text(
                    "REVOKE SELECT (id) ON admin_event_audit_entries "
                    f"FROM {ROLE_RUNTIME}"
                )
            )
        try:
            verified = _run_privilege_tool(
                ["--verify"],
                _role_dsn(ROLE_MIGRATOR, _TEST_ROLE_PASSWORD),
            )
            self.assertNotEqual(verified.returncode, 0)
            self.assertIn("column", verified.stderr)
            self.assertIn("admin_event_audit_entries.id", verified.stderr)
        finally:
            await self._restore_privilege_matrix()

    async def test_verify_reports_a_public_column_grant(self) -> None:
        async with _admin_connection() as connection:
            await connection.execute(
                text(
                    "GRANT SELECT (id) ON admin_event_audit_entries TO PUBLIC"
                )
            )
        try:
            verified = _run_privilege_tool(
                ["--verify"],
                _role_dsn(ROLE_MIGRATOR, _TEST_ROLE_PASSWORD),
            )
            self.assertNotEqual(verified.returncode, 0)
            self.assertIn("PUBLIC", verified.stderr)
        finally:
            async with _admin_connection() as connection:
                await connection.execute(
                    text(
                        "REVOKE SELECT (id) ON admin_event_audit_entries FROM PUBLIC"
                    )
                )
            await self._restore_privilege_matrix()

    async def test_verify_reports_a_column_grant_option(self) -> None:
        async with _admin_connection() as connection:
            await connection.execute(
                text(
                    "GRANT SELECT (id) ON admin_event_audit_entries "
                    f"TO {ROLE_RUNTIME} WITH GRANT OPTION"
                )
            )
        try:
            verified = _run_privilege_tool(
                ["--verify"],
                _role_dsn(ROLE_MIGRATOR, _TEST_ROLE_PASSWORD),
            )
            self.assertNotEqual(verified.returncode, 0)
            self.assertIn("grant option", verified.stderr)
        finally:
            await self._restore_privilege_matrix()

    async def test_verify_reports_a_wrong_role_attribute(self) -> None:
        async with _admin_connection() as connection:
            await connection.execute(
                text(f"ALTER ROLE {ROLE_MIGRATOR} CREATEROLE")
            )
        try:
            verified = _run_privilege_tool(
                ["--verify"],
                _role_dsn(ROLE_MIGRATOR, _TEST_ROLE_PASSWORD),
            )
            self.assertNotEqual(verified.returncode, 0)
            self.assertIn("create roles", verified.stderr)
        finally:
            async with _admin_connection() as connection:
                await connection.execute(
                    text(f"ALTER ROLE {ROLE_MIGRATOR} NOCREATEROLE")
                )
            await self._restore_privilege_matrix()

    async def test_credential_cutover_rehearsal_is_reversible(self) -> None:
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

    async def _drop_disposable_database(self, name: str) -> None:
        autocommit_engine = create_async_engine(
            _ambient_dsn(), isolation_level="AUTOCOMMIT"
        )
        try:
            async with autocommit_engine.connect() as connection:
                await connection.execute(
                    text(
                        "SELECT pg_terminate_backend(pid) FROM "
                        "pg_catalog.pg_stat_activity "
                        "WHERE datname = :database AND pid <> pg_backend_pid()"
                    ),
                    {"database": name},
                )
                await connection.execute(
                    text(f"DROP DATABASE IF EXISTS {name}")
                )
        finally:
            await autocommit_engine.dispose()

    async def _run_in_disposable_database(self, name: str) -> None:
        autocommit_engine = create_async_engine(
            _ambient_dsn(), isolation_level="AUTOCOMMIT"
        )
        try:
            async with autocommit_engine.connect() as connection:
                await connection.execute(
                    text(f"CREATE DATABASE {name} OWNER {ROLE_MIGRATOR}")
                )
            try:
                migrated = _run_alembic(
                    ["upgrade", "head"],
                    _role_dsn(ROLE_MIGRATOR, _TEST_ROLE_PASSWORD, name),
                )
                self.assertEqual(
                    migrated.returncode,
                    0,
                    migrated.stdout[-2000:] + migrated.stderr[-2000:],
                )

                async with _role_connection(
                    ROLE_MIGRATOR, database=name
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
                await self._drop_disposable_database(name)
        finally:
            await autocommit_engine.dispose()


def _sent_email():
    class _Result:
        sent = True
        error = None

    return _Result()


def _run_privilege_tool(
    arguments: list[str],
    dsn: str,
    extra_environment: dict[str, str] | None = None,
) -> subprocess.CompletedProcess:
    environment = _alembic_environment(dsn)
    if extra_environment:
        environment.update(extra_environment)
    return subprocess.run(
        [sys.executable, "-m", "app.db.privileges", *arguments],
        cwd=str(Path(__file__).resolve().parents[1]),
        env=environment,
        capture_output=True,
        text=True,
        timeout=900,
        check=False,
    )


class PrivilegeToolFailureTests(unittest.TestCase):
    """The tool must fail safely when its credentials are unusable."""

    def _run_tool(self, environment: dict[str, str]) -> tuple[int, str]:
        output = io.StringIO()
        with patch.dict(os.environ, environment, clear=True):
            with redirect_stdout(output), redirect_stderr(output):
                code = privileges.main(["--verify"])
        return code, output.getvalue()

    def test_missing_credentials_are_refused(self) -> None:
        code, output = self._run_tool({})
        self.assertNotEqual(code, 0)
        self.assertIn("must be set", output)
        self.assertNotIn("password", output.lower().split("must be set")[0])

    def test_malformed_connection_settings_are_refused(self) -> None:
        code, output = self._run_tool(
            {"API_PRIVILEGES_DSN": "not-a-connection-url"}
        )
        self.assertNotEqual(code, 0)
        self.assertIn("postgresql+asyncpg", output)

    def test_mismatched_credentials_are_refused_without_leaking(self) -> None:
        secret = "synthetic-wrong-password-value"
        code, output = self._run_tool(
            {
                "API_PRIVILEGES_DSN": (
                    "postgresql+asyncpg://sredi_api_migrator:"
                    f"{secret}@api_test_postgres:5432/sredi_api_test"
                )
            }
        )
        self.assertNotEqual(code, 0)
        self.assertNotIn(secret, output)

    def test_malformed_dsn_from_parts_is_refused(self) -> None:
        code, output = self._run_tool(
            {
                "API_PRIVILEGES_HOST": "api_test_postgres",
                "API_PRIVILEGES_PORT": "not-a-port",
                "API_PRIVILEGES_DATABASE": "sredi_api_test",
                "API_PRIVILEGES_USER": "sredi_api_migrator",
            }
        )
        self.assertNotEqual(code, 0)
        self.assertIn("port", output)

    def test_password_with_reserved_url_characters_is_encoded(self) -> None:
        dsn = privileges._dsn_from_parts()
        self.assertIsNone(dsn)
        with patch.dict(
            os.environ,
            {
                "API_PRIVILEGES_HOST": "api_test_postgres",
                "API_PRIVILEGES_PORT": "5432",
                "API_PRIVILEGES_DATABASE": "sredi_api_test",
                "API_PRIVILEGES_USER": "sredi_api_migrator",
                "API_PRIVILEGES_PASSWORD": "p@ss:word/with?reserved#chars",
            },
            clear=True,
        ):
            dsn = privileges._dsn_from_parts()
        self.assertIsNotNone(dsn)
        self.assertNotIn("p@ss:word", dsn)
        self.assertIn("%40", dsn)
        self.assertIn("%3A", dsn)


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

    def test_no_password_is_embedded_in_a_connection_url(self) -> None:
        compose = self._read("infra/docker-compose.prod.yml")
        self.assertNotIn("API_PRIVILEGES_DSN", compose)
        self.assertIn("API_PRIVILEGES_PASSWORD", compose)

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
