from __future__ import annotations

import hashlib
import ipaddress
import logging
import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import delete, func, select, text, update
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings

# Reuse the existing backend-only HMAC infrastructure so limiter keys stay
# pseudonymous and purpose separated without duplicating secret handling.
from app.core.hashids import _hmac_sha256
from app.db.models.auth import AuthLoginRateLimitBucket, RateLimitAttempt
from app.db.session import AsyncSessionLocal, RateLimitSessionLocal

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RateLimitDecision:
    allowed: bool
    remaining: int
    retry_after_seconds: int
    reset_at: datetime


def _utcnow() -> datetime:
    return datetime.now(UTC)


# ---------------------------------------------------------------------------
# Shared sliding-window admission control
# ---------------------------------------------------------------------------
#
# Algorithm: one row per admitted attempt. A key owns the rows of one scope
# and one bucket key, and an attempt counts while its timestamp is newer than
# the window cut-off, so the window slides exactly as the process-local
# limiter did. The rows hold no personal data: the bucket key is a
# purpose-separated HMAC digest, never a raw address or identifier.
#
# Atomicity: every dimension of one request is locked in a fixed order inside
# a single transaction. The lock is a transaction-scoped advisory lock, so
# concurrent requests for the same key are serialized across API processes
# without a lock table and without blocking unrelated keys. A denied attempt
# rolls the transaction back, so it consumes nothing and creates no row.
#
# Durability: the counters are committed before the business work starts, so
# a failed business transaction never restores an abuse-control budget, and
# the budget survives an API restart.
#
# Cleanup: expired rows are deleted in bounded batches in a transaction
# of their own, so a denied request does not roll the cleanup back and an
# admission never waits for the rows of another request. The cleanup takes a
# dedicated non-blocking advisory lock, so concurrent cleanups skip instead
# of competing for the same rows, and it runs with its own tight timeouts.
# While no traffic arrives the rows stay in place; they never affect an
# admission and later traffic removes them.
#
# Timeouts: the admission and the cleanup run with transaction-local lock
# and statement timeouts, so a contended key or a stalled statement cannot
# hold a request indefinitely and the settings never reach another
# transaction. A timeout of the admission fails closed, a timeout of the
# cleanup is a best-effort failure that leaves the decision untouched.
#
# Cardinality: the rows of one key are bounded by the attempts of one
# window, but the number of keys is not bounded by the limiter. The size of
# the table therefore follows the request rate and the window length: at
# most one row per admitted attempt and dimension, and every row is
# removed once its window closed. The cleanup deletes a bounded batch of
# expired rows per request, which is more than a request creates, so
# sustained traffic keeps the table at the steady state of one window
# instead of letting it grow without bound. Under a flood of unique keys
# the rows of that window are removed by later traffic, and the index on
# expires_at keeps the cleanup cheap.

SHARED_RATE_LIMIT_SCOPE_AUTH_EMAIL = "auth_email"
SHARED_RATE_LIMIT_SCOPE_WEB_REGISTRATION = "web_registration"
SHARED_RATE_LIMIT_SCOPE_PRIVACY_EMAIL = "privacy_email"

_SHARED_RATE_LIMIT_CLEANUP_LIMIT = 256

_STORAGE_ERRORS = (SQLAlchemyError, OSError, TimeoutError)

# Timeout budgets of the shared limiter. They are applied with `SET LOCAL`,
# so they belong to the transaction that sets them and never reach another
# request, another connection or a business transaction.
#
# The admission holds every advisory lock for the time of two indexed count
# queries and one insert, which is milliseconds. Three seconds is far above
# the wait of a realistic burst on a single key and bounds the request path
# if a lock is held by a stalled transaction. The statement timeout is
# larger than the lock timeout, so a single slow statement is reported
# after a lock wait would have been reported.
#
# The cleanup is opportunistic and must never delay the request path, so it
# gets the tighter budgets. A cleanup that hits a timeout is a best-effort
# failure: the expired rows stay in place and the next request removes them.
_ADMISSION_LOCK_TIMEOUT = "3s"
_ADMISSION_STATEMENT_TIMEOUT = "10s"
_CLEANUP_LOCK_TIMEOUT = "1s"
_CLEANUP_STATEMENT_TIMEOUT = "5s"

# The cleanup lock uses the two-argument advisory lock space with a
# reserved class id. PostgreSQL keeps that space apart from the
# one-argument space of the admission locks, so a cleanup can never block
# an admission, and the PR-03 login limiter uses row locks instead of
# advisory locks.
_CLEANUP_LOCK_CLASS_ID = 0x53524C43  # "SRLC"
_CLEANUP_LOCK_OBJECT_ID = 1


class SharedRateLimitUnavailable(Exception):
    """Raised when the shared rate-limit storage cannot be used."""


@dataclass(frozen=True)
class SharedRateLimitDimension:
    """One budget of one request: the scope, the key and the allowance."""

    scope: str
    bucket_key: str
    max_attempts: int


class _SharedRateLimitRejected(Exception):
    """Internal signal that rolls the admission transaction back."""

    def __init__(self, decision: RateLimitDecision) -> None:
        super().__init__("shared rate limit exceeded")
        self.decision = decision


def _advisory_lock_id(scope: str, bucket_key: str) -> int:
    """Derive a stable advisory-lock key from a scope and a bucket key.

    The bucket key is already a purpose-separated HMAC digest, so hashing it
    again leaks nothing and keeps the lock key stable across processes.
    """
    digest = hashlib.sha256(
        f"{scope}\x00{bucket_key}".encode("utf-8")
    ).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


async def _lock_shared_rate_limit_dimensions(
    session: AsyncSession,
    dimensions: Sequence[SharedRateLimitDimension],
) -> None:
    """Lock every dimension in a fixed order for the rest of the transaction."""
    for dimension in dimensions:
        await session.execute(
            text("SELECT pg_advisory_xact_lock(:lock_id)"),
            {
                "lock_id": _advisory_lock_id(
                    dimension.scope,
                    dimension.bucket_key,
                )
            },
        )


async def _apply_transaction_timeouts(
    session: AsyncSession,
    *,
    lock_timeout: str,
    statement_timeout: str,
) -> None:
    """Bound the lock wait and the runtime of the current transaction.

    `SET LOCAL` applies the values to the transaction that sets them: they
    are reset when that transaction ends and never reach another request,
    another connection or a business transaction. The values are module
    constants and never request data.
    """
    await session.execute(
        text(f"SET LOCAL lock_timeout = '{lock_timeout}'"),
    )
    await session.execute(
        text(f"SET LOCAL statement_timeout = '{statement_timeout}'"),
    )


async def _try_lock_shared_rate_limit_cleanup(session: AsyncSession) -> bool:
    """Try to take the dedicated cleanup lock without waiting.

    The lock lives in the two-argument advisory lock space, which PostgreSQL
    keeps apart from the one-argument space of the admission locks. Only one
    cleanup runs at a time, and a cleanup that finds the lock busy skips
    immediately instead of competing for the same expired rows.
    """
    acquired = await session.scalar(
        text(
            "SELECT pg_try_advisory_xact_lock("
            "CAST(:class_id AS integer), CAST(:object_id AS integer))"
        ),
        {
            "class_id": _CLEANUP_LOCK_CLASS_ID,
            "object_id": _CLEANUP_LOCK_OBJECT_ID,
        },
    )
    return bool(acquired)


async def _active_attempts(
    session: AsyncSession,
    dimension: SharedRateLimitDimension,
    *,
    cutoff: datetime,
) -> tuple[int, datetime | None]:
    """Return the active attempt count and the oldest active attempt."""
    count, oldest = (
        await session.execute(
            select(
                func.count(RateLimitAttempt.id),
                func.min(RateLimitAttempt.attempted_at),
            ).where(
                RateLimitAttempt.scope == dimension.scope,
                RateLimitAttempt.bucket_key == dimension.bucket_key,
                RateLimitAttempt.attempted_at > cutoff,
            )
        )
    ).one()
    return int(count or 0), oldest


async def consume_shared_rate_limit(
    dimensions: Sequence[SharedRateLimitDimension],
    *,
    window_seconds: int,
) -> RateLimitDecision:
    """Consume one attempt in every dimension of one request.

    The dimensions are locked in a fixed order inside a single transaction, so
    concurrent requests can never exceed a budget. A denied attempt rolls the
    transaction back and therefore consumes nothing in any dimension. Storage
    failures fail closed with SharedRateLimitUnavailable.
    """
    ordered = sorted(dimensions, key=lambda item: (item.scope, item.bucket_key))
    if not ordered:
        return RateLimitDecision(
            allowed=True,
            remaining=0,
            retry_after_seconds=0,
            reset_at=_utcnow(),
        )

    denied: RateLimitDecision | None = None
    allowed = RateLimitDecision(
        allowed=True,
        remaining=0,
        retry_after_seconds=0,
        reset_at=_utcnow(),
    )
    admission_time: datetime | None = None
    try:
        async with RateLimitSessionLocal() as session:
            async with session.begin():
                # The transaction waits for the advisory locks of its
                # dimensions at most for the admission lock timeout and
                # runs at most for the admission statement timeout. A
                # timeout is a storage failure and fails closed.
                await _apply_transaction_timeouts(
                    session,
                    lock_timeout=_ADMISSION_LOCK_TIMEOUT,
                    statement_timeout=_ADMISSION_STATEMENT_TIMEOUT,
                )
                await _lock_shared_rate_limit_dimensions(session, ordered)
                # The authoritative timestamp is taken after the locks: a
                # request that waited for its key must not be recorded with
                # the timestamp it had before the wait.
                admission_time = _utcnow()
                cutoff = admission_time - timedelta(seconds=window_seconds)

                denial_retry_after = 0
                denial_reset_at = admission_time
                remaining_values: list[int] = []
                reset_values: list[datetime] = []
                for dimension in ordered:
                    count, oldest = await _active_attempts(
                        session,
                        dimension,
                        cutoff=cutoff,
                    )
                    reset_at = (oldest or admission_time) + timedelta(
                        seconds=window_seconds
                    )
                    if count >= dimension.max_attempts:
                        retry_after_seconds = max(
                            int((reset_at - admission_time).total_seconds()),
                            1,
                        )
                        if retry_after_seconds > denial_retry_after:
                            denial_retry_after = retry_after_seconds
                            denial_reset_at = reset_at
                        continue
                    remaining_values.append(
                        max(dimension.max_attempts - count - 1, 0)
                    )
                    reset_values.append(reset_at)

                if denial_retry_after:
                    # Rolling back leaves every counter untouched: a denied
                    # attempt consumes nothing in any dimension.
                    raise _SharedRateLimitRejected(
                        RateLimitDecision(
                            allowed=False,
                            remaining=0,
                            retry_after_seconds=denial_retry_after,
                            reset_at=denial_reset_at,
                        )
                    )

                for dimension in ordered:
                    session.add(
                        RateLimitAttempt(
                            scope=dimension.scope,
                            bucket_key=dimension.bucket_key,
                            attempted_at=admission_time,
                            expires_at=admission_time
                            + timedelta(seconds=window_seconds),
                        )
                    )
                allowed = RateLimitDecision(
                    allowed=True,
                    remaining=min(remaining_values) if remaining_values else 0,
                    retry_after_seconds=0,
                    reset_at=(
                        max(reset_values) if reset_values else admission_time
                    ),
                )
    except _SharedRateLimitRejected as exc:
        denied = exc.decision
    except _STORAGE_ERRORS as exc:
        logger.warning(
            "Shared rate-limit storage is unavailable (%s)",
            type(exc).__name__,
        )
        raise SharedRateLimitUnavailable() from None

    await _delete_expired_rate_limit_attempts(now=admission_time or _utcnow())
    if denied is not None:
        return denied
    return allowed


async def _delete_expired_rate_limit_attempts(*, now: datetime) -> None:
    """Delete a bounded batch of expired attempt rows.

    The cleanup runs in a transaction of its own on the dedicated pool, so a
    denied request does not roll it back, an admission never waits for the
    rows of another request, and the batch stays bounded.

    Only one cleanup runs at a time: the transaction takes a dedicated
    non-blocking advisory lock and skips the cleanup when another
    transaction holds it, so concurrent cleanups do not compete for the same
    expired rows. The lock and the statements of the cleanup are bounded by
    the cleanup timeouts.

    A failing cleanup never affects an admission: the rows stay in place and
    are removed by later traffic.
    """
    try:
        async with RateLimitSessionLocal() as session:
            async with session.begin():
                await _apply_transaction_timeouts(
                    session,
                    lock_timeout=_CLEANUP_LOCK_TIMEOUT,
                    statement_timeout=_CLEANUP_STATEMENT_TIMEOUT,
                )
                if not await _try_lock_shared_rate_limit_cleanup(session):
                    # Another transaction is already cleaning up: skipping
                    # keeps the concurrent cleanups from competing for the
                    # same expired rows.
                    logger.debug(
                        "Shared rate-limit cleanup skipped: another "
                        "transaction holds the cleanup lock"
                    )
                    return
                expired = (
                    select(RateLimitAttempt.id)
                    .where(RateLimitAttempt.expires_at <= now)
                    .order_by(RateLimitAttempt.expires_at)
                    .limit(_SHARED_RATE_LIMIT_CLEANUP_LIMIT)
                )
                await session.execute(
                    delete(RateLimitAttempt).where(
                        RateLimitAttempt.id.in_(expired),
                    ),
                )
    except _STORAGE_ERRORS as exc:
        logger.warning(
            "Shared rate-limit cleanup could not run (%s)",
            type(exc).__name__,
        )


# ---------------------------------------------------------------------------
# Password-login admission control (POST /auth/login)
# ---------------------------------------------------------------------------
#
# Algorithm: one fixed window per bucket, anchored at the first admitted
# attempt. A bucket is the row identified by (scope, bucket_key); it holds
# `window_started_at`, `expires_at` and `attempt_count`. An attempt is
# admitted only when every dimension still has capacity inside its own active
# window. Expired buckets are ignored and reset in place, so they never affect
# admission and a key never accumulates more than one row.
#
# Atomicity: the global, per-IP and account/IP dimensions are locked in that
# fixed order inside one transaction. A denied attempt rolls the whole
# transaction back, so it consumes nothing, extends no window and creates no
# bucket row. Counters are committed before password verification, so they
# survive a rollback of the authentication transaction. A valid password
# releases its own reservation inside that authentication transaction, so
# finalization never needs a second pooled connection while the account lock
# is held.
#
# Cardinality and cleanup: bucket rows are created only for admitted attempts,
# and expired rows are deleted in bounded batches on login traffic. During
# periods without login traffic no cleanup runs; expired rows stay inert and
# are removed by later logins.

_LOGIN_SCOPE_GLOBAL = "global"
_LOGIN_SCOPE_IP = "ip"
_LOGIN_SCOPE_ACCOUNT_IP = "account_ip"

_LOGIN_GLOBAL_BUCKET_KEY = "login-endpoint"
_UNKNOWN_CLIENT_ADDRESS = "unknown"

_LOGIN_IP_KEY_PURPOSE = "login-rate-limit-ip"
_LOGIN_PAIR_KEY_PURPOSE = "login-rate-limit-account-ip"

_IPV6_BUCKET_PREFIX_BITS = 64
_EXPIRED_BUCKET_CLEANUP_LIMIT = 256


class LoginRateLimitError(Exception):
    """Base error for password-login admission control."""


class LoginRateLimitDenied(LoginRateLimitError):
    """Raised when an admission budget is exhausted."""

    def __init__(self, *, retry_after_seconds: int) -> None:
        super().__init__("login rate limit exceeded")
        self.retry_after_seconds = retry_after_seconds


class LoginRateLimitUnavailable(LoginRateLimitError):
    """Raised when shared rate-limit storage cannot be used."""


@dataclass(frozen=True)
class LoginRateLimitConfig:
    window_seconds: int
    pair_max_failures: int
    ip_max_attempts: int
    global_max_attempts: int


@dataclass(frozen=True)
class LoginRateLimitReservation:
    """Identity of the account/IP reservation made by one admitted attempt."""

    pair_bucket_id: UUID
    pair_window_started_at: datetime


def get_login_rate_limit_config(settings: Settings | None = None) -> LoginRateLimitConfig:
    resolved_settings = settings or get_settings()
    return LoginRateLimitConfig(
        window_seconds=resolved_settings.api_login_rate_limit_window_seconds,
        pair_max_failures=(
            resolved_settings.api_login_pair_failure_rate_limit_max_attempts
        ),
        ip_max_attempts=resolved_settings.api_login_ip_rate_limit_max_attempts,
        global_max_attempts=resolved_settings.api_login_global_rate_limit_max_attempts,
    )


def normalize_trusted_client_address(value: str | None) -> str | None:
    """Canonicalize a server-resolved client address.

    Only an address the server itself resolved may be passed in; client
    supplied forwarding headers must never reach this function. IPv4 addresses
    are canonicalized, IPv4-mapped IPv6 addresses collapse to their IPv4 form
    and IPv6 addresses are grouped by their /64 prefix so that address
    rotation inside one network cannot bypass the per-network budget.

    `None` is returned when no valid address is available; callers must treat
    that as a bounded shared bucket, never as a bypass.
    """
    if value is None:
        return None

    candidate = value.strip()
    if not candidate:
        return None

    try:
        address = ipaddress.ip_address(candidate)
    except ValueError:
        return None

    if isinstance(address, ipaddress.IPv6Address):
        mapped = address.ipv4_mapped
        if mapped is not None:
            return mapped.compressed
        network = ipaddress.ip_network(
            f"{address}/{_IPV6_BUCKET_PREFIX_BITS}",
            strict=False,
        )
        return f"{network.network_address.compressed}/{_IPV6_BUCKET_PREFIX_BITS}"

    return address.compressed


def _login_address_identity(client_address: str | None) -> str:
    return normalize_trusted_client_address(client_address) or _UNKNOWN_CLIENT_ADDRESS


def _login_ip_bucket_key(client_address: str | None) -> str:
    return _hmac_sha256(_login_address_identity(client_address), _LOGIN_IP_KEY_PURPOSE)


def _login_pair_bucket_key(normalized_email: str, client_address: str | None) -> str:
    identity = f"{normalized_email}\x00{_login_address_identity(client_address)}"
    return _hmac_sha256(identity, _LOGIN_PAIR_KEY_PURPOSE)


def _retry_after_seconds(expires_at: datetime, now: datetime) -> int:
    remaining = (expires_at - now).total_seconds()
    return max(math.ceil(remaining), 1)


async def _lock_login_bucket(
    session: AsyncSession,
    *,
    scope: str,
    bucket_key: str,
    now: datetime,
    window_seconds: int,
) -> AuthLoginRateLimitBucket:
    """Create the bucket if needed and lock it for the rest of the transaction."""
    await session.execute(
        postgresql_insert(AuthLoginRateLimitBucket)
        .values(
            scope=scope,
            bucket_key=bucket_key,
            window_started_at=now,
            expires_at=now + timedelta(seconds=window_seconds),
            attempt_count=0,
            created_at=now,
            updated_at=now,
        )
        .on_conflict_do_nothing(index_elements=["scope", "bucket_key"])
    )
    bucket = await session.scalar(
        select(AuthLoginRateLimitBucket)
        .where(
            AuthLoginRateLimitBucket.scope == scope,
            AuthLoginRateLimitBucket.bucket_key == bucket_key,
        )
        .with_for_update()
    )
    if bucket is None:  # pragma: no cover - the insert above guarantees a row
        raise LoginRateLimitUnavailable()

    return bucket


async def admit_login_attempt(
    *,
    normalized_email: str,
    client_address: str | None,
) -> LoginRateLimitReservation:
    """Reserve capacity for one password-login attempt in every dimension.

    The global, per-IP and account/IP dimensions are locked in a fixed order
    inside a single transaction. A denied attempt rolls the whole transaction
    back, so it consumes nothing, extends no restriction window and creates no
    bucket row. Storage failures fail closed.
    """
    config = get_login_rate_limit_config()
    now = _utcnow()
    dimensions = (
        (_LOGIN_SCOPE_GLOBAL, _LOGIN_GLOBAL_BUCKET_KEY, config.global_max_attempts),
        (_LOGIN_SCOPE_IP, _login_ip_bucket_key(client_address), config.ip_max_attempts),
        (
            _LOGIN_SCOPE_ACCOUNT_IP,
            _login_pair_bucket_key(normalized_email, client_address),
            config.pair_max_failures,
        ),
    )

    denied: LoginRateLimitDenied | None = None
    try:
        async with AsyncSessionLocal() as session:
            async with session.begin():
                locked: list[tuple[AuthLoginRateLimitBucket, bool]] = []
                retry_after_seconds = 0
                for scope, bucket_key, limit in dimensions:
                    bucket = await _lock_login_bucket(
                        session,
                        scope=scope,
                        bucket_key=bucket_key,
                        now=now,
                        window_seconds=config.window_seconds,
                    )
                    active = bucket.expires_at > now
                    if active and bucket.attempt_count >= limit:
                        retry_after_seconds = max(
                            retry_after_seconds,
                            _retry_after_seconds(bucket.expires_at, now),
                        )
                    locked.append((bucket, active))

                if retry_after_seconds:
                    # Rolling back leaves every bucket, window and counter
                    # untouched: a denied attempt consumes nothing.
                    raise LoginRateLimitDenied(
                        retry_after_seconds=retry_after_seconds,
                    )

                for bucket, active in locked:
                    if active:
                        bucket.attempt_count += 1
                        bucket.updated_at = now
                    else:
                        bucket.window_started_at = now
                        bucket.expires_at = now + timedelta(
                            seconds=config.window_seconds,
                        )
                        bucket.attempt_count = 1
                        bucket.updated_at = now

                pair_bucket = locked[-1][0]
                reservation = LoginRateLimitReservation(
                    pair_bucket_id=pair_bucket.id,
                    pair_window_started_at=pair_bucket.window_started_at,
                )
    except LoginRateLimitDenied as exc:
        denied = exc
    except _STORAGE_ERRORS:
        logger.warning("Login rate-limit storage is unavailable")
        raise LoginRateLimitUnavailable() from None

    await _delete_expired_login_buckets(now=now)
    if denied is not None:
        raise denied

    return reservation


async def release_login_pair_reservation(
    session: AsyncSession,
    reservation: LoginRateLimitReservation,
) -> None:
    """Release only the account/IP reservation made by one valid password.

    The statement runs inside the caller's transaction, so a login that already
    holds the account lock never needs a second pooled connection; the caller
    owns the commit. The update is bound to the reserved bucket identity and
    window, so it can never erase unrelated failures and can never modify a
    newer bucket created after the reserved window expired.
    """
    now = _utcnow()
    try:
        await session.execute(
            update(AuthLoginRateLimitBucket)
            .where(
                AuthLoginRateLimitBucket.id == reservation.pair_bucket_id,
                AuthLoginRateLimitBucket.scope == _LOGIN_SCOPE_ACCOUNT_IP,
                AuthLoginRateLimitBucket.window_started_at
                == reservation.pair_window_started_at,
                AuthLoginRateLimitBucket.expires_at > now,
                AuthLoginRateLimitBucket.attempt_count > 0,
            )
            .values(
                attempt_count=AuthLoginRateLimitBucket.attempt_count - 1,
                updated_at=now,
            ),
        )
    except _STORAGE_ERRORS:
        logger.warning("Login rate-limit storage is unavailable")
        raise LoginRateLimitUnavailable() from None


async def _delete_expired_login_buckets(*, now: datetime) -> None:
    """Delete a bounded batch of expired buckets on a best-effort basis.

    Cleanup only runs on login traffic. While no login traffic arrives, expired
    rows stay in place; they never affect admission and are removed by later
    logins. Locked rows are skipped so cleanup never blocks an admission.
    """
    try:
        async with AsyncSessionLocal() as session:
            async with session.begin():
                expired = (
                    select(AuthLoginRateLimitBucket.id)
                    .where(AuthLoginRateLimitBucket.expires_at <= now)
                    .order_by(AuthLoginRateLimitBucket.expires_at)
                    .limit(_EXPIRED_BUCKET_CLEANUP_LIMIT)
                    .with_for_update(skip_locked=True)
                )
                await session.execute(
                    delete(AuthLoginRateLimitBucket).where(
                        AuthLoginRateLimitBucket.id.in_(expired),
                    ),
                )
    except _STORAGE_ERRORS:
        logger.warning("Login rate-limit cleanup could not run")
