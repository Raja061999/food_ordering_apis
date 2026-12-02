"""
PURPOSE:    The outlet's order endpoints (7a): the queue, one order, accept / reject, the hand moves (PREPARING /
            READY / DELIVERED) and a staff cancel of an accepted order.
LAYER:      modules / orders (HTTP)
DEPENDS ON: orders.outlet, orders.schemas, rbac.dependencies, api.docs
USED BY:    app.api.admin_app

RULE: every route is checked at the outlet's scope (`outlet_param="outlet_id"`); an order of another outlet is
      "not found" (404).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.api.docs import describe
from app.common.static_data.cancellation_reasons import STAFF_CANCEL_REASONS, CancellationReason
from app.common.static_data.error_codes import ErrorCode as E
from app.common.static_data.kitchen import STAFF_REJECT_REASONS, RejectReason
from app.common.static_data.order_status import OrderStatus
from app.common.static_data.permissions_catalogue import Permission as Perm
from app.core.middleware.errors import responses_for
from app.core.responses import Envelope, ok
from app.core.uow import UnitOfWork
from app.modules.auth.dependencies import get_request_uow
from app.modules.orders.models import Order
from app.modules.orders.outlet import HAND_MOVES, OutletOrderService
from app.modules.orders.repository import OrderRepository
from app.modules.orders.schemas import OrderDetailOut, OrderSummaryOut
from app.modules.rbac.dependencies import AdminAccess, require_permissions

router = APIRouter(prefix="/outlets/{outlet_id}/orders")
TAG = "Admin - Outlet orders"
AUTH = (E.UNAUTHORIZED, E.TOKEN_INVALID, E.TOKEN_EXPIRED, E.TOKEN_REVOKED, E.WRONG_AUDIENCE)
READ = (*AUTH, E.PERMISSION_DENIED, E.RATE_LIMITED)
MOVE = (*READ, E.VALIDATION_ERROR, E.NOT_FOUND, E.STALE_VERSION, E.INVALID_STATE_TRANSITION, E.ORDER_BUSY)
STAFF = "Outlet staff of this outlet (manager, cashier, kitchen manager) or head office"
Uow = Annotated[UnitOfWork, Depends(get_request_uow)]


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: int | None = Field(default=None, description="The order version you saw (409 if it changed)")


class AcceptIn(_In):
    pass


class RejectIn(_In):
    reason: RejectReason = Field(examples=["OUTLET_BUSY"])

    @field_validator("reason")
    @classmethod
    def _staff_reason(cls, value: RejectReason) -> RejectReason:
        if value not in STAFF_REJECT_REASONS:
            raise ValueError("ACCEPT_TIMEOUT is set by the auto-reject job only")
        return value


class MoveIn(_In):
    to: OrderStatus = Field(examples=["READY"], description="PREPARING, READY or DELIVERED")

    @field_validator("to")
    @classmethod
    def _hand_move(cls, value: OrderStatus) -> OrderStatus:
        if value not in HAND_MOVES:
            raise ValueError("one of PREPARING, READY, DELIVERED")
        return value


class StaffCancelIn(_In):
    reason: CancellationReason = Field(examples=["ITEM_OUT_OF_STOCK"])

    @field_validator("reason")
    @classmethod
    def _staff_reason(cls, value: CancellationReason) -> CancellationReason:
        if value not in STAFF_CANCEL_REASONS:
            raise ValueError("one of " + ", ".join(sorted(STAFF_CANCEL_REASONS)))
        return value


class QueueItemOut(OrderSummaryOut):
    version: int
    pending_at: datetime
    accept_by: datetime | None = Field(description="PENDING: auto-rejected at this time if nobody accepts")
    grand_total_paise: int


def _service(request: Request, uow: UnitOfWork, access: AdminAccess) -> OutletOrderService:
    return OutletOrderService(uow, request.state.container, access.principal)


async def _detail(uow: UnitOfWork, order: Order) -> dict[str, Any]:
    repo = uow.repo(OrderRepository)
    out = OrderDetailOut.detail(order, await repo.items(order.id), await repo.timeline(order.id))
    return out.model_dump(mode="json")


@router.get(
    "",
    tags=[TAG],
    summary="Order queue",
    description=describe(
        "Open orders of this outlet, oldest first (PENDING ones show `accept_by`: the auto-reject deadline).",
        who=STAFF,
        permission=Perm.ORDER_READ,
        scope="outlet",
        rules="`status` repeatable (default: every open status); `limit` 1-200.",
    ),
    operation_id="admin_outlet_orders_queue",
    response_model=Envelope[list[QueueItemOut]],
    responses=responses_for(*READ, E.VALIDATION_ERROR),
)
@require_permissions(Perm.ORDER_READ, outlet_param="outlet_id")
async def queue(
    outlet_id: uuid.UUID,
    request: Request,
    uow: Uow,
    access: AdminAccess,
    status: Annotated[list[OrderStatus] | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
) -> dict[str, Any]:
    """Order queue."""
    service = _service(request, uow, access)
    rows = await service.queue(outlet_id, status, limit)
    return ok(
        [
            QueueItemOut(
                **OrderSummaryOut.of(o).model_dump(),
                version=o.version,
                pending_at=o.pending_at,
                accept_by=service.accept_by(o),
                grand_total_paise=o.grand_total_paise,
            ).model_dump(mode="json")
            for o in rows
        ]
    )


@router.get(
    "/{order_id}",
    tags=[TAG],
    summary="One order",
    description=describe(
        "The order as placed / last modified, its lines and timeline.",
        who=STAFF,
        permission=Perm.ORDER_READ,
        scope="outlet",
    ),
    operation_id="admin_outlet_orders_get",
    response_model=Envelope[OrderDetailOut],
    responses=responses_for(*READ, E.NOT_FOUND),
)
@require_permissions(Perm.ORDER_READ, outlet_param="outlet_id")
async def get_order(
    outlet_id: uuid.UUID, order_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """One order."""
    order, items, timeline = await _service(request, uow, access).detail(outlet_id, order_id)
    return ok(OrderDetailOut.detail(order, items, timeline).model_dump(mode="json"))


@router.post(
    "/{order_id}/accept",
    tags=[TAG],
    summary="Accept an order",
    description=describe(
        "PENDING -> CONFIRMED. From here the customer can no longer modify or cancel; the kitchen worker creates "
        "the tickets (one per station) from the OrderConfirmed event.",
        who=STAFF,
        permission=Perm.ORDER_UPDATE_STATUS,
        scope="outlet",
        rules="Races a customer modify / cancel on the order row: whoever commits second gets 409. Optional "
        "`expected_version` (409 STALE_VERSION).",
        side_effects="audit `order.accept`; status-log row; outbox OrderConfirmed.",
    ),
    operation_id="admin_outlet_orders_accept",
    response_model=Envelope[OrderDetailOut],
    responses=responses_for(*MOVE),
)
@require_permissions(Perm.ORDER_UPDATE_STATUS, outlet_param="outlet_id")
async def accept(
    outlet_id: uuid.UUID, order_id: uuid.UUID, body: AcceptIn, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Accept an order."""
    order = await _service(request, uow, access).accept(
        outlet_id=outlet_id, order_id=order_id, expected_version=body.expected_version
    )
    return ok(await _detail(uow, order), message="Order accepted")


@router.post(
    "/{order_id}/reject",
    tags=[TAG],
    summary="Reject an order",
    description=describe(
        "PENDING -> REJECTED with a reason. Stock and the coupon use are given back; everything the customer paid "
        "is refunded by the refund job (card / UPI to the gateway, the wallet part to the wallet).",
        who=STAFF,
        permission=Perm.ORDER_UPDATE_STATUS,
        scope="outlet",
        rules="Reasons: OUTLET_BUSY, ITEM_OUT_OF_STOCK, OUTLET_CLOSED, ADDRESS_NOT_SERVICEABLE, SUSPECTED_FRAUD, "
        "OTHER (ACCEPT_TIMEOUT is the auto-reject job's). Optional `expected_version`.",
        side_effects="audit `order.reject`; status-log row; refund_due_paise set; outbox OrderRejected.",
    ),
    operation_id="admin_outlet_orders_reject",
    response_model=Envelope[OrderDetailOut],
    responses=responses_for(*MOVE),
)
@require_permissions(Perm.ORDER_UPDATE_STATUS, outlet_param="outlet_id")
async def reject(
    outlet_id: uuid.UUID, order_id: uuid.UUID, body: RejectIn, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Reject an order."""
    order = await _service(request, uow, access).reject(
        outlet_id=outlet_id, order_id=order_id, reason=body.reason, expected_version=body.expected_version
    )
    return ok(await _detail(uow, order), message="Order rejected")


@router.post(
    "/{order_id}/status",
    tags=[TAG],
    summary="Move an order by hand",
    description=describe(
        "CONFIRMED -> PREPARING -> READY -> DELIVERED. The kitchen normally moves the order itself (first ticket "
        "started -> PREPARING, all cooked -> READY); this is the manual path, and READY -> DELIVERED is the "
        "counter / own-fleet handover until riders exist (Phase 9).",
        who=STAFF,
        permission=Perm.ORDER_UPDATE_STATUS,
        scope="outlet",
        rules="Only the next step of the transition table (409 INVALID_STATE_TRANSITION). Optional `expected_version`.",
        side_effects="audit `order.status`; status-log row; outbox OrderStatusChanged.",
    ),
    operation_id="admin_outlet_orders_move",
    response_model=Envelope[OrderDetailOut],
    responses=responses_for(*MOVE),
)
@require_permissions(Perm.ORDER_UPDATE_STATUS, outlet_param="outlet_id")
async def move(
    outlet_id: uuid.UUID, order_id: uuid.UUID, body: MoveIn, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Move an order."""
    order = await _service(request, uow, access).move(
        outlet_id=outlet_id, order_id=order_id, target=body.to, expected_version=body.expected_version
    )
    return ok(await _detail(uow, order), message=f"Order {order.status}")


@router.post(
    "/{order_id}/cancel",
    tags=[TAG],
    summary="Cancel an accepted order",
    description=describe(
        "CONFIRMED / PREPARING -> CANCELLED: its open kitchen tickets are voided, stock and the coupon use given "
        "back, everything paid refunded by the refund job. A PENDING order is rejected instead.",
        who=STAFF,
        permission=Perm.ORDER_CANCEL,
        scope="outlet",
        rules="Reasons: ITEM_OUT_OF_STOCK, OUTLET_CLOSED, ADDRESS_NOT_SERVICEABLE, SUSPECTED_FRAUD, OTHER. "
        "Optional `expected_version`.",
        side_effects="audit `order.cancel`; status-log row; KotVoided per open ticket; outbox OrderCancelled.",
    ),
    operation_id="admin_outlet_orders_cancel",
    response_model=Envelope[OrderDetailOut],
    responses=responses_for(*MOVE),
)
@require_permissions(Perm.ORDER_CANCEL, outlet_param="outlet_id")
async def cancel(
    outlet_id: uuid.UUID, order_id: uuid.UUID, body: StaffCancelIn, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Cancel an accepted order."""
    order = await _service(request, uow, access).cancel(
        outlet_id=outlet_id, order_id=order_id, reason=body.reason.value, expected_version=body.expected_version
    )
    return ok(await _detail(uow, order), message="Order cancelled")
