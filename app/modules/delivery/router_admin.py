"""
PURPOSE:    Delivery admin endpoints (9a): an outlet's riders (profile, KYC) and its dispatcher board (active
            deliveries), assign / reassign / revoke a rider (Commands, undoable), confirm a handover the code could not
            prove, send a failed delivery out again.
LAYER:      modules / delivery (HTTP)
DEPENDS ON: delivery (facade, commands, schemas), rbac.dependencies, api.docs
USED BY:    app.api.admin_app

RULE: every route is checked at the OUTLET's scope (`outlet_param="outlet_id"`): a dispatcher of outlet A cannot see
or move outlet B's riders or deliveries; an id from another outlet is "not found" (404).
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request, WebSocket

from app.api.docs import describe
from app.common.static_data.error_codes import ErrorCode as E
from app.common.static_data.permissions_catalogue import Permission as Perm
from app.core.exceptions import ForbiddenError, NotFoundError
from app.core.middleware.errors import responses_for
from app.core.responses import Envelope, ok
from app.core.uow import UnitOfWork
from app.live.session import serve_live
from app.modules.auth.dependencies import get_request_uow
from app.modules.delivery.commands import AssignRider, ReassignRider, RevokeRider
from app.modules.delivery.facade import DeliveryFacade
from app.modules.delivery.live import FleetFeed
from app.modules.delivery.photos import DeliveryPhotos
from app.modules.delivery.schemas import (
    AssignRiderIn,
    ConfirmIn,
    DeliveryCommandOut,
    DeliveryOut,
    DeliveryPhotoOut,
    KycIn,
    RiderIn,
    RiderOut,
    TrackOut,
    TrackPointOut,
)
from app.modules.rbac.dependencies import AdminAccess, require_permissions

router = APIRouter(prefix="/outlets/{outlet_id}")
TAG = "Admin - Delivery"
AUTH = (E.UNAUTHORIZED, E.TOKEN_INVALID, E.TOKEN_EXPIRED, E.TOKEN_REVOKED, E.WRONG_AUDIENCE)
READ = (*AUTH, E.PERMISSION_DENIED, E.RATE_LIMITED)
WRITE = (*READ, E.VALIDATION_ERROR, E.NOT_FOUND, E.STALE_VERSION)
MOVE = (*WRITE, E.INVALID_DELIVERY_TRANSITION, E.RIDER_NOT_ON_DUTY, E.RIDER_AT_CAPACITY, E.RIDER_CASH_LIMIT)
DISPATCH = "Delivery / outlet managers of this outlet (or head office)"
Uow = Annotated[UnitOfWork, Depends(get_request_uow)]
BOARD_MAX = 200


def _facade(request: Request, uow: UnitOfWork, access: AdminAccess) -> DeliveryFacade:
    return DeliveryFacade(uow, request.state.container, access.principal)


# ================================================================ riders
@router.post(
    "/riders",
    tags=[TAG],
    summary="Make a staff member a rider here",
    description=describe(
        "A rider profile for a staff account holding the RIDER role, delivering for this outlet. KYC starts PENDING: "
        "the rider cannot go on duty until a reviewer VERIFIES it.",
        who="Delivery managers / admins of this outlet",
        permission=Perm.RIDER_MANAGE,
        scope="outlet",
        rules="The account must hold the RIDER role (422); one profile per account (409).",
        side_effects="Audited (`rider.create`).",
    ),
    operation_id="admin_delivery_riders_create",
    response_model=Envelope[RiderOut],
    status_code=201,
    responses=responses_for(*WRITE, E.CONFLICT),
)
@require_permissions(Perm.RIDER_MANAGE, outlet_param="outlet_id")
async def create_rider(outlet_id: uuid.UUID, body: RiderIn, request: Request, uow: Uow, access: AdminAccess) -> Any:
    """Make a staff member a rider here."""
    if body.home_outlet_id != outlet_id:
        raise NotFoundError("Outlet not found")  # one outlet per call: the path's (scope-checked)
    rider = await _facade(request, uow, access).create_rider(
        admin_user_id=body.admin_user_id,
        home_outlet_id=outlet_id,
        vehicle=body.vehicle.value,
        max_active=body.max_active,
    )
    return ok(RiderOut.of(rider).model_dump(mode="json"))


@router.get(
    "/riders",
    tags=[TAG],
    summary="This outlet's riders",
    description=describe(
        "Every rider of this outlet with KYC status, on duty, deliveries in hand / capacity (no positions here).",
        who=DISPATCH,
        permission=Perm.DELIVERY_READ,
        scope="outlet",
    ),
    operation_id="admin_delivery_riders_list",
    response_model=Envelope[list[RiderOut]],
    responses=responses_for(*READ),
)
@require_permissions(Perm.DELIVERY_READ, outlet_param="outlet_id")
async def list_riders(outlet_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """This outlet's riders."""
    rows = await _facade(request, uow, access).riders_of([outlet_id])
    return ok([RiderOut.of(r).model_dump(mode="json") for r in rows])


@router.put(
    "/riders/{rider_id}/kyc",
    tags=[TAG],
    summary="Set a rider's KYC decision",
    description=describe(
        "VERIFIED lets the rider go on duty. PENDING / REJECTED takes an on-duty rider off duty (a pending offer is "
        "withdrawn).",
        who="KYC reviewers",
        permission=Perm.RIDER_KYC_REVIEW,
        scope="outlet",
        rules="409 RIDER_HAS_DELIVERIES when the rider still carries deliveries (reassign them first).",
        side_effects="Audited (`rider.kyc`). Static verification: the reviewer checks the rider's documents outside "
        "the system; no document is uploaded or stored here.",
    ),
    operation_id="admin_delivery_riders_kyc",
    response_model=Envelope[RiderOut],
    responses=responses_for(*WRITE, E.RIDER_HAS_DELIVERIES),
)
@require_permissions(Perm.RIDER_KYC_REVIEW, outlet_param="outlet_id")
async def set_kyc(
    outlet_id: uuid.UUID, rider_id: uuid.UUID, body: KycIn, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Set a rider's KYC decision."""
    facade = _facade(request, uow, access)
    if rider_id not in {r.id for r in await facade.riders_of([outlet_id])}:
        raise NotFoundError("Rider not found")
    rider = await facade.set_kyc(rider_id=rider_id, status=body.status)
    return ok(RiderOut.of(rider).model_dump(mode="json"))


# ================================================================ the dispatcher board
@router.get(
    "/deliveries",
    tags=[TAG],
    summary="Dispatcher board",
    description=describe(
        "This outlet's ACTIVE deliveries (UNASSIGNED / OFFERED / ACCEPTED / PICKED_UP), newest first.",
        who=DISPATCH,
        permission=Perm.DELIVERY_READ,
        scope="outlet",
        notes=f"**Query cost:** 1 statement (ix_deliveries_outlet_active, partial). At most `limit` (<= {BOARD_MAX}).",
    ),
    operation_id="admin_delivery_board",
    response_model=Envelope[list[DeliveryOut]],
    responses=responses_for(*READ, E.VALIDATION_ERROR),
)
@require_permissions(Perm.DELIVERY_READ, outlet_param="outlet_id")
async def board(
    outlet_id: uuid.UUID,
    request: Request,
    uow: Uow,
    access: AdminAccess,
    limit: Annotated[int, Query(ge=1, le=BOARD_MAX)] = 100,
) -> dict[str, Any]:
    """Dispatcher board."""
    rows = await _facade(request, uow, access).board(outlet_id, limit=limit)
    return ok([DeliveryOut.of(d).model_dump(mode="json") for d in rows])


@router.get(
    "/deliveries/{delivery_id}",
    tags=[TAG],
    summary="One delivery",
    description=describe(
        "A delivery of this outlet (any status).", who=DISPATCH, permission=Perm.DELIVERY_READ, scope="outlet"
    ),
    operation_id="admin_delivery_get",
    response_model=Envelope[DeliveryOut],
    responses=responses_for(*READ, E.NOT_FOUND),
)
@require_permissions(Perm.DELIVERY_READ, outlet_param="outlet_id")
async def get_delivery(
    outlet_id: uuid.UUID, delivery_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """One delivery."""
    return ok(
        DeliveryOut.of(await _facade(request, uow, access).delivery(outlet_id, delivery_id)).model_dump(mode="json")
    )


@router.get(
    "/deliveries/{delivery_id}/photo",
    tags=[TAG],
    summary="A delivery's handover photo",
    description=describe(
        "The rider's photo of the handover / doorstep (9c-3): its state and, once READY, a short-lived link to the "
        "re-encoded copy (no camera metadata; the original is never served).",
        who="Outlet / delivery managers and support agents (explicitly granted)",
        permission=Perm.DELIVERY_PHOTO_READ,
        scope="outlet",
        rules="delivery:photo_read is EXPLICIT_ONLY (never implied by another read). 404 when the delivery has none.",
        side_effects="An audit row (`upload.download`, via delivery_photo) for every link handed out.",
    ),
    operation_id="admin_delivery_photo_get",
    response_model=Envelope[DeliveryPhotoOut],
    responses=responses_for(*READ, E.NOT_FOUND),
)
@require_permissions(Perm.DELIVERY_PHOTO_READ, outlet_param="outlet_id")
async def get_delivery_photo(
    outlet_id: uuid.UUID, delivery_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """A delivery's handover photo."""
    c = request.state.container
    view = await DeliveryPhotos(uow, c.storage, c.settings, access.principal).for_staff(outlet_id, delivery_id)
    return ok(DeliveryPhotoOut.of(view).model_dump(mode="json"))


@router.get(
    "/deliveries/{delivery_id}/track",
    tags=[TAG],
    summary="A delivery's GPS track",
    description=describe(
        "The rider's fixes from assignment to the end of the delivery (or now), oldest first: where the rider went.",
        who=DISPATCH,
        permission=Perm.DELIVERY_READ,
        scope="outlet",
        rules="At most RIDER_TRACK_MAX_POINTS points (`truncated` when more exist). Empty before a rider accepted.",
        notes="**PII:** a person's movements: this outlet's dispatchers only; kept RIDER_LOCATION_RETENTION_DAYS (90); "
        "never logged. **Query cost:** 2 statements (the delivery, the pruned range read on pk_rider_locations).",
    ),
    operation_id="admin_delivery_track",
    response_model=Envelope[TrackOut],
    responses=responses_for(*READ, E.NOT_FOUND),
)
@require_permissions(Perm.DELIVERY_READ, outlet_param="outlet_id")
async def track(
    outlet_id: uuid.UUID, delivery_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """A delivery's GPS track."""
    d, points, truncated = await _facade(request, uow, access).track(outlet_id, delivery_id)
    out = TrackOut(
        delivery_id=d.id,
        rider_id=d.rider_id,
        points=[TrackPointOut(recorded_at=t, lat=lat, lng=lng, speed_kmh=v) for t, lat, lng, v in points],
        truncated=truncated,
    )
    return ok(out.model_dump(mode="json"))


def _override_reason(body: AssignRiderIn, access: AdminAccess, outlet_id: uuid.UUID) -> str | None:
    """9c-1: a cash-limit override needs dispatch:override_cash_limit at this outlet (else 403) and a reason."""
    if body.cash_limit_override_reason is None:
        return None
    if not access.permissions.allows(Perm.DISPATCH_OVERRIDE_CASH_LIMIT, str(outlet_id)):
        raise ForbiddenError("Overriding the cash limit needs dispatch:override_cash_limit.")
    return body.cash_limit_override_reason


COMMAND_NOTE = (
    "**Command (undoable):** recorded in the command history with the rider before / after; `POST "
    "/outlets/{outlet_id}/delivery-commands/{command_id}/undo` reverts it while the delivery still shows what it did. "
    "Audited (`delivery.command`). **Locks:** delivery -> offer -> riders (id order); never the order."
)


@router.post(
    "/deliveries/{delivery_id}/assign",
    tags=[TAG],
    summary="Assign a rider (manual dispatch)",
    description=describe(
        "Give an UNASSIGNED / OFFERED delivery to a rider of this outlet: it is ACCEPTED by them at once (a pending "
        "offer to someone else is withdrawn).",
        who=DISPATCH,
        permission=Perm.ORDER_ASSIGN_RIDER,
        scope="outlet",
        rules="The rider must be on duty with a free slot (409 RIDER_NOT_ON_DUTY / RIDER_AT_CAPACITY); an ACCEPTED "
        "delivery is reassigned instead. 9c-1: a COD delivery whose rider would reach the outlet's cash limit (cash "
        "in hand + COD in flight + this one) -> 409 RIDER_CASH_LIMIT, unless you hold "
        "`dispatch:override_cash_limit` and send `cash_limit_override_reason` (recorded in the command, audited).",
        notes=COMMAND_NOTE,
    ),
    operation_id="admin_delivery_assign",
    response_model=Envelope[DeliveryCommandOut],
    responses=responses_for(*MOVE),
)
@require_permissions(Perm.ORDER_ASSIGN_RIDER, outlet_param="outlet_id")
async def assign(
    outlet_id: uuid.UUID, delivery_id: uuid.UUID, body: AssignRiderIn, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Assign a rider (manual dispatch)."""
    reason = _override_reason(body, access, outlet_id)
    command = AssignRider(delivery_id, body.rider_id, cash_override_reason=reason)
    row = await _facade(request, uow, access).run_command(outlet_id, command)
    return ok(DeliveryCommandOut.of(row).model_dump(mode="json"))


@router.post(
    "/deliveries/{delivery_id}/reassign",
    tags=[TAG],
    summary="Reassign to another rider",
    description=describe(
        "Move an ACCEPTED delivery (not yet picked up) to another rider of this outlet.",
        who=DISPATCH,
        permission=Perm.ORDER_ASSIGN_RIDER,
        scope="outlet",
        rules="Not once PICKED_UP (the rider carrying the food finishes it). The new rider: on duty, a free slot, "
        "under the cash limit for a COD delivery (override as for assign).",
        notes=COMMAND_NOTE,
    ),
    operation_id="admin_delivery_reassign",
    response_model=Envelope[DeliveryCommandOut],
    responses=responses_for(*MOVE),
)
@require_permissions(Perm.ORDER_ASSIGN_RIDER, outlet_param="outlet_id")
async def reassign(
    outlet_id: uuid.UUID, delivery_id: uuid.UUID, body: AssignRiderIn, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Reassign to another rider."""
    reason = _override_reason(body, access, outlet_id)
    command = ReassignRider(delivery_id, body.rider_id, cash_override_reason=reason)
    row = await _facade(request, uow, access).run_command(outlet_id, command)
    return ok(DeliveryCommandOut.of(row).model_dump(mode="json"))


@router.post(
    "/deliveries/{delivery_id}/revoke",
    tags=[TAG],
    summary="Take a delivery back from its rider",
    description=describe(
        "An ACCEPTED delivery goes back to the queue (UNASSIGNED); the rider's slot is freed.",
        who=DISPATCH,
        permission=Perm.ORDER_ASSIGN_RIDER,
        scope="outlet",
        rules="Not once PICKED_UP.",
        notes=COMMAND_NOTE,
    ),
    operation_id="admin_delivery_revoke",
    response_model=Envelope[DeliveryCommandOut],
    responses=responses_for(*MOVE),
)
@require_permissions(Perm.ORDER_ASSIGN_RIDER, outlet_param="outlet_id")
async def revoke(
    outlet_id: uuid.UUID, delivery_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Take a delivery back from its rider."""
    row = await _facade(request, uow, access).run_command(outlet_id, RevokeRider(delivery_id))
    return ok(DeliveryCommandOut.of(row).model_dump(mode="json"))


@router.post(
    "/delivery-commands/{command_id}/undo",
    tags=[TAG],
    summary="Undo a dispatch command",
    description=describe(
        "Revert an assign / reassign / revoke while the delivery still shows what it did.",
        who=DISPATCH,
        permission=Perm.ORDER_ASSIGN_RIDER,
        scope="outlet",
        rules="Once only; never an undo of an undo (409 COMMAND_NOT_UNDOABLE).",
        side_effects="A new command-history row pointing at the original; audited (`delivery.command.undo`).",
    ),
    operation_id="admin_delivery_command_undo",
    response_model=Envelope[DeliveryCommandOut],
    responses=responses_for(*MOVE, E.COMMAND_NOT_UNDOABLE),
)
@require_permissions(Perm.ORDER_ASSIGN_RIDER, outlet_param="outlet_id")
async def undo(
    outlet_id: uuid.UUID, command_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Undo a dispatch command."""
    row = await _facade(request, uow, access).undo_command(outlet_id, command_id)
    return ok(DeliveryCommandOut.of(row).model_dump(mode="json"))


@router.post(
    "/deliveries/{delivery_id}/confirm-delivered",
    tags=[TAG],
    summary="Confirm a handover without the code",
    description=describe(
        "The rider handed the food over but the code could not prove it (locked after wrong tries, the customer "
        "cannot see it): the dispatcher confirms. The delivery and the order become DELIVERED.",
        who="Delivery / outlet managers",
        permission=Perm.DELIVERY_MANAGE,
        scope="outlet",
        rules="Only a PICKED_UP delivery; a `reason` (CODE_LOCKED / CUSTOMER_CANNOT_SEE_CODE / OTHER) and a `note` "
        "are required.",
        side_effects="Audited (`delivery.confirm`); OrderStatusChanged + DeliveryDelivered (by: dispatcher). 9c-1: "
        "a COD order's cash is recorded as COLLECTED by the rider (proof DISPATCHER, you as the actor, the reason "
        "and note) and the order's payment becomes CAPTURED.",
    ),
    operation_id="admin_delivery_confirm",
    response_model=Envelope[DeliveryOut],
    responses=responses_for(*WRITE, E.INVALID_DELIVERY_TRANSITION, E.ORDER_BUSY),
)
@require_permissions(Perm.DELIVERY_MANAGE, outlet_param="outlet_id")
async def confirm(
    outlet_id: uuid.UUID, delivery_id: uuid.UUID, body: ConfirmIn, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Confirm a handover without the code."""
    d = await _facade(request, uow, access).confirm_delivered(
        delivery_id=delivery_id, outlet_id=outlet_id, note=body.note, reason=body.reason
    )
    return ok(DeliveryOut.of(d).model_dump(mode="json"))


@router.post(
    "/orders/{order_id}/deliveries/reattempt",
    tags=[TAG],
    summary="Send a failed delivery out again",
    description=describe(
        "A FAILED_DELIVERY order gets a NEW delivery (attempt + 1, a new customer code) in the dispatch queue. "
        "Refunding it instead is the refunds flow.",
        who="Delivery / outlet managers",
        permission=Perm.DELIVERY_MANAGE,
        scope="outlet",
        rules="Only a FAILED_DELIVERY order with no delivery in progress (409 INVALID_DELIVERY_TRANSITION).",
        side_effects="Audited (`delivery.reattempt`); DeliveryCreated (reattempt: true).",
    ),
    operation_id="admin_delivery_reattempt",
    response_model=Envelope[DeliveryOut],
    status_code=201,
    responses=responses_for(*WRITE, E.INVALID_DELIVERY_TRANSITION, E.ORDER_BUSY),
)
@require_permissions(Perm.DELIVERY_MANAGE, outlet_param="outlet_id")
async def reattempt(
    outlet_id: uuid.UUID, order_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Send a failed delivery out again."""
    d = await _facade(request, uow, access).reattempt(order_id=order_id, outlet_id=outlet_id)
    return ok(DeliveryOut.of(d).model_dump(mode="json"))


# ================================================================ 9b-2: the dispatcher's live map
@router.websocket("/riders/stream")
async def riders_stream(websocket: WebSocket) -> None:
    """
    Live positions of this outlet's on-duty riders. First frame: {"type": "auth", "token": "<admin access token>"};
    needs `delivery:read` at this outlet. Snapshot (riders + latest positions + load), then RiderMoved frames (at most
    one per rider per LIVE_LOCATION_MIN_INTERVAL_S), periodic snapshots, pings. Positions are PII: dispatchers only,
    never logged. Protocol: app/common/static_data/live.py, ADR 0030 / 0042.
    """
    await serve_live(websocket, FleetFeed)
