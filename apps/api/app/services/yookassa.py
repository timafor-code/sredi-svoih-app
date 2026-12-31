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

Outcome taxonomy
----------------
A failed request is never proof that a payment does not exist. An earlier
attempt carrying the same idempotency key may already have created one, so
the payment state stays unknown until a status request confirms it.

* ``YooKassaRejectedError`` - the provider refused this attempt with a
  documented 4xx status. It says nothing about whether a payment exists and
  it never implies that an existing payment was canceled.
* ``YooKassaRateLimitError`` - HTTP 429. The request was not processed, so
  the caller may repeat it later with the same idempotency key while the
  provider's idempotency window for that key is still open. The adapter
  never repeats a request by itself.
* ``YooKassaTransportError`` - the request did not complete. Repeating it
  with the same idempotency key is deduplicated by the provider only while
  that window is still open.
* ``YooKassaAmbiguousError`` and ``YooKassaProtocolError`` - a server
  error, an undocumented 4xx status, a redirecting response or a response that
  cannot be trusted. The payment state stays unknown.

Idempotency and retry contract
------------------------------
The provider guarantees idempotency for a limited window only: idempotence is
provided for 24 hours after the first request that carried a given
``Idempotence-Key``. A request repeated after that period is processed as a
new request, so repeating it can create a second payment.

The adapter neither tracks that window nor repeats a request. The caller owns
the following obligations:

* Record the moment the first request with a given idempotency key was sent
  and enforce the 24 hour deadline. After it expires the request must not be
  repeated.
* While the window is open, repeat the original request unchanged: the same
  idempotency key and the same payload, including the amount and the return
  URL and therefore the same derived operation id. The provider treats a
  request as a duplicate only when both the key and the data match.
* Reconcile an ambiguous outcome with a status request rather than retrying
  by default. The provider states that an HTTP 500 response does not show
  whether the transaction failed or succeeded, so the payment state has to be
  read before any further decision is taken.
* Once the window has expired, an ambiguous outcome can no longer be
  resolved by repeating the request. The caller has to reconcile the state
  with a status request or the provider notification, because a late repeat
  would be processed as a new payment.

Security contract
-----------------
* The shop id and the API secret are injected explicitly by the caller. They
  are never read from the environment and never written to logs.
* Every request uses HTTP Basic authentication against the fixed provider
  origin ``https://api.yookassa.ru`` over verified TLS.
* HTTP redirects are never followed, so a redirecting response is surfaced as
  an error instead of silently re-issuing the request somewhere else.
* The caller-owned idempotency key is forwarded unchanged. It must match the
  provider schema: at most 64 characters drawn from ``0-9``, ``a-z``,
  ``A-Z``, ``+``, ``-``, ``_`` and ``.``. Keys that cannot be
  transmitted unchanged in an HTTP header are refused before a request is sent.
* Only an opaque internal operation id is sent as payment metadata.
* The runtime integration must supply an explicit trusted allowlist of return
  hosts through ``allowed_return_url_hosts``. Without that allowlist the
  adapter accepts any syntactically valid HTTPS return URL, which is not
  sufficient for a production deployment.
* Adapter exceptions carry no credential, authorization header, raw provider
  payload or return URL in their message or attributes, and no original
  provider or transport exception is chained through ``__cause__`` or
  ``__context__``. The adapter's own call frames remain on the traceback
  and their locals still hold the request payload, so callers must never dump
  traceback locals.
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
    "MAX_IDEMPOTENCY_KEY_LENGTH",
    "YOOKASSA_API_ORIGIN",
    "YOOKASSA_PROVIDER_NAME",
    "YooKassaAmbiguousError",
    "YooKassaClient",
    "YooKassaError",
    "YooKassaInvalidInputError",
    "YooKassaPayment",
    "YooKassaPaymentStatus",
    "YooKassaProtocolError",
    "YooKassaRateLimitError",
    "YooKassaRejectedError",
    "YooKassaTransportError",
    "amount_kopecks_to_value",
    "operation_id_for_idempotency_key",
]

YOOKASSA_API_ORIGIN: Final = "https://api.yookassa.ru"
#: The non-secret provider identity of this adapter. It is stored with a
#: payment attempt, so a caller can bind its configuration to the adapter
#: that actually performs the request.
YOOKASSA_PROVIDER_NAME: Final = "yookassa"
YOOKASSA_PAYMENTS_PATH: Final = "/v3/payments"
YOOKASSA_CURRENCY: Final = "RUB"
YOOKASSA_CONFIRMATION_TYPE: Final = "redirect"
YOOKASSA_IDEMPOTENCE_HEADER: Final = "Idempotence-Key"

#: The only status code documented as a successful response by the provider.
YOOKASSA_SUCCESS_STATUS_CODE: Final = 200
#: The status code documented for a throttled request.
YOOKASSA_RATE_LIMIT_STATUS_CODE: Final = 429
#: The 4xx status codes documented by the provider for a refused request.
YOOKASSA_DOCUMENTED_ERROR_STATUS_CODES: Final = frozenset({400, 401, 403, 404})

#: Upper sanity bound for a single payment, in integer kopecks.
MAX_AMOUNT_KOPECKS: Final = 10**12
#: Official maximum length of the ``Idempotence-Key`` header value.
MAX_IDEMPOTENCY_KEY_LENGTH: Final = 64
#: Maximum length accepted for the server-owned return URL.
MAX_RETURN_URL_LENGTH: Final = 2048
#: Maximum length accepted for a provider supplied URL.
MAX_PROVIDER_URL_LENGTH: Final = 2048
#: Default finite request timeout, in seconds.
DEFAULT_TIMEOUT_SECONDS: Final = 10.0
#: Upper bound accepted for the finite request timeout, in seconds.
MAX_TIMEOUT_SECONDS: Final = 60.0

_PAYMENT_ID_PATTERN: Final = re.compile(r"^[A-Za-z0-9-]{1,64}$")
_SHOP_ID_PATTERN: Final = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
# The provider documents the idempotency key as "maxLength: 64" with the
# pattern "[0-9a-zA-Z+-_.]{1,64}". The documented character set is enforced
# here, which also guarantees the value is transmitted unchanged in an HTTP
# header: no non-ASCII bytes, no whitespace and no control characters.
_IDEMPOTENCY_KEY_PATTERN: Final = re.compile(r"^[0-9a-zA-Z+._-]{1,64}$")
# At most 15 integer digits keep the exact decimal conversion well inside the
# default decimal context precision, so no rounding can occur.
_AMOUNT_VALUE_PATTERN: Final = re.compile(r"^\d{1,15}(?:\.\d{1,2})?$")
_HOST_LABEL_PATTERN: Final = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")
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
    """Base class for adapter failures.

    No adapter failure asserts that a payment does not exist. A failed HTTP
    request is not proof of absence: an earlier attempt carrying the same
    idempotency key may already have created a payment. The payment state
    therefore stays unknown until a status request confirms it.
    """

    #: Whether the adapter knows whether a payment exists. Always false: a
    #: failure never proves that a payment was never created.
    payment_state_known: bool = False
    #: Whether the caller may repeat the identical request later with the same
    #: idempotency key. The adapter itself never repeats a request. The
    #: provider only deduplicates such a repeat while its 24 hour idempotency
    #: window for that key is still open, and only when the payload is
    #: unchanged.
    retryable: bool = False


class YooKassaInvalidInputError(YooKassaError, ValueError):
    """Caller input rejected before any network request was attempted."""


class YooKassaRejectedError(YooKassaError):
    """The provider refused this request with a documented 4xx status.

    The refusal applies to this attempt only. It is not evidence that no
    payment exists and it never implies that an existing payment was
    canceled. The caller owns the decision to reconcile the state with a
    status request.
    """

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


class YooKassaRateLimitError(YooKassaRejectedError):
    """HTTP 429: the provider throttled this request.

    The request was not processed, so the caller may repeat it later with the
    same idempotency key, provided the provider's 24 hour idempotency window
    for that key has not expired and the payload is unchanged. The adapter
    never repeats a request by itself.
    """

    retryable = True


class YooKassaAmbiguousError(YooKassaError):
    """The payment outcome is unknown: it may or may not have been created."""


class YooKassaTransportError(YooKassaAmbiguousError):
    """The request did not complete, so the payment outcome is unknown.

    Repeating the identical request with the same idempotency key is safe
    only while the provider's 24 hour idempotency window for that key is
    still open: inside the window the provider deduplicates the repeat, and
    after it expires the repeat is processed as a new payment and can create
    a second one. Outside the window the caller has to reconcile the payment
    state instead of repeating the request.
    """

    retryable = True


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


def _is_plain_dns_host(host: str) -> bool:
    """Return whether a host is an unambiguous plain DNS name."""
    if not host or len(host) > 253:
        return False
    labels = host.split(".")
    return all(_HOST_LABEL_PATTERN.fullmatch(label) for label in labels)


def _strict_https_url(value: object, *, max_length: int) -> tuple[str, str] | None:
    """Validate an absolute HTTPS URL and return it with its host.

    The check is deliberately strict because both the server-owned return URL
    and the provider confirmation URL are used to redirect a person. Anything
    a parser could read in more than one way is refused: embedded whitespace,
    control characters, backslashes, malformed ports, empty ports, user info,
    fragments, non-HTTPS schemes and hosts that are not plain DNS names.

    The function never raises: an unusable value is reported as ``None`` so
    that no parsing exception is chained into the caller's error.
    """
    if not isinstance(value, str):
        return None
    if not value or len(value) > max_length:
        return None
    if value != value.strip():
        return None
    if any(
        character.isspace() or ord(character) < 0x20 or ord(character) == 0x7F
        for character in value
    ):
        return None
    if "\\" in value:
        return None
    try:
        parsed = urlsplit(value)
    except ValueError:
        return None
    if parsed.scheme.lower() != "https":
        return None
    if not parsed.netloc:
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    if parsed.fragment:
        return None
    if parsed.netloc.endswith(":"):
        return None
    try:
        # Raises ValueError for a malformed or out-of-range port.
        parsed.port
    except ValueError:
        return None
    host = parsed.hostname
    if not host or not _is_plain_dns_host(host):
        return None
    return value, host


def _decimal_or_none(value: str) -> Decimal | None:
    """Parse a decimal string without raising a chained parsing exception."""
    try:
        return Decimal(value)
    except InvalidOperation:
        return None


class YooKassaClient:
    """Asynchronous client for the subset of YooKassa API v3 used by this app.

    The client is intentionally not wired into the application runtime. It is
    constructed with explicitly injected credentials so that it can be
    contract-tested against ``httpx.MockTransport`` without any network
    access, environment configuration or merchant account.

    The client never repeats a request and it does not enforce the provider's
    24 hour idempotency window. Both obligations stay with the caller; see
    the module docstring for the retry contract.
    """

    def __init__(
        self,
        *,
        shop_id: str,
        secret: str,
        expected_test_mode: bool,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        allowed_return_url_hosts: frozenset[str] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._shop_id = self._validate_shop_id(shop_id)
        self._secret = self._validate_secret(secret)
        self._expected_test_mode = self._validate_expected_test_mode(expected_test_mode)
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

    @property
    def provider_name(self) -> str:
        """The non-secret provider identity of this adapter.

        The identity contract lets a caller bind its configuration to the
        adapter that performs the request. It never carries a credential.
        """
        return YOOKASSA_PROVIDER_NAME

    @property
    def merchant_identity(self) -> str:
        """The non-secret merchant identity this adapter authenticates as.

        The shop id is not a secret: the secret is the API key. The
        identity is exposed so that a caller can refuse a configuration
        that does not match the adapter.
        """
        return self._shop_id

    @property
    def expected_test_mode(self) -> bool:
        """The provider mode this adapter expects the provider to report.

        The adapter validates the reported mode of every provider response
        against this value, and the caller validates its own configuration
        against it as well.
        """
        return self._expected_test_mode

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

        The provider only deduplicates a repeat for 24 hours after the first
        request that carried the key. The caller has to record that moment,
        enforce the deadline and, while the window is still open, repeat the
        original request unchanged: the same key, the same amount and the
        same return URL. Once the window has expired the request must not be
        repeated, and an ambiguous outcome has to be reconciled with a status
        request instead.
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
            expected_amount_kopecks=validated_amount,
            expected_operation_id=operation_id,
            require_confirmation_url=True,
        )

    async def get_payment(
        self,
        payment_id: str,
        *,
        expected_amount_kopecks: int | None = None,
        expected_operation_id: str | None = None,
    ) -> YooKassaPayment:
        """Read the current state of a payment by its provider id.

        A failure never implies that the payment was canceled or that it was
        never created: the caller receives an error and the payment state
        stays unknown.

        This is the reconciliation path for an ambiguous outcome, including an
        outcome whose 24 hour idempotency window has already expired. It only
        reads state: it never creates a payment and never repeats a request.
        """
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
            # A status request may legitimately return a pending payment
            # without a hosted confirmation URL.
            require_confirmation_url=False,
        )

    async def _request_json(
        self,
        *,
        method: str,
        url: str,
        headers: dict[str, str],
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        body, error = await self._perform_request(
            method=method,
            url=url,
            headers=headers,
            json_body=json_body,
        )
        # The error is raised in this frame on purpose. The frame that held
        # the raw provider response and the captured request has already
        # returned, so neither the provider payload nor the Authorization
        # header can be reached through the traceback.
        if error is not None:
            raise error
        if body is None:  # pragma: no cover - defensive
            raise YooKassaProtocolError("YooKassa response had an invalid shape")
        return body

    async def _perform_request(
        self,
        *,
        method: str,
        url: str,
        headers: dict[str, str],
        json_body: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any] | None, YooKassaError | None]:
        """Perform one request and classify its outcome.

        Exactly one request is issued. The adapter never repeats a request,
        so a throttled or failed creation is always the caller's decision to
        resolve by repeating the call with the same idempotency key.
        """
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
                "YooKassa request did not complete (reason=%s)",
                transport_failure,
            )
            return None, YooKassaTransportError(
                "YooKassa request did not complete; the payment state is unknown"
            )

        assert response is not None
        status_code = response.status_code

        if status_code == YOOKASSA_RATE_LIMIT_STATUS_CODE:
            provider_code = self._extract_provider_error_code(response)
            logger.warning(
                "YooKassa throttled the request (status=%s, code=%s)",
                status_code,
                provider_code,
            )
            return None, YooKassaRateLimitError(
                "YooKassa throttled the request; it can be repeated later",
                status_code=status_code,
                provider_code=provider_code,
            )

        if status_code >= 500:
            logger.warning(
                "YooKassa request outcome is ambiguous (reason=provider_error, status=%s)",
                status_code,
            )
            return None, YooKassaAmbiguousError(
                "YooKassa returned a server error; the payment state is unknown"
            )

        if status_code in YOOKASSA_DOCUMENTED_ERROR_STATUS_CODES:
            provider_code = self._extract_provider_error_code(response)
            logger.warning(
                "YooKassa refused the request (status=%s, code=%s)",
                status_code,
                provider_code,
            )
            return None, YooKassaRejectedError(
                "YooKassa refused the request; the payment state is unknown",
                status_code=status_code,
                provider_code=provider_code,
            )

        if 400 <= status_code < 500:
            # An undocumented 4xx status is treated conservatively: the
            # adapter cannot claim that the provider processed nothing.
            logger.warning(
                "YooKassa request outcome is ambiguous (reason=undocumented_status, status=%s)",
                status_code,
            )
            return None, YooKassaProtocolError(
                "YooKassa returned an undocumented error status; "
                "the payment state is unknown"
            )

        if status_code != YOOKASSA_SUCCESS_STATUS_CODE:
            logger.warning(
                "YooKassa request outcome is ambiguous (reason=unexpected_status, status=%s)",
                status_code,
            )
            return None, YooKassaProtocolError(
                "YooKassa returned an unexpected response status; "
                "the payment state is unknown"
            )

        # The raw body is never attached to the returned error: a JSON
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
            return None, YooKassaProtocolError(
                "YooKassa response was not valid JSON; the payment state is unknown"
            )

        if not isinstance(body, dict):
            return None, YooKassaProtocolError(
                "YooKassa response had an invalid shape; the payment state is unknown"
            )

        return body, None

    def _parse_payment(
        self,
        body: dict[str, Any],
        *,
        expected_payment_id: str | None,
        expected_amount_kopecks: int | None,
        expected_operation_id: str | None,
        require_confirmation_url: bool,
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
        status: YooKassaPaymentStatus | None = None
        try:
            status = YooKassaPaymentStatus(raw_status)
        except ValueError:
            status = None
        # The error is raised outside the except block so the original
        # parsing exception is not chained into the adapter error.
        if status is None:
            raise YooKassaProtocolError(
                "YooKassa response contained an unsupported payment status"
            )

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

        if (
            require_confirmation_url
            and status is YooKassaPaymentStatus.PENDING
            and confirmation_url is None
        ):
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
        amount = _decimal_or_none(value)
        if amount is None:
            raise YooKassaProtocolError(
                "YooKassa response contained an invalid amount value"
            )
        kopecks = amount * 100
        if kopecks != kopecks.to_integral_value():
            raise YooKassaProtocolError(
                "YooKassa response contained a fractional amount"
            )
        parsed_kopecks = int(kopecks)
        if parsed_kopecks <= 0:
            raise YooKassaProtocolError(
                "YooKassa response contained a non-positive amount"
            )
        if parsed_kopecks > MAX_AMOUNT_KOPECKS:
            raise YooKassaProtocolError(
                "YooKassa response contained an excessive amount"
            )
        return parsed_kopecks

    @staticmethod
    def _parse_provider_https_url(value: object) -> str:
        validated = _strict_https_url(value, max_length=MAX_PROVIDER_URL_LENGTH)
        if validated is None:
            raise YooKassaProtocolError(
                "YooKassa response contained an invalid provider url"
            )
        return validated[0]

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
    def _validate_expected_test_mode(value: bool) -> bool:
        # An explicit boolean is required. Coercing None, a string or an
        # integer would silently select live mode for a mistyped value.
        if not isinstance(value, bool):
            raise YooKassaInvalidInputError("expected test mode must be a boolean")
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
        """Validate the trusted return host allowlist without weakening it.

        Every configured entry is preserved and validated. Entries are matched
        as a whole host: a subdomain or a lookalike host is never accepted.
        """
        if allowed_return_url_hosts is None:
            return None
        normalized: set[str] = set()
        for host in allowed_return_url_hosts:
            if not isinstance(host, str):
                raise YooKassaInvalidInputError(
                    "allowed return url hosts must be strings"
                )
            candidate = host.strip().lower()
            if not candidate:
                raise YooKassaInvalidInputError(
                    "allowed return url hosts must not contain empty entries"
                )
            if not _is_plain_dns_host(candidate):
                raise YooKassaInvalidInputError(
                    "allowed return url host has an invalid format"
                )
            normalized.add(candidate)
        if not normalized:
            raise YooKassaInvalidInputError(
                "allowed return url hosts must not be empty when provided"
            )
        return frozenset(normalized)

    @staticmethod
    def _validate_idempotency_key(value: str) -> str:
        if not isinstance(value, str):
            raise YooKassaInvalidInputError("idempotency key must be a string")
        if not _IDEMPOTENCY_KEY_PATTERN.fullmatch(value):
            raise YooKassaInvalidInputError(
                "idempotency key must match the provider schema: 1 to 64 characters "
                "from 0-9, a-z, A-Z, '+', '-', '_' and '.'"
            )
        return value

    def _validate_return_url(self, value: str) -> str:
        validated = _strict_https_url(value, max_length=MAX_RETURN_URL_LENGTH)
        if validated is None:
            raise YooKassaInvalidInputError(
                "return url must be an absolute HTTPS URL without whitespace, "
                "control characters, backslashes, user info, a fragment or a "
                "malformed port"
            )
        url, host = validated
        if (
            self._allowed_return_url_hosts is not None
            and host not in self._allowed_return_url_hosts
        ):
            raise YooKassaInvalidInputError("return url host is not allowed")
        return url

    @staticmethod
    def _validate_payment_id(value: str) -> str:
        if not isinstance(value, str) or not _PAYMENT_ID_PATTERN.fullmatch(value):
            raise YooKassaInvalidInputError("payment id has an invalid format")
        return value
