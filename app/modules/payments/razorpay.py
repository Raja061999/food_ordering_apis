"""
PURPOSE:    RazorpayGateway: the real provider behind the PaymentGateway port (6a, ADR 0026), over Razorpay's REST API
            (orders, payments, refunds), plus the two signature checks Razorpay defines:
              - webhook:  HMAC-SHA256(raw body, webhook secret), header X-Razorpay-Signature
              - checkout: HMAC-SHA256("<order_id>|<payment_id>", key secret), returned to the client by Checkout
LAYER:      modules / payments (adapter)
DEPENDS ON: httpx, payments.gateway (port types)
USED BY:    app.infra.factory (cloud family), payments.webhooks, payments.verification

MAPPING (vendor -> port):
  - intent = a Razorpay ORDER (`order_...`, payment_capture=1: a successful payment is captured automatically).
    create_intent is idempotent: the receipt is derived from our key and an existing order with that receipt is
    reused (GET /orders?receipt=...), so a retried saga step never creates a second order.
  - status: order `paid`, or any payment captured / refunded -> CAPTURED; every attempt failed -> FAILED; else
    REQUIRES_PAYMENT (created / attempted / authorized, waiting).
  - void: Razorpay has no "cancel order" API. An unpaid order simply expires; void reports the current status, so a
    capture that happened anyway is CAPTURED (capture wins, ADR 0022), and one that happens LATER arrives by webhook as
    a late capture (needs_refund -> refunded automatically, ADR 0027).
  - refund: on the order's captured payment. Idempotent: the payment's refunds are listed first and one whose
    notes.idempotency_key is ours is returned instead of creating another.
  - errors: transport error / timeout / 5xx / 429 / 401 -> PaymentGatewayUnavailableError (retryable; 401 = our
    credentials: logged as an error); any other 4xx -> PaymentGatewayRejectedError(<razorpay error code>).
SAFETY: the key secret and webhook secrets never appear in logs or exceptions; amounts are integer paise.
"""

from __future__ import annotations

import hashlib
import hmac
from typing import Any

import httpx

from app.core.logging import get_logger
from app.modules.payments.gateway import (
    GatewayStatus,
    IntentHandle,
    PaymentGatewayRejectedError,
    PaymentGatewayUnavailableError,
    RefundHandle,
    RefundState,
)

log = get_logger()
RECEIPT_MAX = 40  # Razorpay's receipt length limit
CAPTURED_PAYMENT = frozenset({"captured", "refunded"})
REFUND_STATES = {"pending": RefundState.PENDING, "processed": RefundState.PROCESSED, "failed": RefundState.FAILED}


def receipt_for(key: str) -> str:
    """Our idempotency key -> a stable Razorpay receipt (<= 40 chars): the key itself, else a digest of it."""
    return key if len(key) <= RECEIPT_MAX else "k_" + hashlib.sha256(key.encode()).hexdigest()[: RECEIPT_MAX - 2]


def _hmac_hex(secret: str, message: bytes) -> str:
    return hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


def webhook_signature_ok(raw_body: bytes, signature: str, secrets: list[str]) -> int | None:
    """Index of the secret that signed `raw_body` (0 = current, 1 = previous), None if none did. Constant time."""
    for index, secret in enumerate(secrets):
        if hmac.compare_digest(_hmac_hex(secret, raw_body), signature):
            return index
    return None


def checkout_signature_ok(order_id: str, payment_id: str, signature: str, key_secret: str) -> bool:
    """Razorpay Checkout's handler signature: HMAC-SHA256("order_id|payment_id", key secret). Constant time."""
    return hmac.compare_digest(_hmac_hex(key_secret, f"{order_id}|{payment_id}".encode()), signature)


class RazorpayGateway:
    """
    PATTERN:      Adapter.
    WHY:          The saga, the consumer, reconciliation and refunds speak the PaymentGateway port (intents, statuses,
                  refunds in paise). Razorpay speaks orders, payments and refunds with its own states and error
                  shapes. The adapter is the ONE place that knows both, so swapping or adding a provider never
                  touches the checkout code, and every vendor error becomes one of two port errors.
    HOW TO EXTEND: another provider (Stripe: PaymentIntents) = another adapter class + a branch in the cloud
                  InfraFactory; the webhook route takes a provider-specific verifier.
    USED BY:      app.infra.factory.CloudInfraFactory (wrapped in GuardedGateway: breaker + timeout)
    """

    name = "razorpay"

    def __init__(
        self,
        api_base: str,
        key_id: str,
        key_secret: str,
        checkout_url: str,
        *,
        timeout_s: float = 10.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.checkout_url = checkout_url
        self._client = httpx.AsyncClient(
            base_url=api_base.rstrip("/"), auth=(key_id, key_secret), timeout=timeout_s, transport=transport
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    # ------------------------------------------------------------------ HTTP + error mapping
    async def _request(self, method: str, path: str, **kw: Any) -> Any:
        try:
            resp = await self._client.request(method, path, **kw)
        except (httpx.TransportError, httpx.TimeoutException) as exc:
            raise PaymentGatewayUnavailableError(f"razorpay {method} {path}: {type(exc).__name__}") from exc
        if resp.status_code == 401:
            log.error("payment.razorpay_auth_failed", path=path)  # our credentials: an operator must fix them
            raise PaymentGatewayUnavailableError("razorpay rejected our credentials (401)")
        if resp.status_code == 429 or resp.status_code >= 500:
            raise PaymentGatewayUnavailableError(f"razorpay {method} {path}: HTTP {resp.status_code}")
        body = resp.json() if resp.content else {}
        if resp.status_code >= 400:
            err = body.get("error", {}) if isinstance(body, dict) else {}
            raise PaymentGatewayRejectedError(
                str(err.get("code") or "BAD_REQUEST_ERROR"), str(err.get("description") or "")
            )
        return body

    def _handle(self, order_id: str, status: GatewayStatus, failure: str | None = None) -> IntentHandle:
        return IntentHandle(order_id, status, f"{self.checkout_url}?order_id={order_id}", failure)

    # ------------------------------------------------------------------ port
    async def create_intent(self, key: str, amount_paise: int) -> IntentHandle:
        receipt = receipt_for(key)
        found = await self._request("GET", "/orders", params={"receipt": receipt, "count": 1})
        items = found.get("items", []) if isinstance(found, dict) else []
        if items:  # idempotent: a retried step reuses the order created before the crash
            order = items[0]
            if int(order["amount"]) != amount_paise:
                raise PaymentGatewayRejectedError("RECEIPT_REUSED", "an order with this receipt has another amount")
        else:
            order = await self._request(
                "POST",
                "/orders",
                json={
                    "amount": amount_paise,
                    "currency": "INR",
                    "receipt": receipt,
                    "payment_capture": 1,
                    "notes": {"idempotency_key": key},
                },
            )
        return await self._status_of(order)

    async def status(self, ref: str) -> IntentHandle:
        return await self._status_of(await self._request("GET", f"/orders/{ref}"))

    async def _status_of(self, order: dict[str, Any]) -> IntentHandle:
        order_id = str(order["id"])
        if order.get("status") == "paid":
            return self._handle(order_id, GatewayStatus.CAPTURED)
        if order.get("status") == "created":
            return self._handle(order_id, GatewayStatus.REQUIRES_PAYMENT)
        payments = (await self._request("GET", f"/orders/{order_id}/payments")).get("items", [])
        if any(p.get("status") in CAPTURED_PAYMENT for p in payments):
            return self._handle(order_id, GatewayStatus.CAPTURED)
        if payments and all(p.get("status") == "failed" for p in payments):
            return self._handle(order_id, GatewayStatus.FAILED, str(payments[0].get("error_code") or "payment_failed"))
        return self._handle(order_id, GatewayStatus.REQUIRES_PAYMENT)

    async def void(self, ref: str) -> IntentHandle:
        seen = await self.status(ref)
        if seen.status is GatewayStatus.CAPTURED:
            return seen  # too late: capture wins
        return IntentHandle(seen.ref, GatewayStatus.VOIDED, seen.pay_url, seen.failure_code)

    async def _captured_payment(self, ref: str) -> str:
        payments = (await self._request("GET", f"/orders/{ref}/payments")).get("items", [])
        captured = [p for p in payments if p.get("status") in CAPTURED_PAYMENT]
        if not captured:
            raise PaymentGatewayRejectedError("BAD_REQUEST_ERROR", "the order has no captured payment")
        return str(captured[0]["id"])

    async def refund(self, key: str, ref: str, amount_paise: int) -> RefundHandle:
        payment_id = await self._captured_payment(ref)
        existing = (await self._request("GET", f"/payments/{payment_id}/refunds", params={"count": 100})).get(
            "items", []
        )
        for item in existing:  # idempotent: our key is in the refund's notes
            if (item.get("notes") or {}).get("idempotency_key") == key:
                return _refund(item)
        created = await self._request(
            "POST", f"/payments/{payment_id}/refund", json={"amount": amount_paise, "notes": {"idempotency_key": key}}
        )
        return _refund(created)

    async def refund_status(self, ref: str, refund_ref: str) -> RefundHandle:
        return _refund(await self._request("GET", f"/refunds/{refund_ref}"))


def _refund(item: dict[str, Any]) -> RefundHandle:
    state = REFUND_STATES.get(str(item.get("status")), RefundState.PENDING)
    failure = "refund_failed" if state is RefundState.FAILED else None
    return RefundHandle(str(item["id"]), state, int(item["amount"]), failure)
