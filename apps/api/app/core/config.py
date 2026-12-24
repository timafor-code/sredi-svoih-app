from base64 import b64decode
from binascii import Error as BinasciiError
from collections.abc import Sequence
from functools import lru_cache
from ipaddress import IPv4Address, IPv6Address, ip_address
import re
from urllib.parse import SplitResult, urlsplit, urlunsplit

from typing import Literal

from pydantic import (
    AliasChoices,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

_DB_DSN_ENV = "DATABASE" + "_URL"
_SUPABASE_SIGNING_KEY_ENV = "SUPABASE" + "_JWT_SECRET"
_PRODUCTION_APP_ENV = "production"
_PRODUCTION_DB_SCHEME = "postgresql+asyncpg"
_LOCAL_JWT_SECRET = "local-dev-jwt-secret-change-me-minimum-32-bytes"
_LOCAL_TOKEN_HASH_SECRET = "local-dev-token-hash-secret-change-me-minimum-32-bytes"
_LOCAL_DB_DSN = "postgresql+asyncpg://sredi_api:sredi_api@localhost:55432/sredi_api"
_LOCAL_EMAIL_FROM_ADDRESS = "dev-null@example.invalid"
_LOCAL_CORS_ALLOWED_ORIGINS = (
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    "http://localhost:8081",
    "http://127.0.0.1:8081",
)

# Signing and hashing secrets must carry at least 32 bytes with enough variety
# to exclude obvious placeholders. These are minimum hygiene gates only: passing
# them does not prove that a value was generated randomly.
_MIN_SECRET_BYTES = 32
_MIN_SECRET_DISTINCT_CHARACTERS = 8
_MAX_REPEATED_PATTERN_PERIOD = 64
_ERASURE_NOTIFICATION_KEY_BYTES = 32

# Committed local/example values that must never reach production.
_KNOWN_DEVELOPMENT_SECRETS = frozenset(
    {
        _LOCAL_JWT_SECRET,
        _LOCAL_TOKEN_HASH_SECRET,
        "c3JlZGktbG9jYWwtZXJhc3VyZS1rZXktMzItYnl0ZSE=",
        "sredi_local_avatar_access",
        "sredi_local_avatar_secret_minio_only",
    }
)
_KNOWN_WEAK_SECRETS = frozenset(
    {
        "123456",
        "12345678",
        "1234567890",
        "abc123",
        "admin",
        "apikey",
        "api-key",
        "change-me",
        "changeme",
        "default",
        "dev",
        "development",
        "hash",
        "jwt",
        "jwt-secret",
        "jwtsecret",
        "letmein",
        "local",
        "none",
        "null",
        "password",
        "qwerty",
        "secret",
        "secret-key",
        "secretkey",
        "sredi-svoih",
        "sredi-svoih-api",
        "sredi-svoih-app",
        "sredi_svoih",
        "supersecret",
        "test",
        "testing",
        "token",
        "undefined",
    }
)
_PLACEHOLDER_TOKENS = frozenset(
    {
        "change",
        "changeme",
        "dummy",
        "example",
        "examples",
        "fake",
        "fill",
        "here",
        "insert",
        "notsecret",
        "placeholder",
        "replace",
        "sample",
        "tbd",
        "todo",
        "unset",
        "xxx",
        "xxxx",
        "your",
        "yours",
    }
)
_PLACEHOLDER_PHRASES = (
    "change-me",
    "change_me",
    "dev-only",
    "insecure",
    "local-dev",
    "localdev",
    "not-a-secret",
    "not_a_secret",
    "replace-with",
    "replace_with",
    "test-only",
    "your-api",
    "your-key",
    "your-secret",
    "your-token",
)
_DEVELOPMENT_HOST_SUFFIXES = (".local", ".localhost", ".internal", ".test")
_HOSTNAME_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_HOSTNAME_PATTERN = re.compile(rf"{_HOSTNAME_LABEL}(?:\.{_HOSTNAME_LABEL})+")

# Characters that can appear in a DNS name, a Docker service name or an IP
# literal. Anything else, including whitespace and control characters, makes a
# hostname malformed.
_HOSTNAME_ALLOWED_CHARACTERS = frozenset(
    "abcdefghijklmnopqrstuvwxyz"
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    "0123456789"
    "-_.:%"
)


class ConfigurationValidationError(RuntimeError):
    """Fail-closed configuration error that never carries configuration values."""

    def __init__(self, problems: Sequence[str], *, production: bool = False) -> None:
        self.problems: tuple[str, ...] = tuple(problems)
        self.production = production
        scope = "Production configuration" if production else "Configuration"
        super().__init__(f"{scope} validation failed: " + "; ".join(self.problems))


class Settings(BaseSettings):
    app_name: str = "sredi-svoih-api"
    app_env: str = "local"
    api_version: str = "0.1.0-local"
    git_sha: str | None = None
    log_level: str = "INFO"
    api_jwt_secret: str = _LOCAL_JWT_SECRET
    api_access_token_ttl_minutes: int = Field(default=15, gt=0)
    api_refresh_token_ttl_days: int = Field(default=30, gt=0)
    api_token_hash_secret: str = _LOCAL_TOKEN_HASH_SECRET
    api_jwt_issuer: str = "sredi-svoih-api"
    api_jwt_audience: str | None = None
    migration_accept_supabase_jwt: bool = False
    supabase_jwt_signing_key: str = Field(
        default="",
        validation_alias=AliasChoices(_SUPABASE_SIGNING_KEY_ENV),
    )
    supabase_jwt_issuer: str = ""
    supabase_jwt_audience: str = ""
    api_auth_code_ttl_minutes: int = Field(default=30, gt=0)
    api_auth_code_max_attempts: int = Field(default=5, ge=1, le=20)
    api_email_enabled: bool = False
    api_email_from_address: str = _LOCAL_EMAIL_FROM_ADDRESS
    api_email_from_name: str = "Sredi Svoih"
    api_email_smtp_host: str = ""
    api_email_smtp_port: int = Field(default=587, gt=0, le=65535)
    api_email_smtp_username: str = ""
    api_email_smtp_password: str = ""
    api_email_smtp_starttls: bool = True
    api_auth_email_rate_limit_window_seconds: int = Field(default=900, gt=0)
    api_auth_email_rate_limit_max_attempts: int = Field(default=5, gt=0)
    # Password-login admission control (POST /auth/login) only. These settings
    # do not affect the OTP, password-reset email, privacy-email or
    # web-registration rate-limit policies.
    api_login_rate_limit_window_seconds: int = Field(default=900, ge=60, le=86400)
    api_login_pair_failure_rate_limit_max_attempts: int = Field(
        default=5,
        ge=1,
        le=100,
    )
    api_login_ip_rate_limit_max_attempts: int = Field(default=60, ge=1, le=10000)
    api_login_global_rate_limit_max_attempts: int = Field(default=600, ge=1, le=100000)
    api_privacy_email_rate_limit_window_seconds: int = Field(default=900, gt=0)
    api_privacy_email_rate_limit_max_attempts: int = Field(default=5, gt=0)
    api_privacy_access_code_ttl_minutes: int = Field(default=15, ge=1, le=120)
    api_privacy_access_code_max_attempts: int = Field(default=5, ge=1, le=20)
    api_privacy_session_ttl_minutes: int = Field(default=15, ge=1, le=120)
    api_privacy_erasure_notification_key_b64: str = ""
    api_privacy_erasure_notification_key_id: str = ""
    api_privacy_erasure_notification_delivery_window_hours: int | None = Field(
        default=None,
        ge=1,
        le=8760,
    )
    api_privacy_erasure_financial_retention_days: int | None = Field(
        default=None,
        ge=1,
        le=36500,
    )
    api_privacy_erasure_worker_enabled: bool = False
    api_privacy_erasure_poll_interval_seconds: int = Field(
        default=30,
        ge=1,
        le=3600,
    )
    api_privacy_erasure_batch_size: int = Field(default=10, ge=1, le=100)
    api_privacy_erasure_register_prefix: str = "privacy-erasure-register/v1"
    api_web_registration_intent_ttl_hours: int = Field(default=24, gt=0, le=168)
    api_web_registration_rate_limit_window_seconds: int = Field(default=900, gt=0)
    api_web_registration_rate_limit_max_attempts: int = Field(default=10, gt=0)
    api_web_registration_code_ttl_minutes: int = Field(default=15, ge=1, le=120)
    api_web_registration_code_max_attempts: int = Field(default=5, ge=1, le=20)
    api_web_registration_resend_cooldown_seconds: int = Field(
        default=60,
        ge=1,
        le=3600,
    )
    api_web_participant_session_ttl_days: int = Field(default=30, ge=1, le=365)
    api_web_participant_session_cookie_domain: str = ""
    public_web_base_url: str = "http://localhost:5174"
    api_public_app_base_url: str = "http://localhost:8081"
    api_cors_allowed_origins: str = ",".join(_LOCAL_CORS_ALLOWED_ORIGINS)
    api_object_storage_enabled: bool = False
    api_object_storage_endpoint_url: str = ""
    api_object_storage_public_endpoint_url: str = ""
    api_object_storage_region: str = "us-east-1"
    api_object_storage_bucket: str = ""
    api_object_storage_event_images_bucket: str = "event-images"
    api_object_storage_access_key_id: str = ""
    api_object_storage_secret_access_key: str = ""
    api_object_storage_path_style: bool = False
    api_event_image_public_base_url: str = ""
    api_avatar_upload_url_ttl_seconds: int = Field(default=300, gt=0, le=3600)
    api_avatar_read_url_ttl_seconds: int = Field(default=300, gt=0, le=3600)
    api_avatar_max_size_bytes: int = Field(default=5 * 1024 * 1024, gt=0)
    api_push_enabled: bool = False
    api_push_production_signoff: bool = False
    api_push_token_environment: Literal[
        "development", "preview", "production", "unknown"
    ] = "development"
    api_expo_push_access_token: str = ""
    api_expo_push_send_url: str = "https://exp.host/--/api/v2/push/send"
    api_expo_push_receipts_url: str = "https://exp.host/--/api/v2/push/getReceipts"
    api_push_poll_interval_seconds: int = Field(default=5, ge=1, le=3600)
    api_push_receipt_delay_minutes: int = Field(default=15, ge=0, le=1440)
    api_push_request_timeout_seconds: int = Field(default=15, gt=0, le=120)
    db_dsn: str = Field(
        default=_LOCAL_DB_DSN,
        validation_alias=AliasChoices(_DB_DSN_ENV, "API_DB_DSN"),
    )

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    @property
    def cors_allowed_origins(self) -> list[str]:
        return [
            origin.strip().rstrip("/")
            for origin in self.api_cors_allowed_origins.split(",")
            if origin.strip()
        ]

    @property
    def web_participant_session_cookie_secure(self) -> bool:
        """Derive cookie transport policy from trusted public-web configuration."""
        parsed = urlsplit(self.public_web_base_url)
        hostname = (parsed.hostname or "").lower()
        is_loopback = hostname == "localhost"
        if not is_loopback:
            try:
                is_loopback = ip_address(hostname).is_loopback
            except ValueError:
                is_loopback = False
        return not is_loopback

    @field_validator("public_web_base_url")
    @classmethod
    def validate_public_web_base_url(cls, value: str) -> str:
        # urlsplit() silently removes tabs, newlines and leading control
        # characters, so malformed input is rejected before it is parsed.
        if _has_forbidden_url_characters(value):
            raise ValueError(
                "PUBLIC_WEB_BASE_URL must not contain whitespace or control characters",
            )
        parsed = _split_url(value.strip())
        if (
            parsed is None
            or parsed.scheme not in {"http", "https"}
            or parsed.hostname is None
        ):
            raise ValueError("PUBLIC_WEB_BASE_URL must be an absolute HTTP(S) URL")
        if parsed.username is not None or parsed.password is not None:
            raise ValueError("PUBLIC_WEB_BASE_URL must not contain user info")
        if parsed.query:
            raise ValueError("PUBLIC_WEB_BASE_URL must not contain a query string")
        if parsed.fragment:
            raise ValueError("PUBLIC_WEB_BASE_URL must not contain a fragment")

        hostname = parsed.hostname.lower()
        is_loopback = hostname == "localhost"
        if not is_loopback:
            try:
                is_loopback = ip_address(hostname).is_loopback
            except ValueError:
                is_loopback = False
        if parsed.scheme == "http" and not is_loopback:
            raise ValueError(
                "PUBLIC_WEB_BASE_URL requires HTTPS outside localhost/loopback",
            )

        if _malformed_port(parsed):
            raise ValueError("PUBLIC_WEB_BASE_URL has an invalid port")

        return urlunsplit(
            (
                parsed.scheme.lower(),
                parsed.netloc,
                parsed.path.rstrip("/"),
                "",
                "",
            ),
        )

    @field_validator("api_web_participant_session_cookie_domain")
    @classmethod
    def validate_web_participant_session_cookie_domain(cls, value: str) -> str:
        normalized = value.strip().lower()
        if not normalized:
            return ""
        if normalized.startswith("."):
            normalized = normalized[1:]
        if (
            "/" in normalized
            or ":" in normalized
            or any(character.isspace() for character in normalized)
            or not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", normalized)
        ):
            raise ValueError("API_WEB_PARTICIPANT_SESSION_COOKIE_DOMAIN is invalid")
        return normalized

    @field_validator("api_object_storage_event_images_bucket")
    @classmethod
    def validate_event_images_bucket(cls, value: str) -> str:
        normalized = value.strip()
        if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", normalized):
            raise ValueError(
                "API_OBJECT_STORAGE_EVENT_IMAGES_BUCKET must be a valid S3 bucket name",
            )
        return normalized

    @field_validator("api_event_image_public_base_url")
    @classmethod
    def validate_event_image_public_base_url(cls, value: str) -> str:
        if _has_forbidden_url_characters(value):
            raise ValueError(
                "API_EVENT_IMAGE_PUBLIC_BASE_URL must not contain whitespace "
                "or control characters",
            )
        normalized = value.strip()
        if not normalized:
            return ""

        parsed = _split_url(normalized)
        if (
            parsed is None
            or parsed.scheme not in {"http", "https"}
            or parsed.hostname is None
        ):
            raise ValueError(
                "API_EVENT_IMAGE_PUBLIC_BASE_URL must be an absolute HTTP(S) URL",
            )
        if parsed.username is not None or parsed.password is not None:
            raise ValueError(
                "API_EVENT_IMAGE_PUBLIC_BASE_URL must not contain user info",
            )
        if parsed.query or parsed.fragment:
            raise ValueError(
                "API_EVENT_IMAGE_PUBLIC_BASE_URL must not contain query or fragment data",
            )
        if any(segment in {".", ".."} for segment in parsed.path.split("/")):
            raise ValueError(
                "API_EVENT_IMAGE_PUBLIC_BASE_URL must not contain dot segments",
            )

        hostname = parsed.hostname.lower()
        address = None
        try:
            address = ip_address(hostname)
        except ValueError:
            pass

        is_loopback = hostname == "localhost" or bool(address and address.is_loopback)
        if parsed.scheme == "http" and not is_loopback:
            raise ValueError(
                "API_EVENT_IMAGE_PUBLIC_BASE_URL requires HTTPS outside localhost/loopback",
            )
        if address is not None and not address.is_global and not address.is_loopback:
            raise ValueError(
                "API_EVENT_IMAGE_PUBLIC_BASE_URL must not use a private/internal address",
            )
        if address is None and (
            hostname in {"api-object-storage", "api_object_storage", "minio"}
            or hostname.endswith((".internal", ".local"))
            or ("." not in hostname and hostname != "localhost")
        ):
            raise ValueError(
                "API_EVENT_IMAGE_PUBLIC_BASE_URL must not use an internal hostname",
            )

        if _malformed_port(parsed):
            raise ValueError(
                "API_EVENT_IMAGE_PUBLIC_BASE_URL has an invalid port",
            )

        return urlunsplit(
            (
                parsed.scheme.lower(),
                parsed.netloc,
                parsed.path.rstrip("/"),
                "",
                "",
            ),
        )

    @property
    def is_production(self) -> bool:
        return self.app_env.strip().lower() == _PRODUCTION_APP_ENV

    @property
    def push_sending_allowed(self) -> bool:
        if not self.api_push_enabled:
            return False
        return not self.is_production or self.api_push_production_signoff

    @model_validator(mode="after")
    def enforce_production_configuration(self) -> "Settings":
        validate_production_configuration(self)
        return self


def _split_url(value: str) -> SplitResult | None:
    try:
        return urlsplit(value)
    except ValueError:
        return None


def _port_value(parsed: SplitResult) -> tuple[bool, int | None]:
    """Read the URL port without exposing parser messages."""
    try:
        return True, parsed.port
    except ValueError:
        return False, None


def _malformed_port(parsed: SplitResult) -> bool:
    return not _port_value(parsed)[0]


def _has_empty_port(parsed: SplitResult) -> bool:
    """True when the authority declares a port separator without a value."""
    authority = parsed.netloc.rpartition("@")[2]
    if authority.startswith("["):
        closing = authority.find("]")
        if closing == -1:
            return False
        remainder = authority[closing + 1 :]
        return remainder.startswith(":") and not remainder[1:]
    _, separator, port = authority.partition(":")
    return bool(separator) and not port


def _url_port_problem(parsed: SplitResult) -> str | None:
    """Safe reason for a malformed, empty, zero or out-of-range URL port."""
    valid, port = _port_value(parsed)
    if not valid:
        return "must not contain a malformed or out-of-range port"
    if _has_empty_port(parsed):
        return "must not contain an empty port"
    if port == 0:
        return "must not use port 0"
    return None


def _normalized_hostname(hostname: str) -> str:
    """Lowercase a hostname and drop a single trailing DNS root dot."""
    host = hostname.strip().lower()
    if host.endswith("."):
        host = host[:-1]
    return host


def _hostname_address(hostname: str) -> IPv4Address | IPv6Address | None:
    try:
        return ip_address(hostname)
    except ValueError:
        return None


def _is_public_address(address: IPv4Address | IPv6Address) -> bool:
    """True only for globally routable unicast addresses."""
    return (
        address.is_global
        and not address.is_multicast
        and not address.is_unspecified
        and not address.is_loopback
        and not address.is_private
        and not address.is_link_local
        and not address.is_reserved
    )


def _has_forbidden_url_characters(value: str) -> bool:
    """True when raw URL text contains whitespace or control characters.

    urlsplit() silently removes tabs, newlines and leading control characters,
    so malformed input must be rejected before parsing instead of being
    normalized into a valid URL.
    """
    for character in value:
        code = ord(character)
        if code < 0x21 or 0x7F <= code <= 0x9F or character.isspace():
            return True
    return False


def _malformed_hostname(hostname: str) -> bool:
    """True when a hostname cannot be a DNS name, service name or IP literal."""
    host = hostname.strip()
    if not host or len(host) > 253:
        return True
    if any(character not in _HOSTNAME_ALLOWED_CHARACTERS for character in host):
        return True
    if ":" in host and _hostname_address(host) is None:
        return True
    labels = host[:-1].split(".") if host.endswith(".") else host.split(".")
    return any(not label for label in labels)


def _is_loopback_hostname(hostname: str) -> bool:
    host = _normalized_hostname(hostname)
    if host == "localhost" or host.endswith(".localhost"):
        return True
    address = _hostname_address(host)
    if address is None:
        return False
    return address.is_loopback or address.is_unspecified


def _is_development_hostname(hostname: str) -> bool:
    host = _normalized_hostname(hostname)
    address = _hostname_address(host)
    if address is not None:
        # IP addresses are classified before the DNS hostname rules.
        return address.is_loopback or address.is_unspecified
    return "." not in host or host.endswith(_DEVELOPMENT_HOST_SUFFIXES)


def _is_placeholder(value: str) -> bool:
    """Detect example placeholders without judging randomness."""
    if "<" in value or ">" in value:
        return True
    lowered = value.lower()
    if any(phrase in lowered for phrase in _PLACEHOLDER_PHRASES):
        return True
    return any(
        token in _PLACEHOLDER_TOKENS
        for token in re.split(r"[^a-z0-9]+", lowered)
        if token
    )


def _is_obviously_weak_secret(value: str) -> bool:
    if len(set(value)) < _MIN_SECRET_DISTINCT_CHARACTERS:
        return True
    length = len(value)
    for period in range(1, min(length // 2, _MAX_REPEATED_PATTERN_PERIOD) + 1):
        if length % period == 0 and value == value[:period] * (length // period):
            return True
    return False


def _secret_problem(name: str, value: str, *, configured: bool) -> str | None:
    if not configured:
        return f"{name} must be set explicitly in production"
    if not value.strip():
        return f"{name} must be set to a unique production secret"
    if value in _KNOWN_DEVELOPMENT_SECRETS or value.lower() in _KNOWN_WEAK_SECRETS:
        return f"{name} must not use a known development default or weak value"
    if _is_placeholder(value):
        return f"{name} must not use an example placeholder"
    if len(value.encode("utf-8")) < _MIN_SECRET_BYTES:
        return f"{name} must be at least {_MIN_SECRET_BYTES} bytes long"
    if _is_obviously_weak_secret(value):
        return (
            f"{name} looks like a repeated or low-variety value; "
            f"use at least {_MIN_SECRET_BYTES} random bytes"
        )
    return None


def _database_problem(db_dsn: str, *, configured: bool) -> str | None:
    if not configured:
        return "DATABASE_URL must be set explicitly in production"
    if _has_forbidden_url_characters(db_dsn):
        return "DATABASE_URL must not contain whitespace or control characters"
    dsn = db_dsn.strip()
    if not dsn:
        return "DATABASE_URL must be set"
    if dsn == _LOCAL_DB_DSN:
        return "DATABASE_URL must not fall back to the built-in local development DSN"
    if _is_placeholder(dsn):
        return "DATABASE_URL must not use an example placeholder"
    parsed = _split_url(dsn)
    if (
        parsed is None
        or parsed.scheme != _PRODUCTION_DB_SCHEME
        or not parsed.hostname
        or not parsed.path.strip("/")
    ):
        return (
            "DATABASE_URL must be an absolute postgresql+asyncpg URL "
            "with a host and database name"
        )
    if _malformed_hostname(parsed.hostname):
        return "DATABASE_URL must not contain a malformed hostname"
    port_reason = _url_port_problem(parsed)
    if port_reason is not None:
        return f"DATABASE_URL {port_reason}"
    if _is_loopback_hostname(parsed.hostname):
        return "DATABASE_URL must not target a loopback host in production"
    return None


def _cors_origin_problem(origin: str) -> str | None:
    if "*" in origin:
        return "must not be a wildcard"
    if not origin.isascii() or any(
        character.isspace() or ord(character) < 0x21 for character in origin
    ):
        return "must be an ASCII origin without whitespace or control characters"
    parsed = _split_url(origin)
    if parsed is None:
        return "must be a well-formed origin"
    if parsed.scheme == "http":
        return "must not use HTTP"
    if (
        parsed.scheme != "https"
        or parsed.hostname is None
        or not origin.startswith("https://")
    ):
        return "must be an absolute https:// origin"
    if parsed.username is not None or parsed.password is not None:
        return "must not contain credentials"
    if parsed.path:
        return "must not contain a path"
    if parsed.query or parsed.fragment:
        return "must not contain a query or fragment"

    hostname = parsed.hostname
    valid_port, port = _port_value(parsed)
    if not valid_port or port == 0:
        return "must not contain an invalid port"
    if port == 443:
        return "must not include the default HTTPS port"

    address = _hostname_address(hostname)
    if address is not None:
        if not _is_public_address(address):
            return "must not use a loopback, private, or non-public address"
        canonical_host = f"[{hostname}]" if address.version == 6 else hostname
    else:
        if hostname == "localhost" or hostname.endswith(_DEVELOPMENT_HOST_SUFFIXES):
            return "must not use a localhost or development hostname"
        if (
            len(hostname) > 253
            or not _HOSTNAME_PATTERN.fullmatch(hostname)
            or hostname.rsplit(".", 1)[-1].isdigit()
        ):
            return "must use a valid lowercase DNS hostname"
        canonical_host = hostname

    canonical = "https://" + canonical_host + (f":{port}" if port is not None else "")
    if origin != canonical:
        return "must be an exact origin (https://host[:port])"
    return None


def _cors_problems(value: str) -> list[str]:
    name = "API_CORS_ALLOWED_ORIGINS"
    if not value.strip():
        return [f"{name} must contain at least one explicit HTTPS origin"]
    problems: list[str] = []
    for index, raw_origin in enumerate(value.split(","), start=1):
        origin = raw_origin.strip()
        if not origin:
            problems.append(f"{name} entry {index} must not be empty")
            continue
        reason = _cors_origin_problem(origin)
        if reason is not None:
            problems.append(f"{name} entry {index} {reason}")
    return problems


def _public_url_problem(name: str, value: str) -> str | None:
    if _has_forbidden_url_characters(value):
        return f"{name} must not contain whitespace or control characters"
    candidate = value.strip()
    if not candidate:
        return f"{name} must be set"
    parsed = _split_url(candidate)
    if parsed is None or parsed.scheme != "https" or parsed.hostname is None:
        return f"{name} must be an absolute HTTPS URL in production"
    if _malformed_hostname(parsed.hostname):
        return f"{name} must not contain a malformed hostname"
    if parsed.username is not None or parsed.password is not None:
        return f"{name} must not contain credentials"
    if parsed.query or parsed.fragment:
        return f"{name} must not contain a query or fragment"
    port_reason = _url_port_problem(parsed)
    if port_reason is not None:
        return f"{name} {port_reason}"
    if _is_loopback_hostname(parsed.hostname):
        return f"{name} must not use a loopback host in production"
    return None


def _https_endpoint_problem(name: str, value: str) -> str | None:
    if _has_forbidden_url_characters(value):
        return f"{name} must not contain whitespace or control characters"
    candidate = value.strip()
    if not candidate:
        return f"{name} must be configured"
    if _is_placeholder(candidate):
        return f"{name} must not use an example placeholder"
    parsed = _split_url(candidate)
    if parsed is None or parsed.scheme != "https" or parsed.hostname is None:
        return f"{name} must be an absolute HTTPS URL in production"
    if _malformed_hostname(parsed.hostname):
        return f"{name} must not contain a malformed hostname"
    if parsed.username is not None or parsed.password is not None:
        return f"{name} must not contain credentials"
    if parsed.query or parsed.fragment:
        return f"{name} must not contain a query or fragment"
    port_reason = _url_port_problem(parsed)
    if port_reason is not None:
        return f"{name} {port_reason}"
    if _is_loopback_hostname(parsed.hostname):
        return f"{name} must not use a loopback host in production"
    return None


def _event_image_public_url_problem(name: str, value: str) -> str | None:
    """Event images are client-reachable: require a public HTTPS base URL."""
    reason = _https_endpoint_problem(name, value)
    if reason is not None:
        return reason
    parsed = _split_url(value.strip())
    if parsed is None or parsed.hostname is None:
        return f"{name} must be an absolute HTTPS URL in production"
    hostname = _normalized_hostname(parsed.hostname)
    address = _hostname_address(hostname)
    if address is not None:
        # IP addresses are classified before the DNS hostname rules.
        if not _is_public_address(address):
            return f"{name} must not use a non-public IP address in production"
        return None
    if _is_development_hostname(hostname):
        return f"{name} must not use an internal or development host in production"
    return None


def _required_value_problem(name: str, value: str) -> str | None:
    if not value.strip():
        return f"{name} must be configured"
    if value in _KNOWN_DEVELOPMENT_SECRETS or _is_placeholder(value):
        return f"{name} must not use a development default or example placeholder"
    return None


def _email_problems(settings: Settings) -> list[str]:
    if not settings.api_email_enabled:
        return []
    problems: list[str] = []
    host = settings.api_email_smtp_host.strip()
    if not host:
        problems.append(
            "API_EMAIL_SMTP_HOST must be configured when API_EMAIL_ENABLED=true"
        )
    elif _is_placeholder(host) or _is_development_hostname(host):
        problems.append(
            "API_EMAIL_SMTP_HOST must not use a placeholder or development host "
            "in production"
        )
    from_address = settings.api_email_from_address.strip()
    if not from_address:
        problems.append(
            "API_EMAIL_FROM_ADDRESS must be configured when API_EMAIL_ENABLED=true"
        )
    elif (
        from_address == _LOCAL_EMAIL_FROM_ADDRESS
        or _is_placeholder(from_address)
        or "@" not in from_address
    ):
        problems.append(
            "API_EMAIL_FROM_ADDRESS must be a real production sender address"
        )
    if settings.api_email_smtp_username and not settings.api_email_smtp_password:
        problems.append(
            "API_EMAIL_SMTP_PASSWORD must be configured when SMTP username is set"
        )
    if settings.api_email_smtp_password and not settings.api_email_smtp_username:
        problems.append(
            "API_EMAIL_SMTP_USERNAME must be configured when SMTP password is set"
        )
    if not settings.api_email_smtp_starttls:
        problems.append("API_EMAIL_SMTP_STARTTLS must be true in production")
    return problems


def _object_storage_problems(settings: Settings) -> list[str]:
    if not settings.api_object_storage_enabled:
        return []
    problems: list[str] = []
    for name, value in (
        ("API_OBJECT_STORAGE_ENDPOINT_URL", settings.api_object_storage_endpoint_url),
        (
            "API_OBJECT_STORAGE_PUBLIC_ENDPOINT_URL",
            settings.api_object_storage_public_endpoint_url,
        ),
    ):
        reason = _https_endpoint_problem(name, value)
        if reason is not None:
            problems.append(reason)
    for name, value in (
        ("API_OBJECT_STORAGE_REGION", settings.api_object_storage_region),
        ("API_OBJECT_STORAGE_BUCKET", settings.api_object_storage_bucket),
        (
            "API_OBJECT_STORAGE_EVENT_IMAGES_BUCKET",
            settings.api_object_storage_event_images_bucket,
        ),
        (
            "API_OBJECT_STORAGE_ACCESS_KEY_ID",
            settings.api_object_storage_access_key_id,
        ),
        (
            "API_OBJECT_STORAGE_SECRET_ACCESS_KEY",
            settings.api_object_storage_secret_access_key,
        ),
    ):
        reason = _required_value_problem(name, value)
        if reason is not None:
            problems.append(reason)

    # The event-image base URL is client-reachable, so production requires a
    # public HTTPS URL even though the field validator tolerates local
    # development values.
    reason = _event_image_public_url_problem(
        "API_EVENT_IMAGE_PUBLIC_BASE_URL",
        settings.api_event_image_public_base_url,
    )
    if reason is not None:
        problems.append(reason)
    return problems


def _privacy_erasure_worker_problems(settings: Settings) -> list[str]:
    if not settings.api_privacy_erasure_worker_enabled:
        return []
    problems: list[str] = []
    if not settings.api_object_storage_enabled:
        problems.append(
            "API_OBJECT_STORAGE_ENABLED must be true when "
            "API_PRIVACY_ERASURE_WORKER_ENABLED=true"
        )
    if not settings.api_email_enabled:
        problems.append(
            "API_EMAIL_ENABLED must be true when "
            "API_PRIVACY_ERASURE_WORKER_ENABLED=true"
        )

    encoded_key = settings.api_privacy_erasure_notification_key_b64.strip()
    key_id = settings.api_privacy_erasure_notification_key_id.strip()
    delivery_window = settings.api_privacy_erasure_notification_delivery_window_hours
    if not encoded_key or not key_id or delivery_window is None:
        problems.append(
            "API_PRIVACY_ERASURE_NOTIFICATION_KEY_B64, "
            "API_PRIVACY_ERASURE_NOTIFICATION_KEY_ID and "
            "API_PRIVACY_ERASURE_NOTIFICATION_DELIVERY_WINDOW_HOURS must be "
            "configured when API_PRIVACY_ERASURE_WORKER_ENABLED=true"
        )
    else:
        if encoded_key in _KNOWN_DEVELOPMENT_SECRETS or _is_placeholder(encoded_key):
            problems.append(
                "API_PRIVACY_ERASURE_NOTIFICATION_KEY_B64 must not use a "
                "development default or example placeholder"
            )
        else:
            try:
                key = b64decode(encoded_key, validate=True)
            except (BinasciiError, ValueError):
                key = b""
            if len(key) != _ERASURE_NOTIFICATION_KEY_BYTES:
                problems.append(
                    "API_PRIVACY_ERASURE_NOTIFICATION_KEY_B64 must be valid base64 "
                    "for exactly 32 bytes"
                )
        if _is_placeholder(key_id):
            problems.append(
                "API_PRIVACY_ERASURE_NOTIFICATION_KEY_ID must not use an "
                "example placeholder"
            )

    prefix = settings.api_privacy_erasure_register_prefix.strip().strip("/")
    if (
        not prefix
        or "//" in prefix
        or any(part in {"", ".", ".."} for part in prefix.split("/"))
        or any(ord(character) < 0x21 or ord(character) > 0x7E for character in prefix)
    ):
        problems.append(
            "API_PRIVACY_ERASURE_REGISTER_PREFIX must be a valid object-key prefix"
        )
    return problems


def _push_problems(settings: Settings) -> list[str]:
    # Push enabled without production sign-off must never block startup: the
    # API, Alembic and unrelated workers start while sending stays prohibited
    # by the runtime push_sending_allowed gate. Only a signed production
    # configuration is validated before sending is allowed.
    if not settings.api_push_enabled or not settings.api_push_production_signoff:
        return []
    problems: list[str] = []
    for name, value in (
        ("API_EXPO_PUSH_SEND_URL", settings.api_expo_push_send_url),
        ("API_EXPO_PUSH_RECEIPTS_URL", settings.api_expo_push_receipts_url),
    ):
        reason = _https_endpoint_problem(name, value)
        if reason is not None:
            problems.append(reason)
    access_token = settings.api_expo_push_access_token
    if access_token and (
        access_token in _KNOWN_DEVELOPMENT_SECRETS or _is_placeholder(access_token)
    ):
        problems.append(
            "API_EXPO_PUSH_ACCESS_TOKEN must not use a development default "
            "or example placeholder"
        )
    return problems


def production_configuration_problems(settings: Settings) -> list[str]:
    """Return safe, value-free reasons why production settings are invalid."""
    problems: list[str] = []
    for name, value in (
        ("API_JWT_SECRET", settings.api_jwt_secret),
        ("API_TOKEN_HASH_SECRET", settings.api_token_hash_secret),
    ):
        reason = _secret_problem(
            name,
            value,
            configured=name.lower() in settings.model_fields_set,
        )
        if reason is not None:
            problems.append(reason)
    if (
        settings.api_jwt_secret.strip()
        and settings.api_jwt_secret == settings.api_token_hash_secret
    ):
        problems.append("API_JWT_SECRET and API_TOKEN_HASH_SECRET must not be identical")

    reason = _database_problem(
        settings.db_dsn,
        configured="db_dsn" in settings.model_fields_set,
    )
    if reason is not None:
        problems.append(reason)

    if settings.migration_accept_supabase_jwt:
        problems.append("MIGRATION_ACCEPT_SUPABASE_JWT must be false in production")

    problems.extend(_cors_problems(settings.api_cors_allowed_origins))

    for name, value in (
        ("PUBLIC_WEB_BASE_URL", settings.public_web_base_url),
        ("API_PUBLIC_APP_BASE_URL", settings.api_public_app_base_url),
    ):
        reason = _public_url_problem(name, value)
        if reason is not None:
            problems.append(reason)

    problems.extend(_email_problems(settings))
    problems.extend(_object_storage_problems(settings))
    problems.extend(_privacy_erasure_worker_problems(settings))
    problems.extend(_push_problems(settings))
    return problems


def validate_production_configuration(settings: Settings) -> None:
    """Reject invalid production configuration before any runtime work."""
    if not settings.is_production:
        return
    problems = production_configuration_problems(settings)
    if problems:
        raise ConfigurationValidationError(problems, production=True)


# Framework-generated validation errors may embed configuration values in their
# message, input and context. Only these controlled reasons are ever surfaced.
_SAFE_ERROR_TYPE_REASONS: dict[str, str] = {
    "bool_parsing": "must be a boolean",
    "bool_type": "must be a boolean",
    "int_parsing": "must be an integer",
    "int_type": "must be an integer",
    "float_parsing": "must be a number",
    "float_type": "must be a number",
    "string_type": "must be a string",
    "literal_error": "must be one of the supported values",
    "greater_than": "must be greater than the allowed minimum",
    "greater_than_equal": "must not be below the allowed minimum",
    "less_than": "must be less than the allowed maximum",
    "less_than_equal": "must not exceed the allowed maximum",
    "missing": "must be provided",
    "extra_forbidden": "is not a supported setting",
    "value_error": "is invalid",
}
_SAFE_FIELD_REASONS: dict[str, str] = {
    "public_web_base_url": (
        "must be an absolute HTTP(S) URL without credentials, query, fragment, "
        "whitespace, control characters or an invalid port"
    ),
    "api_web_participant_session_cookie_domain": "must be a valid cookie domain",
    "api_object_storage_event_images_bucket": "must be a valid S3 bucket name",
    "api_event_image_public_base_url": (
        "must be an absolute HTTP(S) URL without credentials, query, fragment, "
        "dot segments, internal hosts, whitespace, control characters or an "
        "invalid port"
    ),
}
_DEFAULT_SAFE_REASON = "is invalid"


def _trusted_field_name(loc: object) -> str:
    """Return the known settings field name for a framework error location."""
    if isinstance(loc, tuple) and loc and isinstance(loc[0], str):
        return loc[0] if loc[0] in _ENV_NAMES else ""
    return ""


def _setting_name(loc: object) -> str:
    field = _trusted_field_name(loc)
    return _ENV_NAMES.get(field, "SETTINGS") if field else "SETTINGS"


def _safe_reason(field: str, error_type: object) -> str:
    if error_type == "value_error" and field in _SAFE_FIELD_REASONS:
        return _SAFE_FIELD_REASONS[field]
    if isinstance(error_type, str):
        return _SAFE_ERROR_TYPE_REASONS.get(error_type, _DEFAULT_SAFE_REASON)
    return _DEFAULT_SAFE_REASON


def _safe_validation_problems(exc: ValidationError) -> list[str]:
    # Framework-generated errors may embed configuration values in their
    # message, input and context. Only a trusted setting name and a controlled
    # reason are surfaced; raw messages, values and context are never
    # interpolated, and get_settings() raises from None so the original
    # exception cannot appear in a traceback or log.
    problems: list[str] = []
    for error in exc.errors(
        include_url=False,
        include_context=False,
        include_input=False,
    ):
        location = error.get("loc")
        problem = (
            f"{_setting_name(location)} "
            f"{_safe_reason(_trusted_field_name(location), error.get('type'))}"
        )
        if problem not in problems:
            problems.append(problem)
    return problems or [f"SETTINGS {_DEFAULT_SAFE_REASON}"]


_ENV_NAMES = {
    name: (
        field.validation_alias.choices[0]
        if isinstance(field.validation_alias, AliasChoices)
        else name.upper()
    )
    for name, field in Settings.model_fields.items()
}


@lru_cache
def get_settings() -> Settings:
    try:
        return Settings()
    except ValidationError as exc:
        raise ConfigurationValidationError(_safe_validation_problems(exc)) from None
