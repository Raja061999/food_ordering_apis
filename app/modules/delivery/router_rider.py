"""
PURPOSE:    Rider endpoints (9a, role RIDER, `rider:self`): my profile, shift start / end, my position, my offers
            (accept / reject), my deliveries (pickup / deliver with the customer's code / fail); 9c-1: my COD cash;
            9c-2a: my earnings; 9c-2b-1: my payouts.
LAYER:      modules / delivery (HTTP)
DEPENDS ON: delivery (facade, schemas), rbac.dependencies, api.docs
USED BY:    app.api.admin_app (riders log in through admin auth)

RULE: a rider acts only on THEIR OWN offers and deliveries (the caller's rider profile is resolved from the token):
another rider's id is "not found" (404), never 403.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request, WebSocket

from app.api.docs import describe
from app.common.static_data.error_codes import ErrorCode as E
from app.common.static_data.permissions_catalogue import Permission as Perm
from app.core.middleware.errors import responses_for
from app.core.responses import Envelope, ok
from app.core.uow import UnitOfWork
from app.live.session import serve_live
from app.modules.auth.dependencies import get_request_uow
from app.modules.delivery.facade import DeliveryFacade
from app.modules.delivery.live import RiderFeed
from app.modules.delivery.models import Delivery
from app.modules.delivery.pay_schemas import EarningEntryOut, EarningsOut, MyPayoutsOut
from app.modules.delivery.photos import DeliveryPhotos
from app.modules.delivery.riders import Fix
from app.modules.delivery.schemas import (
    CashEntryOut,
    CashTodayOut,
    DeliverIn,
    DeliveryOut,
    DeliveryPhotoOut,
    DropOff,
    FailIn,
    FixesIn,
    FixesOut,
    MyCashOut,
    OfferOut,
    PhotoStartIn,
    PositionIn,
    PositionOut,
    RiderDeliveryOut,
    RiderOut,
    ShiftOut,
)
from app.modules.media.schemas import UploadCompleteRequest, UploadInitOut, UploadOut, init_out, upload_out
from app.modules.orders.models import Order
from app.modules.rbac.dependencies import AdminAccess, require_permissions

router = APIRouter(prefix="/rider")
TAG = "Admin - Rider (me)"
AUTH = (E.UNAUTHORIZED, E.TOKEN_INVALID, E.TOKEN_EXPIRED, E.TOKEN_REVOKED, E.WRONG_AUDIENCE)
BASE = (*AUTH, E.PERMISSION_DENIED, E.RIDER_PROFILE_REQUIRED, E.RATE_LIMITED)
ACT = (*BASE, E.NOT_FOUND, E.VALIDATION_ERROR, E.STALE_VERSION, E.INVALID_DELIVERY_TRANSITION, E.ORDER_BUSY)
WHO = "A rider (role RIDER), for their own profile, offers and deliveries"
Uow = Annotated[UnitOfWork, Depends(get_request_uow)]


def _facade(request: Request, uow: UnitOfWork, access: AdminAccess) -> DeliveryFacade:
    return DeliveryFacade(uow, request.state.container, access.principal)


def _mine(delivery: Delivery, order: Order, lat: float | None, lng: float | None) -> dict[str, Any]:
    drop = DropOff(customer_name=order.customer_name, address=order.address, lat=lat, lng=lng)
    return RiderDeliveryOut(**DeliveryOut.of(delivery).model_dump(), drop_off=drop).model_dump(mode="json")


@router.get(
    "/me",
    tags=[TAG],
    summary="My rider profile",
    description=describe(
        "Your rider profile: home outlet, KYC status, on duty, deliveries in hand / capacity.",
        who=WHO,
        permission=Perm.RIDER_SELF,
    ),
    operation_id="admin_rider_me",
    response_model=Envelope[RiderOut],
    responses=responses_for(*BASE),
)
@require_permissions(Perm.RIDER_SELF, any_outlet=True)
async def me(request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """My rider profile."""
    return ok(RiderOut.of(await _facade(request, uow, access).me()).model_dump(mode="json"))


@router.post(
    "/shift/start",
    tags=[TAG],
    summary="Go on duty",
    description=describe(
        "Start a shift: from now on you can be offered deliveries (send your position too).",
        who=WHO,
        permission=Perm.RIDER_SELF,
        rules="Only a VERIFIED rider (409 RIDER_KYC_NOT_VERIFIED); one open shift at a time "
        "(409 RIDER_ALREADY_ON_DUTY).",
    ),
    operation_id="admin_rider_shift_start",
    response_model=Envelope[ShiftOut],
    status_code=201,
    responses=responses_for(*BASE, E.RIDER_KYC_NOT_VERIFIED, E.RIDER_ALREADY_ON_DUTY),
)
@require_permissions(Perm.RIDER_SELF, any_outlet=True)
async def start_shift(request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """Go on duty."""
    return ok(ShiftOut.of(await _facade(request, uow, access).start_shift()).model_dump(mode="json"))


@router.post(
    "/shift/end",
    tags=[TAG],
    summary="Go off duty",
    description=describe(
        "End your shift. A pending offer is withdrawn (its delivery goes back to the queue).",
        who=WHO,
        permission=Perm.RIDER_SELF,
        rules="Only with no delivery in hand (409 RIDER_HAS_DELIVERIES: finish them, or ask the dispatcher to "
        "reassign); 409 RIDER_NOT_ON_DUTY when not on duty. 9c-1: allowed while you still hold COD cash; the "
        "response then carries `cash_in_hand_paise` and a `warning` (hand it in at the outlet).",
    ),
    operation_id="admin_rider_shift_end",
    response_model=Envelope[ShiftOut],
    responses=responses_for(*BASE, E.RIDER_HAS_DELIVERIES, E.RIDER_NOT_ON_DUTY),
)
@require_permissions(Perm.RIDER_SELF, any_outlet=True)
async def end_shift(request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """Go off duty."""
    shift, cash, short = await _facade(request, uow, access).end_shift()
    return ok(ShiftOut.ended(shift, cash, short).model_dump(mode="json"))


@router.put(
    "/position",
    tags=[TAG],
    summary="My current position",
    description=describe(
        "Report where you are (the device's fix). Used to find the nearest rider for a new delivery.",
        who=WHO,
        permission=Perm.RIDER_SELF,
        rules="The NEWEST fix wins: an older one (a delayed, out-of-order ping) is accepted but ignored "
        "(`applied: false`). A fix stamped more than DELIVERY_POSITION_FUTURE_S in the future -> 422 (device "
        "clock). A position older than DELIVERY_POSITION_MAX_AGE_S does not count for offers.",
        notes="**Privacy:** your position is shown only to your outlet's dispatchers (live map), and to the customer "
        "of a delivery you carry only after pickup, rounded to ~11 m (9b-2). It is never logged. A one-fix "
        "batch of POST /rider/locations (9b-1: it also joins "
        "the history). **Query cost:** 5 statements.",
    ),
    operation_id="admin_rider_position",
    response_model=Envelope[PositionOut],
    responses=responses_for(*BASE, E.VALIDATION_ERROR),
)
@require_permissions(Perm.RIDER_SELF, any_outlet=True)
async def position(body: PositionIn, request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """My current position."""
    result = await _facade(request, uow, access).report_position(
        lat=body.lat, lng=body.lng, recorded_at=body.recorded_at
    )
    return ok(PositionOut(applied=result.applied, recorded_at=result.recorded_at).model_dump(mode="json"))


@router.post(
    "/locations",
    tags=[TAG],
    summary="Send my GPS fixes (batched)",
    description=describe(
        "Up to RIDER_LOCATION_BATCH_MAX fixes in one request (a phone buffers while moving or offline). Each new fix "
        "joins your location history; the NEWEST becomes your current position (used for offers).",
        who=WHO,
        permission=Perm.RIDER_SELF,
        rules="A fix with the same device time as a stored one is a duplicate (a retried batch is harmless); fixes "
        "older than RIDER_LOCATION_MAX_AGE_H are skipped (`too_old`); any fix more than DELIVERY_POSITION_FUTURE_S "
        "in the future refuses the batch (422: fix the device clock). An older batch never moves you back.",
        notes="**Privacy:** the history is kept RIDER_LOCATION_RETENTION_DAYS (90), shown only to your outlet's "
        "dispatchers for a delivery's track, never logged. **Query cost:** 5 statements whatever the batch size "
        "(session check, profile, clock check, ONE history insert, the latest-position upsert).",
    ),
    operation_id="admin_rider_locations",
    response_model=Envelope[FixesOut],
    responses=responses_for(*BASE, E.VALIDATION_ERROR),
)
@require_permissions(Perm.RIDER_SELF, any_outlet=True)
async def locations(body: FixesIn, request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """Send my GPS fixes (batched)."""
    fixes = [Fix(f.lat, f.lng, f.recorded_at, f.accuracy_m, f.speed_kmh) for f in body.fixes]
    r = await _facade(request, uow, access).report_fixes(fixes)
    out = FixesOut(
        stored=r.stored,
        duplicates=r.duplicates,
        too_old=r.too_old,
        latest_applied=r.applied,
        latest_recorded_at=r.recorded_at,
    )
    return ok(out.model_dump(mode="json"))


@router.get(
    "/offers",
    tags=[TAG],
    summary="My open offer",
    description=describe(
        "The delivery you are being offered now (at most one), until its `expires_at`.",
        who=WHO,
        permission=Perm.RIDER_SELF,
        notes="Or receive it pushed: WS /rider/stream (9b-2); this stays the fallback. An offer you do not "
        "answer expires (DELIVERY_OFFER_TIMEOUT_S) and "
        "goes to the next rider; you are not asked again for that delivery.",
    ),
    operation_id="admin_rider_offers",
    response_model=Envelope[list[OfferOut]],
    responses=responses_for(*BASE),
)
@require_permissions(Perm.RIDER_SELF, any_outlet=True)
async def offers(request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """My open offer."""
    return ok([OfferOut.of(o).model_dump(mode="json") for o in await _facade(request, uow, access).my_offers()])


@router.post(
    "/offers/{offer_id}/accept",
    tags=[TAG],
    summary="Accept an offer",
    description=describe(
        "Take the delivery: it is yours (ACCEPTED). Head to the outlet; pick it up when the food is READY.",
        who=WHO,
        permission=Perm.RIDER_SELF,
        rules="409 OFFER_NOT_PENDING when it expired, was withdrawn or is not yours; 409 RIDER_AT_CAPACITY when you "
        "already carry `max_active`; 409 RIDER_NOT_ON_DUTY.",
        side_effects="DeliveryAssigned (foodapp.delivery.events.v1).",
        notes="**Concurrency:** the delivery row, then the offer, then your rider row (capacity) are locked in that "
        "order; an accept racing the offer's expiry: whoever locks first decides.",
    ),
    operation_id="admin_rider_offer_accept",
    response_model=Envelope[DeliveryOut],
    responses=responses_for(*ACT, E.OFFER_NOT_PENDING, E.RIDER_AT_CAPACITY, E.RIDER_NOT_ON_DUTY),
)
@require_permissions(Perm.RIDER_SELF, any_outlet=True)
async def accept(offer_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """Accept an offer."""
    return ok(DeliveryOut.of(await _facade(request, uow, access).accept(offer_id)).model_dump(mode="json"))


@router.post(
    "/offers/{offer_id}/reject",
    tags=[TAG],
    summary="Reject an offer",
    description=describe(
        "Say no: the delivery goes back to the queue for another rider (you are not asked again for it).",
        who=WHO,
        permission=Perm.RIDER_SELF,
        rules="409 OFFER_NOT_PENDING when it is no longer open.",
    ),
    operation_id="admin_rider_offer_reject",
    response_model=Envelope[DeliveryOut],
    responses=responses_for(*ACT, E.OFFER_NOT_PENDING),
)
@require_permissions(Perm.RIDER_SELF, any_outlet=True)
async def reject(offer_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """Reject an offer."""
    return ok(DeliveryOut.of(await _facade(request, uow, access).reject(offer_id)).model_dump(mode="json"))


@router.get(
    "/deliveries",
    tags=[TAG],
    summary="My deliveries in hand",
    description=describe(
        "The deliveries you hold (ACCEPTED / PICKED_UP), oldest first, each with its drop-off (customer name, "
        "address, location).",
        who=WHO,
        permission=Perm.RIDER_SELF,
        notes="**PII:** the drop-off is shown only for deliveries you hold, and disappears once they are finished.",
    ),
    operation_id="admin_rider_deliveries",
    response_model=Envelope[list[RiderDeliveryOut]],
    responses=responses_for(*BASE),
)
@require_permissions(Perm.RIDER_SELF, any_outlet=True)
async def deliveries(request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """My deliveries in hand."""
    return ok([_mine(*row) for row in await _facade(request, uow, access).my_deliveries()])


@router.post(
    "/deliveries/{delivery_id}/pickup",
    tags=[TAG],
    summary="Picked up",
    description=describe(
        "You have the food: the delivery is PICKED_UP and the order OUT_FOR_DELIVERY (the customer now sees their "
        "4-digit code).",
        who=WHO,
        permission=Perm.RIDER_SELF,
        rules="Only your ACCEPTED delivery; the order must be READY (409 ORDER_NOT_READY) or a reattempt after a "
        "failed one.",
        side_effects="OrderStatusChanged + DeliveryPickedUp.",
        notes="**Locks:** order row -> delivery row (the lock order of every delivery change).",
    ),
    operation_id="admin_rider_delivery_pickup",
    response_model=Envelope[DeliveryOut],
    responses=responses_for(*ACT, E.ORDER_NOT_READY),
)
@require_permissions(Perm.RIDER_SELF, any_outlet=True)
async def pickup(delivery_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """Picked up."""
    return ok(DeliveryOut.of(await _facade(request, uow, access).pickup(delivery_id)).model_dump(mode="json"))


@router.post(
    "/deliveries/{delivery_id}/deliver",
    tags=[TAG],
    summary="Delivered (customer's code)",
    description=describe(
        "Hand the food over: type the customer's 4-digit code. The delivery and the order become DELIVERED; collect "
        "`cod_due_paise` in cash for a COD order (9c-1: it is then in YOUR cash balance, GET /rider/cash, until you "
        "hand it in at the outlet; the order's payment is CAPTURED).",
        who=WHO,
        permission=Perm.RIDER_SELF,
        rules="A wrong code -> 422 DELIVERY_OTP_INVALID (counted); after DELIVERY_OTP_MAX_ATTEMPTS wrong codes -> 409 "
        "DELIVERY_OTP_LOCKED (the dispatcher confirms the handover instead). Only your PICKED_UP delivery. A repeat "
        "after success -> 409 INVALID_DELIVERY_TRANSITION (nothing happens twice).",
        side_effects="OrderStatusChanged (-> invoices, 7c-2) + DeliveryDelivered (with cod_due_paise, for 9c).",
    ),
    operation_id="admin_rider_delivery_deliver",
    response_model=Envelope[DeliveryOut],
    responses=responses_for(*ACT, E.DELIVERY_OTP_INVALID, E.DELIVERY_OTP_LOCKED),
)
@require_permissions(Perm.RIDER_SELF, any_outlet=True)
async def deliver(
    delivery_id: uuid.UUID, body: DeliverIn, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Delivered (customer's code)."""
    return ok(
        DeliveryOut.of(await _facade(request, uow, access).deliver(delivery_id, body.code)).model_dump(mode="json")
    )


@router.get(
    "/cash",
    tags=[TAG],
    summary="My cash-on-delivery",
    description=describe(
        "The COD cash you hold, your open shortfall, today's figures (collected / deposited / variance, by your "
        "home outlet's local day) and your newest cash entries.",
        who=WHO,
        permission=Perm.RIDER_SELF,
        rules="Your own cash only: there is no rider id in the path (another rider's cash is not reachable here).",
    ),
    operation_id="admin_rider_cash",
    response_model=Envelope[MyCashOut],
    responses=responses_for(*BASE),
)
@require_permissions(Perm.RIDER_SELF, any_outlet=True)
async def my_cash(request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """My cash-on-delivery."""
    data = await _facade(request, uow, access).my_cash()
    out = MyCashOut(
        cash_in_hand_paise=data["cash_in_hand_paise"],
        shortfall_open_paise=data["shortfall_open_paise"],
        cash_held_since=data["cash_held_since"],
        today=CashTodayOut(**data["today"]),
        entries=[CashEntryOut.of(e) for e in data["entries"]],
    )
    return ok(out.model_dump(mode="json"))


@router.get(
    "/earnings",
    tags=[TAG],
    summary="My earnings",
    description=describe(
        "What you have earned and not been paid yet, this pay period (earned / deducted / what a reviewer's "
        "deduction could take now), today and this week (your home outlet's calendar) and your newest entries: "
        "each delivery's pay with its breakdown (base, distance), deductions of cash shortfalls, adjustments.",
        who=WHO,
        permission=Perm.RIDER_SELF,
        rules="Your own pay only: there is no rider id in the path. A delivery is priced a few seconds after it "
        "finishes (by the rider-earnings worker), so a just-finished delivery may not be listed yet; one finished "
        "while your outlet had no rate card is listed once a card is published. A failed delivery pays the "
        "failed-attempt pay only when you were at the door (your location near the drop-off when you marked it "
        "failed, for a door reason: unreachable, wrong address, refused, unsafe).",
        notes="**PERF:** 3 statements after your profile (ix_rider_earnings_ledger_rider).",
    ),
    operation_id="admin_rider_earnings_mine",
    response_model=Envelope[EarningsOut],
    responses=responses_for(*BASE),
)
@require_permissions(Perm.RIDER_SELF, any_outlet=True)
async def my_earnings(request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """My earnings."""
    view = await _facade(request, uow, access).my_earnings()
    view["entries"] = [EarningEntryOut.of(e) for e in view["entries"]]
    return ok(EarningsOut.model_validate(view).model_dump(mode="json"))


@router.get(
    "/payouts",
    tags=[TAG],
    summary="My payouts",
    description=describe(
        "Your payouts, newest first (the amount, the batch's status, the account it went to: IFSC and last 4 digits) "
        "and the account your next payout goes to, with the time from which a payout may use it.",
        who=WHO,
        permission=Perm.RIDER_SELF,
        rules="Your own only: there is no rider id in the path. Your manager sets the account (you cannot); if the "
        "IFSC or the last 4 digits are not yours, tell them at once. A payout takes your whole balance when it is "
        "drafted; a cancelled one gives it back.",
        notes="**PERF:** 2 statements after your profile (ix_rider_payout_lines_rider).",
    ),
    operation_id="admin_rider_payouts_mine",
    response_model=Envelope[MyPayoutsOut],
    responses=responses_for(*BASE),
)
@require_permissions(Perm.RIDER_SELF, any_outlet=True)
async def my_payouts(request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """My payouts."""
    view = await _facade(request, uow, access).my_payouts()
    return ok(MyPayoutsOut.model_validate(view).model_dump(mode="json"))


@router.post(
    "/deliveries/{delivery_id}/fail",
    tags=[TAG],
    summary="Could not deliver",
    description=describe(
        "The delivery failed (customer unreachable, wrong address, ...): it is FAILED and the order FAILED_DELIVERY. "
        "Bring the food back to the outlet; the dispatcher decides whether it goes out again.",
        who=WHO,
        permission=Perm.RIDER_SELF,
        rules="Only your PICKED_UP delivery; `reason` required; `note` must not carry customer details.",
        side_effects="OrderStatusChanged + DeliveryFailed.",
    ),
    operation_id="admin_rider_delivery_fail",
    response_model=Envelope[DeliveryOut],
    responses=responses_for(*ACT),
)
@require_permissions(Perm.RIDER_SELF, any_outlet=True)
async def fail(delivery_id: uuid.UUID, body: FailIn, request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """Could not deliver."""
    delivery = await _facade(request, uow, access).fail(delivery_id, body.reason, body.note)
    return ok(DeliveryOut.of(delivery).model_dump(mode="json"))


# ================================================================ 9b-2: the rider's offer push
@router.websocket("/stream")
async def rider_stream(websocket: WebSocket) -> None:
    """
    MY offers and deliveries, pushed. First frame: {"type": "auth", "token": "<admin access token>"}; needs
    `rider:self` and a rider profile (4403 otherwise). Snapshot (open offer with `expires_at`, deliveries in hand), then
    DeliveryOffered / Assigned / Unassigned / PickedUp / Delivered / Failed / Cancelled concerning me. Answer an
    offer over HTTP (POST /rider/offers/{id}/accept). GET /rider/offers still works (the fallback).
    """
    await serve_live(websocket, RiderFeed)


# ================================================================ 9c-3: photo proof of delivery
PHOTO_RULES = (
    "Optional: no handover waits for it, and pay never reads it. From pickup until DELIVERY_PHOTO_WINDOW_MINUTES "
    "(30) after the delivery ended (DELIVERED / FAILED), on YOUR delivery only (another rider's: 404). One photo per "
    "delivery (a second -> 409 DELIVERY_PHOTO_EXISTS; one that was REJECTED / FAILED may be replaced). JPEG / PNG / "
    "WebP, at most 10 MB."
)


def _photos(request: Request, uow: UnitOfWork, access: AdminAccess) -> DeliveryPhotos:
    c = request.state.container
    return DeliveryPhotos(uow, c.storage, c.settings, access.principal)


@router.post(
    "/deliveries/{delivery_id}/photo",
    tags=[TAG],
    summary="Start the handover photo",
    status_code=201,
    description=describe(
        "Declare the photo; you get ONE presigned URL to PUT the bytes to storage, then call "
        "`POST .../photo/complete` with its ETag. The photo is checked (type, virus scan) and re-encoded without its "
        "camera metadata (GPS) before anyone can see it.",
        who=WHO,
        permission=Perm.RIDER_SELF,
        rules=PHOTO_RULES,
        side_effects="An upload (category delivery_photo, yours) linked to the delivery. No event: the photo is never "
        "in an event or a live frame.",
    ),
    operation_id="admin_rider_delivery_photo_start",
    response_model=Envelope[UploadInitOut],
    responses=responses_for(
        *BASE,
        E.NOT_FOUND,
        E.VALIDATION_ERROR,
        E.UPLOAD_NOT_ALLOWED,
        E.DELIVERY_PHOTO_WINDOW_CLOSED,
        E.DELIVERY_PHOTO_EXISTS,
    ),
)
@require_permissions(Perm.RIDER_SELF, any_outlet=True)
async def start_photo(
    delivery_id: uuid.UUID, body: PhotoStartIn, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Start the handover photo."""
    result = await _photos(request, uow, access).start(
        delivery_id, filename=body.filename, content_type=body.content_type, size=body.size, sha256=body.sha256
    )
    return ok(init_out(result), message="Upload started")


@router.post(
    "/deliveries/{delivery_id}/photo/complete",
    tags=[TAG],
    summary="Finish the handover photo",
    description=describe(
        "Tell the server the bytes are uploaded (the part's ETag). It verifies size and type; the photo becomes "
        "UPLOADED, then READY once the media worker has scanned and re-encoded it.",
        who=WHO,
        permission=Perm.RIDER_SELF,
        rules="Your delivery's photo only. Allowed after the window if you STARTED it inside the window. A repeat "
        "after success returns the same upload (idempotent).",
    ),
    operation_id="admin_rider_delivery_photo_complete",
    response_model=Envelope[UploadOut],
    responses=responses_for(
        *BASE, E.NOT_FOUND, E.VALIDATION_ERROR, E.UPLOAD_STATE_CONFLICT, E.UPLOAD_INCOMPLETE, E.UPLOAD_REJECTED
    ),
)
@require_permissions(Perm.RIDER_SELF, any_outlet=True)
async def complete_photo(
    delivery_id: uuid.UUID, body: UploadCompleteRequest, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Finish the handover photo."""
    upload = await _photos(request, uow, access).complete(delivery_id, [(p.part_number, p.etag) for p in body.parts])
    return ok(upload_out(upload))


@router.get(
    "/deliveries/{delivery_id}/photo",
    tags=[TAG],
    summary="My handover photo",
    description=describe(
        "Its state and, once READY, a short-lived link to the re-encoded copy (never the original file).",
        who=WHO,
        permission=Perm.RIDER_SELF,
        rules="Your delivery only; 404 when it has no photo.",
    ),
    operation_id="admin_rider_delivery_photo_get",
    response_model=Envelope[DeliveryPhotoOut],
    responses=responses_for(*BASE, E.NOT_FOUND),
)
@require_permissions(Perm.RIDER_SELF, any_outlet=True)
async def my_photo(delivery_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """My handover photo."""
    return ok(DeliveryPhotoOut.of(await _photos(request, uow, access).mine(delivery_id)).model_dump(mode="json"))
