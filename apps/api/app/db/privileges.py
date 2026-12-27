"""PostgreSQL least-privilege roles and the canonical privilege matrix.

This module is the single source of truth for the database privilege split:

- the four service role names and their attribute contract;
- the per-table privilege matrix for the FastAPI runtime role, the
  privacy-erasure worker role and the backup role;
- an idempotent tool that creates the roles, applies the matrix and reports
  the effective privileges of every role.

The tool never reads DATABASE_URL. It uses API_PRIVILEGES_DSN when it is set
and otherwise falls back to API_DB_DSN, so the steady-state API runtime
credential can never be used to change privileges.

Commands:

    python -m app.db.privileges --bootstrap
    python -m app.db.privileges --apply
    python -m app.db.privileges --verify

--bootstrap runs with an administrative role: it creates the roles, sets
their passwords and attributes, transfers application-schema ownership to the
migrator role and revokes the database-level PUBLIC defaults.
--apply runs with the migrator role: it applies the privilege matrix and the
fail-closed default privileges.
--verify is read-only and reports effective privileges.
"""

from __future__ import annotations

import argparse
import asyncio
from dataclasses import dataclass, field
import os
import re
import sys

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

APPLICATION_SCHEMA = "public"

ROLE_MIGRATOR = "sredi_api_migrator"
ROLE_RUNTIME = "sredi_api_runtime"
ROLE_ERASURE = "sredi_api_erasure"
ROLE_BACKUP = "sredi_api_backup"

SERVICE_ROLES = (ROLE_RUNTIME, ROLE_ERASURE, ROLE_BACKUP)
ALL_ROLES = (ROLE_MIGRATOR, ROLE_RUNTIME, ROLE_ERASURE, ROLE_BACKUP)

SELECT = "SELECT"
INSERT = "INSERT"
UPDATE = "UPDATE"
DELETE = "DELETE"

_DSN_ENV = "API_PRIVILEGES_DSN"
_DSN_FALLBACK_ENV = "API_DB_DSN"
_PASSWORD_ENV_TEMPLATE = "API_PRIVILEGES_{role}_PASSWORD"

_ROLE_PASSWORD_ENV = {
    ROLE_MIGRATOR: _PASSWORD_ENV_TEMPLATE.format(role="MIGRATOR"),
    ROLE_RUNTIME: _PASSWORD_ENV_TEMPLATE.format(role="RUNTIME"),
    ROLE_ERASURE: _PASSWORD_ENV_TEMPLATE.format(role="ERASURE"),
    ROLE_BACKUP: _PASSWORD_ENV_TEMPLATE.format(role="BACKUP"),
}

_ROLE_NAME_PATTERN = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")
_IDENTIFIER_PATTERN = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")

_RELATION_KIND_KEYWORDS = {
    "r": "TABLE",
    "p": "TABLE",
    "S": "SEQUENCE",
    "v": "VIEW",
    "m": "MATERIALIZED VIEW",
    "f": "FUNCTION",
}


class PrivilegeError(RuntimeError):
    """Safe privilege-tool error that never carries credential material."""


@dataclass(frozen=True)
class RoleDefinition:
    """A service role and the attributes it must always carry."""

    name: str
    login: bool = True
    superuser: bool = False
    create_db: bool = False
    create_role: bool = False
    inherit: bool = False
    bypass_rls: bool = False


ROLE_DEFINITIONS: tuple[RoleDefinition, ...] = (
    RoleDefinition(ROLE_MIGRATOR),
    RoleDefinition(ROLE_RUNTIME),
    RoleDefinition(ROLE_ERASURE),
    RoleDefinition(ROLE_BACKUP),
)

# Every table the application owns. The list drives the ownership transfer,
# the backup coverage check and the verification report.
APPLICATION_TABLES: tuple[str, ...] = (
    "admin_event_audit_entries",
    "admin_feedback",
    "app_users",
    "auth_email_verification_codes",
    "auth_login_rate_limit_buckets",
    "auth_sessions",
    "auth_set_password_codes",
    "communities",
    "community_contacts",
    "community_event_locations",
    "community_memberships",
    "device_tokens",
    "event_capacity_units",
    "event_categories",
    "event_images",
    "event_import_items",
    "event_import_runs",
    "event_import_sources",
    "event_occurrences",
    "event_participation_option_capacity_units",
    "event_participation_options",
    "event_public_slugs",
    "event_registration_answers",
    "event_registration_capacity_reservations",
    "event_registration_form_fields",
    "event_registration_forms",
    "event_registration_option_selections",
    "event_registrations",
    "event_seating_assignments",
    "event_seating_layout_templates",
    "event_seating_layouts",
    "event_seating_table_connections",
    "event_seating_tables",
    "events",
    "invites",
    "legal_acceptances",
    "legal_documents",
    "password_reset_codes",
    "participant_lineage_declarations",
    "privacy_access_codes",
    "privacy_access_sessions",
    "privacy_destruction_evidence",
    "privacy_erasure_notification_outbox",
    "privacy_financial_review_evidence",
    "privacy_retained_financial_evidence",
    "privacy_requests",
    "profile_avatars",
    "profile_contact_visibility",
    "profiles",
    "prayer_activity_logs",
    "push_notification_deliveries",
    "push_notification_jobs",
    "synced_contacts",
    "web_registration_identity_conflicts",
    "web_registration_intents",
    "web_registration_verification_codes",
    "web_participant_sessions",
)

ALEMBIC_VERSION_TABLE = "alembic_version"

# Tables the FastAPI runtime must never be able to reach. The runtime role is
# not granted any privilege on them and the verification step asserts it.
RUNTIME_DENIED_TABLES: tuple[str, ...] = (
    "privacy_destruction_evidence",
    "privacy_erasure_notification_outbox",
    "privacy_retained_financial_evidence",
    "privacy_financial_review_evidence",
    "community_contacts",
    ALEMBIC_VERSION_TABLE,
)

# FastAPI runtime role: SELECT, INSERT, UPDATE or DELETE per table.
#
# UPDATE is granted on a table whenever the application locks a row with
# SELECT ... FOR UPDATE, because PostgreSQL requires the UPDATE privilege for
# a locking read even when the locked rows are never modified.
RUNTIME_TABLE_PRIVILEGES: dict[str, frozenset[str]] = {
    "admin_event_audit_entries": frozenset({INSERT}),
    "admin_feedback": frozenset({SELECT, INSERT, UPDATE}),
    "app_users": frozenset({SELECT, INSERT, UPDATE}),
    "auth_email_verification_codes": frozenset({SELECT, INSERT, UPDATE}),
    "auth_login_rate_limit_buckets": frozenset({SELECT, INSERT, UPDATE, DELETE}),
    "auth_sessions": frozenset({SELECT, INSERT, UPDATE}),
    "auth_set_password_codes": frozenset({SELECT, INSERT, UPDATE}),
    "communities": frozenset({SELECT}),
    "community_event_locations": frozenset({SELECT, INSERT, UPDATE}),
    "community_memberships": frozenset({SELECT, INSERT, UPDATE}),
    "device_tokens": frozenset({SELECT, INSERT, UPDATE}),
    "event_capacity_units": frozenset({SELECT, INSERT, UPDATE, DELETE}),
    "event_categories": frozenset({SELECT, INSERT, UPDATE}),
    "event_images": frozenset({SELECT, INSERT, UPDATE}),
    "event_import_items": frozenset({SELECT, UPDATE}),
    "event_import_runs": frozenset({SELECT, INSERT, UPDATE}),
    "event_import_sources": frozenset({SELECT, INSERT, UPDATE}),
    "event_occurrences": frozenset({SELECT, INSERT, UPDATE, DELETE}),
    "event_participation_option_capacity_units": frozenset(
        {SELECT, INSERT, UPDATE, DELETE}
    ),
    "event_participation_options": frozenset({SELECT, INSERT, UPDATE, DELETE}),
    "event_public_slugs": frozenset({SELECT, INSERT, UPDATE}),
    "event_registration_answers": frozenset({SELECT, INSERT}),
    "event_registration_capacity_reservations": frozenset({SELECT, INSERT}),
    "event_registration_form_fields": frozenset({SELECT, INSERT, UPDATE, DELETE}),
    "event_registration_forms": frozenset({SELECT, INSERT, UPDATE, DELETE}),
    "event_registration_option_selections": frozenset({SELECT, INSERT}),
    "event_registrations": frozenset({SELECT, INSERT, UPDATE}),
    "event_seating_assignments": frozenset({SELECT, INSERT, UPDATE, DELETE}),
    "event_seating_layout_templates": frozenset({SELECT, INSERT, UPDATE}),
    "event_seating_layouts": frozenset({SELECT, INSERT, UPDATE}),
    "event_seating_table_connections": frozenset({SELECT, INSERT, DELETE}),
    "event_seating_tables": frozenset({SELECT, INSERT, DELETE}),
    "events": frozenset({SELECT, INSERT, UPDATE, DELETE}),
    "invites": frozenset({SELECT, INSERT, UPDATE}),
    "legal_acceptances": frozenset({SELECT, INSERT}),
    "legal_documents": frozenset({SELECT, UPDATE}),
    "password_reset_codes": frozenset({SELECT, INSERT, UPDATE}),
    "participant_lineage_declarations": frozenset({SELECT, INSERT, UPDATE, DELETE}),
    "privacy_access_codes": frozenset({SELECT, INSERT, UPDATE}),
    "privacy_access_sessions": frozenset({SELECT, INSERT, UPDATE}),
    "privacy_requests": frozenset({SELECT, INSERT, UPDATE}),
    "profile_avatars": frozenset({SELECT, INSERT, UPDATE}),
    "profile_contact_visibility": frozenset({SELECT, INSERT, UPDATE}),
    "profiles": frozenset({SELECT, INSERT, UPDATE}),
    "prayer_activity_logs": frozenset({SELECT, INSERT, UPDATE, DELETE}),
    "push_notification_deliveries": frozenset({SELECT, INSERT}),
    "push_notification_jobs": frozenset({SELECT, INSERT}),
    "synced_contacts": frozenset({SELECT, INSERT, DELETE}),
    "web_registration_identity_conflicts": frozenset({SELECT, INSERT, UPDATE}),
    "web_registration_intents": frozenset({SELECT, INSERT, UPDATE, DELETE}),
    "web_registration_verification_codes": frozenset({SELECT, INSERT, UPDATE}),
    "web_participant_sessions": frozenset({SELECT, INSERT, UPDATE}),
}

# Privacy-erasure worker role. The worker runs as its own process with its own
# credential, so it receives only the erasure lifecycle surface.
ERASURE_TABLE_PRIVILEGES: dict[str, frozenset[str]] = {
    "admin_feedback": frozenset({SELECT, DELETE}),
    "app_users": frozenset({SELECT, DELETE}),
    "auth_email_verification_codes": frozenset({SELECT, UPDATE, DELETE}),
    "auth_sessions": frozenset({SELECT, UPDATE, DELETE}),
    "auth_set_password_codes": frozenset({SELECT, UPDATE, DELETE}),
    "community_memberships": frozenset({SELECT, DELETE}),
    "device_tokens": frozenset({SELECT, DELETE}),
    "event_registration_answers": frozenset({SELECT, DELETE}),
    "event_registration_option_selections": frozenset({SELECT}),
    "event_registrations": frozenset({SELECT, DELETE}),
    "event_seating_assignments": frozenset({SELECT, DELETE}),
    "events": frozenset({SELECT}),
    "invites": frozenset({SELECT, UPDATE}),
    "legal_acceptances": frozenset({SELECT, DELETE}),
    "participant_lineage_declarations": frozenset({SELECT, DELETE}),
    "password_reset_codes": frozenset({SELECT, UPDATE, DELETE}),
    "privacy_access_codes": frozenset({SELECT, UPDATE, DELETE}),
    "privacy_access_sessions": frozenset({SELECT, UPDATE, DELETE}),
    "privacy_destruction_evidence": frozenset({SELECT, INSERT}),
    "privacy_erasure_notification_outbox": frozenset({SELECT, INSERT, UPDATE}),
    "privacy_financial_review_evidence": frozenset({SELECT, INSERT}),
    "privacy_retained_financial_evidence": frozenset({SELECT, INSERT}),
    "privacy_requests": frozenset({SELECT, UPDATE}),
    "profile_avatars": frozenset({SELECT, DELETE}),
    "profile_contact_visibility": frozenset({SELECT, DELETE}),
    "profiles": frozenset({SELECT, DELETE}),
    "prayer_activity_logs": frozenset({DELETE}),
    "push_notification_deliveries": frozenset({DELETE}),
    "push_notification_jobs": frozenset({DELETE}),
    "synced_contacts": frozenset({DELETE}),
    "web_registration_intents": frozenset({SELECT, DELETE}),
}

# Backup role: a logical backup of the whole database has to read every table.
# The role is read-only and cannot write, create objects or change privileges.
BACKUP_TABLE_PRIVILEGES: dict[str, frozenset[str]] = {
    table: frozenset({SELECT})
    for table in (*APPLICATION_TABLES, ALEMBIC_VERSION_TABLE)
}

TABLE_PRIVILEGES_BY_ROLE: dict[str, dict[str, frozenset[str]]] = {
    ROLE_RUNTIME: RUNTIME_TABLE_PRIVILEGES,
    ROLE_ERASURE: ERASURE_TABLE_PRIVILEGES,
    ROLE_BACKUP: BACKUP_TABLE_PRIVILEGES,
}

_VERB_ORDER = (SELECT, INSERT, UPDATE, DELETE)


def _validate_identifier(value: str, label: str) -> str:
    if not _IDENTIFIER_PATTERN.fullmatch(value):
        raise PrivilegeError(f"{label} is not a valid PostgreSQL identifier")
    return value


def _as_text(value: object) -> str:
    """Return a PostgreSQL value as text.

    PostgreSQL character columns are returned as bytes by some drivers, so
    identifiers and catalogue codes are decoded before they are compared.
    """
    if isinstance(value, bytes):
        return value.decode("utf-8")
    return str(value)


def _quote_literal(value: str) -> str:
    """Return a safe PostgreSQL string literal for a credential value."""
    if "\x00" in value:
        raise PrivilegeError("a credential value must not contain a null byte")
    return "'" + value.replace("'", "''") + "'"


def resolve_dsn() -> str:
    """Return the DSN the privilege tool must use.

    DATABASE_URL is deliberately ignored: the steady-state API runtime
    credential must never be usable to change database privileges.
    """
    dsn = (os.environ.get(_DSN_ENV) or os.environ.get(_DSN_FALLBACK_ENV) or "").strip()
    if not dsn:
        raise PrivilegeError(
            f"{_DSN_ENV} must be set for the privilege tool "
            f"({_DSN_FALLBACK_ENV} is accepted as a fallback)"
        )
    return dsn


def role_passwords() -> dict[str, str]:
    """Return the configured role passwords without ever logging them."""
    passwords: dict[str, str] = {}
    for role, env_name in _ROLE_PASSWORD_ENV.items():
        value = os.environ.get(env_name, "")
        if value.strip():
            passwords[role] = value
    return passwords


async def _execute(connection: AsyncConnection, statement: str) -> None:
    try:
        await connection.execute(text(statement))
    except SQLAlchemyError as exc:
        raise PrivilegeError(
            "a privilege statement was refused by the database: "
            f"{type(exc).__name__}"
        ) from None


async def role_exists(connection: AsyncConnection, role: str) -> bool:
    result = await connection.execute(
        text("SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = :role"),
        {"role": role},
    )
    return result.scalar() is not None


async def create_or_update_role(
    connection: AsyncConnection,
    definition: RoleDefinition,
    password: str | None,
) -> str:
    """Create the role or align an existing role with its attribute contract."""
    name = _validate_identifier(definition.name, "role name")
    attributes = " ".join(
        (
            "SUPERUSER" if definition.superuser else "NOSUPERUSER",
            "CREATEDB" if definition.create_db else "NOCREATEDB",
            "CREATEROLE" if definition.create_role else "NOCREATEROLE",
            "INHERIT" if definition.inherit else "NOINHERIT",
            "BYPASSRLS" if definition.bypass_rls else "NOBYPASSRLS",
        )
    )
    if password is None:
        await _execute(
            connection,
            f"CREATE ROLE {name} WITH LOGIN {attributes}",
        )
        return "created"

    literal = _quote_literal(password)
    if await role_exists(connection, name):
        await _execute(
            connection,
            f"ALTER ROLE {name} WITH LOGIN {attributes} PASSWORD {literal}",
        )
        return "aligned"

    await _execute(
        connection,
        f"CREATE ROLE {name} WITH LOGIN {attributes} PASSWORD {literal}",
    )
    return "created"


async def transfer_application_ownership(connection: AsyncConnection) -> int:
    """Move application-schema ownership to the migrator role."""
    transferred = 0
    rows = await connection.execute(
        text(
            "SELECT c.relname, c.relkind::text AS relkind "
            "FROM pg_catalog.pg_class c "
            "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = :schema "
            "AND c.relkind IN ('r', 'p', 'S', 'v', 'm', 'f')"
        ),
        {"schema": APPLICATION_SCHEMA},
    )
    for relname, relkind in rows.all():
        _validate_identifier(_as_text(relname), "relation name")
        keyword = _RELATION_KIND_KEYWORDS.get(_as_text(relkind))
        if keyword is None:
            continue
        await _execute(
            connection,
            f"ALTER {keyword} {APPLICATION_SCHEMA}.{relname} "
            f"OWNER TO {ROLE_MIGRATOR}",
        )
        transferred += 1
    return transferred


async def bootstrap_roles(connection: AsyncConnection) -> dict[str, int]:
    """Create the service roles and hand the application schema to the migrator."""
    passwords = role_passwords()
    summary: dict[str, int] = {"created": 0, "aligned": 0, "relations": 0}
    for definition in ROLE_DEFINITIONS:
        outcome = await create_or_update_role(
            connection,
            definition,
            passwords.get(definition.name),
        )
        summary[outcome] += 1

    await _execute(
        connection,
        f"ALTER SCHEMA {APPLICATION_SCHEMA} OWNER TO {ROLE_MIGRATOR}",
    )
    await _execute(
        connection,
        f"REVOKE ALL PRIVILEGES ON SCHEMA {APPLICATION_SCHEMA} FROM PUBLIC",
    )
    summary["relations"] = await transfer_application_ownership(connection)

    database_name = _validate_identifier(
        await _current_database(connection),
        "database name",
    )
    await _execute(
        connection,
        f"REVOKE ALL PRIVILEGES ON DATABASE {database_name} FROM PUBLIC",
    )
    await _execute(
        connection,
        f"GRANT CONNECT ON DATABASE {database_name} TO " + ", ".join(ALL_ROLES),
    )
    return summary


def _grant_statement(role: str, table: str, verbs: frozenset[str]) -> str:
    ordered = [verb for verb in _VERB_ORDER if verb in verbs]
    return (
        f"GRANT {', '.join(ordered)} ON TABLE "
        f"{APPLICATION_SCHEMA}.{table} TO {role}"
    )


async def apply_privilege_matrix(connection: AsyncConnection) -> dict[str, int]:
    """Apply the canonical privilege matrix and the fail-closed defaults."""
    applied = 0
    for role in SERVICE_ROLES:
        await _execute(
            connection,
            f"REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA "
            f"{APPLICATION_SCHEMA} FROM {role}",
        )
        await _execute(
            connection,
            f"REVOKE ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA "
            f"{APPLICATION_SCHEMA} FROM {role}",
        )
        await _execute(
            connection,
            f"REVOKE ALL PRIVILEGES ON ALL FUNCTIONS IN SCHEMA "
            f"{APPLICATION_SCHEMA} FROM {role}",
        )

    await _execute(
        connection,
        f"REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA "
        f"{APPLICATION_SCHEMA} FROM PUBLIC",
    )
    await _execute(
        connection,
        f"REVOKE ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA "
        f"{APPLICATION_SCHEMA} FROM PUBLIC",
    )
    await _execute(
        connection,
        f"REVOKE ALL PRIVILEGES ON ALL FUNCTIONS IN SCHEMA "
        f"{APPLICATION_SCHEMA} FROM PUBLIC",
    )
    await _execute(
        connection,
        f"REVOKE ALL PRIVILEGES ON SCHEMA {APPLICATION_SCHEMA} FROM PUBLIC",
    )

    for role in SERVICE_ROLES:
        await _execute(
            connection,
            f"GRANT USAGE ON SCHEMA {APPLICATION_SCHEMA} TO {role}",
        )

    for role, matrix in TABLE_PRIVILEGES_BY_ROLE.items():
        for table, verbs in sorted(matrix.items()):
            _validate_identifier(table, "table name")
            await _execute(connection, _grant_statement(role, table, verbs))
            applied += 1

    # Fail-closed defaults for objects created later. PostgreSQL grants
    # nothing to PUBLIC on tables and sequences by default, and the global
    # form of the function rule is the one that removes the default PUBLIC
    # EXECUTE grant.
    await _execute(
        connection,
        f"ALTER DEFAULT PRIVILEGES FOR ROLE {ROLE_MIGRATOR} "
        f"REVOKE ALL ON TABLES FROM PUBLIC",
    )
    await _execute(
        connection,
        f"ALTER DEFAULT PRIVILEGES FOR ROLE {ROLE_MIGRATOR} "
        f"REVOKE ALL ON SEQUENCES FROM PUBLIC",
    )
    await _execute(
        connection,
        f"ALTER DEFAULT PRIVILEGES FOR ROLE {ROLE_MIGRATOR} "
        f"REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC",
    )
    return {"grants": applied}


@dataclass
class RoleReport:
    """Effective-privilege report for one role."""

    name: str
    exists: bool = False
    superuser: bool = False
    create_role: bool = False
    create_db: bool = False
    inherit: bool = False
    bypass_rls: bool = False
    memberships: list[str] = field(default_factory=list)
    table_privileges: dict[str, list[str]] = field(default_factory=dict)
    schema_privileges: list[str] = field(default_factory=list)
    database_privileges: list[str] = field(default_factory=list)


async def _current_database(connection: AsyncConnection) -> str:
    result = await connection.execute(text("SELECT current_database()"))
    return str(result.scalar())


async def effective_privilege_report(
    connection: AsyncConnection,
) -> dict[str, RoleReport]:
    """Return the effective privileges of every service role."""
    reports: dict[str, RoleReport] = {}
    tables = (*APPLICATION_TABLES, ALEMBIC_VERSION_TABLE)
    database_name = await _current_database(connection)
    for role in ALL_ROLES:
        report = RoleReport(name=role)
        reports[role] = report
        report.exists = await role_exists(connection, role)
        if not report.exists:
            continue

        attributes = await connection.execute(
            text(
                "SELECT rolsuper, rolcreaterole, rolcreatedb, rolinherit, "
                "rolbypassrls FROM pg_catalog.pg_roles WHERE rolname = :role"
            ),
            {"role": role},
        )
        row = attributes.one()
        report.superuser = bool(row[0])
        report.create_role = bool(row[1])
        report.create_db = bool(row[2])
        report.inherit = bool(row[3])
        report.bypass_rls = bool(row[4])

        memberships = await connection.execute(
            text(
                "SELECT member.rolname FROM pg_catalog.pg_auth_members m "
                "JOIN pg_catalog.pg_roles member ON member.oid = m.member "
                "JOIN pg_catalog.pg_roles granted ON granted.oid = m.roleid "
                "WHERE granted.rolname = :role"
            ),
            {"role": role},
        )
        report.memberships = sorted(str(row[0]) for row in memberships.all())

        for table in tables:
            privileges = [
                verb
                for verb in _VERB_ORDER
                if await connection.scalar(
                    text("SELECT has_table_privilege(:role, :table, :verb)"),
                    {
                        "role": role,
                        "table": f"{APPLICATION_SCHEMA}.{table}",
                        "verb": verb,
                    },
                )
            ]
            if privileges:
                report.table_privileges[table] = privileges

        report.schema_privileges = [
            verb
            for verb in ("USAGE", "CREATE")
            if await connection.scalar(
                text("SELECT has_schema_privilege(:role, :target, :verb)"),
                {
                    "role": role,
                    "target": APPLICATION_SCHEMA,
                    "verb": verb,
                },
            )
        ]
        report.database_privileges = [
            verb
            for verb in ("CONNECT", "TEMPORARY", "CREATE")
            if await connection.scalar(
                text("SELECT has_database_privilege(:role, :target, :verb)"),
                {
                    "role": role,
                    "target": database_name,
                    "verb": verb,
                },
            )
        ]
    return reports


async def missing_backup_tables(connection: AsyncConnection) -> list[str]:
    """Return application tables that the backup matrix does not cover."""
    rows = await connection.execute(
        text(
            "SELECT c.relname FROM pg_catalog.pg_class c "
            "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = :schema AND c.relkind = 'r'"
        ),
        {"schema": APPLICATION_SCHEMA},
    )
    existing = {str(row[0]) for row in rows.all()}
    return sorted(existing - set(BACKUP_TABLE_PRIVILEGES))


async def _run(mode: str) -> int:
    dsn = resolve_dsn()
    engine = create_async_engine(dsn)
    try:
        async with engine.connect() as connection:
            async with connection.begin():
                if mode == "bootstrap":
                    summary = await bootstrap_roles(connection)
                    print(
                        "bootstrap complete: "
                        f"roles_created={summary['created']} "
                        f"roles_aligned={summary['aligned']} "
                        f"relations_transferred={summary['relations']}"
                    )
                elif mode == "apply":
                    summary = await apply_privilege_matrix(connection)
                    print(f"privilege matrix applied: grants={summary['grants']}")
                else:
                    reports = await effective_privilege_report(connection)
                    for role, report in sorted(reports.items()):
                        print(f"role={role} exists={report.exists}")
                        for table, verbs in sorted(report.table_privileges.items()):
                            print(f"  {table}: {','.join(verbs)}")
                    missing = await missing_backup_tables(connection)
                    if missing:
                        print("backup matrix is missing tables: " + ", ".join(missing))
    except PrivilegeError as exc:
        print(f"privilege tool refused: {exc}", file=sys.stderr)
        return 1
    except SQLAlchemyError as exc:
        print(f"privilege tool failed: {type(exc).__name__}", file=sys.stderr)
        return 1
    finally:
        await engine.dispose()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.db.privileges",
        description="Manage the PostgreSQL least-privilege role split.",
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument(
        "--bootstrap",
        action="store_true",
        help="create the service roles and transfer schema ownership",
    )
    group.add_argument(
        "--apply",
        action="store_true",
        help="apply the canonical privilege matrix",
    )
    group.add_argument(
        "--verify",
        action="store_true",
        help="report the effective privileges of every role",
    )
    args = parser.parse_args(argv)
    mode = "bootstrap" if args.bootstrap else "apply" if args.apply else "verify"
    return asyncio.run(_run(mode))


if __name__ == "__main__":
    raise SystemExit(main())
