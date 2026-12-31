from __future__ import annotations

import base64
import json
import traceback
import unittest
import uuid
from typing import Any

import httpx

from app.services import yookassa as yookassa_module
from app.services.yookassa import (
    MAX_AMOUNT_KOPECKS,
    MAX_IDEMPOTENCY_KEY_LENGTH,
    YOOKASSA_API_ORIGIN,
    YOOKASSA_PROVIDER_NAME,
    YooKassaAmbiguousError,
    YooKassaClient,
    YooKassaError,
    YooKassaInvalidInputError,
    YooKassaPayment,
    YooKassaPaymentStatus,
    YooKassaProtocolError,
    YooKassaRateLimitError,
    YooKassaRejectedError,
    YooKassaTransportError,
    amount_kopecks_to_value,
    operation_id_for_idempotency_key,
)

SYNTHETIC_SHOP_ID = "test-shop-0001"
SYNTHETIC_SECRET = "test-secret-not-a-real-credential"
SYNTHETIC_RETURN_URL = "https://payments.example.invalid/return?token=RETURN-MARKER"
SYNTHETIC_IDEMPOTENCY_KEY = "caller-owned-idempotency-key-0001"
SYNTHETIC_ALLOWED_HOST = "payments.example.invalid"
PAYMENT_ID = "23d93cac-000f-5000-8000-126628f15141"
OTHER_PAYMENT_ID = "13d93cac-000f-5000-8000-126628f15142"
CONFIRMATION_URL = (
    "https://yoomoney.ru/api-pages/v2/payment-confirm/epl?orderId=" + PAYMENT_ID
)
PROVIDER_PAYLOAD_MARKER = "PROVIDER-PAYLOAD-MARKER"


def _payment_payload(
    *,
    payment_id: str = PAYMENT_ID,
    status: str = "pending",
    value: str = "100.00",
    currency: str = "RUB",
    account_id: str = SYNTHETIC_SHOP_ID,
    test_mode: bool = True,
    operation_id: str | None = None,
    confirmation_url: str | None = CONFIRMATION_URL,
    include_confirmation: bool = True,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": payment_id,
        "status": status,
        "amount": {"value": value, "currency": currency},
        "recipient": {"account_id": account_id, "gateway_id": "test-gateway"},
        "test": test_mode,
        "metadata": {"operation_id": operation_id},
    }
    if include_confirmation:
        confirmation: dict[str, Any] = {"type": "redirect"}
        if confirmation_url is not None:
            confirmation["confirmation_url"] = confirmation_url
        payload["confirmation"] = confirmation
    return payload


class YooKassaAdapterTests(unittest.IsolatedAsyncioTestCase):
    """Contract tests for the isolated YooKassa adapter.

    Every test uses ``httpx.MockTransport`` and synthetic credentials. No
    request ever leaves the process and no real merchant account is used.
    """

    def _client(
        self,
        handler: Any,
        *,
        expected_test_mode: bool = True,
        shop_id: str = SYNTHETIC_SHOP_ID,
        **kwargs: Any,
    ) -> tuple[YooKassaClient, list[httpx.Request]]:
        captured: list[httpx.Request] = []

        def _handler(request: httpx.Request) -> httpx.Response:
            captured.append(request)
            return handler(request)

        client = YooKassaClient(
            shop_id=shop_id,
            secret=SYNTHETIC_SECRET,
            expected_test_mode=expected_test_mode,
            transport=httpx.MockTransport(_handler),
            **kwargs,
        )
        return client, captured

    @staticmethod
    def _ok_handler(payload: dict[str, Any]) -> Any:
        def handler(request: httpx.Request) -> httpx.Response:
            del request
            return httpx.Response(200, json=payload)

        return handler

    # ------------------------------------------------------------------
    # 1. Correct payment creation request and endpoint.
    # ------------------------------------------------------------------
    async def test_create_payment_uses_documented_endpoint_and_payload(self) -> None:
        operation_id = operation_id_for_idempotency_key(SYNTHETIC_IDEMPOTENCY_KEY)
        client, captured = self._client(
            self._ok_handler(_payment_payload(operation_id=operation_id))
        )

        async with client:
            payment = await client.create_payment(
                amount_kopecks=10000,
                idempotency_key=SYNTHETIC_IDEMPOTENCY_KEY,
                return_url=SYNTHETIC_RETURN_URL,
            )

        self.assertEqual(len(captured), 1)
        request = captured[0]
        self.assertEqual(request.method, "POST")
        self.assertEqual(
            str(request.url),
            f"{YOOKASSA_API_ORIGIN}/v3/payments",
        )

        body = json.loads(request.content)
        self.assertEqual(body["amount"], {"value": "100.00", "currency": "RUB"})
        self.assertIs(body["capture"], True)
        self.assertEqual(
            body["confirmation"],
            {"type": "redirect", "return_url": SYNTHETIC_RETURN_URL},
        )
        self.assertEqual(list(body["metadata"]), ["operation_id"])
        self.assertEqual(body["metadata"]["operation_id"], operation_id)
        # The opaque operation id is the only payment metadata and the request
        # carries no user data, description or receipt.
        self.assertNotIn("description", body)
        self.assertNotIn("receipt", body)
        self.assertNotIn("customer", body)

        self.assertIsInstance(payment, YooKassaPayment)
        self.assertEqual(payment.payment_id, PAYMENT_ID)
        self.assertEqual(payment.status, YooKassaPaymentStatus.PENDING)
        self.assertEqual(payment.amount_kopecks, 10000)
        self.assertEqual(payment.currency, "RUB")
        self.assertEqual(payment.operation_id, operation_id)
        self.assertEqual(payment.confirmation_url, CONFIRMATION_URL)
        self.assertIs(payment.test_mode, True)

    # ------------------------------------------------------------------
    # 2. Correct payment status retrieval.
    # ------------------------------------------------------------------
    async def test_get_payment_reads_payment_state_from_documented_endpoint(
        self,
    ) -> None:
        client, captured = self._client(
            self._ok_handler(
                _payment_payload(
                    status="succeeded",
                    operation_id=operation_id_for_idempotency_key(
                        SYNTHETIC_IDEMPOTENCY_KEY
                    ),
                )
            )
        )

        async with client:
            payment = await client.get_payment(PAYMENT_ID)

        self.assertEqual(len(captured), 1)
        request = captured[0]
        self.assertEqual(request.method, "GET")
        self.assertEqual(
            str(request.url),
            f"{YOOKASSA_API_ORIGIN}/v3/payments/{PAYMENT_ID}",
        )
        self.assertEqual(request.content, b"")
        self.assertEqual(payment.status, YooKassaPaymentStatus.SUCCEEDED)
        self.assertEqual(payment.payment_id, PAYMENT_ID)

    async def test_get_payment_rejects_unsafe_payment_id_before_network(
        self,
    ) -> None:
        client, captured = self._client(self._ok_handler(_payment_payload()))

        async with client:
            with self.assertRaises(YooKassaInvalidInputError):
                await client.get_payment("../../v3/payments/other")

        self.assertEqual(captured, [])

    # ------------------------------------------------------------------
    # 3. Basic Auth and idempotency header.
    # ------------------------------------------------------------------
    async def test_request_uses_basic_auth_and_preserves_idempotency_key(
        self,
    ) -> None:
        client, captured = self._client(
            self._ok_handler(
                _payment_payload(
                    operation_id=operation_id_for_idempotency_key(
                        SYNTHETIC_IDEMPOTENCY_KEY
                    )
                )
            )
        )

        async with client:
            await client.create_payment(
                amount_kopecks=10000,
                idempotency_key=SYNTHETIC_IDEMPOTENCY_KEY,
                return_url=SYNTHETIC_RETURN_URL,
            )

        request = captured[0]
        authorization = request.headers["authorization"]
        self.assertTrue(authorization.startswith("Basic "))
        decoded = base64.b64decode(authorization.split(" ", 1)[1]).decode("ascii")
        self.assertEqual(decoded, f"{SYNTHETIC_SHOP_ID}:{SYNTHETIC_SECRET}")

        self.assertEqual(
            request.headers["idempotence-key"],
            SYNTHETIC_IDEMPOTENCY_KEY,
        )
        self.assertEqual(request.headers["accept"], "application/json")
        self.assertEqual(request.headers["content-type"], "application/json")

    async def test_idempotency_key_is_forwarded_unchanged(self) -> None:
        odd_key = "Key-With.Mixed_Case+And-Symbols.42"
        client, captured = self._client(
            self._ok_handler(
                _payment_payload(operation_id=operation_id_for_idempotency_key(odd_key))
            )
        )

        async with client:
            await client.create_payment(
                amount_kopecks=10000,
                idempotency_key=odd_key,
                return_url=SYNTHETIC_RETURN_URL,
            )

        self.assertEqual(captured[0].headers["idempotence-key"], odd_key)

    # ------------------------------------------------------------------
    # 4. Exact amount conversion.
    # ------------------------------------------------------------------
    def test_amount_conversion_is_exact_for_integer_kopecks(self) -> None:
        self.assertEqual(amount_kopecks_to_value(1), "0.01")
        self.assertEqual(amount_kopecks_to_value(9), "0.09")
        self.assertEqual(amount_kopecks_to_value(10), "0.10")
        self.assertEqual(amount_kopecks_to_value(99), "0.99")
        self.assertEqual(amount_kopecks_to_value(100), "1.00")
        self.assertEqual(amount_kopecks_to_value(10000), "100.00")
        self.assertEqual(amount_kopecks_to_value(100000001), "1000000.01")
        # A float based implementation cannot represent this value exactly.
        self.assertEqual(amount_kopecks_to_value(MAX_AMOUNT_KOPECKS), "10000000000.00")

    async def test_create_payment_sends_the_exact_converted_amount(self) -> None:
        client, captured = self._client(
            self._ok_handler(
                _payment_payload(
                    value="1000000.01",
                    operation_id=operation_id_for_idempotency_key(
                        SYNTHETIC_IDEMPOTENCY_KEY
                    ),
                )
            )
        )

        async with client:
            payment = await client.create_payment(
                amount_kopecks=100000001,
                idempotency_key=SYNTHETIC_IDEMPOTENCY_KEY,
                return_url=SYNTHETIC_RETURN_URL,
            )

        body = json.loads(captured[0].content)
        self.assertEqual(body["amount"]["value"], "1000000.01")
        self.assertEqual(payment.amount_kopecks, 100000001)

    # ------------------------------------------------------------------
    # 5. Invalid input rejected before network execution.
    # ------------------------------------------------------------------
    async def test_invalid_input_is_rejected_before_any_request(self) -> None:
        client, captured = self._client(self._ok_handler(_payment_payload()))

        invalid_calls = [
            {"amount_kopecks": 0, "idempotency_key": "k", "return_url": "https://a.invalid/r"},
            {"amount_kopecks": -1, "idempotency_key": "k", "return_url": "https://a.invalid/r"},
            {"amount_kopecks": "100.00", "idempotency_key": "k", "return_url": "https://a.invalid/r"},
            {"amount_kopecks": 1.5, "idempotency_key": "k", "return_url": "https://a.invalid/r"},
            {"amount_kopecks": True, "idempotency_key": "k", "return_url": "https://a.invalid/r"},
            {
                "amount_kopecks": MAX_AMOUNT_KOPECKS + 1,
                "idempotency_key": "k",
                "return_url": "https://a.invalid/r",
            },
            {"amount_kopecks": 100, "idempotency_key": "", "return_url": "https://a.invalid/r"},
            {
                "amount_kopecks": 100,
                "idempotency_key": " padded ",
                "return_url": "https://a.invalid/r",
            },
            {
                "amount_kopecks": 100,
                "idempotency_key": "control\ncharacter",
                "return_url": "https://a.invalid/r",
            },
            {
                "amount_kopecks": 100,
                "idempotency_key": "x" * 201,
                "return_url": "https://a.invalid/r",
            },
            {
                "amount_kopecks": 100,
                "idempotency_key": "k",
                "return_url": "http://payments.example.invalid/return",
            },
            {
                "amount_kopecks": 100,
                "idempotency_key": "k",
                "return_url": "javascript:alert(1)",
            },
            {
                "amount_kopecks": 100,
                "idempotency_key": "k",
                "return_url": "not-a-url",
            },
            {
                "amount_kopecks": 100,
                "idempotency_key": "k",
                "return_url": "https://user:password@payments.example.invalid/r",
            },
            {
                "amount_kopecks": 100,
                "idempotency_key": "k",
                "return_url": "https://payments.example.invalid/r#fragment",
            },
            {
                "amount_kopecks": 100,
                "idempotency_key": "k",
                "return_url": "https://payments.example.invalid/r\n",
            },
            {
                "amount_kopecks": 100,
                "idempotency_key": "k",
                "return_url": "",
            },
        ]

        async with client:
            for call in invalid_calls:
                with self.subTest(call=call):
                    with self.assertRaises(YooKassaInvalidInputError):
                        await client.create_payment(**call)

        self.assertEqual(captured, [])

    def test_client_rejects_invalid_credentials_timeout_and_test_mode(self) -> None:
        invalid_factories = [
            {"shop_id": "", "secret": SYNTHETIC_SECRET},
            {"shop_id": "shop:with:colons", "secret": SYNTHETIC_SECRET},
            {"shop_id": SYNTHETIC_SHOP_ID, "secret": ""},
            {"shop_id": SYNTHETIC_SHOP_ID, "secret": " secret "},
            {"shop_id": SYNTHETIC_SHOP_ID, "secret": "secret\nwith-control"},
            {
                "shop_id": SYNTHETIC_SHOP_ID,
                "secret": SYNTHETIC_SECRET,
                "timeout_seconds": 0,
            },
            {
                "shop_id": SYNTHETIC_SHOP_ID,
                "secret": SYNTHETIC_SECRET,
                "timeout_seconds": float("inf"),
            },
            {
                "shop_id": SYNTHETIC_SHOP_ID,
                "secret": SYNTHETIC_SECRET,
                "timeout_seconds": float("nan"),
            },
        ]

        for kwargs in invalid_factories:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(YooKassaInvalidInputError):
                    YooKassaClient(expected_test_mode=True, **kwargs)

    # ------------------------------------------------------------------
    # 6. Pending, succeeded and canceled provider responses.
    # ------------------------------------------------------------------
    async def test_supported_provider_statuses_are_accepted(self) -> None:
        operation_id = operation_id_for_idempotency_key(SYNTHETIC_IDEMPOTENCY_KEY)
        cases = [
            ("pending", YooKassaPaymentStatus.PENDING, CONFIRMATION_URL),
            ("succeeded", YooKassaPaymentStatus.SUCCEEDED, None),
            ("canceled", YooKassaPaymentStatus.CANCELED, None),
            (
                "waiting_for_capture",
                YooKassaPaymentStatus.WAITING_FOR_CAPTURE,
                None,
            ),
        ]

        for provider_status, expected_status, expected_url in cases:
            with self.subTest(status=provider_status):
                client, _ = self._client(
                    self._ok_handler(
                        _payment_payload(
                            status=provider_status,
                            operation_id=operation_id,
                            confirmation_url=expected_url,
                        )
                    )
                )

                async with client:
                    payment = await client.create_payment(
                        amount_kopecks=10000,
                        idempotency_key=SYNTHETIC_IDEMPOTENCY_KEY,
                        return_url=SYNTHETIC_RETURN_URL,
                    )

                self.assertEqual(payment.status, expected_status)
                self.assertEqual(payment.confirmation_url, expected_url)

    async def test_unknown_provider_status_is_rejected(self) -> None:
        client, _ = self._client(
            self._ok_handler(
                _payment_payload(
                    status="brand_new_status",
                    operation_id=operation_id_for_idempotency_key(
                        SYNTHETIC_IDEMPOTENCY_KEY
                    ),
                )
            )
        )

        async with client:
            with self.assertRaises(YooKassaProtocolError):
                await client.create_payment(
                    amount_kopecks=10000,
                    idempotency_key=SYNTHETIC_IDEMPOTENCY_KEY,
                    return_url=SYNTHETIC_RETURN_URL,
                )

    # ------------------------------------------------------------------
    # 7. Merchant, amount, currency and test-mode mismatch rejection.
    # ------------------------------------------------------------------
    async def test_identity_mismatches_are_rejected(self) -> None:
        operation_id = operation_id_for_idempotency_key(SYNTHETIC_IDEMPOTENCY_KEY)
        mismatches = [
            {"account_id": "another-shop-0002"},
            {"value": "200.00"},
            {"currency": "USD"},
            {"test_mode": False},
        ]

        for mismatch in mismatches:
            with self.subTest(mismatch=mismatch):
                client, _ = self._client(
                    self._ok_handler(
                        _payment_payload(operation_id=operation_id, **mismatch)
                    )
                )

                async with client:
                    with self.assertRaises(YooKassaProtocolError) as raised:
                        await client.create_payment(
                            amount_kopecks=10000,
                            idempotency_key=SYNTHETIC_IDEMPOTENCY_KEY,
                            return_url=SYNTHETIC_RETURN_URL,
                        )

                # A rejected identity leaves the payment outcome unknown.
                self.assertIsInstance(raised.exception, YooKassaAmbiguousError)

    async def test_adapter_exposes_a_non_secret_provider_identity(self) -> None:
        client, _ = self._client(self._ok_handler(_payment_payload()))

        async with client:
            self.assertEqual(client.provider_name, YOOKASSA_PROVIDER_NAME)
            self.assertEqual(client.merchant_identity, SYNTHETIC_SHOP_ID)
            self.assertTrue(client.expected_test_mode)

        live_client, _ = self._client(
            self._ok_handler(_payment_payload()),
            expected_test_mode=False,
        )

        async with live_client:
            self.assertEqual(live_client.provider_name, YOOKASSA_PROVIDER_NAME)
            self.assertEqual(live_client.merchant_identity, SYNTHETIC_SHOP_ID)
            self.assertFalse(live_client.expected_test_mode)

    def test_the_provider_identity_never_exposes_the_api_secret(self) -> None:
        client, _ = self._client(self._ok_handler(_payment_payload()))

        self.assertNotIn(SYNTHETIC_SECRET, client.provider_name)
        self.assertNotIn(SYNTHETIC_SECRET, client.merchant_identity)
        self.assertNotIn(SYNTHETIC_SECRET, repr(client))

    async def test_the_merchant_identity_is_the_validated_recipient_account(
        self,
    ) -> None:
        operation_id = operation_id_for_idempotency_key(SYNTHETIC_IDEMPOTENCY_KEY)
        client, _ = self._client(
            self._ok_handler(
                _payment_payload(account_id=SYNTHETIC_SHOP_ID, operation_id=operation_id)
            )
        )

        async with client:
            self.assertEqual(client.merchant_identity, SYNTHETIC_SHOP_ID)
            payment = await client.create_payment(
                amount_kopecks=10000,
                idempotency_key=SYNTHETIC_IDEMPOTENCY_KEY,
                return_url=SYNTHETIC_RETURN_URL,
            )

        self.assertEqual(payment.payment_id, PAYMENT_ID)

    async def test_another_merchant_identity_rejects_the_same_recipient(self) -> None:
        operation_id = operation_id_for_idempotency_key(SYNTHETIC_IDEMPOTENCY_KEY)
        client, _ = self._client(
            self._ok_handler(
                _payment_payload(account_id=SYNTHETIC_SHOP_ID, operation_id=operation_id)
            ),
            shop_id="another-shop-0002",
        )

        async with client:
            self.assertEqual(client.merchant_identity, "another-shop-0002")
            with self.assertRaises(YooKassaProtocolError):
                await client.create_payment(
                    amount_kopecks=10000,
                    idempotency_key=SYNTHETIC_IDEMPOTENCY_KEY,
                    return_url=SYNTHETIC_RETURN_URL,
                )

    async def test_operation_id_mismatch_is_rejected(self) -> None:
        client, _ = self._client(
            self._ok_handler(_payment_payload(operation_id="not-the-expected-id"))
        )

        async with client:
            with self.assertRaises(YooKassaProtocolError):
                await client.create_payment(
                    amount_kopecks=10000,
                    idempotency_key=SYNTHETIC_IDEMPOTENCY_KEY,
                    return_url=SYNTHETIC_RETURN_URL,
                )

    # ------------------------------------------------------------------
    # 8. Payment ID mismatch rejection.
    # ------------------------------------------------------------------
    async def test_payment_id_mismatch_is_rejected(self) -> None:
        client, _ = self._client(
            self._ok_handler(_payment_payload(payment_id=OTHER_PAYMENT_ID))
        )

        async with client:
            with self.assertRaises(YooKassaProtocolError):
                await client.get_payment(PAYMENT_ID)

    # ------------------------------------------------------------------
    # 9. Invalid confirmation URL and HTTP redirect rejection.
    # ------------------------------------------------------------------
    async def test_invalid_confirmation_url_is_rejected(self) -> None:
        invalid_urls = [
            "http://yoomoney.ru/api-pages/v2/payment-confirm/epl?orderId=1",
            "javascript:alert(1)",
            "https://user:password@yoomoney.ru/confirm",
            "",
        ]

        for invalid_url in invalid_urls:
            with self.subTest(url=invalid_url):
                client, _ = self._client(
                    self._ok_handler(
                        _payment_payload(
                            operation_id=operation_id_for_idempotency_key(
                                SYNTHETIC_IDEMPOTENCY_KEY
                            ),
                            confirmation_url=invalid_url,
                        )
                    )
                )

                async with client:
                    with self.assertRaises(YooKassaProtocolError):
                        await client.create_payment(
                            amount_kopecks=10000,
                            idempotency_key=SYNTHETIC_IDEMPOTENCY_KEY,
                            return_url=SYNTHETIC_RETURN_URL,
                        )

    async def test_redirect_response_is_rejected_and_not_followed(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            del request
            return httpx.Response(
                302,
                headers={"Location": "https://evil.example.invalid/collect"},
            )

        client, captured = self._client(handler)

        async with client:
            with self.assertRaises(YooKassaProtocolError):
                await client.create_payment(
                    amount_kopecks=10000,
                    idempotency_key=SYNTHETIC_IDEMPOTENCY_KEY,
                    return_url=SYNTHETIC_RETURN_URL,
                )

        # The redirect was neither followed nor retried.
        self.assertEqual(len(captured), 1)

    # ------------------------------------------------------------------
    # 10. Provider rejection, HTTP 5xx, timeout and malformed JSON.
    # ------------------------------------------------------------------
    async def test_definite_provider_rejection_is_distinguished(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            del request
            return httpx.Response(
                400,
                json={
                    "type": "error",
                    "id": "provider-error-id",
                    "code": "invalid_request",
                    "description": PROVIDER_PAYLOAD_MARKER,
                },
            )

        client, captured = self._client(handler)

        async with client:
            with self.assertRaises(YooKassaRejectedError) as raised:
                await client.create_payment(
                    amount_kopecks=10000,
                    idempotency_key=SYNTHETIC_IDEMPOTENCY_KEY,
                    return_url=SYNTHETIC_RETURN_URL,
                )

        self.assertEqual(raised.exception.status_code, 400)
        self.assertEqual(raised.exception.provider_code, "invalid_request")
        # A definite refusal is not an ambiguous transport outcome.
        self.assertNotIsInstance(raised.exception, YooKassaAmbiguousError)
        self.assertEqual(len(captured), 1)

    async def test_authentication_rejection_is_distinguished(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            del request
            return httpx.Response(
                401,
                json={"type": "error", "id": "x", "code": "invalid_credentials"},
            )

        client, _ = self._client(handler)

        async with client:
            with self.assertRaises(YooKassaRejectedError) as raised:
                await client.get_payment(PAYMENT_ID)

        self.assertEqual(raised.exception.status_code, 401)
        self.assertEqual(raised.exception.provider_code, "invalid_credentials")

    async def test_server_error_is_an_ambiguous_outcome(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            del request
            return httpx.Response(
                500,
                json={"type": "error", "id": "x", "code": "internal_server_error"},
            )

        client, _ = self._client(handler)

        async with client:
            with self.assertRaises(YooKassaAmbiguousError) as raised:
                await client.create_payment(
                    amount_kopecks=10000,
                    idempotency_key=SYNTHETIC_IDEMPOTENCY_KEY,
                    return_url=SYNTHETIC_RETURN_URL,
                )

        self.assertNotIsInstance(raised.exception, YooKassaRejectedError)

    async def test_timeout_is_an_ambiguous_outcome(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("simulated read timeout", request=request)

        client, _ = self._client(handler)

        async with client:
            with self.assertRaises(YooKassaTransportError) as raised:
                await client.create_payment(
                    amount_kopecks=10000,
                    idempotency_key=SYNTHETIC_IDEMPOTENCY_KEY,
                    return_url=SYNTHETIC_RETURN_URL,
                )

        self.assertIsInstance(raised.exception, YooKassaAmbiguousError)

    async def test_connection_failure_is_an_ambiguous_outcome(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("simulated connection failure", request=request)

        client, _ = self._client(handler)

        async with client:
            with self.assertRaises(YooKassaTransportError):
                await client.create_payment(
                    amount_kopecks=10000,
                    idempotency_key=SYNTHETIC_IDEMPOTENCY_KEY,
                    return_url=SYNTHETIC_RETURN_URL,
                )

    async def test_malformed_json_is_an_ambiguous_outcome(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            del request
            return httpx.Response(
                200,
                content=f"{{not json {PROVIDER_PAYLOAD_MARKER}".encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )

        client, _ = self._client(handler)

        async with client:
            with self.assertRaises(YooKassaProtocolError) as raised:
                await client.create_payment(
                    amount_kopecks=10000,
                    idempotency_key=SYNTHETIC_IDEMPOTENCY_KEY,
                    return_url=SYNTHETIC_RETURN_URL,
                )

        self.assertIsInstance(raised.exception, YooKassaAmbiguousError)

    async def test_non_object_success_body_is_rejected(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            del request
            return httpx.Response(200, json=["not", "an", "object"])

        client, _ = self._client(handler)

        async with client:
            with self.assertRaises(YooKassaProtocolError):
                await client.create_payment(
                    amount_kopecks=10000,
                    idempotency_key=SYNTHETIC_IDEMPOTENCY_KEY,
                    return_url=SYNTHETIC_RETURN_URL,
                )

    # ------------------------------------------------------------------
    # 11. No automatic duplicate payment creation.
    # ------------------------------------------------------------------
    async def test_failed_creation_is_never_retried_automatically(self) -> None:
        for status_code, provider_code in (
            (500, "internal_server_error"),
            (429, "too_many_requests"),
            (400, "invalid_request"),
        ):

            def handler(
                request: httpx.Request,
                status_code: int = status_code,
                provider_code: str = provider_code,
            ) -> httpx.Response:
                del request
                return httpx.Response(
                    status_code,
                    json={"type": "error", "id": "x", "code": provider_code},
                )

            client, captured = self._client(handler)

            async with client:
                with self.assertRaises(YooKassaError):
                    await client.create_payment(
                        amount_kopecks=10000,
                        idempotency_key=SYNTHETIC_IDEMPOTENCY_KEY,
                        return_url=SYNTHETIC_RETURN_URL,
                    )

            self.assertEqual(len(captured), 1)

    async def test_timeout_creation_is_never_retried_automatically(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("simulated read timeout", request=request)

        client, captured = self._client(handler)

        async with client:
            with self.assertRaises(YooKassaTransportError):
                await client.create_payment(
                    amount_kopecks=10000,
                    idempotency_key=SYNTHETIC_IDEMPOTENCY_KEY,
                    return_url=SYNTHETIC_RETURN_URL,
                )

        self.assertEqual(len(captured), 1)

    async def test_repeated_creation_reuses_the_same_identity(self) -> None:
        operation_id = operation_id_for_idempotency_key(SYNTHETIC_IDEMPOTENCY_KEY)
        client, captured = self._client(
            self._ok_handler(_payment_payload(operation_id=operation_id))
        )

        async with client:
            await client.create_payment(
                amount_kopecks=10000,
                idempotency_key=SYNTHETIC_IDEMPOTENCY_KEY,
                return_url=SYNTHETIC_RETURN_URL,
            )
            await client.create_payment(
                amount_kopecks=10000,
                idempotency_key=SYNTHETIC_IDEMPOTENCY_KEY,
                return_url=SYNTHETIC_RETURN_URL,
            )

        # Two explicit calls produce two requests, and nothing else: the
        # adapter never issues an extra creation of its own.
        self.assertEqual(len(captured), 2)
        for request in captured:
            self.assertEqual(request.method, "POST")
            self.assertEqual(
                request.headers["idempotence-key"],
                SYNTHETIC_IDEMPOTENCY_KEY,
            )
            body = json.loads(request.content)
            self.assertEqual(body["metadata"], {"operation_id": operation_id})

    def test_operation_id_is_opaque_and_deterministic(self) -> None:
        first = operation_id_for_idempotency_key(SYNTHETIC_IDEMPOTENCY_KEY)
        second = operation_id_for_idempotency_key(SYNTHETIC_IDEMPOTENCY_KEY)
        other = operation_id_for_idempotency_key("another-key")

        self.assertEqual(first, second)
        self.assertNotEqual(first, other)
        parsed = uuid.UUID(first)
        self.assertEqual(parsed.version, 5)
        self.assertNotIn(SYNTHETIC_IDEMPOTENCY_KEY, first)

    # ------------------------------------------------------------------
    # 12. No sensitive data exposure through exceptions or logs.
    # ------------------------------------------------------------------
    async def test_failures_expose_no_credentials_or_provider_payload(self) -> None:
        sensitive_values = [
            SYNTHETIC_SECRET,
            SYNTHETIC_SHOP_ID,
            SYNTHETIC_RETURN_URL,
            "RETURN-MARKER",
            PROVIDER_PAYLOAD_MARKER,
            base64.b64encode(
                f"{SYNTHETIC_SHOP_ID}:{SYNTHETIC_SECRET}".encode("ascii")
            ).decode("ascii"),
        ]

        def handler(request: httpx.Request) -> httpx.Response:
            del request
            return httpx.Response(
                500,
                json={
                    "type": "error",
                    "id": "provider-error-id",
                    "code": "internal_server_error",
                    "description": PROVIDER_PAYLOAD_MARKER,
                },
            )

        client, _ = self._client(handler)

        with self.assertLogs("app.services.yookassa", level="DEBUG") as captured_logs:
            async with client:
                with self.assertRaises(YooKassaAmbiguousError) as raised:
                    await client.create_payment(
                        amount_kopecks=10000,
                        idempotency_key=SYNTHETIC_IDEMPOTENCY_KEY,
                        return_url=SYNTHETIC_RETURN_URL,
                    )

        exception = raised.exception
        rendered = "".join(
            [
                str(exception),
                repr(exception),
                "".join(traceback.format_exception(exception)),
            ]
        )
        log_output = "\n".join(captured_logs.output)

        for sensitive_value in sensitive_values:
            with self.subTest(value=sensitive_value):
                self.assertNotIn(sensitive_value, rendered)
                self.assertNotIn(sensitive_value, log_output)

    async def test_transport_failure_does_not_retain_the_captured_request(
        self,
    ) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("simulated read timeout", request=request)

        client, _ = self._client(handler)

        async with client:
            with self.assertRaises(YooKassaTransportError) as raised:
                await client.create_payment(
                    amount_kopecks=10000,
                    idempotency_key=SYNTHETIC_IDEMPOTENCY_KEY,
                    return_url=SYNTHETIC_RETURN_URL,
                )

        exception = raised.exception
        rendered = "".join(traceback.format_exception(exception))
        self.assertNotIn(SYNTHETIC_SECRET, rendered)
        self.assertNotIn("Basic ", rendered)
        self.assertNotIn(SYNTHETIC_RETURN_URL, rendered)

    # ------------------------------------------------------------------
    # Review finding 1: idempotency key length and header encoding.
    # ------------------------------------------------------------------
    async def test_idempotency_key_at_the_official_maximum_is_accepted(self) -> None:
        key = "k" * MAX_IDEMPOTENCY_KEY_LENGTH
        self.assertEqual(len(key), 64)
        client, captured = self._client(
            self._ok_handler(
                _payment_payload(operation_id=operation_id_for_idempotency_key(key))
            )
        )

        async with client:
            await client.create_payment(
                amount_kopecks=10000,
                idempotency_key=key,
                return_url=SYNTHETIC_RETURN_URL,
            )

        self.assertEqual(captured[0].headers["idempotence-key"], key)

    async def test_idempotency_key_above_the_official_maximum_is_rejected(
        self,
    ) -> None:
        key = "k" * (MAX_IDEMPOTENCY_KEY_LENGTH + 1)
        client, captured = self._client(self._ok_handler(_payment_payload()))

        async with client:
            with self.assertRaises(YooKassaInvalidInputError):
                await client.create_payment(
                    amount_kopecks=10000,
                    idempotency_key=key,
                    return_url=SYNTHETIC_RETURN_URL,
                )

        self.assertEqual(captured, [])

    async def test_idempotency_key_with_unsupported_encoding_is_rejected(self) -> None:
        unsupported_keys = [
            "non-ascii-\u043a\u043b\u044e\u0447",
            "key with space",
            "key\r\nX-Injected: 1",
            "key\twith-tab",
            "key/with/slash",
            "key:with-colon",
            "key\u0000with-null",
        ]
        client, captured = self._client(self._ok_handler(_payment_payload()))

        async with client:
            for key in unsupported_keys:
                with self.subTest(key=repr(key)):
                    with self.assertRaises(YooKassaInvalidInputError):
                        await client.create_payment(
                            amount_kopecks=10000,
                            idempotency_key=key,
                            return_url=SYNTHETIC_RETURN_URL,
                        )

        self.assertEqual(captured, [])

    # ------------------------------------------------------------------
    # Review finding 2: error taxonomy.
    # ------------------------------------------------------------------
    async def test_rate_limited_request_is_retryable_without_automatic_retry(
        self,
    ) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            del request
            return httpx.Response(
                429,
                json={"type": "error", "id": "x", "code": "too_many_requests"},
            )

        client, captured = self._client(handler)

        async with client:
            with self.assertRaises(YooKassaRateLimitError) as raised:
                await client.create_payment(
                    amount_kopecks=10000,
                    idempotency_key=SYNTHETIC_IDEMPOTENCY_KEY,
                    return_url=SYNTHETIC_RETURN_URL,
                )

        self.assertEqual(raised.exception.status_code, 429)
        self.assertEqual(raised.exception.provider_code, "too_many_requests")
        self.assertIs(raised.exception.retryable, True)
        # The adapter classifies the throttling but never repeats the request.
        self.assertEqual(len(captured), 1)

    async def test_undocumented_client_error_status_is_treated_conservatively(
        self,
    ) -> None:
        for status_code in (402, 405, 409, 418, 422, 451):
            with self.subTest(status=status_code):

                def handler(
                    request: httpx.Request,
                    status_code: int = status_code,
                ) -> httpx.Response:
                    del request
                    return httpx.Response(
                        status_code,
                        json={"type": "error", "id": "x", "code": "invalid_request"},
                    )

                client, _ = self._client(handler)

                async with client:
                    with self.assertRaises(YooKassaProtocolError) as raised:
                        await client.create_payment(
                            amount_kopecks=10000,
                            idempotency_key=SYNTHETIC_IDEMPOTENCY_KEY,
                            return_url=SYNTHETIC_RETURN_URL,
                        )

                # An undocumented status is not treated as a definite refusal.
                self.assertNotIsInstance(raised.exception, YooKassaRejectedError)
                self.assertIsInstance(raised.exception, YooKassaAmbiguousError)

    async def test_documented_client_error_status_is_a_definite_refusal(self) -> None:
        for status_code in (400, 401, 403, 404):
            with self.subTest(status=status_code):

                def handler(
                    request: httpx.Request,
                    status_code: int = status_code,
                ) -> httpx.Response:
                    del request
                    return httpx.Response(
                        status_code,
                        json={"type": "error", "id": "x", "code": "invalid_request"},
                    )

                client, _ = self._client(handler)

                async with client:
                    with self.assertRaises(YooKassaRejectedError) as raised:
                        await client.create_payment(
                            amount_kopecks=10000,
                            idempotency_key=SYNTHETIC_IDEMPOTENCY_KEY,
                            return_url=SYNTHETIC_RETURN_URL,
                        )

                self.assertEqual(raised.exception.status_code, status_code)
                self.assertNotIsInstance(raised.exception, YooKassaAmbiguousError)

    async def test_only_http_200_is_accepted_as_a_successful_response(self) -> None:
        for status_code in (201, 202, 204):
            with self.subTest(status=status_code):

                def handler(
                    request: httpx.Request,
                    status_code: int = status_code,
                ) -> httpx.Response:
                    del request
                    return httpx.Response(
                        status_code,
                        json=_payment_payload(
                            operation_id=operation_id_for_idempotency_key(
                                SYNTHETIC_IDEMPOTENCY_KEY
                            )
                        ),
                    )

                client, _ = self._client(handler)

                async with client:
                    with self.assertRaises(YooKassaProtocolError):
                        await client.create_payment(
                            amount_kopecks=10000,
                            idempotency_key=SYNTHETIC_IDEMPOTENCY_KEY,
                            return_url=SYNTHETIC_RETURN_URL,
                        )

    async def test_a_failed_request_never_claims_the_payment_state_is_known(
        self,
    ) -> None:
        failures = [
            (500, "internal_server_error"),
            (429, "too_many_requests"),
            (400, "invalid_request"),
            (409, "invalid_request"),
        ]

        for status_code, provider_code in failures:
            with self.subTest(status=status_code):

                def handler(
                    request: httpx.Request,
                    status_code: int = status_code,
                    provider_code: str = provider_code,
                ) -> httpx.Response:
                    del request
                    return httpx.Response(
                        status_code,
                        json={"type": "error", "id": "x", "code": provider_code},
                    )

                client, _ = self._client(handler)

                async with client:
                    with self.assertRaises(YooKassaError) as raised:
                        await client.create_payment(
                            amount_kopecks=10000,
                            idempotency_key=SYNTHETIC_IDEMPOTENCY_KEY,
                            return_url=SYNTHETIC_RETURN_URL,
                        )

                exception = raised.exception
                # A failed request is not proof that a payment does not exist.
                self.assertIs(exception.payment_state_known, False)
                message = str(exception).lower()
                for forbidden_claim in (
                    "canceled",
                    "cancelled",
                    "does not exist",
                    "no payment",
                    "not found",
                    "never created",
                ):
                    self.assertNotIn(forbidden_claim, message)

    async def test_get_failure_never_implies_cancellation_or_absence(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            del request
            return httpx.Response(
                404,
                json={"type": "error", "id": "x", "code": "not_found"},
            )

        client, captured = self._client(handler)

        async with client:
            with self.assertRaises(YooKassaError) as raised:
                await client.get_payment(PAYMENT_ID)

        exception = raised.exception
        self.assertIs(exception.payment_state_known, False)
        message = str(exception).lower()
        for forbidden_claim in (
            "canceled",
            "cancelled",
            "does not exist",
            "no payment",
            "never created",
        ):
            self.assertNotIn(forbidden_claim, message)
        # A status failure never turns into a synthesized payment state.
        self.assertNotIsInstance(exception, YooKassaPayment)
        self.assertEqual(len(captured), 1)

    async def test_failed_creation_preserves_the_ambiguity_of_earlier_attempts(
        self,
    ) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            del request
            return httpx.Response(
                500,
                json={"type": "error", "id": "x", "code": "internal_server_error"},
            )

        client, captured = self._client(handler)

        async with client:
            with self.assertRaises(YooKassaError) as raised:
                await client.create_payment(
                    amount_kopecks=10000,
                    idempotency_key=SYNTHETIC_IDEMPOTENCY_KEY,
                    return_url=SYNTHETIC_RETURN_URL,
                )

        # The failure keeps the payment state unknown and stays consistent
        # with an earlier attempt that used the same idempotency key.
        self.assertIs(raised.exception.payment_state_known, False)
        self.assertEqual(
            operation_id_for_idempotency_key(SYNTHETIC_IDEMPOTENCY_KEY),
            operation_id_for_idempotency_key(SYNTHETIC_IDEMPOTENCY_KEY),
        )
        self.assertEqual(len(captured), 1)

    # ------------------------------------------------------------------
    # Review finding 3: expected test mode must be a real boolean.
    # ------------------------------------------------------------------
    def test_expected_test_mode_requires_an_explicit_boolean(self) -> None:
        for value in (None, "true", "false", "True", "False", 1, 0, [], {}):
            with self.subTest(value=repr(value)):
                with self.assertRaises(YooKassaInvalidInputError):
                    YooKassaClient(
                        shop_id=SYNTHETIC_SHOP_ID,
                        secret=SYNTHETIC_SECRET,
                        expected_test_mode=value,
                    )

    def test_expected_test_mode_accepts_explicit_booleans(self) -> None:
        for value in (True, False):
            with self.subTest(value=value):
                client = YooKassaClient(
                    shop_id=SYNTHETIC_SHOP_ID,
                    secret=SYNTHETIC_SECRET,
                    expected_test_mode=value,
                )
                self.assertIsNotNone(client)

    async def test_live_mode_is_never_selected_by_coercion(self) -> None:
        client, _ = self._client(
            self._ok_handler(
                _payment_payload(
                    operation_id=operation_id_for_idempotency_key(
                        SYNTHETIC_IDEMPOTENCY_KEY
                    ),
                    test_mode=True,
                )
            ),
            expected_test_mode=False,
        )

        async with client:
            with self.assertRaises(YooKassaProtocolError):
                await client.create_payment(
                    amount_kopecks=10000,
                    idempotency_key=SYNTHETIC_IDEMPOTENCY_KEY,
                    return_url=SYNTHETIC_RETURN_URL,
                )

    # ------------------------------------------------------------------
    # Review finding 4: confirmation URL requirements.
    # ------------------------------------------------------------------
    async def test_pending_creation_requires_a_confirmation_url(self) -> None:
        client, _ = self._client(
            self._ok_handler(
                _payment_payload(
                    status="pending",
                    confirmation_url=None,
                    operation_id=operation_id_for_idempotency_key(
                        SYNTHETIC_IDEMPOTENCY_KEY
                    ),
                )
            )
        )

        async with client:
            with self.assertRaises(YooKassaProtocolError):
                await client.create_payment(
                    amount_kopecks=10000,
                    idempotency_key=SYNTHETIC_IDEMPOTENCY_KEY,
                    return_url=SYNTHETIC_RETURN_URL,
                )

    async def test_pending_status_request_may_omit_the_confirmation_url(self) -> None:
        client, _ = self._client(
            self._ok_handler(
                _payment_payload(
                    status="pending",
                    confirmation_url=None,
                    operation_id=operation_id_for_idempotency_key(
                        SYNTHETIC_IDEMPOTENCY_KEY
                    ),
                )
            )
        )

        async with client:
            payment = await client.get_payment(PAYMENT_ID)

        self.assertEqual(payment.status, YooKassaPaymentStatus.PENDING)
        self.assertIsNone(payment.confirmation_url)

    # ------------------------------------------------------------------
    # Review finding 5: hardened URL validation.
    # ------------------------------------------------------------------
    async def test_malformed_return_urls_are_rejected_before_any_request(self) -> None:
        malformed_urls = [
            "https://payments.example.invalid:abc/return",
            "https://payments.example.invalid:99999/return",
            "https://payments.example.invalid:/return",
            "https://payments.example.invalid:443:80/return",
            "https://payments.example.invalid/ret urn",
            "https://payments.example.invalid/return\n",
            "https://payments.example.invalid/return\r\n",
            "https://payments.example.invalid\\@evil.invalid/return",
            "https:/payments.example.invalid/return",
            "https:payments.example.invalid/return",
            "//payments.example.invalid/return",
            "https://user@payments.example.invalid/return",
            "https://payments.example.invalid/return#fragment",
            "https://%65vil.invalid/return",
            "https://\u043f\u0440\u0438\u043c\u0435\u0440.invalid/return",
            "https://payments.example.invalid./return",
            "https://payments example.invalid/return",
        ]
        client, captured = self._client(self._ok_handler(_payment_payload()))

        async with client:
            for url in malformed_urls:
                with self.subTest(url=url):
                    with self.assertRaises(YooKassaInvalidInputError):
                        await client.create_payment(
                            amount_kopecks=10000,
                            idempotency_key=SYNTHETIC_IDEMPOTENCY_KEY,
                            return_url=url,
                        )

        self.assertEqual(captured, [])

    async def test_provider_confirmation_urls_are_validated_strictly(self) -> None:
        malformed_urls = [
            "http://yoomoney.ru/confirm",
            "https://yoomoney.ru:abc/confirm",
            "https://yoomoney.ru:99999/confirm",
            "https://yoomoney.ru/confirm\n",
            "https://yoomoney.ru\\@evil.invalid/confirm",
            "https://user@yoomoney.ru/confirm",
            "https://yoomoney.ru/confirm#fragment",
        ]

        for url in malformed_urls:
            with self.subTest(url=url):
                client, _ = self._client(
                    self._ok_handler(
                        _payment_payload(
                            operation_id=operation_id_for_idempotency_key(
                                SYNTHETIC_IDEMPOTENCY_KEY
                            ),
                            confirmation_url=url,
                        )
                    )
                )

                async with client:
                    with self.assertRaises(YooKassaProtocolError):
                        await client.create_payment(
                            amount_kopecks=10000,
                            idempotency_key=SYNTHETIC_IDEMPOTENCY_KEY,
                            return_url=SYNTHETIC_RETURN_URL,
                        )

    async def test_return_host_allowlist_matches_the_exact_host(self) -> None:
        client, captured = self._client(
            self._ok_handler(
                _payment_payload(
                    operation_id=operation_id_for_idempotency_key(
                        SYNTHETIC_IDEMPOTENCY_KEY
                    )
                )
            ),
            allowed_return_url_hosts=frozenset({SYNTHETIC_ALLOWED_HOST}),
        )

        async with client:
            await client.create_payment(
                amount_kopecks=10000,
                idempotency_key=SYNTHETIC_IDEMPOTENCY_KEY,
                return_url=f"https://{SYNTHETIC_ALLOWED_HOST}/return",
            )
        self.assertEqual(len(captured), 1)

        lookalike_urls = [
            f"https://evil.{SYNTHETIC_ALLOWED_HOST}/return",
            f"https://{SYNTHETIC_ALLOWED_HOST}.evil.invalid/return",
            f"https://{SYNTHETIC_ALLOWED_HOST.replace('.', '')}/return",
            "https://other.invalid/return",
        ]

        for url in lookalike_urls:
            with self.subTest(url=url):
                guarded_client, guarded_captured = self._client(
                    self._ok_handler(
                        _payment_payload(
                            operation_id=operation_id_for_idempotency_key(
                                SYNTHETIC_IDEMPOTENCY_KEY
                            )
                        )
                    ),
                    allowed_return_url_hosts=frozenset({SYNTHETIC_ALLOWED_HOST}),
                )

                async with guarded_client:
                    with self.assertRaises(YooKassaInvalidInputError):
                        await guarded_client.create_payment(
                            amount_kopecks=10000,
                            idempotency_key=SYNTHETIC_IDEMPOTENCY_KEY,
                            return_url=url,
                        )

                self.assertEqual(guarded_captured, [])

    def test_return_host_allowlist_entries_are_validated(self) -> None:
        invalid_allowlists = [
            frozenset({""}),
            frozenset({"payments.example.invalid", ""}),
            frozenset({"https://payments.example.invalid/"}),
            frozenset({"bad host"}),
            frozenset({"payments.example.invalid:443"}),
            frozenset({"payments.example.invalid/path"}),
            frozenset({123}),
        ]

        for allowlist in invalid_allowlists:
            with self.subTest(allowlist=repr(allowlist)):
                with self.assertRaises(YooKassaInvalidInputError):
                    YooKassaClient(
                        shop_id=SYNTHETIC_SHOP_ID,
                        secret=SYNTHETIC_SECRET,
                        expected_test_mode=True,
                        allowed_return_url_hosts=allowlist,
                    )

    # ------------------------------------------------------------------
    # Review finding 6: sanitized exceptions.
    # ------------------------------------------------------------------
    async def test_adapter_errors_never_chain_the_original_exception(self) -> None:
        def timeout_handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("simulated read timeout", request=request)

        def connect_handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("simulated connection failure", request=request)

        def status_handler(request: httpx.Request) -> httpx.Response:
            del request
            return httpx.Response(
                500,
                json={"type": "error", "id": "x", "code": "internal_server_error"},
            )

        def malformed_handler(request: httpx.Request) -> httpx.Response:
            del request
            return httpx.Response(
                200,
                content=b"{not json",
                headers={"Content-Type": "application/json"},
            )

        def shape_handler(request: httpx.Request) -> httpx.Response:
            del request
            return httpx.Response(200, json=["not", "an", "object"])

        def status_value_handler(request: httpx.Request) -> httpx.Response:
            del request
            return httpx.Response(
                200,
                json=_payment_payload(
                    status="not_a_status",
                    operation_id=operation_id_for_idempotency_key(
                        SYNTHETIC_IDEMPOTENCY_KEY
                    ),
                ),
            )

        def amount_handler(request: httpx.Request) -> httpx.Response:
            del request
            return httpx.Response(
                200,
                json=_payment_payload(
                    value="not-a-number",
                    operation_id=operation_id_for_idempotency_key(
                        SYNTHETIC_IDEMPOTENCY_KEY
                    ),
                ),
            )

        scenarios = [
            timeout_handler,
            connect_handler,
            status_handler,
            malformed_handler,
            shape_handler,
            status_value_handler,
            amount_handler,
        ]

        for handler in scenarios:
            with self.subTest(handler=handler.__name__):
                client, _ = self._client(handler)

                async with client:
                    with self.assertRaises(YooKassaError) as raised:
                        await client.create_payment(
                            amount_kopecks=10000,
                            idempotency_key=SYNTHETIC_IDEMPOTENCY_KEY,
                            return_url=SYNTHETIC_RETURN_URL,
                        )

                exception = raised.exception
                # The sanitized error never retains the original provider or
                # transport exception through cause or context.
                self.assertIsNone(exception.__cause__)
                self.assertIsNone(exception.__context__)

    async def test_input_errors_never_chain_the_original_exception(self) -> None:
        client, _ = self._client(self._ok_handler(_payment_payload()))

        async with client:
            with self.assertRaises(YooKassaInvalidInputError) as raised:
                await client.create_payment(
                    amount_kopecks=10000,
                    idempotency_key=SYNTHETIC_IDEMPOTENCY_KEY,
                    return_url="https://payments.example.invalid:abc/return",
                )

        exception = raised.exception
        self.assertIsNone(exception.__cause__)
        self.assertIsNone(exception.__context__)

    def test_documentation_does_not_claim_sanitized_traceback_locals(self) -> None:
        documentation = yookassa_module.__doc__ or ""
        self.assertIn("traceback locals", documentation)
        self.assertIn("must never dump", documentation)

    # ------------------------------------------------------------------
    # Review finding 7: provider response amount validation.
    # ------------------------------------------------------------------
    async def test_provider_amount_must_be_positive_and_bounded(self) -> None:
        invalid_values = [
            "0.00",
            "0",
            "0.01x",
            "-1.00",
            "10000000000000.00",
            "999999999999999.99",
        ]

        for value in invalid_values:
            with self.subTest(value=value):
                client, _ = self._client(
                    self._ok_handler(
                        _payment_payload(
                            value=value,
                            operation_id=operation_id_for_idempotency_key(
                                SYNTHETIC_IDEMPOTENCY_KEY
                            ),
                        )
                    )
                )

                async with client:
                    with self.assertRaises(YooKassaProtocolError):
                        await client.create_payment(
                            amount_kopecks=10000,
                            idempotency_key=SYNTHETIC_IDEMPOTENCY_KEY,
                            return_url=SYNTHETIC_RETURN_URL,
                        )

    async def test_provider_amount_at_the_bound_is_accepted(self) -> None:
        client, _ = self._client(
            self._ok_handler(
                _payment_payload(
                    value="10000000000.00",
                    operation_id=operation_id_for_idempotency_key(
                        SYNTHETIC_IDEMPOTENCY_KEY
                    ),
                )
            )
        )

        async with client:
            payment = await client.create_payment(
                amount_kopecks=MAX_AMOUNT_KOPECKS,
                idempotency_key=SYNTHETIC_IDEMPOTENCY_KEY,
                return_url=SYNTHETIC_RETURN_URL,
            )

        self.assertEqual(payment.amount_kopecks, MAX_AMOUNT_KOPECKS)
