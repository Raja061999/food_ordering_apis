"""
PURPOSE:    Kitchen admin endpoints (7a): the ticket queue and a chef's claim / start / done; void, reprint, priority;
            assign / revoke a chef (Commands, undoable) and the command history; chef profiles; stations; station
            routing of categories and products.
LAYER:      modules / kitchen (HTTP)
DEPENDS ON: kitchen (service, commands, schemas), rbac.dependencies, api.docs
USED BY:    app.api.admin_app

RULE: every outlet route is checked at the outlet's scope (`outlet_param="outlet_id"`): a chef of outlet A cannot
      see or touch outlet B's tickets, and an id from another outlet is "not found" (404).
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request, WebSocket

from app.api.docs import describe
from app.common.static_data.error_codes import ErrorCode as E
from app.common.static_data.kitchen import KotStatus
from app.common.static_data.permissions_catalogue import Permission as Perm
from app.core.middleware.errors import responses_for
from app.core.responses import Envelope, ok
from app.core.uow import UnitOfWork
from app.live.session import serve_live
from app.modules.auth.dependencies import get_request_uow
from app.modules.kitchen.commands import AssignChef, KitchenCommandService, RevokeChef
from app.modules.kitchen.live import KitchenFeed
from app.modules.kitchen.models import Kot
from app.modules.kitchen.schemas import (
    AssignIn,
    AvailabilityIn,
    AvailabilityOut,
    ChefIn,
    ChefOut,
    ChefPatch,
    CommandOut,
    KotActionIn,
    KotOut,
    KotPriorityIn,
    KotVoidIn,
    RoutingIn,
    RoutingOut,
    StationIn,
    StationLoadOut,
    StationOut,
    StationPatch,
)
from app.modules.kitchen.service import KitchenService
from app.modules.rbac.dependencies import AdminAccess, require_permissions

router = APIRouter(prefix="/outlets/{outlet_id}/kitchen")
routing_router = APIRouter(prefix="/kitchen/routing")
TAG = "Admin - Kitchen"
AUTH = (E.UNAUTHORIZED, E.TOKEN_INVALID, E.TOKEN_EXPIRED, E.TOKEN_REVOKED, E.WRONG_AUDIENCE)
READ = (*AUTH, E.PERMISSION_DENIED, E.RATE_LIMITED)
WRITE = (*READ, E.VALIDATION_ERROR, E.NOT_FOUND, E.STALE_VERSION)
TICKET = (*WRITE, E.INVALID_STATE_TRANSITION, E.ORDER_BUSY)
CHEFS = "Chefs and kitchen managers of this outlet (or head office)"
MANAGERS = "Kitchen / outlet managers of this outlet (or head office)"
Uow = Annotated[UnitOfWork, Depends(get_request_uow)]


def _service(request: Request, uow: UnitOfWork, access: AdminAccess) -> KitchenService:
    return KitchenService(uow, request.state.container, access.principal, access.permissions)


async def _kot_out(service: KitchenService, kot: Kot) -> dict[str, Any]:
    items = await service.items_of([kot.id])
    return KotOut.of(kot, items[kot.id]).model_dump(mode="json")


# ================================================================ tickets
@router.get(
    "/kots",
    tags=[TAG],
    summary="Kitchen queue",
    description=describe(
        "Tickets of this outlet, highest priority then oldest first, with their lines. Default: the open ones "
        "(QUEUED + IN_PROGRESS).",
        who=CHEFS,
        permission=Perm.KOT_READ,
        scope="outlet",
        rules="`status` repeatable (QUEUED / IN_PROGRESS / DONE / VOID); `station` filters one station code; at "
        "most KITCHEN_QUEUE_LIMIT tickets.",
    ),
    operation_id="admin_kitchen_kots_list",
    response_model=Envelope[list[KotOut]],
    responses=responses_for(*READ, E.VALIDATION_ERROR),
)
@require_permissions(Perm.KOT_READ, outlet_param="outlet_id")
async def list_kots(
    outlet_id: uuid.UUID,
    request: Request,
    uow: Uow,
    access: AdminAccess,
    status: Annotated[list[KotStatus] | None, Query()] = None,
    station: Annotated[str | None, Query(max_length=16)] = None,
) -> dict[str, Any]:
    """Kitchen queue."""
    service = _service(request, uow, access)
    kots = await service.queue(outlet_id, statuses=status, station=station)
    items = await service.items_of([k.id for k in kots])
    return ok([KotOut.of(k, items[k.id]).model_dump(mode="json") for k in kots])


@router.get(
    "/kots/{kot_id}",
    tags=[TAG],
    summary="One ticket",
    description=describe("A ticket with its lines.", who=CHEFS, permission=Perm.KOT_READ, scope="outlet"),
    operation_id="admin_kitchen_kots_get",
    response_model=Envelope[KotOut],
    responses=responses_for(*READ, E.NOT_FOUND),
)
@require_permissions(Perm.KOT_READ, outlet_param="outlet_id")
async def get_kot(outlet_id: uuid.UUID, kot_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess) -> Any:
    """One ticket."""
    service = _service(request, uow, access)
    return ok(await _kot_out(service, await service.get(outlet_id, kot_id)))


@router.post(
    "/kots/claim",
    tags=[TAG],
    summary="Claim the next ticket",
    description=describe(
        "Gives the calling chef the next QUEUED, unassigned ticket of their stations (skills; MAIN always), "
        "highest priority then oldest. `data` is null when nothing is waiting.",
        who="A chef of this outlet, on shift",
        permission=Perm.KOT_UPDATE,
        scope="outlet",
        rules="Two chefs claiming at the same moment never get the same ticket (FOR UPDATE SKIP LOCKED); 403 "
        "CHEF_PROFILE_REQUIRED without a chef profile here, 409 CHEF_NOT_ON_SHIFT off shift.",
        side_effects="audit `kot.claim`; outbox KotAssigned on foodapp.kot.events.v1.",
    ),
    operation_id="admin_kitchen_kots_claim",
    response_model=Envelope[KotOut | None],
    responses=responses_for(*READ, E.CHEF_PROFILE_REQUIRED, E.CHEF_NOT_ON_SHIFT),
)
@require_permissions(Perm.KOT_UPDATE, outlet_param="outlet_id")
async def claim(outlet_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """Claim the next ticket."""
    service = _service(request, uow, access)
    kot = await service.claim(outlet_id=outlet_id)
    if kot is None:
        return ok(None, message="No ticket waiting")
    return ok(await _kot_out(service, kot), message="Ticket claimed")


@router.post(
    "/kots/{kot_id}/start",
    tags=[TAG],
    summary="Start cooking a ticket",
    description=describe(
        "QUEUED -> IN_PROGRESS. The first started ticket moves its order CONFIRMED -> PREPARING.",
        who=CHEFS,
        permission=Perm.KOT_UPDATE,
        scope="outlet",
        rules="Your own ticket, or an unassigned one (it becomes yours); someone else's -> 409 KOT_ASSIGNED_TO_OTHER "
        "unless you hold `kitchen:manage` here. A station at its capacity -> 409 STATION_AT_CAPACITY (kitchen "
        "managers may still start). Optional `expected_version` (409 STALE_VERSION).",
        side_effects="audit `kot.start`; outbox KotStarted (+ OrderStatusChanged when the order moves).",
    ),
    operation_id="admin_kitchen_kots_start",
    response_model=Envelope[KotOut],
    responses=responses_for(*TICKET, E.KOT_ASSIGNED_TO_OTHER, E.CHEF_PROFILE_REQUIRED, E.STATION_AT_CAPACITY),
)
@require_permissions(Perm.KOT_UPDATE, outlet_param="outlet_id")
async def start(
    outlet_id: uuid.UUID, kot_id: uuid.UUID, body: KotActionIn, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Start a ticket."""
    service = _service(request, uow, access)
    kot = await service.start(outlet_id=outlet_id, kot_id=kot_id, expected_version=body.expected_version)
    return ok(await _kot_out(service, kot), message="Ticket started")


@router.post(
    "/kots/{kot_id}/done",
    tags=[TAG],
    summary="Mark a ticket cooked",
    description=describe(
        "IN_PROGRESS -> DONE. When every ticket of the order that is not void is DONE, the order becomes READY.",
        who=CHEFS,
        permission=Perm.KOT_UPDATE,
        scope="outlet",
        rules="Your own ticket (or any, with `kitchen:manage` here). Optional `expected_version`.",
        side_effects="audit `kot.done`; outbox KotDone (+ OrderStatusChanged when the order moves).",
    ),
    operation_id="admin_kitchen_kots_done",
    response_model=Envelope[KotOut],
    responses=responses_for(*TICKET, E.KOT_ASSIGNED_TO_OTHER),
)
@require_permissions(Perm.KOT_UPDATE, outlet_param="outlet_id")
async def done(
    outlet_id: uuid.UUID, kot_id: uuid.UUID, body: KotActionIn, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Finish a ticket."""
    service = _service(request, uow, access)
    kot = await service.done(outlet_id=outlet_id, kot_id=kot_id, expected_version=body.expected_version)
    return ok(await _kot_out(service, kot), message="Ticket done")


@router.post(
    "/kots/{kot_id}/void",
    tags=[TAG],
    summary="Void a ticket",
    description=describe(
        "QUEUED / IN_PROGRESS -> VOID with a reason (a mistake, a remake). The number stays used (no gap, no reuse). "
        "Cancelling the ORDER voids its open tickets by itself.",
        who=MANAGERS,
        permission=Perm.KOT_VOID,
        scope="outlet",
        rules="A DONE ticket cannot be voided (409 INVALID_STATE_TRANSITION). Optional `expected_version`.",
        side_effects="audit `kot.void`; outbox KotVoided (+ the order may become READY if the rest is cooked).",
    ),
    operation_id="admin_kitchen_kots_void",
    response_model=Envelope[KotOut],
    responses=responses_for(*TICKET),
)
@require_permissions(Perm.KOT_VOID, outlet_param="outlet_id")
async def void(
    outlet_id: uuid.UUID, kot_id: uuid.UUID, body: KotVoidIn, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Void a ticket."""
    service = _service(request, uow, access)
    kot = await service.void(
        outlet_id=outlet_id, kot_id=kot_id, reason=body.reason, expected_version=body.expected_version
    )
    return ok(await _kot_out(service, kot), message="Ticket voided")


@router.post(
    "/kots/{kot_id}/reprint",
    tags=[TAG],
    summary="Reprint a ticket",
    description=describe(
        "Counts a reprint (print_count + 1) and emits KotReprinted for the station printer. Not for VOID tickets.",
        who="Cashiers, chefs and managers of this outlet",
        permission=Perm.KOT_REPRINT,
        scope="outlet",
        side_effects="audit `kot.reprint`; outbox KotReprinted.",
    ),
    operation_id="admin_kitchen_kots_reprint",
    response_model=Envelope[KotOut],
    responses=responses_for(*WRITE, E.INVALID_STATE_TRANSITION),
)
@require_permissions(Perm.KOT_REPRINT, outlet_param="outlet_id")
async def reprint(
    outlet_id: uuid.UUID, kot_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Reprint a ticket."""
    service = _service(request, uow, access)
    return ok(await _kot_out(service, await service.reprint(outlet_id=outlet_id, kot_id=kot_id)))


@router.put(
    "/kots/{kot_id}/priority",
    tags=[TAG],
    summary="Set a ticket's priority",
    description=describe(
        "0 NORMAL, 1 HIGH, 2 RUSH: the queue and the claim take higher priority first.",
        who=MANAGERS,
        permission=Perm.KITCHEN_MANAGE,
        scope="outlet",
        rules="Open tickets only (409 INVALID_STATE_TRANSITION otherwise).",
        side_effects="audit `kot.priority`; outbox KotPriorityChanged (when it changed).",
    ),
    operation_id="admin_kitchen_kots_priority",
    response_model=Envelope[KotOut],
    responses=responses_for(*WRITE, E.INVALID_STATE_TRANSITION),
)
@require_permissions(Perm.KITCHEN_MANAGE, outlet_param="outlet_id")
async def set_priority(
    outlet_id: uuid.UUID, kot_id: uuid.UUID, body: KotPriorityIn, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Set priority."""
    service = _service(request, uow, access)
    kot = await service.set_priority(outlet_id=outlet_id, kot_id=kot_id, priority=body.priority)
    return ok(await _kot_out(service, kot))


# ================================================================ chef commands
@router.post(
    "/kots/{kot_id}/assign",
    tags=[TAG],
    summary="Assign a chef to a ticket",
    description=describe(
        "Gives an open ticket to a chef (AssignChef command, recorded in command_log: undoable).",
        who=MANAGERS,
        permission=Perm.ORDER_ASSIGN_CHEF,
        scope="outlet",
        rules="The chef must be an active, on-shift chef of this outlet (409 CHEF_NOT_ON_SHIFT); the ticket open.",
        side_effects="audit `kitchen.command`; command_log row; outbox KotAssigned.",
    ),
    operation_id="admin_kitchen_kots_assign",
    response_model=Envelope[CommandOut],
    responses=responses_for(*WRITE, E.INVALID_STATE_TRANSITION, E.CHEF_NOT_ON_SHIFT),
)
@require_permissions(Perm.ORDER_ASSIGN_CHEF, outlet_param="outlet_id")
async def assign(
    outlet_id: uuid.UUID, kot_id: uuid.UUID, body: AssignIn, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Assign a chef."""
    service = KitchenCommandService(uow, request.state.container, access.principal)
    row = await service.run(kot_id=kot_id, outlet_id=outlet_id, command=AssignChef(kot_id, body.chef_id))
    return ok(CommandOut.of(row).model_dump(mode="json"), message="Chef assigned")


@router.post(
    "/kots/{kot_id}/revoke",
    tags=[TAG],
    summary="Take a ticket away from its chef",
    description=describe(
        "Unassigns an open ticket (RevokeChef command, undoable): it goes back to the claimable queue.",
        who=MANAGERS,
        permission=Perm.ORDER_ASSIGN_CHEF,
        scope="outlet",
        rules="409 CONFLICT when the ticket has no chef.",
        side_effects="audit `kitchen.command`; command_log row; outbox KotAssigned (chef null).",
    ),
    operation_id="admin_kitchen_kots_revoke",
    response_model=Envelope[CommandOut],
    responses=responses_for(*WRITE, E.CONFLICT, E.INVALID_STATE_TRANSITION),
)
@require_permissions(Perm.ORDER_ASSIGN_CHEF, outlet_param="outlet_id")
async def revoke(
    outlet_id: uuid.UUID, kot_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Revoke a chef."""
    service = KitchenCommandService(uow, request.state.container, access.principal)
    row = await service.run(kot_id=kot_id, outlet_id=outlet_id, command=RevokeChef(kot_id))
    return ok(CommandOut.of(row).model_dump(mode="json"), message="Chef revoked")


@router.get(
    "/commands",
    tags=[TAG],
    summary="Command history",
    description=describe(
        "Assign / revoke commands of this outlet (and their undos), newest first.",
        who=MANAGERS,
        permission=Perm.ORDER_ASSIGN_CHEF,
        scope="outlet",
        rules="`kot_id` filters one ticket; `limit` 1-200.",
    ),
    operation_id="admin_kitchen_commands_list",
    response_model=Envelope[list[CommandOut]],
    responses=responses_for(*READ, E.VALIDATION_ERROR),
)
@require_permissions(Perm.ORDER_ASSIGN_CHEF, outlet_param="outlet_id")
async def commands(
    outlet_id: uuid.UUID,
    request: Request,
    uow: Uow,
    access: AdminAccess,
    kot_id: uuid.UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> dict[str, Any]:
    """Command history."""
    service = KitchenCommandService(uow, request.state.container, access.principal)
    rows = await service.history(outlet_id, kot_id=kot_id, limit=limit)
    return ok([CommandOut.of(r).model_dump(mode="json") for r in rows])


@router.post(
    "/commands/{command_id}/undo",
    tags=[TAG],
    summary="Undo a command",
    description=describe(
        "Puts the ticket's chef back to what it was before the command.",
        who=MANAGERS,
        permission=Perm.ORDER_ASSIGN_CHEF,
        scope="outlet",
        rules="Only while the ticket still shows what the command did and is open, and only once (409 "
        "COMMAND_NOT_UNDOABLE otherwise); an undo itself cannot be undone.",
        side_effects="audit `kitchen.command.undo`; a command_log row pointing at the original; outbox KotAssigned.",
    ),
    operation_id="admin_kitchen_commands_undo",
    response_model=Envelope[CommandOut],
    responses=responses_for(*WRITE, E.COMMAND_NOT_UNDOABLE),
)
@require_permissions(Perm.ORDER_ASSIGN_CHEF, outlet_param="outlet_id")
async def undo(
    outlet_id: uuid.UUID, command_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Undo a command."""
    service = KitchenCommandService(uow, request.state.container, access.principal)
    row = await service.undo(command_id=command_id, outlet_id=outlet_id)
    return ok(CommandOut.of(row).model_dump(mode="json"), message="Command undone")


# ================================================================ chefs
@router.get(
    "/chefs",
    tags=[TAG],
    summary="Chefs of this outlet",
    description=describe(
        "Chef profiles with their skills, shift and open tickets.", who=CHEFS, permission=Perm.CHEF_READ, scope="outlet"
    ),
    operation_id="admin_kitchen_chefs_list",
    response_model=Envelope[list[ChefOut]],
    responses=responses_for(*READ),
)
@require_permissions(Perm.CHEF_READ, outlet_param="outlet_id")
async def list_chefs(outlet_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """List chefs."""
    rows = await _service(request, uow, access).chefs(outlet_id)
    return ok([ChefOut.of(c, name, n).model_dump(mode="json") for c, name, n in rows])


@router.post(
    "/chefs",
    status_code=201,
    tags=[TAG],
    summary="Add a chef profile",
    description=describe(
        "Makes a staff member a chef at this outlet. `skills` = station codes they cook (empty: any station).",
        who=MANAGERS,
        permission=Perm.CHEF_MANAGE,
        scope="outlet",
        rules="One profile per staff member and outlet (409 CONFLICT). The staff member still needs a role with "
        "`kot:update` at this outlet (CHEF) to work tickets.",
        side_effects="audit `chef.create`.",
    ),
    operation_id="admin_kitchen_chefs_create",
    response_model=Envelope[ChefOut],
    responses=responses_for(*WRITE, E.CONFLICT),
)
@require_permissions(Perm.CHEF_MANAGE, outlet_param="outlet_id")
async def create_chef(
    outlet_id: uuid.UUID, body: ChefIn, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Create a chef profile."""
    service = _service(request, uow, access)
    chef = await service.create_chef(
        outlet_id=outlet_id, admin_user_id=body.admin_user_id, skills=body.skills, on_shift=body.on_shift
    )
    row = next(r for r in await service.chefs(outlet_id) if r[0].id == chef.id)
    return ok(ChefOut.of(*row).model_dump(mode="json"), message="Chef added")


@router.patch(
    "/chefs/{chef_id}",
    tags=[TAG],
    summary="Change a chef's skills / shift",
    description=describe(
        "Skills, on/off shift, active. Off shift: no new auto-assigned or claimed tickets; the open ones stay "
        "(reassign them with the assign command).",
        who=MANAGERS,
        permission=Perm.CHEF_MANAGE,
        scope="outlet",
        rules="Optimistic lock on `version` (409 STALE_VERSION).",
        side_effects="audit `chef.update`.",
    ),
    operation_id="admin_kitchen_chefs_update",
    response_model=Envelope[ChefOut],
    responses=responses_for(*WRITE),
)
@require_permissions(Perm.CHEF_MANAGE, outlet_param="outlet_id")
async def update_chef(
    outlet_id: uuid.UUID, chef_id: uuid.UUID, body: ChefPatch, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Update a chef profile."""
    service = _service(request, uow, access)
    changes = body.model_dump(exclude_unset=True, exclude={"version"})
    await service.update_chef(outlet_id=outlet_id, chef_id=chef_id, version=body.version, changes=changes)
    row = next(r for r in await service.chefs(outlet_id) if r[0].id == chef_id)
    return ok(ChefOut.of(*row).model_dump(mode="json"), message="Chef updated")


# ================================================================ stations
@router.get(
    "/stations",
    tags=[TAG],
    summary="Kitchen stations",
    description=describe(
        "This outlet's stations. MAIN is built in (no row): the fallback for anything unrouted.",
        who=CHEFS,
        permission=Perm.KOT_READ,
        scope="outlet",
    ),
    operation_id="admin_kitchen_stations_list",
    response_model=Envelope[list[StationOut]],
    responses=responses_for(*READ),
)
@require_permissions(Perm.KOT_READ, outlet_param="outlet_id")
async def list_stations(outlet_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """List stations."""
    rows = await _service(request, uow, access).stations(outlet_id)
    return ok([StationOut.of(r).model_dump(mode="json") for r in rows])


@router.post(
    "/stations",
    status_code=201,
    tags=[TAG],
    summary="Add a station",
    description=describe(
        "A station code (A-Z, 0-9, _; 2-16 chars) that categories / products route to; optional `capacity` (7b): "
        "tickets it cooks at once.",
        who=MANAGERS,
        permission=Perm.KITCHEN_MANAGE,
        scope="outlet",
        rules="Unique per outlet (409 CONFLICT); MAIN is reserved.",
        side_effects="audit `kitchen_station.create`.",
    ),
    operation_id="admin_kitchen_stations_create",
    response_model=Envelope[StationOut],
    responses=responses_for(*WRITE, E.CONFLICT),
)
@require_permissions(Perm.KITCHEN_MANAGE, outlet_param="outlet_id")
async def create_station(
    outlet_id: uuid.UUID, body: StationIn, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Create a station."""
    row = await _service(request, uow, access).create_station(
        outlet_id=outlet_id, code=body.code, name=body.name, capacity=body.capacity
    )
    return ok(StationOut.of(row).model_dump(mode="json"), message="Station added")


@router.patch(
    "/stations/{station_id}",
    tags=[TAG],
    summary="Rename / switch a station on or off",
    description=describe(
        "An inactive station's NEW tickets go to MAIN; its open tickets stay where they are. `capacity` (7b): tickets "
        "cooked at once (null = no limit); a start beyond it is refused with 409 STATION_AT_CAPACITY (kitchen "
        "managers may still start).",
        who=MANAGERS,
        permission=Perm.KITCHEN_MANAGE,
        scope="outlet",
        rules="Optimistic lock on `version` (409 STALE_VERSION).",
        side_effects="audit `kitchen_station.update`.",
    ),
    operation_id="admin_kitchen_stations_update",
    response_model=Envelope[StationOut],
    responses=responses_for(*WRITE),
)
@require_permissions(Perm.KITCHEN_MANAGE, outlet_param="outlet_id")
async def update_station(
    outlet_id: uuid.UUID, station_id: uuid.UUID, body: StationPatch, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Update a station."""
    row = await _service(request, uow, access).update_station(
        outlet_id=outlet_id,
        station_id=station_id,
        version=body.version,
        changes=body.model_dump(exclude_unset=True, exclude={"version"}),
    )
    return ok(StationOut.of(row).model_dump(mode="json"), message="Station updated")


@router.get(
    "/load",
    tags=[TAG],
    summary="Station load",
    description=describe(
        "7b: per station: capacity (null = no limit), queued and cooking tickets. MAIN is always listed.",
        who=CHEFS,
        permission=Perm.KOT_READ,
        scope="outlet",
    ),
    operation_id="admin_kitchen_load",
    response_model=Envelope[list[StationLoadOut]],
    responses=responses_for(*READ),
)
@require_permissions(Perm.KOT_READ, outlet_param="outlet_id")
async def load(outlet_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """Station load."""
    return ok(await _service(request, uow, access).loads(outlet_id))


@router.put(
    "/availability/{variant_id}",
    tags=[TAG],
    summary="Sold out / back in stock",
    description=describe(
        "7b: the kitchen marks a dish (variant) sold out at this outlet, or available again. It is the SAME per-outlet "
        "availability customers' carts and checkout read (the override's price is kept). The answer lists this "
        "outlet's PENDING orders that contain it: staff decide (reject with ITEM_OUT_OF_STOCK, or call).",
        who=MANAGERS,
        permission=Perm.KITCHEN_MANAGE,
        scope="outlet",
        rules="Last write wins (no version from the kitchen screen).",
        side_effects="audit `outlet_override.set`; this outlet's catalog cache version is bumped after commit.",
    ),
    operation_id="admin_kitchen_availability",
    response_model=Envelope[AvailabilityOut],
    responses=responses_for(*WRITE),
)
@require_permissions(Perm.KITCHEN_MANAGE, outlet_param="outlet_id")
async def availability(
    outlet_id: uuid.UUID, variant_id: uuid.UUID, body: AvailabilityIn, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Sold out / back."""
    pending = await _service(request, uow, access).set_availability(
        outlet_id=outlet_id, variant_id=variant_id, available=body.available
    )
    out = AvailabilityOut(variant_id=variant_id, available=body.available, pending_orders=pending)
    return ok(out.model_dump(mode="json"), message="Sold out" if not body.available else "Available again")


# ================================================================ 7b: the kitchen display (KDS) stream
@router.websocket("/stream")
async def stream(websocket: WebSocket) -> None:
    """
    KDS WebSocket (`?station=CODE` optional). First frame: {"type": "auth", "token": "<admin access token>"} within
    LIVE_AUTH_TIMEOUT_S; needs `kot:read` at this outlet. Then a snapshot, KOT events, periodic snapshots, pings.
    Protocol and close codes: app/common/static_data/live.py, ADR 0030.
    """
    await serve_live(websocket, KitchenFeed)


# ================================================================ routing (catalog-wide)
ROUTING = "Head office kitchen managers (global grant)"


@routing_router.put(
    "/categories/{category_id}",
    tags=[TAG],
    summary="Route a category to a station",
    description=describe(
        "The station code that cooks this category's dishes everywhere (null: MAIN). An outlet without an active "
        "station of that code sends them to MAIN.",
        who=ROUTING,
        permission=Perm.KITCHEN_MANAGE,
        side_effects="audit `category.station`; applies to tickets created from now on.",
    ),
    operation_id="admin_kitchen_routing_category",
    response_model=Envelope[RoutingOut],
    responses=responses_for(*WRITE),
)
@require_permissions(Perm.KITCHEN_MANAGE)
async def route_category(
    category_id: uuid.UUID, body: RoutingIn, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Route a category."""
    row = await _service(request, uow, access).route_category(category_id=category_id, station_code=body.station_code)
    return ok(RoutingOut(id=row.id, station_code=row.station_code).model_dump(mode="json"))


@routing_router.put(
    "/products/{product_id}",
    tags=[TAG],
    summary="Route a product to a station",
    description=describe(
        "Overrides the category's station for one product (null: back to the category's).",
        who=ROUTING,
        permission=Perm.KITCHEN_MANAGE,
        side_effects="audit `product.station`; applies to tickets created from now on.",
    ),
    operation_id="admin_kitchen_routing_product",
    response_model=Envelope[RoutingOut],
    responses=responses_for(*WRITE),
)
@require_permissions(Perm.KITCHEN_MANAGE)
async def route_product(
    product_id: uuid.UUID, body: RoutingIn, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Route a product."""
    row = await _service(request, uow, access).route_product(product_id=product_id, station_code=body.station_code)
    return ok(RoutingOut(id=row.id, station_code=row.station_code).model_dump(mode="json"))
