"""
PURPOSE:    Customer order endpoints: `GET /orders` (my orders, newest first, keyset pages), `GET /orders/{id}`
            (the order snapshot with lines, GST heads, timeline and modify deadline), and 5c: modify-preview, modify,
            cancel, revisions (list + one with its diff).
LAYER:      modules / orders (HTTP)
DEPENDS ON: orders.service, orders.changes, auth.dependencies, api.docs
USED BY:    app.api.customer_app

RULES: an order is visible only to its customer (another id -> 404). Responses are `Cache-Control: no-store`.
       modify and cancel require an Idempotency-Key (the same key + body replays the stored answer); preview writes
       nothing, needs no key and is rate-limited (route group `preview`).
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, Path, Query, Request, WebSocket
from fastapi.responses import JSONResponse

from app.api.docs import describe
from app.common.static_data.error_codes import ErrorCode as E
from app.core.middleware.errors import responses_for
from app.core.responses import Envelope, ok
from app.core.uow import UnitOfWork
from app.live.session import serve_live
from app.modules.auth.dependencies import CurrentCustomer, get_request_uow
from app.modules.delivery.live import DeliveryTrackFeed
from app.modules.delivery.photos import DeliveryPhotos
from app.modules.delivery.schemas import DeliveryPhotoOut
from app.modules.orders.changes import OrderChangeService
from app.modules.orders.live import OrderStatusFeed
from app.modules.orders.schemas import (
    CancelIn,
    ModifyIn,
    ModifyOut,
    ModifyPreviewIn,
    ModifyPreviewOut,
    OrderDetailOut,
    OrderPageOut,
    RevisionDetailOut,
    RevisionSummaryOut,
)
from app.modules.orders.service import PAGE_MAX, OrderReadService

router = APIRouter()
Uow = Annotated[UnitOfWork, Depends(get_request_uow)]
TAG = "Customer - Orders"
AUTH = (E.UNAUTHORIZED, E.TOKEN_INVALID, E.TOKEN_EXPIRED, E.TOKEN_REVOKED, E.WRONG_AUDIENCE)
IdempotencyKey = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=200)]
MODIFY_REFUSALS = (
    E.ORDER_NOT_MODIFIABLE,
    E.STALE_VERSION,
    E.ORDER_MODIFY_WINDOW_CLOSED,
    E.ORDER_MODIFY_LIMIT_REACHED,
    E.ORDER_BLOCKED,
    E.COUPON_NO_LONGER_APPLIES,
    E.ORDER_TOTAL_INCREASE,
    E.COD_LIMIT_EXCEEDED,
)


@router.get(
    "/orders",
    tags=[TAG],
    summary="My orders",
    description=describe(
        "My orders, newest first.",
        who="A logged-in customer (their own orders)",
        rules=f"Keyset pages: pass `next_cursor` back as `cursor`. `limit` 1-{PAGE_MAX} (default 20).",
        notes="**Query cost:** one index range scan (`ix_orders_customer_placed`) per page.",
    ),
    operation_id="customer_orders_list",
    response_model=Envelope[OrderPageOut],
    responses=responses_for(*AUTH, E.VALIDATION_ERROR, E.RATE_LIMITED),
)
async def list_orders(
    request: Request,
    principal: CurrentCustomer,
    uow: Uow,
    limit: Annotated[int, Query(ge=1, le=PAGE_MAX)] = 20,
    cursor: Annotated[str | None, Query(max_length=200)] = None,
) -> dict[str, Any]:
    """My orders."""
    page = await OrderReadService(uow, request.state.container.settings).page(
        principal.subject_id, limit=limit, cursor=cursor
    )
    return ok(page.model_dump(mode="json"))


@router.get(
    "/orders/{order_id}",
    tags=[TAG],
    summary="One of my orders",
    description=describe(
        "The placed order: lines with HSN and GST heads, fees, totals, delivery address and status timeline, exactly "
        "as priced at checkout (a snapshot: later menu, price or address changes do not alter it).",
        who="The customer who placed it (anyone else: 404)",
    ),
    operation_id="customer_orders_get",
    response_model=Envelope[OrderDetailOut],
    responses=responses_for(*AUTH, E.NOT_FOUND, E.RATE_LIMITED),
)
async def get_order(order_id: uuid.UUID, request: Request, principal: CurrentCustomer, uow: Uow) -> dict[str, Any]:
    """One order."""
    service = OrderReadService(uow, request.state.container.settings)
    return ok((await service.detail(principal.subject_id, order_id)).model_dump(mode="json"))


@router.get(
    "/orders/{order_id}/delivery/photos",
    tags=[TAG],
    summary="My order's handover photos",
    description=describe(
        "The rider's handover photo of each delivery attempt of your order (9c-3), newest attempt first: its state "
        "and, once checked (READY), a short-lived link to the re-encoded copy. Deleted after the retention period.",
        who="The customer who placed it (anyone else: 404)",
        rules="Empty when no photo was taken (photos are optional).",
    ),
    operation_id="customer_orders_delivery_photos",
    response_model=Envelope[list[DeliveryPhotoOut]],
    responses=responses_for(*AUTH, E.NOT_FOUND, E.RATE_LIMITED),
)
async def delivery_photos(
    order_id: uuid.UUID, request: Request, principal: CurrentCustomer, uow: Uow
) -> dict[str, Any]:
    """My order's handover photos."""
    c = request.state.container
    views = await DeliveryPhotos(uow, c.storage, c.settings, principal).for_customer(principal.subject_id, order_id)
    return ok([DeliveryPhotoOut.of(v).model_dump(mode="json") for v in views])


@router.post(
    "/orders/{order_id}/modify-preview",
    tags=[TAG],
    summary="Preview a change to my order",
    description=describe(
        "What `POST /orders/{id}/modify` would do with this body: the new breakdown and its `pricing_hash`, the "
        "refund owed back, the coupon outcome and every reason it would be refused (`blocking_issues`). "
        "**Writes nothing.**",
        who="The customer who placed the order (anyone else: 404)",
        rules="Same body as modify without `expected_pricing_hash`: the FULL desired order (`lines` replace the "
        "current ones, in order) + `address_id` + `expected_order_version`. Lines you leave unchanged (same variant, "
        "same quantity) keep the price they were sold at; new or changed lines use today's price. The delivery fee "
        "stays while the address is in the same delivery zone. When the coupon no longer applies, `without_coupon` "
        "shows the price after dropping it. **Stock (8c-3b):** `blocking_issues` lists OUT_OF_STOCK exactly when "
        "modify would answer 409 OUT_OF_STOCK on the same state: the NET per-ingredient increase over what the order "
        "already holds (every line summed; a line that does not grow is never refused). Stock can move before you "
        "send the modify, which re-checks under its locks.",
        notes="No Idempotency-Key. Rate-limited (`RATE_LIMIT_PREVIEW` per IP and per user per window). "
        "**Query cost:** order + lines + catalog (1 statement for all lines) + destination zone (1) [+ coupon (2)] "
        "+ stock when the lines change (order, hold, its lines, recipe needs, shortage: read-only, no locks).",
    ),
    operation_id="customer_orders_modify_preview",
    response_model=Envelope[ModifyPreviewOut],
    responses=responses_for(
        *AUTH,
        E.NOT_FOUND,
        E.ORDER_NOT_MODIFIABLE,
        E.STALE_VERSION,
        E.ORDER_MODIFY_WINDOW_CLOSED,
        E.ORDER_MODIFY_LIMIT_REACHED,
        E.VALIDATION_ERROR,
        E.RATE_LIMITED,
    ),
)
async def modify_preview(
    order_id: uuid.UUID, body: ModifyPreviewIn, request: Request, principal: CurrentCustomer
) -> dict[str, Any]:
    """Preview a modify."""
    view = await OrderChangeService(request.state.container).preview(principal.subject_id, order_id, body)
    return ok(ModifyPreviewOut(**view).model_dump(mode="json"))


@router.post(
    "/orders/{order_id}/modify",
    tags=[TAG],
    summary="Change my order (while PENDING)",
    description=describe(
        "Replaces the order's lines and/or delivery address with the body (the FULL desired order), at the price "
        "previewed. Unchanged lines keep their sold price; the order's rounding rule is kept; the coupon is "
        "re-checked against the new cart only (it may have expired since: the order's use still counts).",
        who="The customer who placed the order (anyone else: 404)",
        rules="**Idempotency-Key header is required**; same key + same body -> the stored answer; the same key on "
        "another body, operation or order -> 409 IDEMPOTENCY_KEY_REUSED. `expected_pricing_hash` = the preview's "
        "`pricing_hash` for THIS body. Refusals write nothing: 409 ORDER_NOT_MODIFIABLE (not PENDING), 409 "
        "STALE_VERSION, 409 ORDER_MODIFY_WINDOW_CLOSED (`ORDER_MODIFY_WINDOW_S` after the order became PENDING; "
        "cancel is still allowed), 409 ORDER_MODIFY_LIMIT_REACHED (`ORDER_MAX_MODIFICATIONS`), 422 ORDER_BLOCKED "
        "(unavailable line, not serviceable, minimum order: listed, `data.pricing`), 409 COUPON_NO_LONGER_APPLIES "
        "(`data.current` and `data.after_dropping_coupon`: resend with `drop_coupon=true` and that hash), 409 "
        "ORDER_TOTAL_INCREASE (ONLINE: the new payable is above what was paid; cancel and reorder), 422 "
        "COD_LIMIT_EXCEEDED, 409 PRICE_CHANGED (`data.pricing_hash` = the new hash). A body equal to the current "
        "order returns it unchanged (no revision, no version bump).",
        side_effects="A revision (the order BEFORE the change); the lines, totals, address and coupon amount are "
        "replaced; `refund_due_paise` is re-derived; the coupon use is adjusted in place or released (dropped); "
        "`OrderModified` to the outbox. No status-history row (the status does not change).",
        notes="**Locks:** order row -> coupon row (last). **503 ORDER_BUSY + Retry-After**: another change holds "
        "the order; retry with the SAME key.",
    ),
    operation_id="customer_orders_modify",
    response_model=Envelope[ModifyOut],
    responses=responses_for(
        *AUTH,
        *MODIFY_REFUSALS,
        E.PRICE_CHANGED,
        E.IDEMPOTENCY_KEY_REUSED,
        E.IDEMPOTENCY_IN_PROGRESS,
        E.NOT_FOUND,
        E.VALIDATION_ERROR,
        E.RATE_LIMITED,
        E.ORDER_BUSY,
    ),
)
async def modify_order(
    order_id: uuid.UUID,
    body: ModifyIn,
    request: Request,
    principal: CurrentCustomer,
    idempotency_key: IdempotencyKey,
) -> JSONResponse:
    """Modify an order."""
    status, envelope = await OrderChangeService(request.state.container).modify(
        principal.subject_id, order_id, idempotency_key, body
    )
    return JSONResponse(envelope, status_code=status)


@router.post(
    "/orders/{order_id}/cancel",
    tags=[TAG],
    summary="Cancel my order (while PENDING)",
    description=describe(
        "Cancels a PENDING order: releases its coupon use and stock, records the reason in the status history and "
        "sets `refund_due_paise` to everything paid (ONLINE; the refund itself is Phase 6).",
        who="The customer who placed the order (anyone else: 404)",
        rules="**Idempotency-Key header is required** (same rules as modify). `reason` from the customer reason "
        "list. Allowed whenever the order is PENDING (the modify window does not apply); otherwise 409 "
        "ORDER_NOT_CANCELLABLE.",
        side_effects="Status PENDING -> CANCELLED (compare-and-set) + a status-history row; coupon use REDEEMED -> "
        "RELEASED (counters decremented); `OrderCancelled` to the outbox.",
        notes="**Locks:** order row -> coupon row (last).",
    ),
    operation_id="customer_orders_cancel",
    response_model=Envelope[OrderDetailOut],
    responses=responses_for(
        *AUTH,
        E.ORDER_NOT_CANCELLABLE,
        E.IDEMPOTENCY_KEY_REUSED,
        E.NOT_FOUND,
        E.VALIDATION_ERROR,
        E.RATE_LIMITED,
        E.ORDER_BUSY,
    ),
)
async def cancel_order(
    order_id: uuid.UUID,
    body: CancelIn,
    request: Request,
    principal: CurrentCustomer,
    idempotency_key: IdempotencyKey,
) -> JSONResponse:
    """Cancel an order."""
    status, envelope = await OrderChangeService(request.state.container).cancel(
        principal.subject_id, order_id, idempotency_key, body
    )
    return JSONResponse(envelope, status_code=status)


@router.get(
    "/orders/{order_id}/revisions",
    tags=[TAG],
    summary="The change history of my order",
    description=describe(
        "One entry per modification: revision n holds the order as it was BEFORE modification n.",
        who="The customer who placed the order (anyone else: 404)",
        notes="**Query cost:** orders PK + one index range (`uq_order_revisions_order_no`).",
    ),
    operation_id="customer_orders_revisions",
    response_model=Envelope[list[RevisionSummaryOut]],
    responses=responses_for(*AUTH, E.NOT_FOUND, E.RATE_LIMITED),
)
async def list_revisions(order_id: uuid.UUID, request: Request, principal: CurrentCustomer, uow: Uow) -> dict[str, Any]:
    """Revisions."""
    rows = await OrderReadService(uow, request.state.container.settings).revisions(principal.subject_id, order_id)
    return ok([r.model_dump(mode="json") for r in rows])


@router.get(
    "/orders/{order_id}/revisions/{revision_no}",
    tags=[TAG],
    summary="One revision of my order, with what changed",
    description=describe(
        "Revision n (the order BEFORE modification n), the state right after it (revision n + 1, or the current "
        "order) and the computed difference (lines added / removed / changed, totals, address, coupon).",
        who="The customer who placed the order (anyone else: 404)",
    ),
    operation_id="customer_orders_revision",
    response_model=Envelope[RevisionDetailOut],
    responses=responses_for(*AUTH, E.NOT_FOUND, E.RATE_LIMITED),
)
async def get_revision(
    order_id: uuid.UUID,
    revision_no: Annotated[int, Path(ge=1, le=32767)],
    request: Request,
    principal: CurrentCustomer,
    uow: Uow,
) -> dict[str, Any]:
    """One revision."""
    service = OrderReadService(uow, request.state.container.settings)
    return ok((await service.revision(principal.subject_id, order_id, revision_no)).model_dump(mode="json"))


# ---------------------------------------------------------------- 7b: live order status
@router.websocket("/orders/{order_id}/stream")
async def order_stream(websocket: WebSocket) -> None:
    """
    Live status of one of MY orders. First frame: {"type": "auth", "token": "<customer access token>"}; someone
    else's order closes with 4404. Then a snapshot, status events, periodic snapshots, pings (ADR 0030).
    """
    await serve_live(websocket, OrderStatusFeed)


# ---------------------------------------------------------------- 9b-2: live delivery (rider + ETA)
@router.websocket("/orders/{order_id}/delivery/stream")
async def delivery_stream(websocket: WebSocket) -> None:
    """
    The delivery of one of MY orders. First frame: {"type": "auth", "token": "<customer access token>"}; someone
    else's order closes with 4404. Snapshot: status, phase (TO_OUTLET / TO_CUSTOMER), `eta_s` (an ESTIMATE), and the
    rider's approximate position ONLY once the food is on its way (PICKED_UP). Then status events, EtaUpdated /
    RiderMoved frames, periodic snapshots, pings (ADR 0042). Never the rider's identity or the delivery code.
    """
    await serve_live(websocket, DeliveryTrackFeed)
