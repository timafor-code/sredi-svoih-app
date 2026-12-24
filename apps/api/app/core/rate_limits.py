from __future__ import annotations

import ipaddress
import logging
import math
from collections import defaultdict, deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings

# Reuse the existing backend-only HMAC infrastructure so limiter keys stay
# pseudonymous and purpose separated without duplicating secret handling.
from app.core.hashids import _hmac_sha256
from app.db.models.auth import AuthLoginRateLimitBucket
from app.db.session import AsyncSessionLocal

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class AuthEmailRateLimitConfig:
    window_seconds: int
    max_attempts: int


@dataclass(frozen=True)
class RateLimitDecision:
    allowed: bool
    remaining: int
    retry_after_seconds: int
    reset_at: datetime


def get_auth_email_rate_limit_config(
    settings: Settings | None = None,
) -> AuthEmailRateLimitConfig:
    resolved_settings = settings or get_settings()
    return AuthEmailRateLimitConfig(
        window_seconds=resolved_settings.api_auth_email_rate_limit_window_seconds,
        max_attempts=resolved_settings.api_auth_email_rate_limit_max_attempts,
    )


def _utcnow() -> datetime:
    return datetime.now(UTC)


class InMemoryAuthEmailRateLimiter:
    """Local helper only; replace with persistent/distributed storage if needed."""

    def __init__(
        self,
        config: AuthEmailRateLimitConfig | None = None,
        *,
        now_fn: Callable[[], datetime] = _utcnow,
    ) -> None:
        self._config = config or get_auth_email_rate_limit_config()
        self._now_fn = now_fn
        self._attempts: dict[str, deque[datetime]] = defaultdict(deque)

    def check(self, key: str) -> RateLimitDecision:
        now = self._now_fn()
        attempts = self._active_attempts(key, now)
        return self._decision(attempts, now)

    def consume(self, key: str) -> RateLimitDecision:
        now = self._now_fn()
        attempts = self._active_attempts(key, now)
        if len(attempts) >= self._config.max_attempts:
            return self._decision(attempts, now)

        attempts.append(now)
        return RateLimitDecision(
            allowed=True,
            remaining=max(self._config.max_attempts - len(attempts), 0),
            retry_after_seconds=0,
            reset_at=attempts[0] + timedelta(seconds=self._config.window_seconds),
        )

    def clear(self, key: str) -> None:
        self._attempts.pop(key, None)

    def _active_attempts(self, key: str, now: datetime) -> deque[datetime]:
        if not key:
            raise ValueError("rate limit key must not be empty")

        attempts = self._attempts[key]
        cutoff = now - timedelta(seconds=self._config.window_seconds)
        while attempts and attempts[0] <= cutoff:
            attempts.popleft()

        return attempts

    def _decision(self, attempts: deque[datetime], now: datetime) -> RateLimitDecision:
        remaining = max(self._config.max_attempts - len(attempts), 0)
        if remaining > 0:
            return RateLimitDecision(
                allowed=True,
                remaining=remaining,
                retry_after_seconds=0,
                reset_at=now + timedelta(seconds=self._config.window_seconds),
            )

        oldest = attempts[0]
        reset_at = oldest + timedelta(seconds=self._config.window_seconds)
        retry_after_seconds = max(int((reset_at - now).total_seconds()), 1)
        return RateLimitDecision(
            allowed=False,
            remaining=0,
            retry_after_seconds=retry_after_seconds,
            reset_at=reset_at,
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

_STORAGE_ERRORS = (SQLAlchemyError, OSError, TimeoutError)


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
