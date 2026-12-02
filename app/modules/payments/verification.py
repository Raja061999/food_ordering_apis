"""
PURPOSE:    Payment verification (6a, SPEC "payment verification"):
              - customer: after Razorpay Checkout, the client sends (order id, payment id, signature); we check the
                signature (HMAC with the key secret) AND ask the provider. A valid signature only proves the client
                saw that payment; the provider's answer decides. Captured -> recorded like a webhook (the order is
                placed without waiting for the webhook; the webhook later is a no-op).
              - admin (`payment:verify`, audited): ask the provider for one intent and reconcile ours with it (a lost
                webhook, a support call): CAPTURED there but not here -> record the capture; FAILED there while
                pending here -> record the failure; otherwise report only.
              - admin (`payment:read`): the refunds list (status filter) for support / finance.
LAYER:      modules / payments (application)
DEPENDS ON: payments (razorpay signatures, service, models, dependencies), checkout.models, audit
USED BY:    payments.router_customer, payments.router_admin
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select

from app.common.static_data.checkout import PaymentEventType, PaymentGatewayName, RefundStatus
from app.common.static_data.error_codes import ErrorCode
from app.common.static_data.payment_methods import PaymentStatus
from app.core.container import AppContainer
from app.core.exceptions import AppError, NotFoundError
from app.core.logging import LoggerName, get_logger
from app.core.uow import UnitOfWork
from app.modules.audit.decorator import audit_log
from app.modules.auth.principal import Principal
from app.modules.checkout.models import CheckoutSaga
from app.modules.payments.dependencies import payment_gateway
from app.modules.payments.gateway import GatewayStatus
from app.modules.payments.models import PaymentIntent, Refund
from app.modules.payments.razorpay import checkout_signature_ok
from app.modules.payments.service import record_notification

security_log = get_logger(LoggerName.SECURITY)
OPEN = (PaymentStatus.CREATED, PaymentStatus.PENDING, PaymentStatus.FAILED)


class PaymentSignatureInvalidError(AppError):
    code = ErrorCode.PAYMENT_SIGNATURE_INVALID


async def verify_checkout(
    container: AppContainer,
    customer_id: uuid.UUID,
    saga_id: uuid.UUID,
    order_ref: str,
    payment_ref: str,
    signature: str,
) -> dict[str, Any]:
    """The customer's Razorpay Checkout callback (see module docstring). Someone else's saga -> 404 (IDOR)."""
    settings = container.settings
    async with UnitOfWork(container.session_factory) as uow:
        saga = await uow.session.get(CheckoutSaga, saga_id)
        intent = (
            await uow.session.scalars(select(PaymentIntent).where(PaymentIntent.checkout_saga_id == saga_id))
        ).one_or_none()
        if saga is None or saga.customer_id != customer_id or intent is None:
            raise NotFoundError("Checkout not found")
        if intent.gateway != PaymentGatewayName.RAZORPAY or intent.gateway_ref != order_ref:
            raise PaymentSignatureInvalidError("This payment does not belong to this checkout.")
        gateway_name = intent.gateway  # read while the session is open (the instance is detached after it)
    secret = settings.RAZORPAY_KEY_SECRET.get_secret_value() if settings.RAZORPAY_KEY_SECRET else ""
    if not secret or not checkout_signature_ok(order_ref, payment_ref, signature, secret):
        security_log.warning("security.payment_signature_invalid", saga_id=str(saga_id))
        raise PaymentSignatureInvalidError()
    seen = await payment_gateway(container).status(order_ref)  # the provider decides, not the client
    recorded = False
    if seen.status is GatewayStatus.CAPTURED:
        async with UnitOfWork(container.session_factory) as uow:
            recorded = (
                await record_notification(uow, gateway_name, order_ref, PaymentEventType.CAPTURED, None) is not None
            )
            await uow.commit()
    return {"saga_id": saga_id, "provider_status": seen.status.value, "capture_recorded": recorded}


class PaymentAdminService:
    """Admin verification + refund reads. Writes go through @audit_log (one commit with the audit row)."""

    def __init__(self, uow: UnitOfWork, container: AppContainer, actor: Principal) -> None:
        self.uow = uow
        self.container = container
        self.actor = actor

    async def _snapshot_intent(self, intent_id: uuid.UUID) -> dict[str, Any] | None:
        intent = await self.uow.session.get(PaymentIntent, intent_id, populate_existing=True)
        if intent is None:
            return None
        return {"status": intent.status, "needs_refund": intent.needs_refund, "refunded_paise": intent.refunded_paise}

    @audit_log("payment.verify", entity="payment_intent", entity_arg="intent_id", snapshot="_snapshot_intent")
    async def verify(self, *, intent_id: uuid.UUID) -> dict[str, Any]:
        """
        Ask the provider and reconcile. NOTE: the provider call runs inside this (audited) transaction, bounded by the
        gateway timeout: admin-only and rare, unlike checkout, where calls never hold a transaction they need not.
        """
        intent = await self.uow.session.get(PaymentIntent, intent_id)
        if intent is None:
            raise NotFoundError("Payment not found")
        seen = await payment_gateway(self.container).status(intent.gateway_ref)
        action = "none"
        if seen.status is GatewayStatus.CAPTURED and intent.status in OPEN:
            await record_notification(self.uow, intent.gateway, intent.gateway_ref, PaymentEventType.CAPTURED, None)
            action = "capture_recorded"
        elif seen.status is GatewayStatus.FAILED and intent.status in (PaymentStatus.CREATED, PaymentStatus.PENDING):
            await record_notification(
                self.uow, intent.gateway, intent.gateway_ref, PaymentEventType.FAILED, seen.failure_code
            )
            action = "failure_recorded"
        return {
            "intent_id": intent.id,
            "ours": intent.status,
            "provider": seen.status.value,
            "action": action,
        }

    async def refunds(self, *, status: RefundStatus | None, limit: int) -> list[Refund]:
        """PERF: ix_refunds_open for the open statuses; a bounded scan by created_at otherwise (ops screen)."""
        stmt = select(Refund).order_by(Refund.created_at.desc()).limit(limit)
        if status is not None:
            stmt = stmt.where(Refund.status == status)
        return list((await self.uow.session.scalars(stmt)).all())
