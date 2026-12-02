"""
PURPOSE:    Purchasing admin endpoints (Phase 8b-1, ADR 0034):
            - head office (`/inventory/suppliers`): the supplier list and what each supplies;
            - an outlet (`/outlets/{outlet_id}/purchase-orders`): purchase orders (draft, submit, approve / reject,
              cancel, close), goods receipts against them; `/outlets/{outlet_id}/inventory/reorder-suggestions`.
LAYER:      modules / purchasing (HTTP)
DEPENDS ON: purchasing (services, schemas), rbac.dependencies, api.docs
USED BY:    app.api.admin_app

RULES:
  - the supplier list is shared by every outlet: changing it needs `supplier:manage` held GLOBALLY (head office);
    reading it needs `inventory:read` at any outlet;
  - purchase orders are checked at the ORDER'S outlet: `purchase:manage` raises / edits / submits / cancels / closes
    / receives, `purchase:approve` approves / rejects (four eyes: never the requester); reads need `inventory:read`;
  - receiving requires an Idempotency-Key header (the same key + body replays the receipt; nothing is added twice).
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, Query, Request

from app.api.docs import describe
from app.common.static_data.error_codes import ErrorCode as E
from app.common.static_data.permissions_catalogue import Permission as Perm
from app.common.static_data.purchasing import PoStatus
from app.core.middleware.errors import responses_for
from app.core.responses import Envelope, ok
from app.core.uow import UnitOfWork
from app.modules.auth.dependencies import get_request_uow
from app.modules.purchasing.orders import LineSpec, PurchaseOrderService
from app.modules.purchasing.receiving import ReceiveLine, ReceivingService
from app.modules.purchasing.schemas import (
    ApproveIn,
    EndIn,
    PoDetailOut,
    PoIn,
    PoLineIn,
    PoLineOut,
    PoOut,
    PoPatchIn,
    ReceiptIn,
    ReceiptOut,
    RejectIn,
    SuggestionOut,
    SupplierDetailOut,
    SupplierIn,
    SupplierItemIn,
    SupplierItemOut,
    SupplierOut,
    SupplierPatchIn,
    VersionIn,
)
from app.modules.purchasing.suggestions import suggestions
from app.modules.purchasing.suppliers import SupplierService
from app.modules.rbac.dependencies import AdminAccess, require_permissions

router = APIRouter(prefix="/inventory/suppliers")
outlet_router = APIRouter(prefix="/outlets/{outlet_id}")
TAG = "Admin - Purchasing"
AUTH = (E.UNAUTHORIZED, E.TOKEN_INVALID, E.TOKEN_EXPIRED, E.TOKEN_REVOKED, E.WRONG_AUDIENCE)
READ = (*AUTH, E.PERMISSION_DENIED, E.RATE_LIMITED)
WRITE = (*READ, E.VALIDATION_ERROR, E.NOT_FOUND)
MOVE = (*WRITE, E.STALE_VERSION, E.INVALID_STATE_TRANSITION)
HEAD_OFFICE = "Head office (admins; supplier:manage held globally)"
BUYER = "Inventory managers of this outlet (or head office)"
APPROVER = "Outlet managers of this outlet (or head office); never whoever raised or submitted the order"
READER = "Inventory / outlet / kitchen managers of this outlet (or head office)"
Uow = Annotated[UnitOfWork, Depends(get_request_uow)]


def _suppliers(request: Request, uow: UnitOfWork, access: AdminAccess) -> SupplierService:
    return SupplierService(uow, request.state.container, access.principal)


def _orders(request: Request, uow: UnitOfWork, access: AdminAccess) -> PurchaseOrderService:
    return PurchaseOrderService(uow, request.state.container, access.principal)


def _specs(lines: list[PoLineIn]) -> list[LineSpec]:
    return [LineSpec(ln.item_id, ln.packs, ln.pack_size, ln.price_per_pack_paise) for ln in lines]


async def _detail(service: PurchaseOrderService, outlet_id: uuid.UUID, po_id: uuid.UUID) -> dict[str, Any]:
    po, supplier, lines = await service.order(outlet_id, po_id)
    out = PoDetailOut(**PoOut.of(po, supplier).model_dump(), lines=[PoLineOut.of(ln, i) for ln, i in lines])
    return out.model_dump(mode="json")


# ================================================================ suppliers (head office)
@router.get(
    "",
    tags=[TAG],
    summary="Suppliers",
    description=describe(
        "The supplier list, by code.",
        who="Anyone holding inventory:read at any outlet",
        permission=Perm.INVENTORY_READ,
        scope="any outlet",
        rules="`active_only` (default true); at most `limit` (default 200, max 500).",
    ),
    operation_id="admin_suppliers_list",
    response_model=Envelope[list[SupplierOut]],
    responses=responses_for(*READ, E.VALIDATION_ERROR),
)
@require_permissions(Perm.INVENTORY_READ, any_outlet=True)
async def list_suppliers(
    request: Request,
    uow: Uow,
    access: AdminAccess,
    active_only: bool = True,
    limit: Annotated[int, Query(ge=1, le=500)] = 200,
) -> dict[str, Any]:
    """List suppliers."""
    rows = await _suppliers(request, uow, access).suppliers(active_only=active_only, limit=limit)
    return ok([SupplierOut.of(s).model_dump(mode="json") for s in rows])


@router.post(
    "",
    status_code=201,
    tags=[TAG],
    summary="Add a supplier",
    description=describe(
        "A new supplier: code, name, optional GSTIN, contact and payment terms (days of credit).",
        who=HEAD_OFFICE,
        permission=Perm.SUPPLIER_MANAGE,
        scope="global",
        rules="`code` unique (409). GSTIN: 15 characters (2 digits + 13 letters / digits).",
        side_effects="audit `purchasing.supplier.create` (without contact details).",
    ),
    operation_id="admin_supplier_create",
    response_model=Envelope[SupplierOut],
    responses=responses_for(*WRITE, E.CONFLICT),
)
@require_permissions(Perm.SUPPLIER_MANAGE)
async def create_supplier(body: SupplierIn, request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """Add a supplier."""
    fields = body.model_dump(exclude={"code", "name"})
    row = await _suppliers(request, uow, access).create(code=body.code, name=body.name, **fields)
    return ok(SupplierOut.of(row).model_dump(mode="json"), message="Supplier created")


@router.get(
    "/{supplier_id}",
    tags=[TAG],
    summary="A supplier and what it supplies",
    description=describe(
        "The supplier with its items: pack size, last price per pack, whether it is the item's preferred supplier.",
        who="Anyone holding inventory:read at any outlet",
        permission=Perm.INVENTORY_READ,
        scope="any outlet",
    ),
    operation_id="admin_supplier_get",
    response_model=Envelope[SupplierDetailOut],
    responses=responses_for(*READ, E.NOT_FOUND),
)
@require_permissions(Perm.INVENTORY_READ, any_outlet=True)
async def get_supplier(supplier_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """A supplier."""
    service = _suppliers(request, uow, access)
    row = await service.supplier(supplier_id)
    items = [SupplierItemOut.of(link, item) for link, item in await service.items(supplier_id)]
    return ok(SupplierDetailOut(**SupplierOut.of(row).model_dump(), items=items).model_dump(mode="json"))


@router.patch(
    "/{supplier_id}",
    tags=[TAG],
    summary="Change a supplier",
    description=describe(
        "Name, GSTIN, contact, payment terms, active. An inactive supplier takes no new purchase orders; orders "
        "already approved can still be received.",
        who=HEAD_OFFICE,
        permission=Perm.SUPPLIER_MANAGE,
        scope="global",
        rules="Optional `expected_version` (409 STALE_VERSION when it changed).",
        side_effects="audit `purchasing.supplier.update`.",
    ),
    operation_id="admin_supplier_update",
    response_model=Envelope[SupplierOut],
    responses=responses_for(*WRITE, E.STALE_VERSION),
)
@require_permissions(Perm.SUPPLIER_MANAGE)
async def update_supplier(
    supplier_id: uuid.UUID, body: SupplierPatchIn, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Change a supplier."""
    changes = body.model_dump(exclude_unset=True, exclude={"expected_version"})
    row = await _suppliers(request, uow, access).update(
        supplier_id=supplier_id, changes=changes, expected_version=body.expected_version
    )
    return ok(SupplierOut.of(row).model_dump(mode="json"))


@router.put(
    "/{supplier_id}/items/{item_id}",
    tags=[TAG],
    summary="Set what a supplier supplies",
    description=describe(
        "Adds or changes one item the supplier supplies: its pack (in the item's base unit), the price per pack, "
        "and whether this is the item's preferred supplier (used by the reorder suggestions). Goods receipts keep "
        "the pack and last price up to date.",
        who=HEAD_OFFICE,
        permission=Perm.SUPPLIER_MANAGE,
        scope="global",
        rules="Active ingredients only (422). One preferred supplier per item: naming this one un-prefers the old one "
        "(409 if another manager did the same at that moment).",
        side_effects="audit `purchasing.supplier.item`.",
    ),
    operation_id="admin_supplier_item_set",
    response_model=Envelope[list[SupplierItemOut]],
    responses=responses_for(*WRITE, E.PURCHASE_ORDER_INVALID, E.CONFLICT),
)
@require_permissions(Perm.SUPPLIER_MANAGE)
async def set_supplier_item(
    supplier_id: uuid.UUID,
    item_id: uuid.UUID,
    body: SupplierItemIn,
    request: Request,
    uow: Uow,
    access: AdminAccess,
) -> dict[str, Any]:
    """Set a supplier item."""
    service = _suppliers(request, uow, access)
    await service.set_item(
        supplier_id=supplier_id,
        item_id=item_id,
        pack_size=body.pack_size,
        last_price_paise=body.last_price_paise,
        is_preferred=body.is_preferred,
    )
    return ok([SupplierItemOut.of(link, i).model_dump(mode="json") for link, i in await service.items(supplier_id)])


@router.delete(
    "/{supplier_id}/items/{item_id}",
    tags=[TAG],
    summary="Stop listing an item for a supplier",
    description=describe(
        "Removes the item from the supplier's list (orders already raised are not affected).",
        who=HEAD_OFFICE,
        permission=Perm.SUPPLIER_MANAGE,
        scope="global",
        side_effects="audit `purchasing.supplier.item_remove`.",
    ),
    operation_id="admin_supplier_item_remove",
    response_model=Envelope[list[SupplierItemOut]],
    responses=responses_for(*WRITE),
)
@require_permissions(Perm.SUPPLIER_MANAGE)
async def remove_supplier_item(
    supplier_id: uuid.UUID, item_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Remove a supplier item."""
    service = _suppliers(request, uow, access)
    await service.remove_item(supplier_id=supplier_id, item_id=item_id)
    return ok([SupplierItemOut.of(link, i).model_dump(mode="json") for link, i in await service.items(supplier_id)])


# ================================================================ purchase orders (outlet)
@outlet_router.get(
    "/purchase-orders",
    tags=[TAG],
    summary="This outlet's purchase orders",
    description=describe(
        "Newest first. Keyset paging with `before` (an order id); `status` filters (e.g. SUBMITTED: waiting for "
        "approval).",
        who=READER,
        permission=Perm.INVENTORY_READ,
        scope="outlet",
        rules="At most `limit` (default 50, max 200).",
    ),
    operation_id="admin_purchase_orders_list",
    response_model=Envelope[list[PoOut]],
    responses=responses_for(*READ, E.VALIDATION_ERROR),
)
@require_permissions(Perm.INVENTORY_READ, outlet_param="outlet_id")
async def list_orders(
    outlet_id: uuid.UUID,
    request: Request,
    uow: Uow,
    access: AdminAccess,
    status: PoStatus | None = None,
    before: uuid.UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> dict[str, Any]:
    """List purchase orders."""
    rows = await _orders(request, uow, access).orders(outlet_id, status=status, before=before, limit=limit)
    return ok([PoOut.of(p, s).model_dump(mode="json") for p, s in rows])


@outlet_router.post(
    "/purchase-orders",
    status_code=201,
    tags=[TAG],
    summary="Raise a purchase order (draft)",
    description=describe(
        "A DRAFT order to one supplier. Each line: `packs` of `pack_size` base units at `price_per_pack_paise` "
        "(prices are per PACK, never per gram). Edit it while DRAFT, then submit it for approval.",
        who=BUYER,
        permission=Perm.PURCHASE_MANAGE,
        scope="outlet",
        rules="Active supplier and ingredients, each ingredient once, 1-100 lines, a line at most 100,000,000 base "
        "units (422 PURCHASE_ORDER_INVALID).",
        side_effects="audit `purchasing.po.create`.",
    ),
    operation_id="admin_purchase_order_create",
    response_model=Envelope[PoDetailOut],
    responses=responses_for(*WRITE, E.PURCHASE_ORDER_INVALID),
)
@require_permissions(Perm.PURCHASE_MANAGE, outlet_param="outlet_id")
async def create_order(
    outlet_id: uuid.UUID, body: PoIn, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Raise a purchase order."""
    service = _orders(request, uow, access)
    po = await service.create(
        outlet_id=outlet_id,
        supplier_id=body.supplier_id,
        lines=_specs(body.lines),
        expected_on=body.expected_on,
        note=body.note,
    )
    return ok(await _detail(service, outlet_id, po.id), message="Purchase order drafted")


@outlet_router.get(
    "/purchase-orders/{po_id}",
    tags=[TAG],
    summary="A purchase order",
    description=describe(
        "The order with its lines: packs ordered / received / outstanding, base quantities, prices.",
        who=READER,
        permission=Perm.INVENTORY_READ,
        scope="outlet",
    ),
    operation_id="admin_purchase_order_get",
    response_model=Envelope[PoDetailOut],
    responses=responses_for(*READ, E.NOT_FOUND),
)
@require_permissions(Perm.INVENTORY_READ, outlet_param="outlet_id")
async def get_order(
    outlet_id: uuid.UUID, po_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """A purchase order."""
    return ok(await _detail(_orders(request, uow, access), outlet_id, po_id))


@outlet_router.patch(
    "/purchase-orders/{po_id}",
    tags=[TAG],
    summary="Edit a draft purchase order",
    description=describe(
        "A DRAFT only: note, expected date, and (all of) its lines.",
        who=BUYER,
        permission=Perm.PURCHASE_MANAGE,
        scope="outlet",
        rules="`version` = the one you saw (409 STALE_VERSION); not a DRAFT -> 409 INVALID_STATE_TRANSITION.",
        side_effects="audit `purchasing.po.update`.",
    ),
    operation_id="admin_purchase_order_update",
    response_model=Envelope[PoDetailOut],
    responses=responses_for(*MOVE, E.PURCHASE_ORDER_INVALID),
)
@require_permissions(Perm.PURCHASE_MANAGE, outlet_param="outlet_id")
async def update_order(
    outlet_id: uuid.UUID, po_id: uuid.UUID, body: PoPatchIn, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Edit a draft."""
    service = _orders(request, uow, access)
    changes = body.model_dump(exclude_unset=True, include={"note", "expected_on"})
    await service.update(
        outlet_id=outlet_id,
        po_id=po_id,
        version=body.version,
        changes=changes,
        lines=_specs(body.lines) if body.lines is not None else None,
    )
    return ok(await _detail(service, outlet_id, po_id))


@outlet_router.post(
    "/purchase-orders/{po_id}/submit",
    tags=[TAG],
    summary="Submit for approval",
    description=describe(
        "DRAFT -> SUBMITTED. You become its requester: someone else must approve it.",
        who=BUYER,
        permission=Perm.PURCHASE_MANAGE,
        scope="outlet",
        rules="`version`; the supplier and every ingredient still active (422).",
        side_effects="audit `purchasing.po.submit`.",
    ),
    operation_id="admin_purchase_order_submit",
    response_model=Envelope[PoDetailOut],
    responses=responses_for(*MOVE, E.PURCHASE_ORDER_INVALID),
)
@require_permissions(Perm.PURCHASE_MANAGE, outlet_param="outlet_id")
async def submit_order(
    outlet_id: uuid.UUID, po_id: uuid.UUID, body: VersionIn, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Submit."""
    service = _orders(request, uow, access)
    await service.submit(outlet_id=outlet_id, po_id=po_id, version=body.version)
    return ok(await _detail(service, outlet_id, po_id), message="Submitted for approval")


@outlet_router.post(
    "/purchase-orders/{po_id}/approve",
    tags=[TAG],
    summary="Approve a purchase order",
    description=describe(
        "SUBMITTED -> APPROVED: goods can now be received against it.",
        who=APPROVER,
        permission=Perm.PURCHASE_APPROVE,
        scope="outlet",
        rules="Four eyes: not the order's creator or submitter (403 PURCHASE_SELF_APPROVAL). `version`.",
        side_effects="audit `purchasing.po.approve`.",
    ),
    operation_id="admin_purchase_order_approve",
    response_model=Envelope[PoDetailOut],
    responses=responses_for(*MOVE, E.PURCHASE_SELF_APPROVAL),
)
@require_permissions(Perm.PURCHASE_APPROVE, outlet_param="outlet_id")
async def approve_order(
    outlet_id: uuid.UUID, po_id: uuid.UUID, body: ApproveIn, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Approve."""
    service = _orders(request, uow, access)
    await service.approve(outlet_id=outlet_id, po_id=po_id, version=body.version, note=body.note)
    return ok(await _detail(service, outlet_id, po_id), message="Approved")


@outlet_router.post(
    "/purchase-orders/{po_id}/reject",
    tags=[TAG],
    summary="Reject a purchase order",
    description=describe(
        "SUBMITTED -> REJECTED, with a note saying why. A rejected order is final; raise a new one.",
        who=APPROVER,
        permission=Perm.PURCHASE_APPROVE,
        scope="outlet",
        rules="Four eyes (403 PURCHASE_SELF_APPROVAL). `version`; `note` required.",
        side_effects="audit `purchasing.po.reject`.",
    ),
    operation_id="admin_purchase_order_reject",
    response_model=Envelope[PoDetailOut],
    responses=responses_for(*MOVE, E.PURCHASE_SELF_APPROVAL),
)
@require_permissions(Perm.PURCHASE_APPROVE, outlet_param="outlet_id")
async def reject_order(
    outlet_id: uuid.UUID, po_id: uuid.UUID, body: RejectIn, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Reject."""
    service = _orders(request, uow, access)
    await service.reject(outlet_id=outlet_id, po_id=po_id, version=body.version, note=body.note)
    return ok(await _detail(service, outlet_id, po_id), message="Rejected")


@outlet_router.post(
    "/purchase-orders/{po_id}/cancel",
    tags=[TAG],
    summary="Cancel a purchase order",
    description=describe(
        "DRAFT / SUBMITTED / APPROVED -> CANCELLED, before any goods arrived. A part-delivered order is CLOSED "
        "instead.",
        who=BUYER,
        permission=Perm.PURCHASE_MANAGE,
        scope="outlet",
        rules="`version`; `reason` required.",
        side_effects="audit `purchasing.po.cancel`.",
    ),
    operation_id="admin_purchase_order_cancel",
    response_model=Envelope[PoDetailOut],
    responses=responses_for(*MOVE),
)
@require_permissions(Perm.PURCHASE_MANAGE, outlet_param="outlet_id")
async def cancel_order(
    outlet_id: uuid.UUID, po_id: uuid.UUID, body: EndIn, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Cancel."""
    service = _orders(request, uow, access)
    await service.cancel(outlet_id=outlet_id, po_id=po_id, version=body.version, reason=body.reason)
    return ok(await _detail(service, outlet_id, po_id), message="Cancelled")


@outlet_router.post(
    "/purchase-orders/{po_id}/close",
    tags=[TAG],
    summary="Close a part-delivered order",
    description=describe(
        "PARTIALLY_RECEIVED -> CLOSED: the short delivery is accepted as final; nothing more is expected (it no "
        "longer counts as on order).",
        who=BUYER,
        permission=Perm.PURCHASE_MANAGE,
        scope="outlet",
        rules="`version`; `reason` required.",
        side_effects="audit `purchasing.po.close`.",
    ),
    operation_id="admin_purchase_order_close",
    response_model=Envelope[PoDetailOut],
    responses=responses_for(*MOVE),
)
@require_permissions(Perm.PURCHASE_MANAGE, outlet_param="outlet_id")
async def close_order(
    outlet_id: uuid.UUID, po_id: uuid.UUID, body: EndIn, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Close short."""
    service = _orders(request, uow, access)
    await service.close(outlet_id=outlet_id, po_id=po_id, version=body.version, reason=body.reason)
    return ok(await _detail(service, outlet_id, po_id), message="Closed")


# ================================================================ goods receipts
@outlet_router.post(
    "/purchase-orders/{po_id}/receipts",
    status_code=201,
    tags=[TAG],
    summary="Receive goods (GRN)",
    description=describe(
        "Goods delivered against an APPROVED (or part-received) order. Each line becomes a new batch with its cost "
        "(packs x the price actually charged), use-by date and supplier batch code, and adds to stock. The order "
        "becomes PARTIALLY_RECEIVED or RECEIVED.",
        who=BUYER,
        permission=Perm.PURCHASE_MANAGE,
        scope="outlet",
        rules="**Idempotency-Key header is required** (8-80 chars `A-Z a-z 0-9 _ -`): the same key + the same body "
        "answers the same receipt (`replayed: true`, nothing added twice); another body -> 409 "
        "IDEMPOTENCY_KEY_REUSED. Never above what a line has outstanding (409 GRN_OVER_RECEIPT). FEFO ingredients "
        "need `expires_on`; goods already past it are refused (422 GRN_INVALID).",
        side_effects="batches + GRN ledger rows; supplier's last price; maybe StockLow re-armed; outbox "
        "GoodsReceived; audit `purchasing.po.receive`.",
    ),
    operation_id="admin_purchase_order_receive",
    response_model=Envelope[ReceiptOut],
    responses=responses_for(*MOVE, E.GRN_INVALID, E.GRN_OVER_RECEIPT, E.IDEMPOTENCY_KEY_REUSED),
)
@require_permissions(Perm.PURCHASE_MANAGE, outlet_param="outlet_id")
async def receive(
    outlet_id: uuid.UUID,
    po_id: uuid.UUID,
    body: ReceiptIn,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=200)],
    request: Request,
    uow: Uow,
    access: AdminAccess,
) -> dict[str, Any]:
    """Receive goods."""
    service = ReceivingService(uow, request.state.container, access.principal)
    done = await service.receive(
        outlet_id=outlet_id,
        po_id=po_id,
        key=idempotency_key,
        body=body.model_dump(mode="json"),
        lines=[
            ReceiveLine(ln.po_line_id, ln.packs, ln.price_per_pack_paise, ln.expires_on, ln.supplier_batch_code)
            for ln in body.lines
        ],
        supplier_invoice_no=body.supplier_invoice_no,
        note=body.note,
    )
    out = ReceiptOut.of(done.receipt, done.lines, replayed=done.replayed)
    return ok(out.model_dump(mode="json"), message="Already received" if done.replayed else "Goods received")


@outlet_router.get(
    "/purchase-orders/{po_id}/receipts",
    tags=[TAG],
    summary="An order's goods receipts",
    description=describe(
        "Every delivery against the order, oldest first (totals; open one batch from the stock screen).",
        who=READER,
        permission=Perm.INVENTORY_READ,
        scope="outlet",
    ),
    operation_id="admin_purchase_order_receipts",
    response_model=Envelope[list[ReceiptOut]],
    responses=responses_for(*READ, E.NOT_FOUND),
)
@require_permissions(Perm.INVENTORY_READ, outlet_param="outlet_id")
async def list_receipts(
    outlet_id: uuid.UUID, po_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """An order's receipts."""
    rows = await _orders(request, uow, access).receipts(outlet_id, po_id)
    return ok([ReceiptOut.of(r).model_dump(mode="json") for r in rows])


# ================================================================ reorder suggestions
@outlet_router.get(
    "/inventory/reorder-suggestions",
    tags=[TAG],
    summary="What to reorder",
    description=describe(
        "Items whose USABLE available stock (on hand - expired - held) is below their reorder level, with what is "
        "already on order, the preferred supplier, its pack and last price, and the packs that would top the item "
        "back up to its target (rounded up): the par level (target_source PAR) or, with none set, twice the "
        "reorder level (HEURISTIC). Computed now: always current. The morning LowStockDigest lists the same rows.",
        who=READER,
        permission=Perm.INVENTORY_READ,
        scope="outlet",
        rules="At most `limit` (default 200, max 500). Without a preferred active supplier `packs` is null. An item "
        "whose target is already covered by what is on order is not listed (need > 0 only).",
    ),
    operation_id="admin_reorder_suggestions",
    response_model=Envelope[list[SuggestionOut]],
    responses=responses_for(*READ, E.VALIDATION_ERROR),
)
@require_permissions(Perm.INVENTORY_READ, outlet_param="outlet_id")
async def reorder_suggestions(
    outlet_id: uuid.UUID,
    uow: Uow,
    access: AdminAccess,
    limit: Annotated[int, Query(ge=1, le=500)] = 200,
) -> dict[str, Any]:
    """Reorder suggestions."""
    rows = await suggestions(uow.session, outlet_id, limit=limit)
    return ok([SuggestionOut.of(s).model_dump(mode="json") for s in rows])
