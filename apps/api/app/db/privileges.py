"""PostgreSQL least-privilege roles and the canonical privilege matrix.

This module is the single source of truth for the database privilege split:

- the four service role names and their attribute contract;
- the per-table and per-column privilege matrix for the FastAPI runtime role,
  the privacy-erasure worker role and the backup role;
- an idempotent tool that creates the roles, applies the matrix and reports
  the effective privileges of every role.

The tool never reads DATABASE_URL. It uses API_PRIVILEGES_DSN when it is set,
otherwise the API_PRIVILEGES_HOST / _PORT / _DATABASE / _USER / _PASSWORD
parts, and only then API_DB_DSN, so the steady-state API runtime credential
can never be used to change privileges. Passwords are percent-encoded when a
connection URL is assembled from parts, so generated passwords that contain
reserved URL characters still work.

Commands:

    python -m app.db.privileges --bootstrap
    python -m app.db.privileges --apply
    python -m app.db.privileges --verify

--bootstrap runs with an administrative role: it creates the roles, sets
their passwords and attributes, transfers application-schema ownership to the
migrator role and revokes the database-level PUBLIC defaults.
--apply runs with the migrator role: it applies the privilege matrix and the
fail-closed default privileges.
--verify is read-only. It reports the effective privileges of every role and
exits with a nonzero status when any expected privilege, attribute,
membership or ownership is missing or unexpected.
"""

from __future__ import annotations

import argparse
import asyncio
from dataclasses import dataclass, field
import os
import re
import sys
from urllib.parse import quote

from sqlalchemy import bindparam, text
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

# Privileges that no service role may hold on an application table.
FORBIDDEN_TABLE_VERBS = ("TRUNCATE", "REFERENCES", "TRIGGER")

# Attributes that turn a role into an administrative escalation path.
ELEVATED_ROLE_ATTRIBUTES = (
    "rolsuper",
    "rolcreaterole",
    "rolcreatedb",
    "rolreplication",
    "rolbypassrls",
)

_DSN_ENV = "API_PRIVILEGES_DSN"
_DSN_FALLBACK_ENV = "API_DB_DSN"
_DSN_PART_ENV = {
    "host": "API_PRIVILEGES_HOST",
    "port": "API_PRIVILEGES_PORT",
    "database": "API_PRIVILEGES_DATABASE",
    "user": "API_PRIVILEGES_USER",
    "password": "API_PRIVILEGES_PASSWORD",
}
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
    replication: bool = False


ROLE_DEFINITIONS: tuple[RoleDefinition, ...] = (
    RoleDefinition(ROLE_MIGRATOR),
    RoleDefinition(ROLE_RUNTIME),
    RoleDefinition(ROLE_ERASURE),
    RoleDefinition(ROLE_BACKUP),
)

# Every table the application owns. The list drives the ownership transfer,
# the backup coverage check and the verification report. A migration that
# creates a table must add it here and to the matrix in the same change.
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
    "payment_attempts",
    "payment_refund_operations",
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
    "rate_limit_attempts",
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
    "payment_attempts",
    "payment_refund_operations",
    "privacy_destruction_evidence",
    "privacy_erasure_notification_outbox",
    "privacy_retained_financial_evidence",
    "privacy_financial_review_evidence",
    "community_contacts",
    ALEMBIC_VERSION_TABLE,
)

# FastAPI runtime role: table-level SELECT, INSERT, UPDATE or DELETE.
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
    "communities": frozenset({SELECT, UPDATE}),
    "community_event_locations": frozenset({SELECT, INSERT, UPDATE}),
    "community_memberships": frozenset({SELECT, INSERT, UPDATE}),
    "device_tokens": frozenset({SELECT, INSERT, UPDATE}),
    "event_capacity_units": frozenset({SELECT, INSERT, UPDATE, DELETE}),
    "event_categories": frozenset({SELECT, INSERT, UPDATE}),
    "event_images": frozenset({SELECT, INSERT, UPDATE}),
    "event_import_items": frozenset({SELECT, INSERT, UPDATE}),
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
    "rate_limit_attempts": frozenset({SELECT, INSERT, DELETE}),
    "synced_contacts": frozenset({SELECT, INSERT, UPDATE, DELETE}),
    "web_registration_identity_conflicts": frozenset({SELECT, INSERT, UPDATE}),
    "web_registration_intents": frozenset({SELECT, INSERT, UPDATE, DELETE}),
    "web_registration_verification_codes": frozenset({SELECT, INSERT, UPDATE}),
    "web_participant_sessions": frozenset({SELECT, INSERT, UPDATE}),
}

# Column-level grants of the FastAPI runtime role.
#
# PostgreSQL requires the SELECT privilege on the columns that a statement
# reads in its WHERE clause. The admin audit entry is written with an INSERT
# that returns the generated identifier, so the returned column needs SELECT.
RUNTIME_COLUMN_PRIVILEGES: dict[str, dict[str, frozenset[str]]] = {
    "admin_event_audit_entries": {
        "id": frozenset({SELECT}),
        "created_at": frozenset({SELECT}),
    },
}

# Privacy-erasure worker role. The worker runs as its own process with its own
# credential, so it receives only the erasure lifecycle surface.
ERASURE_TABLE_PRIVILEGES: dict[str, frozenset[str]] = {
    "admin_feedback": frozenset({SELECT, DELETE}),
    "app_users": frozenset({SELECT, UPDATE, DELETE}),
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

# Column-level grants of the privacy-erasure worker role.
#
# A DELETE needs the SELECT privilege on the columns it reads in its WHERE
# clause. The worker deletes by owner only, so it receives the owner column
# and nothing else. The prayer activity content columns stay unreadable: the
# worker may remove a prayer row but can never retrieve what was prayed.
ERASURE_COLUMN_PRIVILEGES: dict[str, dict[str, frozenset[str]]] = {
    "prayer_activity_logs": {"user_id": frozenset({SELECT})},
    "push_notification_deliveries": {"user_id": frozenset({SELECT})},
    "push_notification_jobs": {"target_user_id": frozenset({SELECT})},
    "synced_contacts": {"user_id": frozenset({SELECT})},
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

COLUMN_PRIVILEGES_BY_ROLE: dict[str, dict[str, dict[str, frozenset[str]]]] = {
    ROLE_RUNTIME: RUNTIME_COLUMN_PRIVILEGES,
    ROLE_ERASURE: ERASURE_COLUMN_PRIVILEGES,
    ROLE_BACKUP: {},
}

_VERB_ORDER = (SELECT, INSERT, UPDATE, DELETE)


def _as_text(value: object) -> str:
    """Return a PostgreSQL value as text.

    PostgreSQL character columns are returned as bytes by some drivers, so
    identifiers and catalogue codes are decoded before they are compared.
    """
    if isinstance(value, bytes):
        return value.decode("utf-8")
    return str(value)


def _validate_identifier(value: str, label: str) -> str:
    if not _IDENTIFIER_PATTERN.fullmatch(value):
        raise PrivilegeError(f"{label} is not a valid PostgreSQL identifier")
    return value


def _quote_literal(value: str) -> str:
    """Return a safe PostgreSQL string literal for a credential value."""
    if "\x00" in value:
        raise PrivilegeError("a credential value must not contain a null byte")
    return "'" + value.replace("'", "''") + "'"


def _quote_url_component(value: str) -> str:
    """Percent-encode a value so it is safe inside a connection URL."""
    return quote(value, safe="")


def _dsn_from_parts() -> str | None:
    """Assemble a connection URL from discrete parts, with a safe password."""
    parts = {key: os.environ.get(env_name, "").strip() for key, env_name in _DSN_PART_ENV.items()}
    if not parts["host"] or not parts["database"] or not parts["user"]:
        return None
    host = parts["host"]
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    port = parts["port"] or "5432"
    if not port.isdigit() or not 1 <= int(port) <= 65535:
        raise PrivilegeError("the configured database port is not a valid port")
    credentials = _quote_url_component(parts["user"])
    if parts["password"]:
        credentials = f"{credentials}:{_quote_url_component(parts['password'])}"
    return (
        f"postgresql+asyncpg://{credentials}@{host}:{port}/"
        f"{_quote_url_component(parts['database'])}"
    )


def resolve_dsn() -> str:
    """Return the DSN the privilege tool must use.

    DATABASE_URL is deliberately ignored: the steady-state API runtime
    credential must never be usable to change database privileges.
    """
    dsn = (os.environ.get(_DSN_ENV) or "").strip()
    if not dsn:
        dsn = _dsn_from_parts() or ""
    if not dsn:
        dsn = (os.environ.get(_DSN_FALLBACK_ENV) or "").strip()
    if not dsn:
        raise PrivilegeError(
            f"{_DSN_ENV} must be set for the privilege tool "
            f"({_DSN_FALLBACK_ENV} is accepted as a fallback)"
        )
    if not dsn.startswith("postgresql+asyncpg://"):
        raise PrivilegeError(
            "the privilege tool requires a postgresql+asyncpg connection URL"
        )
    if "@" not in dsn.split("://", 1)[-1]:
        raise PrivilegeError(
            "the privilege tool requires an explicit user in the connection URL"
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


def _redact_statement(statement: str) -> str:
    """Return a statement with every quoted literal removed.

    The statements carry role passwords, so the failing statement is only
    reported with its literals redacted.
    """
    return re.sub(r"'[^']*'", "'<redacted>'", statement)


async def _execute(connection: AsyncConnection, statement: str) -> None:
    try:
        await connection.execute(text(statement))
    except SQLAlchemyError as exc:
        raise PrivilegeError(
            f"a privilege statement was refused by the database "
            f"({type(exc).__name__}): {_redact_statement(statement)}"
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
            "REPLICATION" if definition.replication else "NOREPLICATION",
        )
    )
    if password is None:
        if await role_exists(connection, name):
            await _execute(
                connection,
                f"ALTER ROLE {name} WITH LOGIN {attributes}",
            )
            return "aligned"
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


async def _extension_owned_relations(connection: AsyncConnection) -> set[str]:
    rows = await connection.execute(
        text(
            "SELECT c.relname FROM pg_catalog.pg_depend d "
            "JOIN pg_catalog.pg_class c ON c.oid = d.objid "
            "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
            "WHERE d.deptype = 'e' AND n.nspname = :schema"
        ),
        {"schema": APPLICATION_SCHEMA},
    )
    return {_as_text(row[0]) for row in rows.all()}


async def _extension_owned_functions(connection: AsyncConnection) -> set[str]:
    rows = await connection.execute(
        text(
            "SELECT p.proname FROM pg_catalog.pg_depend d "
            "JOIN pg_catalog.pg_proc p ON p.oid = d.objid "
            "JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace "
            "WHERE d.deptype = 'e' AND n.nspname = :schema"
        ),
        {"schema": APPLICATION_SCHEMA},
    )
    return {_as_text(row[0]) for row in rows.all()}


async def application_function_names(connection: AsyncConnection) -> list[str]:
    """Return the application-owned functions of the application schema.

    Functions installed by an extension are excluded: their ownership belongs
    to the extension and must not be transferred.
    """
    excluded = await _extension_owned_functions(connection)
    rows = await connection.execute(
        text(
            "SELECT p.proname FROM pg_catalog.pg_proc p "
            "JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace "
            "WHERE n.nspname = :schema"
        ),
        {"schema": APPLICATION_SCHEMA},
    )
    names = {_as_text(row[0]) for row in rows.all()}
    return sorted(names - excluded)


async def transfer_application_ownership(connection: AsyncConnection) -> dict[str, int]:
    """Move application-schema ownership to the migrator role.

    Only the objects the application owns are transferred: the canonical table
    list, the Alembic revision table and the application functions. Objects
    that belong to an extension keep their extension ownership.
    """
    excluded_relations = await _extension_owned_relations(connection)
    transferred_relations = 0
    rows = await connection.execute(
        text(
            "SELECT c.relname, c.relkind::text AS relkind "
            "FROM pg_catalog.pg_class c "
            "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = :schema "
            "AND c.relkind IN ('r', 'p', 'S', 'v', 'm')"
        ),
        {"schema": APPLICATION_SCHEMA},
    )
    application_objects = set(APPLICATION_TABLES) | {ALEMBIC_VERSION_TABLE}
    for relname, relkind in rows.all():
        name = _as_text(relname)
        if name in excluded_relations or name not in application_objects:
            continue
        keyword = _RELATION_KIND_KEYWORDS.get(_as_text(relkind))
        if keyword is None:
            continue
        await _execute(
            connection,
            f"ALTER {keyword} {APPLICATION_SCHEMA}.{name} "
            f"OWNER TO {ROLE_MIGRATOR}",
        )
        transferred_relations += 1

    transferred_functions = 0
    for function_name in await application_function_names(connection):
        _validate_identifier(function_name, "function name")
        await _execute(
            connection,
            f"ALTER FUNCTION {APPLICATION_SCHEMA}.{function_name}() "
            f"OWNER TO {ROLE_MIGRATOR}",
        )
        transferred_functions += 1

    return {
        "relations": transferred_relations,
        "functions": transferred_functions,
    }


async def bootstrap_roles(connection: AsyncConnection) -> dict[str, int]:
    """Create the service roles and hand the application schema to the migrator."""
    passwords = role_passwords()
    summary: dict[str, int] = {"created": 0, "aligned": 0}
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
    summary.update(await transfer_application_ownership(connection))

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


def _column_grant_statement(
    role: str,
    table: str,
    columns: dict[str, frozenset[str]],
) -> str:
    parts = []
    for column in sorted(columns):
        verbs = [verb for verb in _VERB_ORDER if verb in columns[column]]
        parts.append(f"{', '.join(verbs)} ({column})")
    return (
        f"GRANT {', '.join(parts)} ON TABLE "
        f"{APPLICATION_SCHEMA}.{table} TO {role}"
    )


async def _existing_column_privileges(
    connection: AsyncConnection,
    role: str,
) -> list[tuple[str, str, str, bool]]:
    """Return the column grants of a role with their grant option state."""
    rows = await connection.execute(
        text(
            "SELECT c.relname, a.attname, x.privilege_type, x.is_grantable "
            "FROM pg_catalog.pg_attribute a "
            "JOIN pg_catalog.pg_class c ON c.oid = a.attrelid "
            "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
            "CROSS JOIN LATERAL aclexplode(a.attacl) AS x "
            "JOIN pg_catalog.pg_roles g ON g.oid = x.grantee "
            "WHERE n.nspname = :schema AND c.relkind = 'r' "
            "AND a.attnum > 0 AND NOT a.attisdropped "
            "AND g.rolname = :role"
        ),
        {"schema": APPLICATION_SCHEMA, "role": role},
    )
    return [
        (
            _as_text(row[0]),
            _as_text(row[1]),
            _as_text(row[2]),
            bool(row[3]),
        )
        for row in rows.all()
    ]


async def _assert_no_unexpected_memberships(
    connection: AsyncConnection,
) -> None:
    """Refuse to apply the matrix while a service role can assume another role.

    A membership is an escalation path even for a role with NOINHERIT, because
    the member may still assume the granted role. The tool reports the
    violation and never revokes a membership on its own.
    """
    rows = await connection.execute(
        text(
            "SELECT member.rolname, granted.rolname "
            "FROM pg_catalog.pg_auth_members m "
            "JOIN pg_catalog.pg_roles member ON member.oid = m.member "
            "JOIN pg_catalog.pg_roles granted ON granted.oid = m.roleid "
            "WHERE member.rolname IN :names"
        ).bindparams(bindparam("names", expanding=True)),
        {"names": list(ALL_ROLES)},
    )
    memberships = [(_as_text(row[0]), _as_text(row[1])) for row in rows.all()]
    if memberships:
        detail = ", ".join(f"{member} in {granted}" for member, granted in memberships)
        raise PrivilegeError(
            "the privilege matrix was not applied because a service role has "
            f"an unexpected membership: {detail}"
        )


async def _assert_application_ownership(
    connection: AsyncConnection,
) -> None:
    """Refuse to apply the matrix while the migrator role does not own the schema."""
    owner = await connection.scalar(
        text(
            "SELECT pg_catalog.pg_get_userbyid(nspowner) "
            "FROM pg_catalog.pg_namespace WHERE nspname = :schema"
        ),
        {"schema": APPLICATION_SCHEMA},
    )
    if owner != ROLE_MIGRATOR:
        raise PrivilegeError(
            "the privilege matrix was not applied because the application "
            f"schema is owned by {owner}, expected {ROLE_MIGRATOR}"
        )


async def apply_privilege_matrix(connection: AsyncConnection) -> dict[str, int]:
    """Apply the canonical privilege matrix and the fail-closed defaults."""
    await _assert_no_unexpected_memberships(connection)
    await _assert_application_ownership(connection)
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

    for role, matrix in COLUMN_PRIVILEGES_BY_ROLE.items():
        expected_by_table: dict[str, dict[str, frozenset[str]]] = {}
        for table, columns in matrix.items():
            _validate_identifier(table, "table name")
            for column in columns:
                _validate_identifier(column, "column name")
            expected_by_table[table] = dict(columns)
        for table_name, column, privilege, is_grantable in (
            await _existing_column_privileges(connection, role)
        ):
            expected = expected_by_table.get(table_name, {}).get(
                column, frozenset()
            )
            if privilege not in expected:
                await _execute(
                    connection,
                    f"REVOKE {privilege} ({column}) ON TABLE "
                    f"{APPLICATION_SCHEMA}.{table_name} FROM {role}",
                )
            elif is_grantable:
                # The matrix never carries a grant option, so an inherited
                # one is removed before the grant is reissued.
                await _execute(
                    connection,
                    f"REVOKE GRANT OPTION FOR {privilege} ({column}) ON TABLE "
                    f"{APPLICATION_SCHEMA}.{table_name} FROM {role}",
                )
        for table, columns in sorted(matrix.items()):
            await _execute(
                connection,
                _column_grant_statement(role, table, columns),
            )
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
    replication: bool = False
    can_login: bool = False
    memberships: list[str] = field(default_factory=list)
    escalation_paths: list[str] = field(default_factory=list)
    table_privileges: dict[str, list[str]] = field(default_factory=dict)
    column_privileges: dict[str, list[str]] = field(default_factory=dict)
    forbidden_privileges: list[str] = field(default_factory=list)
    grant_options: list[str] = field(default_factory=list)
    public_column_privileges: list[str] = field(default_factory=list)
    column_grant_options: list[str] = field(default_factory=list)
    schema_privileges: list[str] = field(default_factory=list)
    database_privileges: list[str] = field(default_factory=list)
    owned_objects: list[str] = field(default_factory=list)


async def _current_database(connection: AsyncConnection) -> str:
    result = await connection.execute(text("SELECT current_database()"))
    return str(result.scalar())


async def _membership_graph(connection: AsyncConnection) -> list[tuple[str, str]]:
    rows = await connection.execute(
        text(
            "SELECT member.rolname, granted.rolname "
            "FROM pg_catalog.pg_auth_members m "
            "JOIN pg_catalog.pg_roles member ON member.oid = m.member "
            "JOIN pg_catalog.pg_roles granted ON granted.oid = m.roleid"
        )
    )
    return [(_as_text(row[0]), _as_text(row[1])) for row in rows.all()]


async def _escalation_paths(
    connection: AsyncConnection,
    graph: list[tuple[str, str]],
) -> dict[str, list[str]]:
    """Return the roles each service role can assume, directly or transitively.

    The membership direction is the one that matters for escalation: a role
    that is a member of another role can assume that role, so the chain is
    followed upwards.
    """
    parents: dict[str, set[str]] = {}
    for member, granted in graph:
        parents.setdefault(member, set()).add(granted)

    elevated = await connection.execute(
        text(
            "SELECT rolname FROM pg_catalog.pg_roles WHERE "
            + " OR ".join(ELEVATED_ROLE_ATTRIBUTES)
        )
    )
    elevated_roles = {_as_text(row[0]) for row in elevated.all()}

    paths: dict[str, list[str]] = {}
    for role in ALL_ROLES:
        seen: set[str] = set()
        queue = list(parents.get(role, ()))
        while queue:
            current = queue.pop()
            if current in seen:
                continue
            seen.add(current)
            queue.extend(parents.get(current, ()))
        paths[role] = sorted(seen)
    return {
        role: sorted(
            ancestor
            for ancestor in ancestors
            if ancestor in elevated_roles
        )
        for role, ancestors in paths.items()
    }


async def effective_privilege_report(
    connection: AsyncConnection,
) -> dict[str, RoleReport]:
    """Return the effective privileges of every service role."""
    reports: dict[str, RoleReport] = {}
    tables = (*APPLICATION_TABLES, ALEMBIC_VERSION_TABLE)
    database_name = await _current_database(connection)
    graph = await _membership_graph(connection)
    escalation = await _escalation_paths(connection, graph)

    for role in ALL_ROLES:
        report = RoleReport(name=role)
        reports[role] = report
        report.exists = await role_exists(connection, role)
        if not report.exists:
            continue

        attributes = await connection.execute(
            text(
                "SELECT rolsuper, rolcreaterole, rolcreatedb, rolinherit, "
                "rolbypassrls, rolreplication, rolcanlogin "
                "FROM pg_catalog.pg_roles WHERE rolname = :role"
            ),
            {"role": role},
        )
        row = attributes.one()
        report.superuser = bool(row[0])
        report.create_role = bool(row[1])
        report.create_db = bool(row[2])
        report.inherit = bool(row[3])
        report.bypass_rls = bool(row[4])
        report.replication = bool(row[5])
        report.can_login = bool(row[6])

        parents: dict[str, set[str]] = {}
        for member, granted in graph:
            parents.setdefault(member, set()).add(granted)
        report.memberships = sorted(parents.get(role, ()))
        report.escalation_paths = escalation.get(role, [])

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
            forbidden = [
                verb
                for verb in FORBIDDEN_TABLE_VERBS
                if await connection.scalar(
                    text("SELECT has_table_privilege(:role, :table, :verb)"),
                    {
                        "role": role,
                        "table": f"{APPLICATION_SCHEMA}.{table}",
                        "verb": verb,
                    },
                )
            ]
            if forbidden:
                report.forbidden_privileges.append(
                    f"{table}: {','.join(forbidden)}"
                )

        column_rows = await connection.execute(
            text(
                "SELECT c.relname, a.attname, x.privilege_type, x.is_grantable, "
                "CASE WHEN x.grantee = 0 THEN 'PUBLIC' ELSE g.rolname END "
                "FROM pg_catalog.pg_attribute a "
                "JOIN pg_catalog.pg_class c ON c.oid = a.attrelid "
                "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
                "CROSS JOIN LATERAL aclexplode(a.attacl) AS x "
                "LEFT JOIN pg_catalog.pg_roles g ON g.oid = x.grantee "
                "WHERE n.nspname = :schema AND c.relkind = 'r' "
                "AND a.attnum > 0 AND NOT a.attisdropped "
                "AND (x.grantee = 0 OR g.rolname = :role)"
            ),
            {"schema": APPLICATION_SCHEMA, "role": role},
        )
        column_map: dict[str, list[str]] = {}
        public_columns: set[str] = set()
        grant_option_columns: set[str] = set()
        for table, column, privilege, is_grantable, grantee in column_rows.all():
            key = f"{_as_text(table)}.{_as_text(column)}"
            grantee_name = _as_text(grantee)
            if grantee_name == "PUBLIC":
                public_columns.add(key)
                continue
            column_map.setdefault(key, []).append(_as_text(privilege))
            if is_grantable:
                grant_option_columns.add(key)
        report.column_privileges = column_map
        report.public_column_privileges = sorted(public_columns)
        report.column_grant_options = sorted(grant_option_columns)

        grant_rows = await connection.execute(
            text(
                "SELECT c.relname FROM pg_catalog.pg_class c "
                "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
                "CROSS JOIN LATERAL aclexplode(c.relacl) AS x "
                "JOIN pg_catalog.pg_roles g ON g.oid = x.grantee "
                "WHERE n.nspname = :schema AND c.relkind = 'r' "
                "AND x.is_grantable AND g.rolname = :role"
            ),
            {"schema": APPLICATION_SCHEMA, "role": role},
        )
        report.grant_options = sorted({_as_text(row[0]) for row in grant_rows.all()})

        owned = await connection.execute(
            text(
                "SELECT c.relname FROM pg_catalog.pg_class c "
                "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = :schema AND c.relkind = 'r' "
                "AND pg_catalog.pg_get_userbyid(c.relowner) = :role"
            ),
            {"schema": APPLICATION_SCHEMA, "role": role},
        )
        report.owned_objects = sorted({_as_text(row[0]) for row in owned.all()})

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
    existing = {_as_text(row[0]) for row in rows.all()}
    return sorted(existing - set(BACKUP_TABLE_PRIVILEGES))


ROLE_DEFINITION_BY_NAME: dict[str, RoleDefinition] = {
    definition.name: definition for definition in ROLE_DEFINITIONS
}


def _role_attribute_problems(role: str, report: RoleReport) -> list[str]:
    """Return every role attribute that does not match its definition.

    The check covers every service role, the migrator included, and every
    attribute that could turn the role into an escalation path.
    """
    definition = ROLE_DEFINITION_BY_NAME[role]
    problems: list[str] = []

    def compare(label: str, actual: bool, expected: bool) -> None:
        if actual == expected:
            return
        if actual:
            problems.append(f"role {role} must not {label}")
        else:
            problems.append(f"role {role} must {label}")

    compare("be a superuser", report.superuser, definition.superuser)
    compare("create roles", report.create_role, definition.create_role)
    compare("create databases", report.create_db, definition.create_db)
    compare("inherit privileges", report.inherit, definition.inherit)
    compare("bypass row security", report.bypass_rls, definition.bypass_rls)
    compare("replicate", report.replication, definition.replication)
    compare("log in", report.can_login, definition.login)
    return problems


async def verification_problems(
    connection: AsyncConnection,
) -> tuple[list[str], dict[str, RoleReport]]:
    """Return every reason the live database does not match the matrix."""
    reports = await effective_privilege_report(connection)
    problems: list[str] = []

    for role in ALL_ROLES:
        report = reports[role]
        if not report.exists:
            problems.append(f"role {role} is missing")
            continue
        problems.extend(_role_attribute_problems(role, report))
        if report.memberships:
            problems.append(
                f"role {role} is a member of {', '.join(report.memberships)}"
            )
        if report.escalation_paths:
            problems.append(
                f"role {role} can assume {', '.join(report.escalation_paths)}"
            )

    for role in SERVICE_ROLES:
        report = reports[role]
        matrix = TABLE_PRIVILEGES_BY_ROLE[role]
        column_matrix = COLUMN_PRIVILEGES_BY_ROLE[role]
        for table in (*APPLICATION_TABLES, ALEMBIC_VERSION_TABLE):
            expected = set(matrix.get(table, frozenset()))
            actual = set(report.table_privileges.get(table, ()))
            if actual != expected:
                problems.append(
                    f"role {role} has {sorted(actual) or ['no']} on {table}, "
                    f"expected {sorted(expected) or ['no']}"
                )
        expected_columns: dict[str, set[str]] = {}
        for table, columns in column_matrix.items():
            for column, verbs in columns.items():
                expected_columns[f"{table}.{column}"] = set(verbs)
        actual_columns = {
            key: set(privileges)
            for key, privileges in report.column_privileges.items()
        }
        for key in sorted(set(expected_columns) | set(actual_columns)):
            expected = expected_columns.get(key, set())
            actual = actual_columns.get(key, set())
            if actual != expected:
                problems.append(
                    f"role {role} has column {key} {sorted(actual) or ['no']}, "
                    f"expected {sorted(expected) or ['no']}"
                )
        if report.column_grant_options:
            problems.append(
                f"role {role} holds column grant options on "
                + ", ".join(report.column_grant_options)
            )
        if report.forbidden_privileges:
            problems.append(
                f"role {role} holds forbidden privileges: "
                + ", ".join(report.forbidden_privileges)
            )
        if report.grant_options:
            problems.append(
                f"role {role} holds grant options on "
                + ", ".join(report.grant_options)
            )
        if report.owned_objects:
            problems.append(
                f"role {role} owns application objects: "
                + ", ".join(report.owned_objects)
            )
        if "CREATE" in report.schema_privileges:
            problems.append(f"role {role} may create objects in the schema")
        if report.database_privileges != ["CONNECT"]:
            problems.append(
                f"role {role} holds database privileges "
                f"{', '.join(report.database_privileges) or ['none']}"
            )

    public_columns = sorted(
        {
            key
            for report in reports.values()
            for key in report.public_column_privileges
        }
    )
    if public_columns:
        problems.append(
            "columns are granted to PUBLIC: " + ", ".join(public_columns)
        )

    for role in SERVICE_ROLES:
        report = reports[role]
        if role == ROLE_RUNTIME:
            for table in RUNTIME_DENIED_TABLES:
                if report.table_privileges.get(table):
                    problems.append(
                        f"role {role} reaches the denied table {table}"
                    )
                reached_columns = [
                    key
                    for key in report.column_privileges
                    if key.startswith(f"{table}.")
                ]
                if reached_columns:
                    problems.append(
                        f"role {role} reaches the denied table {table}"
                    )

    schema_owner = await connection.scalar(
        text(
            "SELECT pg_catalog.pg_get_userbyid(nspowner) "
            "FROM pg_catalog.pg_namespace WHERE nspname = :schema"
        ),
        {"schema": APPLICATION_SCHEMA},
    )
    if schema_owner != ROLE_MIGRATOR:
        problems.append(
            f"the application schema is owned by {schema_owner}, "
            f"expected {ROLE_MIGRATOR}"
        )

    for table in APPLICATION_TABLES:
        owner = await connection.scalar(
            text(
                "SELECT pg_catalog.pg_get_userbyid(c.relowner) "
                "FROM pg_catalog.pg_class c "
                "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = :schema AND c.relname = :table"
            ),
            {"schema": APPLICATION_SCHEMA, "table": table},
        )
        if owner != ROLE_MIGRATOR:
            problems.append(
                f"table {table} is owned by {owner}, expected {ROLE_MIGRATOR}"
            )

    missing = await missing_backup_tables(connection)
    if missing:
        problems.append(
            "the backup matrix does not cover: " + ", ".join(missing)
        )

    return problems, reports


async def _run(mode: str) -> int:
    try:
        dsn = resolve_dsn()
    except PrivilegeError as exc:
        print(f"privilege tool refused: {exc}", file=sys.stderr)
        return 1
    try:
        engine = create_async_engine(dsn)
    except SQLAlchemyError as exc:
        print(
            f"privilege tool refused the connection settings: "
            f"{type(exc).__name__}",
            file=sys.stderr,
        )
        return 1
    try:
        async with engine.connect() as connection:
            async with connection.begin():
                if mode == "bootstrap":
                    summary = await bootstrap_roles(connection)
                    print(
                        "bootstrap complete: "
                        f"roles_created={summary['created']} "
                        f"roles_aligned={summary['aligned']} "
                        f"relations_transferred={summary['relations']} "
                        f"functions_transferred={summary['functions']}"
                    )
                elif mode == "apply":
                    summary = await apply_privilege_matrix(connection)
                    print(f"privilege matrix applied: grants={summary['grants']}")
                else:
                    problems, reports = await verification_problems(connection)
                    for role, report in sorted(reports.items()):
                        print(f"role={role} exists={report.exists}")
                        for table, verbs in sorted(report.table_privileges.items()):
                            print(f"  {table}: {','.join(verbs)}")
                        for key, verbs in sorted(report.column_privileges.items()):
                            print(f"  {key}: {','.join(verbs)}")
                    if problems:
                        print(
                            "verification failed:",
                            file=sys.stderr,
                        )
                        for problem in problems:
                            print(f"  {problem}", file=sys.stderr)
                        return 1
                    print("verification passed")
    except PrivilegeError as exc:
        print(f"privilege tool refused: {exc}", file=sys.stderr)
        return 1
    except SQLAlchemyError as exc:
        print(
            f"privilege tool failed: {type(exc).__name__}",
            file=sys.stderr,
        )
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
