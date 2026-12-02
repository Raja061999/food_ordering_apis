"""
PURPOSE:    The provider's signed webhook (6a, ADR 0026): `POST /webhooks/payments/razorpay`. It replaces the mock's dev
            notification for real providers and feeds the SAME path: a payment outcome -> record_notification ->
            outbox -> Kafka -> the checkout-payments consumer (the saga does not change); a refund outcome -> the
            refund is settled in this transaction.
LAYER:      modules / payments (HTTP, root app: not a customer / admin surface, no JWT; the signature IS the auth)
DEPENDS ON: payments (razorpay signatures, service, refunds, models), core.uow, core.metrics
USED BY:    app.main.create_app (root router)

SECURITY (each checked, in this order, before anything is written):
  1. signature: HMAC-SHA256 of the RAW body with a webhook secret, constant-time compare; TWO secrets may be active
     (rotation: current first, then previous); bad -> 401 WEBHOOK_SIGNATURE_INVALID (security log + metric)
  2. replay: the event id (X-Razorpay-Event-Id) is stored once (payment_webhook_events PK); the same id again ->
     200 "duplicate" (the provider retries until it sees a 2xx, so a duplicate must be ACKNOWLEDGED, never applied)
  3. age: `created_at` older than WEBHOOK_MAX_AGE_S (48 h: Razorpay retries for 24 h) -> 400 WEBHOOK_REJECTED, so a
     captured old request cannot be replayed after its id was pruned (retention keeps ids longer than this window)
  An unknown intent / refund / event type is acknowledged (200, metric "ignored"): it is not ours or not yet ours.
  Logs carry the event id and type only (never the body: it holds card / VPA metadata).
"""

from __future__ import annotations

import time
from typing import Any

import orjson
from fastapi import APIRouter, Header, Request
from sqlalchemy.dialects.postgresql import insert

from app.common.static_data.checkout import PaymentEventType, PaymentGatewayName
from app.common.static_data.error_codes import ErrorCode
from app.core.exceptions import AppError, NotFoundError
from app.core.logging import LoggerName, get_logger
from app.core.metrics import PAYMENT_WEBHOOKS
from app.core.responses import ok
from app.core.uow import UnitOfWork
from app.modules.payments.gateway import RefundHandle, RefundState
from app.modules.payments.models import PaymentWebhookEvent
from app.modules.payments.razorpay import REFUND_STATES, webhook_signature_ok
from app.modules.payments.refunds import settle_from_provider
from app.modules.payments.service import record_notification

router = APIRouter(prefix="/webhooks/payments", include_in_schema=False)
log = get_logger()
security_log = get_logger(LoggerName.SECURITY)
PROVIDER = PaymentGatewayName.RAZORPAY.value
PAYMENT_EVENTS = {
    "payment.captured": PaymentEventType.CAPTURED,
    "order.paid": PaymentEventType.CAPTURED,
    "payment.failed": PaymentEventType.FAILED,
}
REFUND_EVENTS = ("refund.processed", "refund.failed")


class WebhookSignatureError(AppError):
    code = ErrorCode.WEBHOOK_SIGNATURE_INVALID


class WebhookRejectedError(AppError):
    code = ErrorCode.WEBHOOK_REJECTED


def _count(outcome: str) -> None:
    PAYMENT_WEBHOOKS.labels(provider=PROVIDER, outcome=outcome).inc()


@router.post("/razorpay", operation_id="webhook_payments_razorpay")
async def razorpay_webhook(
    request: Request,
    signature: str = Header(default="", alias="X-Razorpay-Signature", max_length=128),
    event_id: str = Header(default="", alias="X-Razorpay-Event-Id", max_length=64),
) -> dict[str, Any]:
    """Razorpay's signed webhook (see module docstring)."""
    settings = request.state.container.settings
    if settings.PAYMENT_GATEWAY is not PaymentGatewayName.RAZORPAY:
        raise NotFoundError()  # not configured here: indistinguishable from an unknown path
    raw = await request.body()
    secret_index = webhook_signature_ok(raw, signature, settings.webhook_secrets())  # STEP 1
    if secret_index is None:
        _count("bad_signature")
        client = request.client.host if request.client else "unknown"
        security_log.warning("security.webhook_bad_signature", provider=PROVIDER, client_ip=client)
        raise WebhookSignatureError()
    try:
        event = orjson.loads(raw)
        event_type = str(event["event"])
        created_at = int(event["created_at"])
    except (orjson.JSONDecodeError, KeyError, TypeError, ValueError):
        _count("malformed")
        raise WebhookRejectedError("Malformed webhook body.") from None
    if not event_id:
        _count("malformed")
        raise WebhookRejectedError("Missing X-Razorpay-Event-Id.")
    if time.time() - created_at > settings.WEBHOOK_MAX_AGE_S:  # STEP 3 (before writing anything)
        _count("too_old")
        security_log.warning("security.webhook_too_old", provider=PROVIDER, event_id=event_id)
        raise WebhookRejectedError("Webhook event is too old.")

    async with UnitOfWork(request.state.container.session_factory) as uow:
        seen = (  # STEP 2: the event id, once (in the SAME transaction as its effect)
            await uow.session.execute(
                insert(PaymentWebhookEvent)
                .values(provider=PROVIDER, event_id=event_id, event_type=event_type[:40])
                .on_conflict_do_nothing(index_elements=["provider", "event_id"])
                .returning(PaymentWebhookEvent.event_id)
            )
        ).scalar_one_or_none()
        if seen is None:
            _count("duplicate")
            return ok({"outcome": "duplicate"})
        outcome = await _apply(uow, settings, event_type, event.get("payload") or {})
        await uow.commit()
    _count(outcome)
    log.info(
        "payment.webhook",
        provider=PROVIDER,
        event_id=event_id,
        event_type=event_type,
        outcome=outcome,
        secret="previous" if secret_index else "current",
    )
    return ok({"outcome": outcome})


async def _apply(uow: UnitOfWork, settings: Any, event_type: str, payload: dict[str, Any]) -> str:
    if event_type in PAYMENT_EVENTS:
        payment = (payload.get("payment") or {}).get("entity") or {}
        order = (payload.get("order") or {}).get("entity") or {}
        order_id = payment.get("order_id") or order.get("id")
        if not order_id:
            return "ignored"
        failure = payment.get("error_code") if PAYMENT_EVENTS[event_type] is PaymentEventType.FAILED else None
        intent_id = await record_notification(uow, PROVIDER, str(order_id), PAYMENT_EVENTS[event_type], failure)
        return "accepted" if intent_id is not None else "ignored"
    if event_type in REFUND_EVENTS:
        entity = (payload.get("refund") or {}).get("entity") or {}
        if not entity.get("id"):
            return "ignored"
        state = REFUND_STATES.get(str(entity.get("status")), RefundState.PENDING)
        handle = RefundHandle(
            str(entity["id"]),
            state,
            int(entity.get("amount") or 0),
            "refund_failed" if state is RefundState.FAILED else None,
        )
        return "accepted" if await settle_from_provider(uow, settings, str(entity["id"]), handle) else "ignored"
    return "ignored"
