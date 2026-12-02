"""
PURPOSE:    The MOCK provider's "hosted payment page" and its notification, for dev / test / demos (5b-2):
              GET  /debug/mock-gateway/intents/{ref}            the page (amount, status)
              POST /debug/mock-gateway/intents/{ref}/succeed    the customer pays  -> PaymentCaptured
              POST /debug/mock-gateway/intents/{ref}/fail       the card is declined -> PaymentFailed
              PUT  /debug/mock-gateway/control                  kill / slow the provider ({down, latency_ms})
            Paying first changes the MOCK's ledger (the provider's state), then records the notification exactly as a
            signed webhook would in Phase 6 (payments.service.record_notification -> outbox -> Kafka -> consumer).
LAYER:      modules / payments (HTTP, dev only)
DEPENDS ON: payments (models, service), core.uow
USED BY:    app.api.dev_tools.register_dev_tools (ONLY dev/test AND PAYMENT_GATEWAY=mock; prod refuses the mock)
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field
from sqlalchemy import update

from app.common.static_data.checkout import PaymentEventType
from app.core.exceptions import ConflictError, NotFoundError
from app.core.responses import ok
from app.core.uow import UnitOfWork
from app.modules.payments.models import MockGatewayControl, MockGatewayPayment
from app.modules.payments.service import record_notification

router = APIRouter(prefix="/debug/mock-gateway", tags=["Dev - Mock payment gateway"])


class ControlBody(BaseModel):
    down: bool = Field(default=False, description="Every gateway call fails (an outage)")
    latency_ms: int = Field(default=0, ge=0, le=60_000, description="Added to every gateway call")


def _factory(request: Request) -> Any:
    return request.state.container.session_factory


@router.get("/intents/{ref}", summary="Mock provider: the hosted payment page", operation_id="dev_mock_gateway_page")
async def page(ref: str, request: Request) -> dict[str, Any]:
    """The page the customer would see."""
    async with _factory(request)() as session:
        row = await session.get(MockGatewayPayment, ref)
        if row is None:
            raise NotFoundError("Unknown payment")
        return ok({"ref": row.ref, "amount_paise": row.amount_paise, "status": row.status})


async def _settle(request: Request, ref: str, event: PaymentEventType) -> dict[str, Any]:
    target, allowed = (
        ("CAPTURED", ("REQUIRES_PAYMENT", "FAILED"))
        if event is PaymentEventType.CAPTURED
        else (
            "FAILED",
            ("REQUIRES_PAYMENT",),
        )
    )
    factory = _factory(request)
    async with factory() as session, session.begin():  # the PROVIDER's transaction
        moved = await session.execute(
            update(MockGatewayPayment)
            .where(MockGatewayPayment.ref == ref, MockGatewayPayment.status.in_(allowed))
            .values(status=target)
            .returning(MockGatewayPayment.ref)
        )
        if moved.first() is None:
            row = await session.get(MockGatewayPayment, ref)
            if row is None:
                raise NotFoundError("Unknown payment")
            raise ConflictError(f"Payment is {row.status}; it cannot become {target}")
    async with UnitOfWork(factory) as uow:  # OUR notification handler (Phase 6: the signed webhook)
        failure = "card_declined" if event is PaymentEventType.FAILED else None
        intent_id = await record_notification(uow, "mock", ref, event, failure)
        await uow.commit()
    return ok({"ref": ref, "status": target, "notified_intent": str(intent_id) if intent_id else None})


@router.post("/intents/{ref}/succeed", summary="Mock provider: pay", operation_id="dev_mock_gateway_succeed")
async def succeed(ref: str, request: Request) -> dict[str, Any]:
    """The customer pays (REQUIRES_PAYMENT or a FAILED retry -> CAPTURED)."""
    return await _settle(request, ref, PaymentEventType.CAPTURED)


@router.post("/intents/{ref}/fail", summary="Mock provider: decline", operation_id="dev_mock_gateway_fail")
async def fail(ref: str, request: Request) -> dict[str, Any]:
    """The card is declined (REQUIRES_PAYMENT -> FAILED)."""
    return await _settle(request, ref, PaymentEventType.FAILED)


@router.put("/control", summary="Mock provider: outage / latency", operation_id="dev_mock_gateway_control")
async def control(body: ControlBody, request: Request) -> dict[str, Any]:
    """Kill or slow the provider for demos and chaos tests."""
    async with _factory(request)() as session, session.begin():
        row = await session.get(MockGatewayControl, 1)
        if row is None:
            session.add(MockGatewayControl(id=1, down=body.down, latency_ms=body.latency_ms))
        else:
            row.down, row.latency_ms = body.down, body.latency_ms
    return ok(body.model_dump())
