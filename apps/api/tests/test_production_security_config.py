from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
import sys
import traceback
import unittest
from unittest.mock import patch

from app.core.config import (
    ConfigurationValidationError,
    Settings,
    get_settings,
    validate_production_configuration,
)

_API_ROOT = Path(__file__).resolve().parents[1]
_COMPOSE_RELATIVE_PATH = Path("infra") / "docker-compose.prod.yml"

# Synthetic, non-secret values used only by these tests.
_SYNTHETIC_JWT_SECRET = "a1f0c9d4e7b2836519af0c7d3e6b5284"
_SYNTHETIC_TOKEN_HASH_SECRET = "5c2e8b71d4a09f36e1b7c4d28a5f093e"
_SYNTHETIC_DB_PASSWORD = "9f3ac7d1e5b20846"
_SYNTHETIC_DB_DSN = (
    f"postgresql+asyncpg://sredi_api:{_SYNTHETIC_DB_PASSWORD}"
    "@api_postgres:5432/sredi_api"
)
_SYNTHETIC_ERASURE_KEY_B64 = "AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8="
_LOCAL_JWT_SECRET = "local-dev-jwt-secret-change-me-minimum-32-bytes"
_LOCAL_TOKEN_HASH_SECRET = "local-dev-token-hash-secret-change-me-minimum-32-bytes"
_LOCAL_DB_DSN = "postgresql+asyncpg://sredi_api:sredi_api@localhost:55432/sredi_api"
_LOCAL_ERASURE_KEY_B64 = "c3JlZGktbG9jYWwtZXJhc3VyZS1rZXktMzItYnl0ZSE="

# Synthetic credentials embedded in malformed URLs. They must never appear in a
# configuration error, a formatted traceback or any startup output.
_SYNTHETIC_URL_PASSWORD = "url-password-9f3ac7d1e5b2"
_SYNTHETIC_URL_TOKEN = "url-token-5c2e8b71d4a0"
_EMBEDDED_SYNTHETIC_SECRETS = (_SYNTHETIC_URL_PASSWORD, _SYNTHETIC_URL_TOKEN)

_SENSITIVE_ENV_NAMES = frozenset(
    {
        "API_JWT_SECRET",
        "API_TOKEN_HASH_SECRET",
        "DATABASE_URL",
        "API_EMAIL_SMTP_PASSWORD",
        "API_OBJECT_STORAGE_ACCESS_KEY_ID",
        "API_OBJECT_STORAGE_SECRET_ACCESS_KEY",
        "API_PRIVACY_ERASURE_NOTIFICATION_KEY_B64",
        "API_EXPO_PUSH_ACCESS_TOKEN",
    }
)

# The documented inert .invalid bootstrap origins are intentionally preserved.
_VALID_PRODUCTION_ENV: dict[str, str] = {
    "APP_ENV": "production",
    "DATABASE_URL": _SYNTHETIC_DB_DSN,
    "API_JWT_SECRET": _SYNTHETIC_JWT_SECRET,
    "API_TOKEN_HASH_SECRET": _SYNTHETIC_TOKEN_HASH_SECRET,
    "API_JWT_ISSUER": "sredi-svoih-api",
    "API_JWT_AUDIENCE": "sredi-svoih-app",
    "MIGRATION_ACCEPT_SUPABASE_JWT": "false",
    "API_CORS_ALLOWED_ORIGINS": (
        "https://admin.example.invalid,https://public-web.example.invalid"
    ),
    "PUBLIC_WEB_BASE_URL": "https://public-web.example.invalid",
    "API_PUBLIC_APP_BASE_URL": "https://public-app.example.invalid",
    "API_EMAIL_ENABLED": "false",
    "API_OBJECT_STORAGE_ENABLED": "false",
    "API_PRIVACY_ERASURE_WORKER_ENABLED": "false",
    "API_PUSH_ENABLED": "false",
    "API_PUSH_PRODUCTION_SIGNOFF": "false",
}
_VALID_EMAIL_ENV: dict[str, str] = {
    "API_EMAIL_ENABLED": "true",
    "API_EMAIL_FROM_ADDRESS": "noreply@sredisvoihapp.ru",
    "API_EMAIL_SMTP_HOST": "smtp.sredisvoihapp.ru",
    "API_EMAIL_SMTP_PORT": "587",
    "API_EMAIL_SMTP_USERNAME": "smtp-user",
    "API_EMAIL_SMTP_PASSWORD": "smtp-password-4f2c9a7e",
    "API_EMAIL_SMTP_STARTTLS": "true",
}
_VALID_OBJECT_STORAGE_ENV: dict[str, str] = {
    "API_OBJECT_STORAGE_ENABLED": "true",
    "API_OBJECT_STORAGE_ENDPOINT_URL": "https://s3.sredisvoihapp.ru",
    "API_OBJECT_STORAGE_PUBLIC_ENDPOINT_URL": "https://cdn.sredisvoihapp.ru",
    "API_OBJECT_STORAGE_REGION": "ru-1",
    "API_OBJECT_STORAGE_BUCKET": "avatars",
    "API_OBJECT_STORAGE_EVENT_IMAGES_BUCKET": "event-images",
    "API_OBJECT_STORAGE_ACCESS_KEY_ID": "AKIA7F3C9D1E5B20",
    "API_OBJECT_STORAGE_SECRET_ACCESS_KEY": "object-storage-6d4a2f8c1e7b0935",
    "API_EVENT_IMAGE_PUBLIC_BASE_URL": "https://cdn.sredisvoihapp.ru/event-images",
}
_VALID_ERASURE_WORKER_ENV: dict[str, str] = {
    "API_PRIVACY_ERASURE_WORKER_ENABLED": "true",
    "API_PRIVACY_ERASURE_NOTIFICATION_KEY_B64": _SYNTHETIC_ERASURE_KEY_B64,
    "API_PRIVACY_ERASURE_NOTIFICATION_KEY_ID": "erasure-v1",
    "API_PRIVACY_ERASURE_NOTIFICATION_DELIVERY_WINDOW_HOURS": "24",
    "API_PRIVACY_ERASURE_REGISTER_PREFIX": "privacy-erasure-register/v1",
}
_VALID_PUSH_ENV: dict[str, str] = {
    "API_PUSH_ENABLED": "true",
    "API_PUSH_PRODUCTION_SIGNOFF": "true",
    "API_PUSH_TOKEN_ENVIRONMENT": "production",
    "API_EXPO_PUSH_ACCESS_TOKEN": "expo-access-3c8e1a5d7f20",
}
_VALID_WORKER_ENV: dict[str, str] = {
    **_VALID_EMAIL_ENV,
    **_VALID_OBJECT_STORAGE_ENV,
    **_VALID_ERASURE_WORKER_ENV,
}


def synthetic_production_environment(**overrides: object) -> dict[str, str]:
    """Return a complete, valid, synthetic production environment.

    A `None` override removes the setting so its built-in default applies.
    """
    env = dict(_VALID_PRODUCTION_ENV)
    for key, value in overrides.items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = str(value)
    return env


def load_production_settings(**overrides: object) -> Settings:
    """Load settings from a synthetic production environment."""
    env = synthetic_production_environment(**overrides)
    with patch.dict(os.environ, env, clear=True):
        return Settings(_env_file=None)


def _load_environment(env: dict[str, str]) -> Settings:
    with patch.dict(os.environ, env, clear=True):
        return Settings(_env_file=None)


def _sensitive_values(env: dict[str, str]) -> list[str]:
    return [env[name] for name in sorted(_SENSITIVE_ENV_NAMES) if env.get(name)]


def _leaked_values(output: str, env: dict[str, str]) -> list[str]:
    """Return every sensitive value that reached `output`."""
    leaked = [value for value in _sensitive_values(env) if value in output]
    leaked.extend(value for value in _EMBEDDED_SYNTHETIC_SECRETS if value in output)
    return leaked


def _load_settings_sanitized(env: dict[str, str]) -> Settings:
    """Load settings through get_settings() so framework errors are sanitized."""
    with patch.dict(os.environ, env, clear=True):
        get_settings.cache_clear()
        try:
            return get_settings()
        finally:
            get_settings.cache_clear()


def _find_compose_file() -> Path | None:
    for parent in Path(__file__).resolve().parents:
        candidate = parent / _COMPOSE_RELATIVE_PATH
        if candidate.is_file():
            return candidate
    return None


class ProductionConfigurationValidationTests(unittest.TestCase):
    def assertRejected(
        self,
        setting: str,
        **overrides: object,
    ) -> ConfigurationValidationError:
        with self.assertRaises(ConfigurationValidationError) as caught:
            load_production_settings(**overrides)
        error = caught.exception
        self.assertTrue(error.production)
        self.assertTrue(
            any(setting in problem for problem in error.problems),
            error.problems,
        )
        return error

    def assertRefusedSanitized(
        self,
        setting: str,
        **overrides: object,
    ) -> ConfigurationValidationError:
        """Assert a value-free refusal through the sanitized entry-point path."""
        env = synthetic_production_environment(**overrides)
        with self.assertRaises(ConfigurationValidationError) as caught:
            _load_settings_sanitized(env)
        error = caught.exception
        rendered = "".join(traceback.format_exception(error))
        self.assertIn(setting, str(error))
        self.assertEqual(_leaked_values(str(error), env), [])
        self.assertEqual(_leaked_values(rendered, env), [])
        return error

    def test_valid_production_configuration_is_accepted(self) -> None:
        settings = load_production_settings()
        self.assertTrue(settings.is_production)
        self.assertEqual(
            settings.cors_allowed_origins,
            ["https://admin.example.invalid", "https://public-web.example.invalid"],
        )
        self.assertTrue(settings.web_participant_session_cookie_secure)
        self.assertIsNone(validate_production_configuration(settings))

    def test_production_environment_name_is_matched_case_insensitively(self) -> None:
        settings = load_production_settings(APP_ENV=" Production ")
        self.assertTrue(settings.is_production)
        self.assertFalse(settings.push_sending_allowed)
        with self.assertRaises(ConfigurationValidationError):
            load_production_settings(APP_ENV="Production", API_JWT_SECRET=None)

    def test_missing_jwt_signing_secret_is_rejected(self) -> None:
        self.assertRejected("API_JWT_SECRET", API_JWT_SECRET=None)
        self.assertRejected("API_JWT_SECRET", API_JWT_SECRET="")

    def test_missing_token_hashing_secret_is_rejected(self) -> None:
        self.assertRejected("API_TOKEN_HASH_SECRET", API_TOKEN_HASH_SECRET=None)
        self.assertRejected("API_TOKEN_HASH_SECRET", API_TOKEN_HASH_SECRET="")

    def test_default_development_secrets_are_rejected(self) -> None:
        for name, default in (
            ("API_JWT_SECRET", _LOCAL_JWT_SECRET),
            ("API_TOKEN_HASH_SECRET", _LOCAL_TOKEN_HASH_SECRET),
        ):
            with self.subTest(setting=name):
                error = self.assertRejected(name, **{name: default})
                self.assertTrue(
                    any("development default" in problem for problem in error.problems),
                    error.problems,
                )

    def test_placeholder_and_obviously_weak_secrets_are_rejected(self) -> None:
        for name in ("API_JWT_SECRET", "API_TOKEN_HASH_SECRET"):
            for label, value in (
                ("example placeholder", "replace-with-at-least-32-random-bytes"),
                ("angle bracket placeholder", "<at-least-32-random-bytes>"),
                ("too short", "x9Qv3ZpL7mT2"),
                ("repeated character", "a" * 48),
                ("repeated pattern", "0123456789abcdef" * 4),
                ("known weak value", "password"),
            ):
                with self.subTest(setting=name, case=label):
                    self.assertRejected(name, **{name: value})

    def test_identical_signing_and_hashing_secrets_are_rejected(self) -> None:
        error = self.assertRejected(
            "API_JWT_SECRET",
            API_TOKEN_HASH_SECRET=_SYNTHETIC_JWT_SECRET,
        )
        self.assertTrue(
            any("must not be identical" in problem for problem in error.problems),
            error.problems,
        )

    def test_invalid_or_missing_production_database_configuration_is_rejected(
        self,
    ) -> None:
        for label, value in (
            ("unset", None),
            ("empty", ""),
            ("built-in local DSN", _LOCAL_DB_DSN),
            ("loopback address", "postgresql+asyncpg://sredi_api:pw@127.0.0.1:5432/db"),
            ("localhost host", "postgresql+asyncpg://sredi_api:pw@localhost:5432/db"),
            (
                "placeholder password",
                "postgresql+asyncpg://sredi_api:replace-with-strong-random-database"
                "-password@api_postgres:5432/sredi_api",
            ),
            ("non-async scheme", "postgresql://sredi_api:pw@api_postgres:5432/db"),
            ("missing database name", "postgresql+asyncpg://sredi_api:pw@api_postgres:5432"),
        ):
            with self.subTest(case=label):
                self.assertRejected("DATABASE_URL", DATABASE_URL=value)

    def test_enabled_legacy_jwt_acceptance_is_rejected(self) -> None:
        self.assertRejected(
            "MIGRATION_ACCEPT_SUPABASE_JWT",
            MIGRATION_ACCEPT_SUPABASE_JWT="true",
        )

    def test_wildcard_empty_and_malformed_cors_origins_are_rejected(self) -> None:
        for label, value in (
            ("wildcard", "*"),
            ("wildcard host", "https://*"),
            ("empty allowlist", ""),
            ("blank allowlist", "   "),
            ("empty entry", "https://admin.example.invalid,"),
            ("missing scheme", "admin.example.invalid"),
            ("scheme relative", "//admin.example.invalid"),
            ("whitespace", "https://admin example.invalid"),
            ("invalid port", "https://admin.example.invalid:notaport"),
            ("unbracketed ipv6", "https://::1"),
            ("malformed ipv6", "https://[::1"),
            ("uppercase scheme", "HTTPS://admin.example.invalid"),
            ("uppercase host", "https://Admin.example.invalid"),
        ):
            with self.subTest(case=label):
                self.assertRejected(
                    "API_CORS_ALLOWED_ORIGINS",
                    API_CORS_ALLOWED_ORIGINS=value,
                )

    def test_insecure_http_and_non_origin_cors_urls_are_rejected(self) -> None:
        for label, value in (
            ("http origin", "http://admin.example.invalid"),
            ("http localhost", "http://localhost:5173"),
            ("credentials", "https://admin:secret@admin.example.invalid"),
            ("path", "https://admin.example.invalid/admin"),
            ("trailing slash", "https://admin.example.invalid/"),
            ("query", "https://admin.example.invalid?x=1"),
            ("fragment", "https://admin.example.invalid#section"),
            ("default https port", "https://admin.example.invalid:443"),
        ):
            with self.subTest(case=label):
                self.assertRejected(
                    "API_CORS_ALLOWED_ORIGINS",
                    API_CORS_ALLOWED_ORIGINS=value,
                )

    def test_localhost_and_development_cors_origins_are_rejected(self) -> None:
        for label, value in (
            ("localhost", "https://localhost"),
            ("localhost port", "https://localhost:5173"),
            ("loopback ipv4", "https://127.0.0.1"),
            ("loopback ipv6", "https://[::1]"),
            ("private ipv4", "https://10.0.0.5"),
            ("private ipv4 class c", "https://192.168.1.10"),
            ("link local", "https://169.254.1.1"),
            ("single label", "https://admin"),
            ("local suffix", "https://admin.local"),
            ("test suffix", "https://admin.test"),
            ("internal suffix", "https://admin.internal"),
        ):
            with self.subTest(case=label):
                self.assertRejected(
                    "API_CORS_ALLOWED_ORIGINS",
                    API_CORS_ALLOWED_ORIGINS=value,
                )

    def test_valid_https_cors_origins_are_preserved(self) -> None:
        origins = [
            "https://admin.sredisvoihapp.ru",
            "https://reg.sredisvoihapp.ru:8443",
            "https://admin.example.invalid",
            "https://147.45.154.166",
        ]
        settings = load_production_settings(
            API_CORS_ALLOWED_ORIGINS=", ".join(origins),
        )
        self.assertEqual(settings.cors_allowed_origins, origins)

    def test_production_public_urls_require_https(self) -> None:
        self.assertRejected(
            "PUBLIC_WEB_BASE_URL",
            PUBLIC_WEB_BASE_URL="http://localhost:5174",
        )
        self.assertRejected(
            "PUBLIC_WEB_BASE_URL",
            PUBLIC_WEB_BASE_URL="https://localhost:5174",
        )
        self.assertRejected(
            "API_PUBLIC_APP_BASE_URL",
            API_PUBLIC_APP_BASE_URL="http://localhost:8081",
        )
        self.assertRejected(
            "API_PUBLIC_APP_BASE_URL",
            API_PUBLIC_APP_BASE_URL="https://user:pass@public-app.example.invalid",
        )

    def test_public_web_base_url_contract_is_preserved(self) -> None:
        settings = load_production_settings(
            PUBLIC_WEB_BASE_URL="https://reg.sredisvoihapp.ru/registration/",
        )
        self.assertEqual(
            settings.public_web_base_url,
            "https://reg.sredisvoihapp.ru/registration",
        )
        self.assertTrue(settings.web_participant_session_cookie_secure)

    def test_valid_local_and_test_configurations_are_accepted(self) -> None:
        local = _load_environment({"APP_ENV": "local"})
        self.assertFalse(local.is_production)
        self.assertEqual(
            local.cors_allowed_origins,
            [
                "http://localhost:5173",
                "http://127.0.0.1:5173",
                "http://localhost:8081",
                "http://127.0.0.1:8081",
            ],
        )
        self.assertFalse(local.web_participant_session_cookie_secure)

        test_settings = _load_environment(
            {
                "APP_ENV": "test",
                "DATABASE_URL": (
                    "postgresql+asyncpg://sredi_api_test:sredi_api_test"
                    "@api_test_postgres:5432/sredi_api_test"
                ),
            }
        )
        self.assertFalse(test_settings.is_production)

        # The ambient isolated test contour (email, storage and worker enabled
        # with synthetic local values) must stay valid.
        ambient = Settings(_env_file=None)
        self.assertFalse(ambient.is_production)
        self.assertIsNone(validate_production_configuration(ambient))

    def test_valid_enabled_integrations_are_accepted(self) -> None:
        for label, overrides in (
            ("email", _VALID_EMAIL_ENV),
            ("object storage", _VALID_OBJECT_STORAGE_ENV),
            ("privacy erasure worker", _VALID_WORKER_ENV),
            ("push", _VALID_PUSH_ENV),
            (
                "all",
                {**_VALID_WORKER_ENV, **_VALID_PUSH_ENV},
            ),
        ):
            with self.subTest(integration=label):
                settings = load_production_settings(**overrides)
                self.assertTrue(settings.is_production)

    def test_invalid_enabled_integrations_are_rejected(self) -> None:
        email = _VALID_EMAIL_ENV
        storage = _VALID_OBJECT_STORAGE_ENV
        worker = _VALID_WORKER_ENV
        push = _VALID_PUSH_ENV
        for label, setting, overrides in (
            ("email without host", "API_EMAIL_SMTP_HOST", {**email, "API_EMAIL_SMTP_HOST": ""}),
            (
                "email with development host",
                "API_EMAIL_SMTP_HOST",
                {**email, "API_EMAIL_SMTP_HOST": "api_mailpit"},
            ),
            (
                "email with placeholder sender",
                "API_EMAIL_FROM_ADDRESS",
                {**email, "API_EMAIL_FROM_ADDRESS": "dev-null@example.invalid"},
            ),
            (
                "email without starttls",
                "API_EMAIL_SMTP_STARTTLS",
                {**email, "API_EMAIL_SMTP_STARTTLS": "false"},
            ),
            (
                "email username without password",
                "API_EMAIL_SMTP_PASSWORD",
                {**email, "API_EMAIL_SMTP_PASSWORD": ""},
            ),
            (
                "email password without username",
                "API_EMAIL_SMTP_USERNAME",
                {**email, "API_EMAIL_SMTP_USERNAME": ""},
            ),
            (
                "storage with http endpoint",
                "API_OBJECT_STORAGE_ENDPOINT_URL",
                {**storage, "API_OBJECT_STORAGE_ENDPOINT_URL": "http://s3.sredisvoihapp.ru"},
            ),
            (
                "storage with placeholder endpoint",
                "API_OBJECT_STORAGE_PUBLIC_ENDPOINT_URL",
                {
                    **storage,
                    "API_OBJECT_STORAGE_PUBLIC_ENDPOINT_URL": "https://s3-public.example.invalid",
                },
            ),
            (
                "storage without bucket",
                "API_OBJECT_STORAGE_BUCKET",
                {**storage, "API_OBJECT_STORAGE_BUCKET": ""},
            ),
            (
                "storage with local development key",
                "API_OBJECT_STORAGE_SECRET_ACCESS_KEY",
                {
                    **storage,
                    "API_OBJECT_STORAGE_SECRET_ACCESS_KEY": "sredi_local_avatar_secret_minio_only",
                },
            ),
            (
                "storage without event image base URL",
                "API_EVENT_IMAGE_PUBLIC_BASE_URL",
                {**storage, "API_EVENT_IMAGE_PUBLIC_BASE_URL": ""},
            ),
            (
                "worker without object storage",
                "API_OBJECT_STORAGE_ENABLED",
                {**email, **_VALID_ERASURE_WORKER_ENV},
            ),
            (
                "worker without email",
                "API_EMAIL_ENABLED",
                {**storage, **_VALID_ERASURE_WORKER_ENV},
            ),
            (
                "worker with short notification key",
                "API_PRIVACY_ERASURE_NOTIFICATION_KEY_B64",
                {**worker, "API_PRIVACY_ERASURE_NOTIFICATION_KEY_B64": "c2hvcnQ="},
            ),
            (
                "worker with local notification key",
                "API_PRIVACY_ERASURE_NOTIFICATION_KEY_B64",
                {
                    **worker,
                    "API_PRIVACY_ERASURE_NOTIFICATION_KEY_B64": _LOCAL_ERASURE_KEY_B64,
                },
            ),
            (
                "worker without delivery window",
                "API_PRIVACY_ERASURE_NOTIFICATION_DELIVERY_WINDOW_HOURS",
                {
                    **worker,
                    "API_PRIVACY_ERASURE_NOTIFICATION_DELIVERY_WINDOW_HOURS": None,
                },
            ),
            (
                "worker with invalid register prefix",
                "API_PRIVACY_ERASURE_REGISTER_PREFIX",
                {**worker, "API_PRIVACY_ERASURE_REGISTER_PREFIX": "register//v1"},
            ),
            (
                "push with http endpoint",
                "API_EXPO_PUSH_SEND_URL",
                {**push, "API_EXPO_PUSH_SEND_URL": "http://exp.host/--/api/v2/push/send"},
            ),
            (
                "push with placeholder token",
                "API_EXPO_PUSH_ACCESS_TOKEN",
                {**push, "API_EXPO_PUSH_ACCESS_TOKEN": "replace-with-expo-access-token"},
            ),
        ):
            with self.subTest(case=label):
                self.assertRejected(setting, **overrides)

    def test_disabled_integrations_do_not_require_credentials(self) -> None:
        settings = load_production_settings(
            API_EMAIL_SMTP_HOST="",
            API_EMAIL_SMTP_USERNAME="",
            API_EMAIL_SMTP_PASSWORD="",
            API_OBJECT_STORAGE_ENDPOINT_URL="",
            API_OBJECT_STORAGE_ACCESS_KEY_ID="",
            API_OBJECT_STORAGE_SECRET_ACCESS_KEY="",
            API_PRIVACY_ERASURE_NOTIFICATION_KEY_B64="",
            API_PRIVACY_ERASURE_NOTIFICATION_KEY_ID="",
            API_EXPO_PUSH_ACCESS_TOKEN="",
        )
        self.assertFalse(settings.api_email_enabled)
        self.assertFalse(settings.api_object_storage_enabled)
        self.assertFalse(settings.api_privacy_erasure_worker_enabled)
        self.assertFalse(settings.api_push_enabled)

    def test_production_database_url_rejects_invalid_ports(self) -> None:
        for label, port in (
            ("non-numeric", "notaport"),
            ("negative", "-1"),
            ("zero", "0"),
            ("out of range", "70000"),
            ("empty", ""),
        ):
            with self.subTest(case=label):
                self.assertRejected(
                    "DATABASE_URL",
                    DATABASE_URL=(
                        "postgresql+asyncpg://sredi_api:"
                        f"{_SYNTHETIC_URL_PASSWORD}@api_postgres:{port}/sredi_api"
                    ),
                )

    def test_production_database_url_accepts_valid_ports(self) -> None:
        for label, authority in (
            ("default port", "api_postgres:5432"),
            ("custom port", "api_postgres:65432"),
            ("no port", "api_postgres"),
        ):
            with self.subTest(case=label):
                settings = load_production_settings(
                    DATABASE_URL=(
                        "postgresql+asyncpg://sredi_api:"
                        f"{_SYNTHETIC_DB_PASSWORD}@{authority}/sredi_api"
                    ),
                )
                self.assertTrue(settings.is_production)

    def test_integration_https_urls_reject_invalid_ports(self) -> None:
        storage = _VALID_OBJECT_STORAGE_ENV
        push = _VALID_PUSH_ENV
        for label, setting, overrides in (
            (
                "storage endpoint",
                "API_OBJECT_STORAGE_ENDPOINT_URL",
                {
                    **storage,
                    "API_OBJECT_STORAGE_ENDPOINT_URL": "https://s3.sredisvoihapp.ru:notaport",
                },
            ),
            (
                "storage public endpoint",
                "API_OBJECT_STORAGE_PUBLIC_ENDPOINT_URL",
                {
                    **storage,
                    "API_OBJECT_STORAGE_PUBLIC_ENDPOINT_URL": "https://cdn.sredisvoihapp.ru:0",
                },
            ),
            (
                "push send url",
                "API_EXPO_PUSH_SEND_URL",
                {
                    **push,
                    "API_EXPO_PUSH_SEND_URL": "https://exp.host:70000/--/api/v2/push/send",
                },
            ),
            (
                "push receipts url",
                "API_EXPO_PUSH_RECEIPTS_URL",
                {
                    **push,
                    "API_EXPO_PUSH_RECEIPTS_URL": "https://exp.host:/--/api/v2/push/getReceipts",
                },
            ),
        ):
            with self.subTest(case=label):
                self.assertRejected(setting, **overrides)

    def test_integration_https_urls_accept_valid_ports(self) -> None:
        settings = load_production_settings(
            **{
                **_VALID_OBJECT_STORAGE_ENV,
                **_VALID_PUSH_ENV,
                "API_OBJECT_STORAGE_ENDPOINT_URL": "https://s3.sredisvoihapp.ru:8443",
                "API_OBJECT_STORAGE_PUBLIC_ENDPOINT_URL": "https://cdn.sredisvoihapp.ru:8443",
                "API_EXPO_PUSH_SEND_URL": "https://exp.host:8443/--/api/v2/push/send",
                "API_EXPO_PUSH_RECEIPTS_URL": "https://exp.host:8443/--/api/v2/push/getReceipts",
            },
        )
        self.assertTrue(settings.is_production)
        self.assertTrue(settings.push_sending_allowed)

    def test_public_base_urls_reject_invalid_ports(self) -> None:
        for setting, value in (
            ("PUBLIC_WEB_BASE_URL", "https://public-web.example.invalid:notaport"),
            ("PUBLIC_WEB_BASE_URL", "https://public-web.example.invalid:0"),
            ("API_PUBLIC_APP_BASE_URL", "https://public-app.example.invalid:70000"),
            ("API_PUBLIC_APP_BASE_URL", "https://public-app.example.invalid:"),
        ):
            with self.subTest(setting=setting, value=value):
                self.assertRefusedSanitized(setting, **{setting: value})

    def test_event_image_public_base_url_requires_public_https(self) -> None:
        storage = _VALID_OBJECT_STORAGE_ENV
        for label, value in (
            ("http loopback host", "http://localhost:9000/event-images"),
            ("http loopback address", "http://127.0.0.1:9000/event-images"),
            ("http loopback ipv6", "http://[::1]:9000/event-images"),
            ("https loopback host", "https://localhost/event-images"),
            (
                "localhost suffix",
                f"https://{_SYNTHETIC_URL_TOKEN}.localhost/event-images",
            ),
            ("test suffix", "https://cdn.test/event-images"),
        ):
            with self.subTest(case=label):
                self.assertRejected(
                    "API_EVENT_IMAGE_PUBLIC_BASE_URL",
                    **{**storage, "API_EVENT_IMAGE_PUBLIC_BASE_URL": value},
                )

    def test_event_image_public_base_url_framework_errors_are_sanitized(self) -> None:
        storage = _VALID_OBJECT_STORAGE_ENV
        for label, value in (
            ("internal host", "https://api-object-storage/event-images"),
            ("private address", "https://10.0.0.5/event-images"),
            (
                "credentials",
                f"https://user:{_SYNTHETIC_URL_TOKEN}@cdn.sredisvoihapp.ru/event-images",
            ),
            ("malformed port", "https://cdn.sredisvoihapp.ru:notaport/event-images"),
        ):
            with self.subTest(case=label):
                self.assertRefusedSanitized(
                    "API_EVENT_IMAGE_PUBLIC_BASE_URL",
                    **{**storage, "API_EVENT_IMAGE_PUBLIC_BASE_URL": value},
                )

    def test_event_image_public_base_url_is_ignored_when_storage_is_disabled(
        self,
    ) -> None:
        settings = load_production_settings(
            API_EVENT_IMAGE_PUBLIC_BASE_URL="http://localhost:9000/event-images",
        )
        self.assertTrue(settings.is_production)
        self.assertFalse(settings.api_object_storage_enabled)

    def test_event_image_public_base_url_accepts_public_https(self) -> None:
        settings = load_production_settings(**_VALID_OBJECT_STORAGE_ENV)
        self.assertEqual(
            settings.api_event_image_public_base_url,
            "https://cdn.sredisvoihapp.ru/event-images",
        )

    def test_unsigned_production_push_configuration_is_accepted(self) -> None:
        settings = load_production_settings(
            API_PUSH_ENABLED="true",
            API_PUSH_PRODUCTION_SIGNOFF="false",
        )
        self.assertTrue(settings.is_production)
        self.assertTrue(settings.api_push_enabled)
        self.assertFalse(settings.api_push_production_signoff)
        self.assertFalse(settings.push_sending_allowed)

    def test_unsigned_production_push_configuration_skips_push_validation(self) -> None:
        settings = load_production_settings(
            API_PUSH_ENABLED="true",
            API_PUSH_PRODUCTION_SIGNOFF="false",
            API_EXPO_PUSH_SEND_URL="http://exp.host/--/api/v2/push/send",
            API_EXPO_PUSH_RECEIPTS_URL="https://exp.host:70000/--/api/v2/push/getReceipts",
            API_EXPO_PUSH_ACCESS_TOKEN="replace-with-expo-access-token",
        )
        self.assertTrue(settings.is_production)
        self.assertFalse(settings.push_sending_allowed)

    def test_signed_production_push_configuration_is_validated(self) -> None:
        push = _VALID_PUSH_ENV
        for label, setting, overrides in (
            (
                "http send url",
                "API_EXPO_PUSH_SEND_URL",
                {**push, "API_EXPO_PUSH_SEND_URL": "http://exp.host/--/api/v2/push/send"},
            ),
            (
                "placeholder token",
                "API_EXPO_PUSH_ACCESS_TOKEN",
                {
                    **push,
                    "API_EXPO_PUSH_ACCESS_TOKEN": "replace-with-expo-access-token",
                },
            ),
            (
                "invalid port",
                "API_EXPO_PUSH_RECEIPTS_URL",
                {
                    **push,
                    "API_EXPO_PUSH_RECEIPTS_URL": "https://exp.host:0/--/api/v2/push/getReceipts",
                },
            ),
        ):
            with self.subTest(case=label):
                self.assertRejected(setting, **overrides)

    def test_signed_production_push_configuration_allows_sending(self) -> None:
        settings = load_production_settings(**_VALID_PUSH_ENV)
        self.assertTrue(settings.push_sending_allowed)

    def test_production_rule_errors_never_expose_configuration_values(self) -> None:
        for label, setting, overrides in (
            (
                "database port",
                "DATABASE_URL",
                {
                    "DATABASE_URL": (
                        "postgresql+asyncpg://sredi_api:"
                        f"{_SYNTHETIC_URL_PASSWORD}@api_postgres:notaport/sredi_api"
                    ),
                },
            ),
            (
                "storage endpoint",
                "API_OBJECT_STORAGE_ENDPOINT_URL",
                {
                    **_VALID_OBJECT_STORAGE_ENV,
                    "API_OBJECT_STORAGE_ENDPOINT_URL": (
                        f"https://user:{_SYNTHETIC_URL_PASSWORD}@s3.sredisvoihapp.ru:70000"
                    ),
                },
            ),
            (
                "event image url",
                "API_EVENT_IMAGE_PUBLIC_BASE_URL",
                {
                    **_VALID_OBJECT_STORAGE_ENV,
                    "API_EVENT_IMAGE_PUBLIC_BASE_URL": (
                        f"https://{_SYNTHETIC_URL_TOKEN}.localhost/event-images"
                    ),
                },
            ),
            (
                "push send url",
                "API_EXPO_PUSH_SEND_URL",
                {
                    **_VALID_PUSH_ENV,
                    "API_EXPO_PUSH_SEND_URL": (
                        f"https://user:{_SYNTHETIC_URL_TOKEN}@exp.host:0/--/api/v2/push/send"
                    ),
                },
            ),
        ):
            with self.subTest(case=label):
                env = synthetic_production_environment(**overrides)
                with self.assertRaises(ConfigurationValidationError) as caught:
                    _load_environment(env)
                error = caught.exception
                rendered = "".join(traceback.format_exception(error))
                self.assertIn(setting, str(error))
                self.assertEqual(_leaked_values(str(error), env), [])
                self.assertEqual(_leaked_values(rendered, env), [])

    def test_framework_errors_never_expose_configuration_values(self) -> None:
        storage = _VALID_OBJECT_STORAGE_ENV
        for label, setting, overrides in (
            (
                "public url credentials",
                "PUBLIC_WEB_BASE_URL",
                {
                    "PUBLIC_WEB_BASE_URL": (
                        f"https://user:{_SYNTHETIC_URL_PASSWORD}@public-web.example.invalid"
                    ),
                },
            ),
            (
                "public url malformed port",
                "PUBLIC_WEB_BASE_URL",
                {"PUBLIC_WEB_BASE_URL": "https://public-web.example.invalid:notaport"},
            ),
            (
                "malformed ipv6 url",
                "PUBLIC_WEB_BASE_URL",
                {"PUBLIC_WEB_BASE_URL": "https://[bad"},
            ),
            (
                "event image credentials",
                "API_EVENT_IMAGE_PUBLIC_BASE_URL",
                {
                    **storage,
                    "API_EVENT_IMAGE_PUBLIC_BASE_URL": (
                        f"https://user:{_SYNTHETIC_URL_TOKEN}@cdn.sredisvoihapp.ru/event-images"
                    ),
                },
            ),
            (
                "integer parsing",
                "API_ACCESS_TOKEN_TTL_MINUTES",
                {"API_ACCESS_TOKEN_TTL_MINUTES": _SYNTHETIC_URL_TOKEN},
            ),
            (
                "literal",
                "API_PUSH_TOKEN_ENVIRONMENT",
                {"API_PUSH_TOKEN_ENVIRONMENT": _SYNTHETIC_URL_PASSWORD},
            ),
        ):
            with self.subTest(case=label):
                self.assertRefusedSanitized(setting, **overrides)

    def test_loopback_hostnames_with_and_without_trailing_dot_are_rejected(self) -> None:
        storage = _VALID_OBJECT_STORAGE_ENV
        for label, host in (
            ("localhost", "localhost"),
            ("localhost with root dot", "localhost."),
            ("localhost subdomain", "app.localhost"),
            ("localhost subdomain with root dot", "app.localhost."),
        ):
            with self.subTest(case=label):
                self.assertRejected(
                    "DATABASE_URL",
                    DATABASE_URL=(
                        "postgresql+asyncpg://sredi_api:"
                        f"{_SYNTHETIC_DB_PASSWORD}@{host}:5432/sredi_api"
                    ),
                )
                self.assertRejected(
                    "PUBLIC_WEB_BASE_URL",
                    PUBLIC_WEB_BASE_URL=f"https://{host}",
                )
                self.assertRejected(
                    "API_EVENT_IMAGE_PUBLIC_BASE_URL",
                    **{
                        **storage,
                        "API_EVENT_IMAGE_PUBLIC_BASE_URL": f"https://{host}/event-images",
                    },
                )

    def test_valid_production_docker_postgresql_hostnames_are_accepted(self) -> None:
        for label, host in (
            ("compose service", "api_postgres"),
            ("underscored service", "sredi_svoih_api_postgres"),
            ("hyphenated service", "api-postgres"),
            ("root dot", "api_postgres."),
        ):
            with self.subTest(case=label):
                settings = load_production_settings(
                    DATABASE_URL=(
                        "postgresql+asyncpg://sredi_api:"
                        f"{_SYNTHETIC_DB_PASSWORD}@{host}:5432/sredi_api"
                    ),
                )
                self.assertTrue(settings.is_production)

    def test_malformed_hostnames_are_rejected_in_production_urls(self) -> None:
        storage = _VALID_OBJECT_STORAGE_ENV
        push = _VALID_PUSH_ENV
        for label, setting, overrides in (
            (
                "database host with space",
                "DATABASE_URL",
                {
                    "DATABASE_URL": (
                        "postgresql+asyncpg://sredi_api:"
                        f"{_SYNTHETIC_URL_PASSWORD}@api postgres:5432/sredi_api"
                    ),
                },
            ),
            (
                "database host with tab",
                "DATABASE_URL",
                {
                    "DATABASE_URL": (
                        "postgresql+asyncpg://sredi_api:"
                        f"{_SYNTHETIC_URL_PASSWORD}@api\tpostgres:5432/sredi_api"
                    ),
                },
            ),
            (
                "database host with control character",
                "DATABASE_URL",
                {
                    "DATABASE_URL": (
                        "postgresql+asyncpg://sredi_api:"
                        f"{_SYNTHETIC_URL_PASSWORD}@api\x01postgres:5432/sredi_api"
                    ),
                },
            ),
            (
                "database host with empty label",
                "DATABASE_URL",
                {
                    "DATABASE_URL": (
                        "postgresql+asyncpg://sredi_api:"
                        f"{_SYNTHETIC_DB_PASSWORD}@api..postgres:5432/sredi_api"
                    ),
                },
            ),
            (
                "database host with double root dot",
                "DATABASE_URL",
                {
                    "DATABASE_URL": (
                        "postgresql+asyncpg://sredi_api:"
                        f"{_SYNTHETIC_DB_PASSWORD}@api_postgres..:5432/sredi_api"
                    ),
                },
            ),
            (
                "storage endpoint with space",
                "API_OBJECT_STORAGE_ENDPOINT_URL",
                {
                    **storage,
                    "API_OBJECT_STORAGE_ENDPOINT_URL": "https://s3 .sredisvoihapp.ru",
                },
            ),
            (
                "storage endpoint with newline",
                "API_OBJECT_STORAGE_ENDPOINT_URL",
                {
                    **storage,
                    "API_OBJECT_STORAGE_ENDPOINT_URL": "https://s3.sredisvoihapp.ru\n",
                },
            ),
            (
                "storage endpoint with empty label",
                "API_OBJECT_STORAGE_PUBLIC_ENDPOINT_URL",
                {
                    **storage,
                    "API_OBJECT_STORAGE_PUBLIC_ENDPOINT_URL": "https://cdn..sredisvoihapp.ru",
                },
            ),
            (
                "push send url with control character",
                "API_EXPO_PUSH_SEND_URL",
                {
                    **push,
                    "API_EXPO_PUSH_SEND_URL": "https://exp.host\x7f/--/api/v2/push/send",
                },
            ),
            (
                "public app url with space",
                "API_PUBLIC_APP_BASE_URL",
                {"API_PUBLIC_APP_BASE_URL": "https://public app.example.invalid"},
            ),
            (
                "event image url with empty label",
                "API_EVENT_IMAGE_PUBLIC_BASE_URL",
                {
                    **storage,
                    "API_EVENT_IMAGE_PUBLIC_BASE_URL": (
                        "https://cdn..sredisvoihapp.ru/event-images"
                    ),
                },
            ),
        ):
            with self.subTest(case=label):
                self.assertRejected(setting, **overrides)

    def test_malformed_public_urls_are_not_silently_normalized(self) -> None:
        storage = _VALID_OBJECT_STORAGE_ENV
        for label, setting, overrides in (
            (
                "public web url with tab",
                "PUBLIC_WEB_BASE_URL",
                {"PUBLIC_WEB_BASE_URL": "https://public-web\t.example.invalid"},
            ),
            (
                "public web url with newline",
                "PUBLIC_WEB_BASE_URL",
                {"PUBLIC_WEB_BASE_URL": "https://public-web.example.invalid\n"},
            ),
            (
                "event image url with newline",
                "API_EVENT_IMAGE_PUBLIC_BASE_URL",
                {
                    **storage,
                    "API_EVENT_IMAGE_PUBLIC_BASE_URL": (
                        "https://cdn.sredisvoihapp.ru\n/event-images"
                    ),
                },
            ),
            (
                "event image url with space",
                "API_EVENT_IMAGE_PUBLIC_BASE_URL",
                {
                    **storage,
                    "API_EVENT_IMAGE_PUBLIC_BASE_URL": (
                        "https://cdn .sredisvoihapp.ru/event-images"
                    ),
                },
            ),
        ):
            with self.subTest(case=label):
                self.assertRefusedSanitized(setting, **overrides)

    def test_non_public_ip_addresses_are_rejected_in_public_event_image_urls(
        self,
    ) -> None:
        storage = _VALID_OBJECT_STORAGE_ENV
        for label, value in (
            ("ipv4 multicast", "https://224.0.0.1/event-images"),
            ("ipv4 multicast range", "https://239.255.255.250/event-images"),
            ("ipv6 multicast", "https://[ff02::1]/event-images"),
            ("ipv4 unspecified", "https://0.0.0.0/event-images"),
            ("ipv6 unspecified", "https://[::]/event-images"),
            ("ipv4 private", "https://10.0.0.5/event-images"),
            ("ipv4 link local", "https://169.254.1.1/event-images"),
            ("ipv6 link local", "https://[fe80::1]/event-images"),
            ("ipv4 reserved", "https://240.0.0.1/event-images"),
            ("ipv6 documentation", "https://[2001:db8::1]/event-images"),
            ("ipv4 loopback", "https://127.0.0.1/event-images"),
            ("ipv6 loopback", "https://[::1]/event-images"),
        ):
            with self.subTest(case=label):
                self.assertRefusedSanitized(
                    "API_EVENT_IMAGE_PUBLIC_BASE_URL",
                    **{**storage, "API_EVENT_IMAGE_PUBLIC_BASE_URL": value},
                )

        # Multicast addresses report is_global in the standard library, so the
        # production rule must reject them explicitly.
        self.assertRejected(
            "API_EVENT_IMAGE_PUBLIC_BASE_URL",
            **{
                **storage,
                "API_EVENT_IMAGE_PUBLIC_BASE_URL": "https://224.0.0.1/event-images",
            },
        )
        self.assertRejected(
            "API_CORS_ALLOWED_ORIGINS",
            API_CORS_ALLOWED_ORIGINS="https://224.0.0.1",
        )

    def test_valid_public_ipv4_and_ipv6_urls_are_accepted(self) -> None:
        storage = _VALID_OBJECT_STORAGE_ENV
        for label, value in (
            ("public ipv4", "https://93.184.216.34/event-images"),
            ("public ipv6", "https://[2606:4700:4700::1111]/event-images"),
            ("public ipv6 google", "https://[2a00:1450:4001:80f::200e]/event-images"),
        ):
            with self.subTest(case=label):
                settings = load_production_settings(
                    **{**storage, "API_EVENT_IMAGE_PUBLIC_BASE_URL": value},
                )
                self.assertTrue(settings.is_production)

        settings = load_production_settings(
            API_CORS_ALLOWED_ORIGINS=(
                "https://93.184.216.34,https://[2606:4700:4700::1111]"
            ),
            PUBLIC_WEB_BASE_URL="https://[2606:4700:4700::1111]",
            API_PUBLIC_APP_BASE_URL="https://93.184.216.34",
        )
        self.assertEqual(
            settings.cors_allowed_origins,
            ["https://93.184.216.34", "https://[2606:4700:4700::1111]"],
        )

    def test_hostname_rejections_never_expose_configuration_values(self) -> None:
        storage = _VALID_OBJECT_STORAGE_ENV
        for label, setting, overrides in (
            (
                "database host with tab",
                "DATABASE_URL",
                {
                    "DATABASE_URL": (
                        "postgresql+asyncpg://sredi_api:"
                        f"{_SYNTHETIC_URL_PASSWORD}@api\tpostgres:5432/sredi_api"
                    ),
                },
            ),
            (
                "storage endpoint with space",
                "API_OBJECT_STORAGE_ENDPOINT_URL",
                {
                    **storage,
                    "API_OBJECT_STORAGE_ENDPOINT_URL": (
                        f"https://user:{_SYNTHETIC_URL_PASSWORD}@s3 .sredisvoihapp.ru"
                    ),
                },
            ),
            (
                "event image url with newline",
                "API_EVENT_IMAGE_PUBLIC_BASE_URL",
                {
                    **storage,
                    "API_EVENT_IMAGE_PUBLIC_BASE_URL": (
                        f"https://{_SYNTHETIC_URL_TOKEN}.sredisvoihapp.ru\n/event-images"
                    ),
                },
            ),
        ):
            with self.subTest(case=label):
                env = synthetic_production_environment(**overrides)
                with self.assertRaises(ConfigurationValidationError) as caught:
                    _load_settings_sanitized(env)
                error = caught.exception
                rendered = "".join(traceback.format_exception(error))
                self.assertIn(setting, str(error))
                self.assertEqual(_leaked_values(str(error), env), [])
                self.assertEqual(_leaked_values(rendered, env), [])

    def test_local_and_test_hostname_behavior_is_preserved(self) -> None:
        local = _load_environment(
            {
                "APP_ENV": "local",
                "DATABASE_URL": _LOCAL_DB_DSN,
                "PUBLIC_WEB_BASE_URL": "http://localhost:5174",
                "API_PUBLIC_APP_BASE_URL": "http://localhost:8081",
                "API_EVENT_IMAGE_PUBLIC_BASE_URL": "http://127.0.0.1:59000/event-images",
            },
        )
        self.assertFalse(local.is_production)
        self.assertFalse(local.web_participant_session_cookie_secure)

        test_settings = _load_environment(
            {
                "APP_ENV": "test",
                "DATABASE_URL": (
                    "postgresql+asyncpg://sredi_api_test:sredi_api_test"
                    "@api_test_postgres:5432/sredi_api_test"
                ),
            },
        )
        self.assertFalse(test_settings.is_production)

        # The malformed-hostname rules are production-scoped, so local settings
        # keep their existing behaviour for hostnames production rejects.
        lenient = _load_environment(
            {
                "APP_ENV": "local",
                "API_EVENT_IMAGE_PUBLIC_BASE_URL": "https://cdn..example.ru/event-images",
            },
        )
        self.assertFalse(lenient.is_production)

    def test_custom_validation_errors_are_secret_free(self) -> None:
        for label, overrides in (
            ("weak signing secret", {"API_JWT_SECRET": "a" * 48}),
            (
                "identical secrets",
                {"API_TOKEN_HASH_SECRET": _SYNTHETIC_JWT_SECRET},
            ),
            ("local database", {"DATABASE_URL": _LOCAL_DB_DSN}),
            ("wildcard cors", {"API_CORS_ALLOWED_ORIGINS": "*"}),
            (
                "enabled email without host",
                {**_VALID_EMAIL_ENV, "API_EMAIL_SMTP_HOST": ""},
            ),
            (
                "enabled worker with local storage key",
                {
                    **_VALID_WORKER_ENV,
                    "API_OBJECT_STORAGE_SECRET_ACCESS_KEY": "sredi_local_avatar_secret_minio_only",
                },
            ),
        ):
            with self.subTest(case=label):
                env = synthetic_production_environment(**overrides)
                with self.assertRaises(ConfigurationValidationError) as caught:
                    _load_environment(env)
                error = caught.exception
                rendered = "".join(traceback.format_exception(error))
                self.assertIn("Production configuration validation failed", str(error))
                for value in _sensitive_values(env):
                    self.assertNotIn(value, rendered)

    def test_framework_generated_validation_errors_are_sanitized(self) -> None:
        env = synthetic_production_environment(
            API_PUSH_TOKEN_ENVIRONMENT=_SYNTHETIC_JWT_SECRET,
            API_ACCESS_TOKEN_TTL_MINUTES=_SYNTHETIC_TOKEN_HASH_SECRET,
        )
        with patch.dict(os.environ, env, clear=True):
            get_settings.cache_clear()
            try:
                with self.assertRaises(ConfigurationValidationError) as caught:
                    get_settings()
            finally:
                get_settings.cache_clear()
        error = caught.exception
        rendered = "".join(traceback.format_exception(error))
        self.assertFalse(error.production)
        self.assertIn("API_PUSH_TOKEN_ENVIRONMENT", str(error))
        self.assertIn("API_ACCESS_TOKEN_TTL_MINUTES", str(error))
        for value in _sensitive_values(env):
            self.assertNotIn(value, rendered)

    def test_get_settings_accepts_valid_production_configuration(self) -> None:
        with patch.dict(os.environ, synthetic_production_environment(), clear=True):
            get_settings.cache_clear()
            try:
                settings = get_settings()
            finally:
                get_settings.cache_clear()
        self.assertTrue(settings.is_production)

    def test_create_app_revalidates_patched_production_settings(self) -> None:
        from app.main import create_app

        unsafe = Settings(_env_file=None, app_env="local").model_copy(
            update={"app_env": "production"}
        )
        with patch("app.main.get_settings", return_value=unsafe):
            with self.assertRaises(ConfigurationValidationError):
                create_app()


class EntryPointStartupTests(unittest.TestCase):
    def _run(self, args: list[str], **overrides: object) -> subprocess.CompletedProcess[str]:
        env = synthetic_production_environment(**overrides)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        return subprocess.run(
            [sys.executable, *args],
            cwd=_API_ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )

    def _assert_refused(
        self,
        completed: subprocess.CompletedProcess[str],
        env: dict[str, str],
        *settings: str,
    ) -> None:
        output = completed.stdout + completed.stderr
        self.assertNotEqual(completed.returncode, 0, output)
        for setting in settings:
            self.assertIn(setting, output)
        self.assertEqual(_leaked_values(output, env), [])
        # No database connection may be attempted before validation fails.
        self.assertNotIn("api_test_postgres", output)
        self.assertNotIn("api_postgres", output)

    def test_api_startup_accepts_valid_production_configuration(self) -> None:
        completed = self._run(["-c", "from app.main import app; print('startup-ok')"])
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("startup-ok", completed.stdout)

    def test_api_startup_refuses_invalid_production_configuration(self) -> None:
        overrides = {
            "API_JWT_SECRET": _LOCAL_JWT_SECRET,
            "API_CORS_ALLOWED_ORIGINS": "*",
        }
        completed = self._run(["-c", "from app.main import app"], **overrides)
        self._assert_refused(
            completed,
            synthetic_production_environment(**overrides),
            "API_JWT_SECRET",
            "API_CORS_ALLOWED_ORIGINS",
        )

    def test_alembic_entry_point_accepts_valid_production_configuration(self) -> None:
        # The offline plan loads alembic/env.py and its settings without
        # connecting to any database or running a migration function.
        completed = self._run(["-m", "alembic", "upgrade", "base", "--sql"])
        self.assertEqual(completed.returncode, 0, completed.stderr[-3000:])

    def test_alembic_entry_point_refuses_invalid_production_configuration(self) -> None:
        overrides = {"DATABASE_URL": None}
        completed = self._run(["-m", "alembic", "upgrade", "base", "--sql"], **overrides)
        self._assert_refused(
            completed,
            synthetic_production_environment(**overrides),
            "DATABASE_URL",
        )

    def test_worker_entry_point_accepts_valid_production_configuration(self) -> None:
        completed = self._run(["-m", "app.workers.privacy_erasure"])
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn(
            "Privacy erasure worker disabled",
            completed.stdout + completed.stderr,
        )

    def test_worker_entry_point_refuses_invalid_production_configuration(self) -> None:
        overrides = {"API_TOKEN_HASH_SECRET": _SYNTHETIC_JWT_SECRET}
        completed = self._run(["-m", "app.workers.privacy_erasure"], **overrides)
        self._assert_refused(
            completed,
            synthetic_production_environment(**overrides),
            "API_TOKEN_HASH_SECRET",
        )


    def test_entry_points_refuse_malformed_urls_without_leaking_values(self) -> None:
        overrides = {
            "DATABASE_URL": (
                "postgresql+asyncpg://sredi_api:"
                f"{_SYNTHETIC_URL_PASSWORD}@api_postgres:notaport/sredi_api"
            ),
        }
        env = synthetic_production_environment(**overrides)
        for label, args in (
            ("api", ["-c", "from app.main import app"]),
            ("alembic", ["-m", "alembic", "upgrade", "base", "--sql"]),
            ("worker", ["-m", "app.workers.privacy_erasure"]),
        ):
            with self.subTest(entry_point=label):
                completed = self._run(args, **overrides)
                self._assert_refused(completed, env, "DATABASE_URL")

    def test_entry_points_refuse_framework_errors_without_leaking_values(self) -> None:
        overrides = {
            "PUBLIC_WEB_BASE_URL": (
                f"https://user:{_SYNTHETIC_URL_TOKEN}@public-web.example.invalid"
            ),
        }
        env = synthetic_production_environment(**overrides)
        for label, args in (
            ("api", ["-c", "from app.main import app"]),
            ("alembic", ["-m", "alembic", "upgrade", "base", "--sql"]),
            ("worker", ["-m", "app.workers.privacy_erasure"]),
        ):
            with self.subTest(entry_point=label):
                completed = self._run(args, **overrides)
                self._assert_refused(completed, env, "PUBLIC_WEB_BASE_URL")

    def test_entry_points_accept_unsigned_production_push_configuration(self) -> None:
        overrides = {
            "API_PUSH_ENABLED": "true",
            "API_PUSH_PRODUCTION_SIGNOFF": "false",
        }
        api = self._run(
            ["-c", "from app.main import app; print('startup-ok')"],
            **overrides,
        )
        self.assertEqual(api.returncode, 0, api.stderr)
        self.assertIn("startup-ok", api.stdout)

        alembic = self._run(["-m", "alembic", "upgrade", "base", "--sql"], **overrides)
        self.assertEqual(alembic.returncode, 0, alembic.stderr[-3000:])

        worker = self._run(["-m", "app.workers.privacy_erasure"], **overrides)
        self.assertEqual(worker.returncode, 0, worker.stderr)
        self.assertIn(
            "Privacy erasure worker disabled",
            worker.stdout + worker.stderr,
        )


def _block_after(text: str, header: str) -> str | None:
    """Return the lines nested under an exact `header` line."""
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if line != header:
            continue
        indent = len(line) - len(line.lstrip(" \t"))
        block: list[str] = []
        for candidate in lines[index + 1 :]:
            if candidate.strip():
                candidate_indent = len(candidate) - len(candidate.lstrip(" \t"))
                if candidate_indent <= indent:
                    break
            block.append(candidate)
        return "\n".join(block)
    return None


class ProductionComposeEnvironmentTests(unittest.TestCase):
    def test_shared_api_service_enforces_production_app_env(self) -> None:
        compose_path = _find_compose_file()
        if compose_path is None:
            self.skipTest(
                "infra/docker-compose.prod.yml is not part of the API test image"
            )
        text = compose_path.read_text(encoding="utf-8")

        anchor_block = _block_after(text, "x-api-service: &api-service")
        self.assertIsNotNone(anchor_block)
        self.assertRegex(anchor_block, r"(?m)^[ \t]+environment:[ \t]*$")
        self.assertRegex(
            anchor_block,
            r"(?m)^[ \t]+APP_ENV:[ \t]*[\"']?production[\"']?[ \t]*$",
        )

        for service in (
            "api_backend",
            "api_migrate",
            "api_privacy_erasure_worker",
        ):
            with self.subTest(service=service):
                service_block = _block_after(text, f"  {service}:")
                self.assertIsNotNone(service_block)
                self.assertIn("<<: *api-service", service_block)
                self.assertNotRegex(service_block, r"(?m)^[ \t]+APP_ENV:")


if __name__ == "__main__":
    unittest.main()
