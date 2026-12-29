"""Isolated, server-only adapter for the YooKassa API v3 payment contract.

This module is deliberately standalone. It is not imported by the FastAPI
application, it has no environment configuration, no database access, no
routes, no webhooks and no payment buttons. It exists so that the payment
provider boundary can be contract-tested in isolation before it is connected to
the application runtime.

Supported scope
---------------
* ``POST /v3/payments`` creates a one-stage hosted payment (``capture=true``
  with a ``redirect`` confirmation).
* ``GET /v3/payments/{payment_id}`` reads the current state of a payment.

Security contract
-----------------
* The shop id and the API secret are injected explicitly by the caller. They
  are never read from the environment and never written to logs.
* Every request uses HTTP Basic authentication against the fixed provider
  origin ``https://api.yookassa.ru`` over verified TLS.
* HTTP redirects are never followed, so a redirecting response is surfaced as
  an error instead of silently re-issuing the request somewhere else.
* The caller-owned idempotency key is forwarded unchanged. The adapter never
  retries a payment creation on its own; deduplication is the caller's job
  through the idempotency key.
* Only an opaque internal operation id is sent as payment metadata.
* Exceptions and log records never contain credentials, authorization
  headers, raw provider payloads or the caller-owned return URL.
"""

from __future__ import annotations

import logging
import math
import re
import uuid
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import Any, Final
from urllib.parse import quote, urlsplit

import httpx

logger = logging.getLogger(__name__)

__all__ = [
    "MAX_AMOUNT_KOPECKS",
    "YOOKASSA_API_ORIGIN",
    "YooKassaAmbiguousError",
    "YooKassaClient",
    "YooKassaInvalidInputError",
    "YooKassaPayment",
    "YooKassaPaymentStatus",
    "YooKassaProtocolError",
    "YooKassaRejectedError",
    "YooKassaTransportError",
    "amount_kopecks_to_value",
    "operation_id_for_idempotency_key",
]

YOOKASSA_API_ORIGIN: Final = "https://api.yookassa.ru"
YOOKASSA_PAYMENTS_PATH: Final = "/v3/payments"
YOOKASSA_CURRENCY: Final = "RUB"
YOOKASSA_CONFIRMATION_TYPE: Final = "redirect"
YOOKASSA_IDEMPOTENCE_HEADER: Final = "Idempotence-Key"

#: Upper sanity bound for a single payment, in integer kopecks.
MAX_AMOUNT_KOPECKS: Final = 10**12
#: Maximum length accepted for a caller-owned idempotency key.
MAX_IDEMPOTENCY_KEY_LENGTH: Final = 200
#: Maximum length accepted for the server-owned return URL.
MAX_RETURN_URL_LENGTH: Final = 2048
#: Default finite request timeout, in seconds.
DEFAULT_TIMEOUT_SECONDS: Final = 10.0
#: Upper bound accepted for the finite request timeout, in seconds.
MAX_TIMEOUT_SECONDS: Final = 60.0

_PAYMENT_ID_PATTERN: Final = re.compile(r"^[A-Za-z0-9-]{1,64}$")
_SHOP_ID_PATTERN: Final = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
# At most 15 integer digits keep the exact decimal conversion well inside the
# default decimal context precision, so no rounding can occur.
_AMOUNT_VALUE_PATTERN: Final = re.compile(r"^\d{1,15}(?:\.\d{1,2})?$")
_OPERATION_ID_NAMESPACE: Final = uuid.UUID("0f3c6a94-1d2e-4b57-9a08-6c5e1b7d4f22")
_PROVIDER_ERROR_CODES: Final = frozenset(
    {
        "invalid_request",
        "invalid_credentials",
        "forbidden",
        "not_found",
        "too_many_requests",
        "internal_server_error",
    }
)


class YooKassaError(Exception):
    """Base class for adapter failures that never carry provider secrets."""


class YooKassaInvalidInputError(YooKassaError, ValueError):
    """Caller input rejected before any network request was attempted."""


class YooKassaRejectedError(YooKassaError):
    """Definite provider rejection: the request was refused, no payment exists."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int,
        provider_code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.provider_code = provider_code


class YooKassaAmbiguousError(YooKassaError):
    """The payment outcome is unknown: it may or may not have been created."""


class YooKassaTransportError(YooKassaAmbiguousError):
    """The request did not complete, so the payment outcome is unknown."""


class YooKassaProtocolError(YooKassaAmbiguousError):
    """The provider response could not be trusted, so the outcome is unknown."""


class YooKassaPaymentStatus(str, Enum):
    """Payment statuses defined by the YooKassa API v3 contract."""

    PENDING = "pending"
    WAITING_FOR_CAPTURE = "waiting_for_capture"
    SUCCEEDED = "succeeded"
    CANCELED = "canceled"


@dataclass(frozen=True, slots=True)
class YooKassaPayment:
    """Minimal typed payment data returned by the adapter."""

    payment_id: str
    status: YooKassaPaymentStatus
    amount_kopecks: int
    currency: str
    operation_id: str | None
    confirmation_url: str | None
    test_mode: bool


def _validate_amount_kopecks(amount_kopecks: int) -> int:
    """Validate a payment amount expressed in integer kopecks."""
    if isinstance(amount_kopecks, bool) or not isinstance(amount_kopecks, int):
        raise YooKassaInvalidInputError("amount must be an integer number of kopecks")
    if amount_kopecks <= 0:
        raise YooKassaInvalidInputError("amount must be greater than zero")
    if amount_kopecks > MAX_AMOUNT_KOPECKS:
        raise YooKassaInvalidInputError("amount exceeds the supported maximum")
    return amount_kopecks


def amount_kopecks_to_value(amount_kopecks: int) -> str:
    """Convert integer kopecks into an exact RUB decimal string.

    The conversion uses integer arithmetic only, so no floating-point rounding
    can occur. ``1`` becomes ``"0.01"`` and ``100000001`` becomes
    ``"1000000.01"``.
    """
    rubles, kopecks = divmod(_validate_amount_kopecks(amount_kopecks), 100)
    return f"{rubles}.{kopecks:02d}"


def operation_id_for_idempotency_key(idempotency_key: str) -> str:
    """Derive the opaque internal operation id for a caller-owned key.

    The id is deterministic, so repeating a payment creation with the same
    idempotency key reuses the same operation id and therefore the same
    provider metadata. It is a UUIDv5, which keeps the value opaque: it
    carries no user identifier, no amount and no internal record id.
    """
    return str(uuid.uuid5(_OPERATION_ID_NAMESPACE, idempotency_key))


class YooKassaClient:
    """Asynchronous client for the subset of YooKassa API v3 used by this app.

    The client is intentionally not wired into the application runtime. It is
    constructed with explicitly injected credentials so that it can be
    contract-tested against ``httpx.MockTransport`` without any network
    access, environment configuration or merchant account.
    """

    def __init__(
        self,
        *,
        shop_id: str,
        secret: str,
        expected_test_mode: bool = True,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        allowed_return_url_hosts: frozenset[str] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._shop_id = self._validate_shop_id(shop_id)
        self._secret = self._validate_secret(secret)
        self._expected_test_mode = bool(expected_test_mode)
        self._allowed_return_url_hosts = self._normalize_allowed_hosts(
            allowed_return_url_hosts
        )
        self._timeout_seconds = self._validate_timeout(timeout_seconds)
        self._client = httpx.AsyncClient(
            auth=httpx.BasicAuth(self._shop_id, self._secret),
            timeout=httpx.Timeout(self._timeout_seconds),
            follow_redirects=False,
            verify=True,
            # Environment-provided proxies and CA bundles could silently
            # weaken TLS verification or capture the Basic credentials.
            trust_env=False,
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> YooKassaClient:
        return self

    async def __aexit__(self, *args: object) -> None:
        await self.aclose()

    async def create_payment(
        self,
        *,
        amount_kopecks: int,
        idempotency_key: str,
        return_url: str,
    ) -> YooKassaPayment:
        """Create a one-stage hosted payment and return its minimal state.

        The caller owns ``idempotency_key`` and it is forwarded unchanged.
        No retry is attempted under any circumstance: a repeated call with the
        same key is the caller's explicit decision and the provider resolves
        it through the idempotency key.
        """
        validated_amount = _validate_amount_kopecks(amount_kopecks)
        validated_key = self._validate_idempotency_key(idempotency_key)
        validated_return_url = self._validate_return_url(return_url)
        operation_id = operation_id_for_idempotency_key(validated_key)

        payload: dict[str, Any] = {
            "amount": {
                "value": amount_kopecks_to_value(validated_amount),
                "currency": YOOKASSA_CURRENCY,
            },
            "capture": True,
            "confirmation": {
                "type": YOOKASSA_CONFIRMATION_TYPE,
                "return_url": validated_return_url,
            },
            "metadata": {"operation_id": operation_id},
        }

        body = await self._request_json(
            method="POST",
            url=f"{YOOKASSA_API_ORIGIN}{YOOKASSA_PAYMENTS_PATH}",
            json_body=payload,
            headers={
                "Accept": "application/json",
                YOOKASSA_IDEMPOTENCE_HEADER: validated_key,
            },
        )

        return self._parse_payment(
            body,
            expected_payment_id=None,
            expected_amount_kopecks=amount_kopecks,
            expected_operation_id=operation_id,
        )

    async def get_payment(
        self,
        payment_id: str,
        *,
        expected_amount_kopecks: int | None = None,
        expected_operation_id: str | None = None,
    ) -> YooKassaPayment:
        """Read the current state of a payment by its provider id."""
        validated_payment_id = self._validate_payment_id(payment_id)
        validated_amount = (
            None
            if expected_amount_kopecks is None
            else _validate_amount_kopecks(expected_amount_kopecks)
        )

        body = await self._request_json(
            method="GET",
            url=(
                f"{YOOKASSA_API_ORIGIN}{YOOKASSA_PAYMENTS_PATH}"
                f"/{quote(validated_payment_id, safe='')}"
            ),
            headers={"Accept": "application/json"},
        )

        return self._parse_payment(
            body,
            expected_payment_id=validated_payment_id,
            expected_amount_kopecks=validated_amount,
            expected_operation_id=expected_operation_id,
        )

    async def _request_json(
        self,
        *,
        method: str,
        url: str,
        headers: dict[str, str],
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        # Transport failures are re-raised outside the ``except`` block on
        # purpose: keeping the original httpx exception out of the chain
        # prevents a captured request (with its Authorization header) or a raw
        # provider payload from becoming reachable through ``__cause__`` or
        # ``__context__``.
        transport_failure: str | None = None
        response: httpx.Response | None = None
        try:
            response = await self._client.request(
                method,
                url,
                json=json_body,
                headers=headers,
            )
        except httpx.TimeoutException:
            transport_failure = "timeout"
        except httpx.RequestError:
            transport_failure = "transport_error"

        if transport_failure is not None:
            logger.warning(
                "YooKassa request outcome is ambiguous (reason=%s)",
                transport_failure,
            )
            raise YooKassaTransportError(
                "YooKassa request did not complete; the payment outcome is unknown"
            )

        assert response is not None
        status_code = response.status_code

        if status_code >= 500:
            logger.warning(
                "YooKassa request outcome is ambiguous (reason=provider_error, status=%s)",
                status_code,
            )
            raise YooKassaAmbiguousError(
                "YooKassa returned a server error; the payment outcome is unknown"
            )

        if 300 <= status_code < 400:
            logger.warning(
                "YooKassa request outcome is ambiguous (reason=unexpected_redirect, status=%s)",
                status_code,
            )
            raise YooKassaProtocolError(
                "YooKassa returned an unexpected redirect response"
            )

        if status_code >= 400:
            provider_code = self._extract_provider_error_code(response)
            logger.warning(
                "YooKassa rejected the request (status=%s, code=%s)",
                status_code,
                provider_code,
            )
            raise YooKassaRejectedError(
                "YooKassa rejected the request",
                status_code=status_code,
                provider_code=provider_code,
            )

        # The raw body is never attached to the raised exception: a JSON
        # decoding error would otherwise retain the provider payload.
        malformed_json = False
        body: object = None
        try:
            body = response.json()
        except ValueError:
            malformed_json = True

        if malformed_json:
            logger.warning(
                "YooKassa request outcome is ambiguous (reason=invalid_json)",
            )
            raise YooKassaProtocolError("YooKassa response was not valid JSON")

        if not isinstance(body, dict):
            raise YooKassaProtocolError("YooKassa response had an invalid shape")

        return body

    def _parse_payment(
        self,
        body: dict[str, Any],
        *,
        expected_payment_id: str | None,
        expected_amount_kopecks: int | None,
        expected_operation_id: str | None,
    ) -> YooKassaPayment:
        payment_id = body.get("id")
        if not isinstance(payment_id, str) or not _PAYMENT_ID_PATTERN.fullmatch(
            payment_id
        ):
            raise YooKassaProtocolError("YooKassa response contained an invalid id")
        if expected_payment_id is not None and payment_id != expected_payment_id:
            raise YooKassaProtocolError(
                "YooKassa response contained an unexpected payment id"
            )

        raw_status = body.get("status")
        if not isinstance(raw_status, str):
            raise YooKassaProtocolError(
                "YooKassa response contained an invalid payment status"
            )
        try:
            status = YooKassaPaymentStatus(raw_status)
        except ValueError:
            raise YooKassaProtocolError(
                "YooKassa response contained an unsupported payment status"
            ) from None

        raw_amount = body.get("amount")
        if not isinstance(raw_amount, dict):
            raise YooKassaProtocolError("YooKassa response contained an invalid amount")
        currency = raw_amount.get("currency")
        if not isinstance(currency, str) or currency != YOOKASSA_CURRENCY:
            raise YooKassaProtocolError(
                "YooKassa response contained an unexpected currency"
            )
        amount_kopecks = self._parse_amount_value(raw_amount.get("value"))
        if expected_amount_kopecks is not None and amount_kopecks != expected_amount_kopecks:
            raise YooKassaProtocolError(
                "YooKassa response contained an unexpected amount"
            )

        recipient = body.get("recipient")
        if not isinstance(recipient, dict):
            raise YooKassaProtocolError(
                "YooKassa response omitted the payment recipient"
            )
        account_id = recipient.get("account_id")
        if not isinstance(account_id, str) or account_id != self._shop_id:
            raise YooKassaProtocolError(
                "YooKassa response was addressed to an unexpected merchant"
            )

        test_mode = body.get("test")
        if not isinstance(test_mode, bool):
            raise YooKassaProtocolError("YooKassa response omitted the test mode flag")
        if test_mode != self._expected_test_mode:
            raise YooKassaProtocolError(
                "YooKassa response reported an unexpected test mode"
            )

        raw_metadata = body.get("metadata")
        if raw_metadata is not None and not isinstance(raw_metadata, dict):
            raise YooKassaProtocolError("YooKassa response contained invalid metadata")
        metadata: dict[str, Any] = raw_metadata if isinstance(raw_metadata, dict) else {}
        operation_id = metadata.get("operation_id")
        if operation_id is not None and not isinstance(operation_id, str):
            raise YooKassaProtocolError(
                "YooKassa response contained an invalid operation id"
            )
        if expected_operation_id is not None and operation_id != expected_operation_id:
            raise YooKassaProtocolError(
                "YooKassa response contained an unexpected operation id"
            )

        confirmation_url: str | None = None
        raw_confirmation = body.get("confirmation")
        if raw_confirmation is not None:
            if not isinstance(raw_confirmation, dict):
                raise YooKassaProtocolError(
                    "YooKassa response contained an invalid confirmation"
                )
            if raw_confirmation.get("type") != YOOKASSA_CONFIRMATION_TYPE:
                raise YooKassaProtocolError(
                    "YooKassa response contained an unsupported confirmation type"
                )
            raw_confirmation_url = raw_confirmation.get("confirmation_url")
            if raw_confirmation_url is not None:
                confirmation_url = self._parse_provider_https_url(raw_confirmation_url)
            raw_return_url = raw_confirmation.get("return_url")
            if raw_return_url is not None:
                self._parse_provider_https_url(raw_return_url)

        if status is YooKassaPaymentStatus.PENDING and confirmation_url is None:
            raise YooKassaProtocolError(
                "YooKassa response omitted the hosted confirmation url"
            )

        return YooKassaPayment(
            payment_id=payment_id,
            status=status,
            amount_kopecks=amount_kopecks,
            currency=currency,
            operation_id=operation_id,
            confirmation_url=confirmation_url,
            test_mode=test_mode,
        )

    @staticmethod
    def _parse_amount_value(value: object) -> int:
        if not isinstance(value, str) or not _AMOUNT_VALUE_PATTERN.fullmatch(value):
            raise YooKassaProtocolError(
                "YooKassa response contained an invalid amount value"
            )
        try:
            amount = Decimal(value)
        except InvalidOperation:
            raise YooKassaProtocolError(
                "YooKassa response contained an invalid amount value"
            ) from None
        kopecks = amount * 100
        if kopecks != kopecks.to_integral_value():
            raise YooKassaProtocolError(
                "YooKassa response contained a fractional amount"
            )
        return int(kopecks)

    @staticmethod
    def _parse_provider_https_url(value: object) -> str:
        if not isinstance(value, str) or not value:
            raise YooKassaProtocolError(
                "YooKassa response contained an invalid provider url"
            )
        try:
            parsed = urlsplit(value)
        except ValueError:
            raise YooKassaProtocolError(
                "YooKassa response contained an invalid provider url"
            ) from None
        if parsed.scheme.lower() != "https" or not parsed.hostname:
            raise YooKassaProtocolError(
                "YooKassa response contained an invalid provider url"
            )
        if parsed.username is not None or parsed.password is not None:
            raise YooKassaProtocolError(
                "YooKassa response contained an invalid provider url"
            )
        return value

    @staticmethod
    def _extract_provider_error_code(response: httpx.Response) -> str | None:
        try:
            body = response.json()
        except ValueError:
            return None
        if not isinstance(body, dict):
            return None
        code = body.get("code")
        # Only the documented, non-sensitive error codes are surfaced.
        if isinstance(code, str) and code in _PROVIDER_ERROR_CODES:
            return code
        return None

    @staticmethod
    def _validate_shop_id(value: str) -> str:
        if not isinstance(value, str) or not _SHOP_ID_PATTERN.fullmatch(value):
            raise YooKassaInvalidInputError("shop id has an invalid format")
        return value

    @staticmethod
    def _validate_secret(value: str) -> str:
        if not isinstance(value, str) or not value or len(value) > 256:
            raise YooKassaInvalidInputError("secret has an invalid length")
        if value != value.strip():
            raise YooKassaInvalidInputError("secret must not have surrounding whitespace")
        if any(ord(character) < 0x20 or ord(character) == 0x7F for character in value):
            raise YooKassaInvalidInputError("secret must not contain control characters")
        return value

    @staticmethod
    def _validate_timeout(value: float) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise YooKassaInvalidInputError("timeout must be a number of seconds")
        timeout = float(value)
        if not math.isfinite(timeout) or timeout <= 0:
            raise YooKassaInvalidInputError("timeout must be a finite positive number")
        if timeout > MAX_TIMEOUT_SECONDS:
            raise YooKassaInvalidInputError("timeout exceeds the supported maximum")
        return timeout

    @staticmethod
    def _normalize_allowed_hosts(
        allowed_return_url_hosts: frozenset[str] | None,
    ) -> frozenset[str] | None:
        if allowed_return_url_hosts is None:
            return None
        normalized = frozenset(
            host.strip().lower() for host in allowed_return_url_hosts if host.strip()
        )
        if not normalized:
            raise YooKassaInvalidInputError(
                "allowed return url hosts must not be empty when provided"
            )
        return normalized

    @staticmethod
    def _validate_idempotency_key(value: str) -> str:
        if not isinstance(value, str):
            raise YooKassaInvalidInputError("idempotency key must be a string")
        if not value or len(value) > MAX_IDEMPOTENCY_KEY_LENGTH:
            raise YooKassaInvalidInputError("idempotency key has an invalid length")
        if value != value.strip():
            raise YooKassaInvalidInputError(
                "idempotency key must not have surrounding whitespace"
            )
        if any(ord(character) < 0x20 or ord(character) == 0x7F for character in value):
            raise YooKassaInvalidInputError(
                "idempotency key must not contain control characters"
            )
        return value

    def _validate_return_url(self, value: str) -> str:
        if not isinstance(value, str):
            raise YooKassaInvalidInputError("return url must be a string")
        if not value or len(value) > MAX_RETURN_URL_LENGTH:
            raise YooKassaInvalidInputError("return url has an invalid length")
        if value != value.strip():
            raise YooKassaInvalidInputError(
                "return url must not have surrounding whitespace"
            )
        if any(
            character.isspace() or ord(character) < 0x20 or ord(character) == 0x7F
            for character in value
        ):
            raise YooKassaInvalidInputError(
                "return url must not contain whitespace or control characters"
            )
        try:
            parsed = urlsplit(value)
        except ValueError:
            raise YooKassaInvalidInputError("return url is not a valid URL") from None
        if parsed.scheme.lower() != "https":
            raise YooKassaInvalidInputError("return url must use HTTPS")
        if not parsed.netloc or not parsed.hostname:
            raise YooKassaInvalidInputError(
                "return url must be an absolute URL with a host"
            )
        if parsed.username is not None or parsed.password is not None:
            raise YooKassaInvalidInputError("return url must not contain user info")
        if parsed.fragment:
            raise YooKassaInvalidInputError("return url must not contain a fragment")
        if (
            self._allowed_return_url_hosts is not None
            and parsed.hostname.lower() not in self._allowed_return_url_hosts
        ):
            raise YooKassaInvalidInputError("return url host is not allowed")
        return value

    @staticmethod
    def _validate_payment_id(value: str) -> str:
        if not isinstance(value, str) or not _PAYMENT_ID_PATTERN.fullmatch(value):
            raise YooKassaInvalidInputError("payment id has an invalid format")
        return value
