"""
PURPOSE:    Inventory admin endpoints (Phase 8a):
            - head office (`/inventory`): the ingredient catalogue and the variants' recipes;
            - an outlet (`/outlets/{outlet_id}/inventory`): its stock, one item with its open batches, the ledger, the
              reorder level and manual adjustments; 8b-2: wastage (record, list + totals) and transfers to / from
              other outlets (dispatch, list, one, receive, cancel); 8c-1: stock counts (open, list, one, count lines,
              submit, post, cancel); 8c-2: the par level (with the reorder level), the valuation report
              (`/outlets/{id}/inventory/valuation`) and the head-office summary (`/inventory/valuation`), both
              behind inventory:valuation_read (batch costs on the stock read too).
LAYER:      modules / inventory (HTTP)
DEPENDS ON: inventory (service, schemas), rbac.dependencies, api.docs
USED BY:    app.api.admin_app

RULE: the catalogue and recipes are shared by every outlet, so changing them needs `recipe:manage` held GLOBALLY
      (head office, like products); reading them needs `inventory:read` at any outlet. Stock routes are checked at the
      outlet's scope: another outlet's stock is out of reach.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, Query, Request, Response

from app.api.docs import describe
from app.common.ids import uuid7
from app.common.static_data.error_codes import ErrorCode as E
from app.common.static_data.inventory import CountStatus, WasteReason
from app.common.static_data.permissions_catalogue import Permission as Perm
from app.core.middleware.errors import responses_for
from app.core.responses import Envelope, ok
from app.core.uow import UnitOfWork
from app.modules.auth.dependencies import get_request_uow
from app.modules.inventory.counts import CountService
from app.modules.inventory.errors import TransferInvalidError
from app.modules.inventory.schemas import (
    AdjustIn,
    BatchOut,
    CountCancelIn,
    CountDetailOut,
    CountOpenIn,
    CountOut,
    CountRecordIn,
    CountVersionIn,
    ItemIn,
    ItemOut,
    ItemPatchIn,
    LedgerOut,
    OutletValuationOut,
    OutletValuationSummaryOut,
    RecipeIn,
    RecipeLineOut,
    RecipeOut,
    ReorderIn,
    StockDetailOut,
    StockOut,
    TransferCancelIn,
    TransferDetailOut,
    TransferIn,
    TransferOut,
    TransferReceiveIn,
    ValuationItemOut,
    ValuationTotalsOut,
    WastageIn,
    WastageListOut,
    WastageOut,
    WastageTotalOut,
)
from app.modules.inventory.service import InventoryService
from app.modules.inventory.transfers import TransferService
from app.modules.inventory.valuation_report import COSTING_METHOD, outlet_valuation, valuation_summary
from app.modules.inventory.wastage import WastageService
from app.modules.rbac.dependencies import AdminAccess, require_permissions

router = APIRouter(prefix="/inventory")
outlet_router = APIRouter(prefix="/outlets/{outlet_id}/inventory")
TAG = "Admin - Inventory"
AUTH = (E.UNAUTHORIZED, E.TOKEN_INVALID, E.TOKEN_EXPIRED, E.TOKEN_REVOKED, E.WRONG_AUDIENCE)
READ = (*AUTH, E.PERMISSION_DENIED, E.RATE_LIMITED)
WRITE = (*READ, E.VALIDATION_ERROR, E.NOT_FOUND)
HEAD_OFFICE = "Head office (admins; recipe:manage held globally)"
STAFF = "Inventory / outlet / kitchen managers of this outlet (or head office)"
Uow = Annotated[UnitOfWork, Depends(get_request_uow)]


def _service(request: Request, uow: UnitOfWork, access: AdminAccess) -> InventoryService:
    return InventoryService(uow, request.state.container, access.principal)


# ================================================================ items (head office)
@router.get(
    "/items",
    tags=[TAG],
    summary="Ingredients",
    description=describe(
        "The ingredient catalogue, by code. Quantities everywhere are whole base units (g, ml, pcs).",
        who="Anyone holding inventory:read at any outlet",
        permission=Perm.INVENTORY_READ,
        scope="any outlet",
        rules="`active_only` (default true); at most `limit` (default 200, max 500).",
    ),
    operation_id="admin_inventory_items_list",
    response_model=Envelope[list[ItemOut]],
    responses=responses_for(*READ, E.VALIDATION_ERROR),
)
@require_permissions(Perm.INVENTORY_READ, any_outlet=True)
async def list_items(
    request: Request,
    uow: Uow,
    access: AdminAccess,
    active_only: bool = True,
    limit: Annotated[int, Query(ge=1, le=500)] = 200,
) -> dict[str, Any]:
    """List ingredients."""
    rows = await _service(request, uow, access).items(active_only=active_only, limit=limit)
    return ok([ItemOut.of(i).model_dump(mode="json") for i in rows])


@router.post(
    "/items",
    status_code=201,
    tags=[TAG],
    summary="Add an ingredient",
    description=describe(
        "A new ingredient with its base unit (fixed for good) and deduction rule (FEFO for perishables, FIFO for "
        "dry goods).",
        who=HEAD_OFFICE,
        permission=Perm.RECIPE_MANAGE,
        scope="global",
        rules="`code` unique (409).",
        side_effects="audit `inventory.item.create`.",
    ),
    operation_id="admin_inventory_item_create",
    response_model=Envelope[ItemOut],
    responses=responses_for(*WRITE, E.CONFLICT),
)
@require_permissions(Perm.RECIPE_MANAGE)
async def create_item(body: ItemIn, request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """Add an ingredient."""
    item = await _service(request, uow, access).create_item(
        code=body.code, name=body.name, unit=body.unit, deduction_rule=body.deduction_rule
    )
    return ok(ItemOut.of(item).model_dump(mode="json"), message="Item created")


@router.patch(
    "/items/{item_id}",
    tags=[TAG],
    summary="Change an ingredient",
    description=describe(
        "Name, deduction rule, active. The unit cannot change. An inactive item cannot go into new recipes.",
        who=HEAD_OFFICE,
        permission=Perm.RECIPE_MANAGE,
        scope="global",
        rules="Optional `expected_version` (409 STALE_VERSION when it changed).",
        side_effects="audit `inventory.item.update`.",
    ),
    operation_id="admin_inventory_item_update",
    response_model=Envelope[ItemOut],
    responses=responses_for(*WRITE, E.STALE_VERSION),
)
@require_permissions(Perm.RECIPE_MANAGE)
async def update_item(
    item_id: uuid.UUID, body: ItemPatchIn, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Change an ingredient."""
    changes = body.model_dump(exclude_unset=True, exclude={"expected_version"})
    item = await _service(request, uow, access).update_item(
        item_id=item_id, changes=changes, expected_version=body.expected_version
    )
    return ok(ItemOut.of(item).model_dump(mode="json"))


# ================================================================ recipes (head office)
@router.get(
    "/recipes/{variant_id}",
    tags=[TAG],
    summary="A variant's recipe",
    description=describe(
        "What ONE unit of the variant uses. No lines = not tracked (always available), unless it is a combo whose "
        "components have recipes.",
        who="Anyone holding inventory:read at any outlet",
        permission=Perm.INVENTORY_READ,
        scope="any outlet",
    ),
    operation_id="admin_inventory_recipe_get",
    response_model=Envelope[RecipeOut],
    responses=responses_for(*READ, E.NOT_FOUND),
)
@require_permissions(Perm.INVENTORY_READ, any_outlet=True)
async def get_recipe(variant_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """A recipe."""
    rows = await _service(request, uow, access).recipe(variant_id)
    lines = [RecipeLineOut(item_id=i.id, code=i.code, name=i.name, unit=i.unit, qty=r.qty) for r, i in rows]
    return ok(RecipeOut(variant_id=variant_id, tracked=bool(lines), lines=lines).model_dump(mode="json"))


@router.put(
    "/recipes/{variant_id}",
    tags=[TAG],
    summary="Set a variant's recipe",
    description=describe(
        "Replaces the recipe (the BOM): base units of each ingredient per ONE unit sold. `lines: []` stops tracking "
        "the variant. Orders already taken keep what they hold.",
        who=HEAD_OFFICE,
        permission=Perm.RECIPE_MANAGE,
        scope="global",
        rules="Active ingredients only, each once (422 RECIPE_INVALID).",
        side_effects="audit `inventory.recipe.set`.",
    ),
    operation_id="admin_inventory_recipe_set",
    response_model=Envelope[RecipeOut],
    responses=responses_for(*WRITE, E.RECIPE_INVALID),
)
@require_permissions(Perm.RECIPE_MANAGE)
async def set_recipe(
    variant_id: uuid.UUID, body: RecipeIn, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Set a recipe."""
    service = _service(request, uow, access)
    await service.set_recipe(variant_id=variant_id, lines=[(ln.item_id, ln.qty) for ln in body.lines])
    rows = await service.recipe(variant_id)
    lines = [RecipeLineOut(item_id=i.id, code=i.code, name=i.name, unit=i.unit, qty=r.qty) for r, i in rows]
    return ok(RecipeOut(variant_id=variant_id, tracked=bool(lines), lines=lines).model_dump(mode="json"))


# ================================================================ outlet stock
@outlet_router.get(
    "/stock",
    tags=[TAG],
    summary="This outlet's stock",
    description=describe(
        "Every ingredient the outlet has stock rows for: on hand, held by open orders, available, reorder level.",
        who=STAFF,
        permission=Perm.INVENTORY_READ,
        scope="outlet",
        rules="`low_only`: only items below their reorder level. At most `limit` (default 200, max 500).",
    ),
    operation_id="admin_inventory_stock_list",
    response_model=Envelope[list[StockOut]],
    responses=responses_for(*READ, E.NOT_FOUND, E.VALIDATION_ERROR),
)
@require_permissions(Perm.INVENTORY_READ, outlet_param="outlet_id")
async def list_stock(
    outlet_id: uuid.UUID,
    request: Request,
    uow: Uow,
    access: AdminAccess,
    low_only: bool = False,
    limit: Annotated[int, Query(ge=1, le=500)] = 200,
) -> dict[str, Any]:
    """This outlet's stock."""
    rows = await _service(request, uow, access).stock(outlet_id, low_only=low_only, limit=limit)
    return ok([StockOut.of(s, i).model_dump(mode="json") for s, i in rows])


@outlet_router.get(
    "/stock/{item_id}",
    tags=[TAG],
    summary="One ingredient's stock and batches",
    description=describe(
        "The stock row and its open batches in FEFO order (use-by date, then receipt): what the next deduction "
        "takes first when the item's rule is FEFO.",
        who=STAFF,
        permission=Perm.INVENTORY_READ,
        scope="outlet",
        rules="Batch `cost_paise` / `value_paise` are shown only with `inventory:valuation_read` at this outlet "
        "(8c-2); otherwise null.",
    ),
    operation_id="admin_inventory_stock_get",
    response_model=Envelope[StockDetailOut],
    responses=responses_for(*READ, E.NOT_FOUND),
)
@require_permissions(Perm.INVENTORY_READ, outlet_param="outlet_id")
async def get_stock(
    outlet_id: uuid.UUID, item_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """One ingredient's stock."""
    stock, item, batches = await _service(request, uow, access).stock_item(outlet_id, item_id)
    costs = access.permissions.allows(Perm.INVENTORY_VALUATION_READ, str(outlet_id))  # 8c-2: costs are gated
    out = StockDetailOut(
        **StockOut.of(stock, item).model_dump(),
        deduction_rule=item.deduction_rule,
        batches=[BatchOut.of(b, costs=costs) for b in batches],
    )
    return ok(out.model_dump(mode="json"))


@outlet_router.put(
    "/stock/{item_id}/reorder-level",
    tags=[TAG],
    summary="Set the reorder level and the par level",
    description=describe(
        "Below the reorder level (AVAILABLE quantity) the outlet is low on the item: one StockLow event per crossing "
        "(not per sale); it re-arms once stock is back at or above it. The par level (8c-2) is what a reorder tops "
        "the item up to (reorder suggestions, the morning digest); without one, suggestions use 2 x the reorder "
        "level (target_source HEURISTIC).",
        who=STAFF,
        permission=Perm.INVENTORY_ADJUST,
        scope="outlet",
        rules="Optimistic: without a lock; a quantity change that won meanwhile is retried. `expected_version` "
        "already stale -> 409 STALE_VERSION. `par_level` omitted = kept, null = cleared; it must be >= the reorder "
        "level after the change, whichever moves (422 PAR_BELOW_REORDER).",
        side_effects="audit `inventory.stock.reorder_level`; maybe outbox StockLow.",
    ),
    operation_id="admin_inventory_reorder_level",
    response_model=Envelope[StockOut],
    responses=responses_for(*WRITE, E.STALE_VERSION, E.PAR_BELOW_REORDER),
)
@require_permissions(Perm.INVENTORY_ADJUST, outlet_param="outlet_id")
async def reorder_level(
    outlet_id: uuid.UUID, item_id: uuid.UUID, body: ReorderIn, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Set the reorder level and the par level."""
    service = _service(request, uow, access)
    stock = await service.set_reorder_level(
        outlet_id=outlet_id,
        item_id=item_id,
        reorder_level=body.reorder_level,
        expected_version=body.expected_version,
        par_level=body.par_level,
        set_par="par_level" in body.model_fields_set,
    )
    return ok(StockOut.of(stock, await service.item(item_id)).model_dump(mode="json"))


@outlet_router.post(
    "/stock/{item_id}/adjustments",
    tags=[TAG],
    summary="Adjust stock",
    description=describe(
        "A manual correction with a reason. `delta > 0`: a new batch (opening stock the first time; optional "
        "`expires_on`). `delta < 0`: taken from the batches by the item's rule (FEFO / FIFO). Goods in come from "
        "purchase-order receipts (8b-1); wastage and transfers have their own routes (8b-2).",
        who=STAFF,
        permission=Perm.INVENTORY_ADJUST,
        scope="outlet",
        rules="Never below what open orders hold (409 STOCK_BELOW_RESERVED).",
        side_effects="audit `inventory.stock.adjust`; ledger rows (OPENING / ADJUST_IN / ADJUST_OUT); maybe StockLow.",
    ),
    operation_id="admin_inventory_adjust",
    response_model=Envelope[StockOut],
    responses=responses_for(*WRITE, E.STOCK_BELOW_RESERVED),
)
@require_permissions(Perm.INVENTORY_ADJUST, outlet_param="outlet_id")
async def adjust(
    outlet_id: uuid.UUID, item_id: uuid.UUID, body: AdjustIn, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Adjust stock."""
    service = _service(request, uow, access)
    stock = await service.adjust(
        outlet_id=outlet_id, item_id=item_id, delta=body.delta, reason=body.reason, expires_on=body.expires_on
    )
    return ok(StockOut.of(stock, await service.item(item_id)).model_dump(mode="json"), message="Stock adjusted")


@outlet_router.get(
    "/stock/{item_id}/ledger",
    tags=[TAG],
    summary="An ingredient's stock ledger",
    description=describe(
        "Every movement of the item at this outlet, newest first: holds, releases, consumption per batch, "
        "adjustments, each with the on-hand / reserved after it. Append-only. Keyset paging with `before` (an id).",
        who=STAFF,
        permission=Perm.INVENTORY_READ,
        scope="outlet",
    ),
    operation_id="admin_inventory_ledger",
    response_model=Envelope[list[LedgerOut]],
    responses=responses_for(*READ, E.VALIDATION_ERROR),
)
@require_permissions(Perm.INVENTORY_READ, outlet_param="outlet_id")
async def ledger(
    outlet_id: uuid.UUID,
    item_id: uuid.UUID,
    request: Request,
    uow: Uow,
    access: AdminAccess,
    before: uuid.UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> dict[str, Any]:
    """The ledger."""
    rows = await _service(request, uow, access).ledger(outlet_id, item_id, before=before, limit=limit)
    return ok([LedgerOut.of(r).model_dump(mode="json") for r in rows])


# ================================================================ 8b-2: wastage
@outlet_router.post(
    "/stock/{item_id}/wastage",
    status_code=201,
    tags=[TAG],
    summary="Record wastage",
    description=describe(
        "Stock thrown away, with a reason: taken by the item's rule (FEFO / FIFO), or from ONE named batch (the "
        "expired one). Valued at batch cost.",
        who="Kitchen / inventory managers of this outlet (or head office)",
        permission=Perm.INVENTORY_WASTAGE,
        scope="outlet",
        rules="Never below what open orders hold (409 STOCK_BELOW_RESERVED). A named batch must be this item's here "
        "and hold the quantity; TRANSIT_LOSS is recorded by a short transfer receipt only (422 WASTAGE_INVALID).",
        side_effects="WASTAGE ledger rows; maybe StockLow; outbox WastageRecorded; audit `inventory.wastage`.",
    ),
    operation_id="admin_inventory_wastage_record",
    response_model=Envelope[WastageOut],
    responses=responses_for(*WRITE, E.STOCK_BELOW_RESERVED, E.WASTAGE_INVALID),
)
@require_permissions(Perm.INVENTORY_WASTAGE, outlet_param="outlet_id")
async def record_wastage(
    outlet_id: uuid.UUID, item_id: uuid.UUID, body: WastageIn, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Record wastage."""
    service = WastageService(uow, request.state.container, access.principal)
    entry = await service.record(
        outlet_id=outlet_id, item_id=item_id, qty=body.qty, reason=body.reason, note=body.note, batch_id=body.batch_id
    )
    item = await _service(request, uow, access).item(item_id)
    return ok(WastageOut.of(entry, item).model_dump(mode="json"), message="Wastage recorded")


@outlet_router.get(
    "/wastage",
    tags=[TAG],
    summary="This outlet's wastage",
    description=describe(
        "Wastage entries newest first (keyset paging with `before`), with the value per reason over the same filter. "
        "Includes TRANSIT_LOSS charged to this outlet by its short transfers.",
        who=STAFF,
        permission=Perm.INVENTORY_READ,
        scope="outlet",
        rules="Filters: `reason`, `since` (ISO time). At most `limit` (default 100, max 500).",
    ),
    operation_id="admin_inventory_wastage_list",
    response_model=Envelope[WastageListOut],
    responses=responses_for(*READ, E.VALIDATION_ERROR),
)
@require_permissions(Perm.INVENTORY_READ, outlet_param="outlet_id")
async def list_wastage(
    outlet_id: uuid.UUID,
    request: Request,
    uow: Uow,
    access: AdminAccess,
    reason: WasteReason | None = None,
    since: datetime | None = None,
    before: uuid.UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> dict[str, Any]:
    """Wastage."""
    service = WastageService(uow, request.state.container, access.principal)
    rows = await service.entries(outlet_id, reason=reason, since=since, before=before, limit=limit)
    totals = await service.totals(outlet_id, reason=reason, since=since)
    out = WastageListOut(
        totals=[WastageTotalOut(reason=t.reason, value_paise=t.value_paise, entries=t.entries) for t in totals],
        entries=[WastageOut.of(e, i) for e, i in rows],
    )
    return ok(out.model_dump(mode="json"))


# ================================================================ 8b-2: transfers
def _transfers(request: Request, uow: UnitOfWork, access: AdminAccess) -> TransferService:
    return TransferService(uow, request.state.container, access.principal)


async def _transfer_detail(
    service: TransferService, outlet_id: uuid.UUID, transfer_id: uuid.UUID, *, replayed: bool = False
) -> dict[str, Any]:
    t, lines, portions = await service.transfer(outlet_id, transfer_id)
    return TransferDetailOut.build(t, lines, portions, replayed=replayed).model_dump(mode="json")


@outlet_router.post(
    "/transfers",
    status_code=201,
    tags=[TAG],
    summary="Send stock to another outlet",
    description=describe(
        "Dispatches ingredients from THIS outlet: they leave its stock now (by each item's rule) and are IN_TRANSIT "
        "until the other outlet receives them. Each source batch's use-by date, arrival and cost share go with them.",
        who="Inventory managers of this outlet (or head office)",
        permission=Perm.INVENTORY_TRANSFER,
        scope="outlet (the source)",
        rules="**Idempotency-Key header is required** (8-80 chars `A-Z a-z 0-9 _ -`): the same key + body answers the "
        "same transfer (`replayed: true`); another body -> 409 IDEMPOTENCY_KEY_REUSED. Another, existing outlet; "
        "active ingredients once each (422 TRANSFER_INVALID); never below what open orders hold here (409 "
        "STOCK_BELOW_RESERVED).",
        side_effects="TRANSFER_OUT ledger rows; maybe StockLow; outbox TransferDispatched; audit "
        "`inventory.transfer.dispatch`.",
    ),
    operation_id="admin_inventory_transfer_dispatch",
    response_model=Envelope[TransferDetailOut],
    responses=responses_for(*WRITE, E.TRANSFER_INVALID, E.STOCK_BELOW_RESERVED, E.IDEMPOTENCY_KEY_REUSED),
)
@require_permissions(Perm.INVENTORY_TRANSFER, outlet_param="outlet_id")
async def dispatch_transfer(
    outlet_id: uuid.UUID,
    body: TransferIn,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=200)],
    request: Request,
    uow: Uow,
    access: AdminAccess,
) -> dict[str, Any]:
    """Dispatch a transfer."""
    service = _transfers(request, uow, access)
    done = await service.dispatch(
        from_outlet=outlet_id,
        to_outlet=body.to_outlet_id,
        lines=[(ln.item_id, ln.qty) for ln in body.lines],
        note=body.note,
        key=idempotency_key,
        body=body.model_dump(mode="json"),
    )
    data = await _transfer_detail(service, outlet_id, done.transfer.id, replayed=done.replayed)
    return ok(data, message="Already sent" if done.replayed else "Sent")


@outlet_router.get(
    "/transfers",
    tags=[TAG],
    summary="This outlet's transfers",
    description=describe(
        "Transfers sent from (`direction=out`) or to (`in`) this outlet, or both (default), newest first; keyset "
        "paging with `before`.",
        who=STAFF,
        permission=Perm.INVENTORY_READ,
        scope="outlet",
        rules="At most `limit` (default 50, max 200).",
    ),
    operation_id="admin_inventory_transfers_list",
    response_model=Envelope[list[TransferOut]],
    responses=responses_for(*READ, E.VALIDATION_ERROR),
)
@require_permissions(Perm.INVENTORY_READ, outlet_param="outlet_id")
async def list_transfers(
    outlet_id: uuid.UUID,
    request: Request,
    uow: Uow,
    access: AdminAccess,
    direction: Annotated[str, Query(pattern="^(in|out|all)$")] = "all",
    before: uuid.UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> dict[str, Any]:
    """Transfers."""
    rows = await _transfers(request, uow, access).transfers(outlet_id, direction=direction, before=before, limit=limit)
    return ok([TransferOut.of(t).model_dump(mode="json") for t in rows])


@outlet_router.get(
    "/transfers/{transfer_id}",
    tags=[TAG],
    summary="A transfer",
    description=describe(
        "The transfer with its lines and, per line, the source batches it came from (use-by date, cost share) and, "
        "once received, the destination batches they became.",
        who=STAFF,
        permission=Perm.INVENTORY_READ,
        scope="outlet (either end)",
    ),
    operation_id="admin_inventory_transfer_get",
    response_model=Envelope[TransferDetailOut],
    responses=responses_for(*READ, E.NOT_FOUND),
)
@require_permissions(Perm.INVENTORY_READ, outlet_param="outlet_id")
async def get_transfer(
    outlet_id: uuid.UUID, transfer_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """A transfer."""
    return ok(await _transfer_detail(_transfers(request, uow, access), outlet_id, transfer_id))


@outlet_router.post(
    "/transfers/{transfer_id}/receive",
    tags=[TAG],
    summary="Receive a transfer",
    description=describe(
        "At the DESTINATION: IN_TRANSIT -> RECEIVED. What arrived becomes new batches here, keeping each source "
        "batch's use-by date, arrival time and cost share. List only items that arrived short (`lines`); the rest "
        "arrived in full. A shortfall is recorded as TRANSIT_LOSS wastage of the SOURCE, valued at cost.",
        who="Inventory managers of the destination (or head office)",
        permission=Perm.INVENTORY_TRANSFER,
        scope="outlet (the destination)",
        rules="`version` (409 STALE_VERSION); not IN_TRANSIT -> 409 INVALID_STATE_TRANSITION; items on the transfer "
        "only, 0 up to what was sent (422 TRANSFER_INVALID).",
        side_effects="TRANSFER_IN ledger rows; maybe StockLow re-armed; outbox TransferReceived (+ WastageRecorded per "
        "short line); audit `inventory.transfer.receive`.",
    ),
    operation_id="admin_inventory_transfer_receive",
    response_model=Envelope[TransferDetailOut],
    responses=responses_for(*WRITE, E.STALE_VERSION, E.INVALID_STATE_TRANSITION, E.TRANSFER_INVALID),
)
@require_permissions(Perm.INVENTORY_TRANSFER, outlet_param="outlet_id")
async def receive_transfer(
    outlet_id: uuid.UUID,
    transfer_id: uuid.UUID,
    body: TransferReceiveIn,
    request: Request,
    uow: Uow,
    access: AdminAccess,
) -> dict[str, Any]:
    """Receive a transfer."""
    service = _transfers(request, uow, access)
    received = {ln.item_id: ln.qty_received for ln in body.lines}
    if len(received) != len(body.lines):
        raise TransferInvalidError("An item appears twice in `lines`.")
    await service.receive(outlet_id=outlet_id, transfer_id=transfer_id, version=body.version, received=received)
    return ok(await _transfer_detail(service, outlet_id, transfer_id), message="Received")


@outlet_router.post(
    "/transfers/{transfer_id}/cancel",
    tags=[TAG],
    summary="Cancel a transfer in transit",
    description=describe(
        "At the SOURCE, while IN_TRANSIT: everything goes back into the batches it came from (their use-by dates and "
        "costs unchanged).",
        who="Inventory managers of the source (or head office)",
        permission=Perm.INVENTORY_TRANSFER,
        scope="outlet (the source)",
        rules="`version`; `reason` required; not IN_TRANSIT (already received) -> 409 INVALID_STATE_TRANSITION.",
        side_effects="TRANSFER_IN ledger rows; maybe StockLow re-armed; outbox TransferCancelled; audit "
        "`inventory.transfer.cancel`.",
    ),
    operation_id="admin_inventory_transfer_cancel",
    response_model=Envelope[TransferDetailOut],
    responses=responses_for(*WRITE, E.STALE_VERSION, E.INVALID_STATE_TRANSITION),
)
@require_permissions(Perm.INVENTORY_TRANSFER, outlet_param="outlet_id")
async def cancel_transfer(
    outlet_id: uuid.UUID,
    transfer_id: uuid.UUID,
    body: TransferCancelIn,
    request: Request,
    uow: Uow,
    access: AdminAccess,
) -> dict[str, Any]:
    """Cancel a transfer."""
    service = _transfers(request, uow, access)
    await service.cancel(outlet_id=outlet_id, transfer_id=transfer_id, version=body.version, reason=body.reason)
    return ok(await _transfer_detail(service, outlet_id, transfer_id), message="Cancelled")


# ================================================================ 8c-1: stock counts
COUNT_WHO = "Inventory / outlet managers of this outlet (or head office)"


def _counts(request: Request, uow: UnitOfWork, access: AdminAccess) -> CountService:
    return CountService(uow, request.state.container, access.principal)


async def _count_detail(service: CountService, outlet_id: uuid.UUID, count_id: uuid.UUID) -> dict[str, Any]:
    c, lines = await service.count(outlet_id, count_id)
    return CountDetailOut.build(c, lines).model_dump(mode="json")


@outlet_router.post(
    "/counts",
    status_code=201,
    tags=[TAG],
    summary="Start a stock count",
    description=describe(
        "Opens a physical count: FULL (omit `item_ids`: every active item this outlet holds stock of) or a cycle "
        "count of chosen items. The kitchen keeps working: nothing is frozen.",
        who=COUNT_WHO,
        permission=Perm.INVENTORY_ADJUST,
        scope="outlet",
        rules="One count open or waiting for review per outlet (409 COUNT_ALREADY_OPEN). At most 500 lines; active "
        "ingredients once each (422 COUNT_INVALID).",
        side_effects="audit `inventory.count.open`.",
    ),
    operation_id="admin_inventory_count_open",
    response_model=Envelope[CountDetailOut],
    responses=responses_for(*WRITE, E.COUNT_INVALID, E.COUNT_ALREADY_OPEN),
)
@require_permissions(Perm.INVENTORY_ADJUST, outlet_param="outlet_id")
async def open_count(
    outlet_id: uuid.UUID, body: CountOpenIn, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Open a count."""
    service = _counts(request, uow, access)
    count = await service.open(count_id=uuid7(), outlet_id=outlet_id, item_ids=body.item_ids, note=body.note)
    return ok(await _count_detail(service, outlet_id, count.id), message="Count started")


@outlet_router.get(
    "/counts",
    tags=[TAG],
    summary="This outlet's stock counts",
    description=describe(
        "Counts newest first (keyset paging with `before`), optionally of one `status`.",
        who=STAFF,
        permission=Perm.INVENTORY_READ,
        scope="outlet",
        rules="At most `limit` (default 50, max 200).",
    ),
    operation_id="admin_inventory_counts_list",
    response_model=Envelope[list[CountOut]],
    responses=responses_for(*READ, E.VALIDATION_ERROR),
)
@require_permissions(Perm.INVENTORY_READ, outlet_param="outlet_id")
async def list_counts(
    outlet_id: uuid.UUID,
    request: Request,
    uow: Uow,
    access: AdminAccess,
    status: CountStatus | None = None,
    before: uuid.UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> dict[str, Any]:
    """Counts."""
    rows = await _counts(request, uow, access).counts(outlet_id, status=status, before=before, limit=limit)
    return ok([CountOut.of(c).model_dump(mode="json") for c in rows])


@outlet_router.get(
    "/counts/{count_id}",
    tags=[TAG],
    summary="A stock count",
    description=describe(
        "The count with its lines. While OPEN the count is BLIND: `system_qty` and `variance_qty` are null, so "
        "counters write down what they see, not what the system expects. From SUBMITTED on, each line shows the "
        "system quantity at the moment it was counted and the variance; once POSTED, what was applied and its value.",
        who=STAFF,
        permission=Perm.INVENTORY_READ,
        scope="outlet",
    ),
    operation_id="admin_inventory_count_get",
    response_model=Envelope[CountDetailOut],
    responses=responses_for(*READ, E.NOT_FOUND),
)
@require_permissions(Perm.INVENTORY_READ, outlet_param="outlet_id")
async def get_count(
    outlet_id: uuid.UUID, count_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """A count."""
    return ok(await _count_detail(_counts(request, uow, access), outlet_id, count_id))


@outlet_router.put(
    "/counts/{count_id}/lines",
    tags=[TAG],
    summary="Record counted quantities",
    description=describe(
        "What is physically there, for some or all lines (several people can count at once; a recount overwrites). "
        "Each line keeps the system quantity of THIS moment: posting applies counted - system to today's stock, so "
        "orders cooked after the line was counted are not lost.",
        who=COUNT_WHO,
        permission=Perm.INVENTORY_ADJUST,
        scope="outlet",
        rules="Only while OPEN (409 INVALID_STATE_TRANSITION); items on this count, each once (422 COUNT_INVALID).",
        side_effects="audit `inventory.count.record`.",
    ),
    operation_id="admin_inventory_count_record",
    response_model=Envelope[CountDetailOut],
    responses=responses_for(*WRITE, E.COUNT_INVALID, E.INVALID_STATE_TRANSITION),
)
@require_permissions(Perm.INVENTORY_ADJUST, outlet_param="outlet_id")
async def record_count(
    outlet_id: uuid.UUID, count_id: uuid.UUID, body: CountRecordIn, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Record counted quantities."""
    service = _counts(request, uow, access)
    counted = {ln.item_id: ln.counted_qty for ln in body.lines}
    await service.record(outlet_id=outlet_id, count_id=count_id, counted=counted)
    return ok(await _count_detail(service, outlet_id, count_id), message="Counted")


@outlet_router.post(
    "/counts/{count_id}/submit",
    tags=[TAG],
    summary="Submit a count for review",
    description=describe(
        "OPEN -> SUBMITTED: the lines are fixed and their variances shown to the reviewer.",
        who=COUNT_WHO,
        permission=Perm.INVENTORY_ADJUST,
        scope="outlet",
        rules="`version` (409 STALE_VERSION); every line counted (422 COUNT_INVALID); not OPEN -> 409 "
        "INVALID_STATE_TRANSITION.",
        side_effects="audit `inventory.count.submit`.",
    ),
    operation_id="admin_inventory_count_submit",
    response_model=Envelope[CountDetailOut],
    responses=responses_for(*WRITE, E.STALE_VERSION, E.INVALID_STATE_TRANSITION, E.COUNT_INVALID),
)
@require_permissions(Perm.INVENTORY_ADJUST, outlet_param="outlet_id")
async def submit_count(
    outlet_id: uuid.UUID, count_id: uuid.UUID, body: CountVersionIn, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Submit a count."""
    service = _counts(request, uow, access)
    await service.submit(outlet_id=outlet_id, count_id=count_id, version=body.version)
    return ok(await _count_detail(service, outlet_id, count_id), message="Submitted")


@outlet_router.post(
    "/counts/{count_id}/post",
    tags=[TAG],
    summary="Post a count to stock",
    description=describe(
        "SUBMITTED -> POSTED: each line's variance (counted - system when counted) is applied to today's stock. "
        "Found stock is a new COUNT batch costed at the newest shelf cost; missing stock is taken by the item's rule "
        "(FEFO / FIFO) and valued at batch cost.",
        who=COUNT_WHO,
        permission=Perm.INVENTORY_ADJUST,
        scope="outlet",
        rules="`version`; never below what open orders hold (409 STOCK_BELOW_RESERVED, naming the items). **Four "
        "eyes:** if losses + gains at cost exceed the review limit (INVENTORY_COUNT_REVIEW_PAISE, default Rs 2,000) "
        "or a difference has no known cost, the poster must not have opened, counted or submitted it (403 "
        "COUNT_SELF_APPROVAL).",
        side_effects="COUNT_IN / COUNT_OUT ledger rows; maybe StockLow; outbox StockCounted; audit "
        "`inventory.count.post`.",
    ),
    operation_id="admin_inventory_count_post",
    response_model=Envelope[CountDetailOut],
    responses=responses_for(
        *WRITE, E.STALE_VERSION, E.INVALID_STATE_TRANSITION, E.STOCK_BELOW_RESERVED, E.COUNT_SELF_APPROVAL
    ),
)
@require_permissions(Perm.INVENTORY_ADJUST, outlet_param="outlet_id")
async def post_count(
    outlet_id: uuid.UUID, count_id: uuid.UUID, body: CountVersionIn, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Post a count."""
    service = _counts(request, uow, access)
    await service.post(outlet_id=outlet_id, count_id=count_id, version=body.version)
    return ok(await _count_detail(service, outlet_id, count_id), message="Posted")


@outlet_router.post(
    "/counts/{count_id}/cancel",
    tags=[TAG],
    summary="Cancel a count",
    description=describe(
        "OPEN or SUBMITTED -> CANCELLED. Nothing was applied yet, so stock is unchanged; a new count can start.",
        who=COUNT_WHO,
        permission=Perm.INVENTORY_ADJUST,
        scope="outlet",
        rules="`version`; `reason` required; POSTED -> 409 INVALID_STATE_TRANSITION.",
        side_effects="audit `inventory.count.cancel`.",
    ),
    operation_id="admin_inventory_count_cancel",
    response_model=Envelope[CountDetailOut],
    responses=responses_for(*WRITE, E.STALE_VERSION, E.INVALID_STATE_TRANSITION),
)
@require_permissions(Perm.INVENTORY_ADJUST, outlet_param="outlet_id")
async def cancel_count(
    outlet_id: uuid.UUID, count_id: uuid.UUID, body: CountCancelIn, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Cancel a count."""
    service = _counts(request, uow, access)
    await service.cancel(outlet_id=outlet_id, count_id=count_id, version=body.version, reason=body.reason)
    return ok(await _count_detail(service, outlet_id, count_id), message="Cancelled")


# ================================================================ 8c-2: valuation (ADR 0037)
VALUERS = "Accountants, inventory managers, outlet managers of this outlet, head office"


@outlet_router.get(
    "/valuation",
    tags=[TAG],
    summary="What this outlet's stock is worth",
    description=describe(
        "Per item, costing method BATCH_COST: usable (unexpired) costed quantity and value, uncosted quantity, "
        "EXPIRED quantity and value reported separately (not a usable asset), and unbatched_qty (on hand minus the "
        "batches: expected 0). Each batch is valued once (remaining x cost / received, half up), so items sum to "
        "the totals exactly. `totals` cover EVERY item of the outlet, not just the page.",
        who=VALUERS,
        permission=Perm.INVENTORY_VALUATION_READ,
        scope="outlet",
        rules="Keyset by item code: pass `next_after` as `after`. At most `limit` (default 100, max 500). Pages are "
        "not a point-in-time snapshot: each reads committed data when it runs. inventory:read does not grant this.",
        side_effects="none; `Cache-Control: no-store`.",
    ),
    operation_id="admin_inventory_valuation",
    response_model=Envelope[OutletValuationOut],
    responses=responses_for(*READ, E.NOT_FOUND, E.VALIDATION_ERROR),
)
@require_permissions(Perm.INVENTORY_VALUATION_READ, outlet_param="outlet_id")
async def outlet_valuation_report(
    outlet_id: uuid.UUID,
    request: Request,
    response: Response,
    uow: Uow,
    access: AdminAccess,
    after: Annotated[str | None, Query(max_length=32)] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> dict[str, Any]:
    """Outlet valuation."""
    response.headers["Cache-Control"] = "no-store"
    await _service(request, uow, access).outlet(outlet_id)
    page = await outlet_valuation(uow.session, outlet_id, after=after, limit=limit)
    out = OutletValuationOut(
        outlet_id=outlet_id,
        costing_method=COSTING_METHOD,
        totals=ValuationTotalsOut(**page.totals),
        items=[ValuationItemOut(**i) for i in page.items],
        next_after=page.next_after,
    )
    return ok(out.model_dump(mode="json"))


@router.get(
    "/valuation",
    tags=[TAG],
    summary="Stock value per outlet (head office)",
    description=describe(
        "Per-outlet totals only (no items), BATCH_COST: usable value, expired value, items with uncosted or expired "
        "stock. Only outlets where the caller holds inventory:valuation_read are listed; another outlet is simply "
        "absent (never an error).",
        who="Anyone holding inventory:valuation_read at any outlet",
        permission=Perm.INVENTORY_VALUATION_READ,
        scope="any outlet (rows filtered to the caller's)",
        rules="Keyset by outlet code: pass `meta.next_after` as `after`. At most `limit` (default 50, max 200).",
        side_effects="none; `Cache-Control: no-store`.",
    ),
    operation_id="admin_inventory_valuation_summary",
    response_model=Envelope[list[OutletValuationSummaryOut]],
    responses=responses_for(*READ, E.VALIDATION_ERROR),
)
@require_permissions(Perm.INVENTORY_VALUATION_READ, any_outlet=True)
async def valuation_by_outlet(
    response: Response,
    uow: Uow,
    access: AdminAccess,
    after: Annotated[str | None, Query(max_length=16)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> dict[str, Any]:
    """Valuation per outlet."""
    response.headers["Cache-Control"] = "no-store"
    scope = access.permissions.outlet_scope(Perm.INVENTORY_VALUATION_READ)
    rows, next_after = await valuation_summary(uow.session, scope, after=after, limit=limit)
    data = [OutletValuationSummaryOut(**r).model_dump(mode="json") for r in rows]
    return ok(data, meta={"next_after": next_after})
