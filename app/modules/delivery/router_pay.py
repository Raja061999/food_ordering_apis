"""
PURPOSE:    Rider pay at an outlet (9c-2a, ADR 0044): rate cards (publish / list), a rider's earnings, the variance
            review queue and its decisions (DEDUCT / WAIVE / CONFIRM), maker-checker adjustments (request / list /
            approve / reject).
LAYER:      modules / delivery (HTTP)
DEPENDS ON: delivery (earnings, settlement, pay_schemas), rbac.dependencies, api.docs
USED BY:    app.api.admin_app

RULES: every route is checked at the OUTLET's scope; a rider / variance / adjustment of another outlet is "not
found" (404): pay belongs to the rider's home outlet. A rider reads their own pay at GET /rider/earnings.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, Query, Request

from app.api.docs import describe
from app.common.static_data.error_codes import ErrorCode as E
from app.common.static_data.permissions_catalogue import Permission as Perm
from app.common.static_data.rider_pay import (
    ADJUSTMENT_LIST_MAX,
    EARNINGS_LIST_MAX,
    RATE_CARD_LIST_MAX,
    REVIEW_LIST_MAX,
    AdjustmentStatus,
    AdjustmentTarget,
)
from app.core.middleware.errors import responses_for
from app.core.responses import Envelope, ok
from app.core.uow import UnitOfWork
from app.modules.auth.dependencies import get_request_uow
from app.modules.delivery.earnings import RateCardRequest, RateCards, earnings_view, outlet_rider
from app.modules.delivery.pay_schemas import (
    AdjustmentIn,
    AdjustmentOut,
    DecideIn,
    EarningEntryOut,
    EarningsOut,
    RateCardIn,
    RateCardOut,
    ResolveIn,
    ResolveOut,
    ReviewItemOut,
)
from app.modules.delivery.settlement import AdjustmentRequest, ResolveRequest, RiderSettlementDesk
from app.modules.rbac.dependencies import AdminAccess, require_permissions

router = APIRouter(prefix="/outlets/{outlet_id}")
TAG = "Admin - Rider pay"
AUTH = (E.UNAUTHORIZED, E.TOKEN_INVALID, E.TOKEN_EXPIRED, E.TOKEN_REVOKED, E.WRONG_AUDIENCE)
READ = (*AUTH, E.PERMISSION_DENIED, E.RATE_LIMITED, E.NOT_FOUND, E.VALIDATION_ERROR)
WRITE = (*READ, E.STALE_VERSION)
Uow = Annotated[UnitOfWork, Depends(get_request_uow)]
IdemKey = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=200)]
MANAGERS = "Outlet managers of this outlet (or head office)"
_KEY_RULE = (
    "**Idempotency-Key header is required** (8-80 chars `A-Z a-z 0-9 _ -`): the same key + the same body replays the "
    "first answer and writes nothing; the same key + another body -> 409 IDEMPOTENCY_KEY_REUSED."
)


def _desk(request: Request, uow: UnitOfWork, access: AdminAccess) -> RiderSettlementDesk:
    return RiderSettlementDesk(uow, request.state.container, access.principal, access.permissions)


# ================================================================ rate cards
@router.get(
    "/rider-rate-cards",
    tags=[TAG],
    summary="This outlet's rider rate cards",
    description=describe(
        "The outlet's rate cards, newest first; `current` marks the card in force now. A delivery is paid by the card "
        "in force when it FINISHED (DELIVERED: base + per road km beyond the included distance; FAILED: the "
        "failed-attempt pay).",
        who=f"{MANAGERS}, delivery managers, accountants",
        permission=Perm.RIDER_PAY_READ,
        scope="outlet",
        notes="**PERF:** uq_rider_rate_cards_outlet_from (2 statements).",
    ),
    operation_id="admin_rider_rate_cards_list",
    response_model=Envelope[list[RateCardOut]],
    responses=responses_for(*READ),
)
@require_permissions(Perm.RIDER_PAY_READ, outlet_param="outlet_id")
async def rate_cards(
    outlet_id: uuid.UUID,
    request: Request,
    uow: Uow,
    access: AdminAccess,
    limit: Annotated[int, Query(ge=1, le=RATE_CARD_LIST_MAX)] = 20,
) -> dict[str, Any]:
    """This outlet's rider rate cards."""
    cards, current = await RateCards(uow, request.state.container, access.principal).list(outlet_id, limit)
    return ok([RateCardOut.of(c, current=c.id == current).model_dump(mode="json") for c in cards])


@router.post(
    "/rider-rate-cards",
    tags=[TAG],
    summary="Publish a rider rate card",
    description=describe(
        "A NEW rate card for the outlet from `effective_from` (now, or later). Cards are never edited: a change is "
        "a new card, so every recorded earning stays recomputable from the card it names. Deliveries that were "
        "waiting for a card (the outlet had none in force when they finished) and that this card covers are priced "
        "at once (`priced_pending`; the rest by the pending sweep).",
        who=MANAGERS,
        permission=Perm.RIDER_PAY_MANAGE,
        scope="outlet",
        rules="`effective_from` in the past -> 422, except BEFORE the outlet's earliest card (it can then only cover "
        "waiting deliveries; everything after the earliest card keeps the card that priced it). Another card "
        "starting at the same instant -> 409 RIDER_RATE_CARD_CONFLICT. Integer paise / metres; the road factor in "
        "basis points.",
        side_effects="Audited (`rider_pay.rate_card.publish`). EARNING rows + RiderEarningRecorded events for the "
        "waiting deliveries it prices. **Locks:** the outlet's rate cards (advisory, exclusive), then those riders.",
    ),
    operation_id="admin_rider_rate_cards_publish",
    response_model=Envelope[RateCardOut],
    status_code=201,
    responses=responses_for(*WRITE, E.RIDER_RATE_CARD_CONFLICT),
)
@require_permissions(Perm.RIDER_PAY_MANAGE, outlet_param="outlet_id")
async def publish_rate_card(
    outlet_id: uuid.UUID, body: RateCardIn, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Publish a rider rate card."""
    req = RateCardRequest(
        base_paise=body.base_paise,
        per_km_paise=body.per_km_paise,
        included_m=body.included_m,
        failed_attempt_paise=body.failed_attempt_paise,
        road_factor_bp=body.road_factor_bp,
        effective_from=body.effective_from,
    )
    cards = RateCards(uow, request.state.container, access.principal)
    card = await cards.publish(outlet_id=outlet_id, req=req)
    out = RateCardOut.of(card, priced_pending=cards.priced_pending)
    return ok(out.model_dump(mode="json"), message="Rate card published")


# ================================================================ earnings
@router.get(
    "/riders/{rider_id}/earnings",
    tags=[TAG],
    summary="A rider's earnings",
    description=describe(
        "The rider's earnings balance, this pay period (earned / deducted / what a DEDUCT could take now), today and "
        "this week (the outlet's local calendar), and the newest entries with their breakdown.",
        who=f"{MANAGERS}, delivery managers, accountants",
        permission=Perm.RIDER_PAY_READ,
        scope="outlet",
        notes="**PERF:** 3 statements (ix_rider_earnings_ledger_rider).",
    ),
    operation_id="admin_rider_earnings",
    response_model=Envelope[EarningsOut],
    responses=responses_for(*READ),
)
@require_permissions(Perm.RIDER_PAY_READ, outlet_param="outlet_id")
async def rider_earnings(
    outlet_id: uuid.UUID,
    rider_id: uuid.UUID,
    request: Request,
    uow: Uow,
    access: AdminAccess,
    limit: Annotated[int, Query(ge=1, le=EARNINGS_LIST_MAX)] = 50,
) -> dict[str, Any]:
    """A rider's earnings."""
    rider = await outlet_rider(uow.session, outlet_id, rider_id)
    view = await earnings_view(uow.session, request.state.container.settings, rider, limit)
    view["entries"] = [EarningEntryOut.of(e) for e in view["entries"]]
    return ok(EarningsOut.model_validate(view).model_dump(mode="json"))


# ================================================================ variance review
@router.get(
    "/rider-cash/review",
    tags=[TAG],
    summary="Variances waiting for a decision",
    description=describe(
        "Deposit variances still open at this outlet, oldest first: shortfalls not fully resolved (DEDUCT / WAIVE) "
        "and overages not confirmed (CONFIRM), with the cashier who counted each (who may not decide it).",
        who=f"{MANAGERS}, delivery managers, accountants",
        permission=Perm.RIDER_PAY_READ,
        scope="outlet",
        notes="**PERF:** one statement over the outlet's variances only (ix_rider_cash_ledger_variances, partial).",
    ),
    operation_id="admin_rider_cash_review",
    response_model=Envelope[list[ReviewItemOut]],
    responses=responses_for(*READ),
)
@require_permissions(Perm.RIDER_PAY_READ, outlet_param="outlet_id")
async def review_queue(
    outlet_id: uuid.UUID,
    request: Request,
    uow: Uow,
    access: AdminAccess,
    limit: Annotated[int, Query(ge=1, le=REVIEW_LIST_MAX)] = 50,
) -> dict[str, Any]:
    """Variances waiting for a decision."""
    rows = await _desk(request, uow, access).review_queue(outlet_id, limit)
    out = [
        ReviewItemOut(
            variance_id=r.id,
            rider_id=r.rider_id,
            rider_name=r.rider_name,
            direction="SHORT" if r.amount_paise < 0 else "OVER",
            variance_paise=r.amount_paise,
            open_paise=int(r.open_paise),
            reason_code=r.reason_code,
            needs_review=r.needs_review,
            counted_by=r.counted_by,
            pos_shift_id=r.pos_shift_id,
            decisions=int(r.decisions),
            created_at=r.created_at,
        ).model_dump(mode="json")
        for r in rows
    ]
    return ok(out)


@router.post(
    "/rider-cash/variances/{variance_id}/resolve",
    tags=[TAG],
    summary="Decide on a deposit variance",
    description=describe(
        "A shortfall: DEDUCT `amount_paise` from the rider's earnings (capped) or WAIVE it (the outlet absorbs it); "
        "several partial decisions may close one variance. A DEDUCT above the cap deducts the cap and the rest STAYS "
        "OPEN (`capped: true`): decide it later, when the rider has earned more, or WAIVE it. An overage: CONFIRM it "
        "(the cash stays in the drawer as recorded; nothing is credited).",
        who=f"{MANAGERS}, accountants: never the cashier who counted it, never the rider",
        permission=Perm.RIDER_CASH_REVIEW,
        scope="outlet",
        rules="403 RIDER_REVIEW_SELF (you counted it / it is your cash). DEDUCT / WAIVE: 0 < amount <= open, "
        "`expected_open_paise` = the open amount you saw (409 RIDER_VARIANCE_CHANGED with the current one). The "
        "DEDUCT cap = RIDER_DEDUCTION_MAX_PCT of this PAY PERIOD's earnings minus what it already deducted, never "
        "more than the balance; a cap of 0 -> 409 RIDER_DEDUCTION_CAP (nothing written). 409 "
        "RIDER_VARIANCE_NOT_OPEN: reversed, fully resolved, or already confirmed. A variance with any decision can "
        "no longer be reversed.",
        side_effects="A cash RESOLUTION row (+ an earnings DEDUCTION row), the rider's balances: one transaction. "
        "Event RiderVarianceResolved. Audited (`rider_cash.resolve`). **Locks:** the rider row (the DB trigger then "
        "locks the variance row).",
    ),
    operation_id="admin_rider_cash_resolve",
    response_model=Envelope[ResolveOut],
    responses=responses_for(
        *WRITE,
        E.RIDER_REVIEW_SELF,
        E.RIDER_VARIANCE_NOT_OPEN,
        E.RIDER_VARIANCE_CHANGED,
        E.RIDER_DEDUCTION_CAP,
    ),
)
@require_permissions(Perm.RIDER_CASH_REVIEW, outlet_param="outlet_id")
async def resolve(
    outlet_id: uuid.UUID, variance_id: uuid.UUID, body: ResolveIn, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Decide on a deposit variance."""
    req = ResolveRequest(
        decision=body.decision,
        note=body.note,
        amount_paise=body.amount_paise,
        expected_open_paise=body.expected_open_paise,
    )
    data = await _desk(request, uow, access).resolve(outlet_id=outlet_id, variance_id=variance_id, req=req)
    return ok(ResolveOut.model_validate(data).model_dump(mode="json"), message="Variance resolved")


# ================================================================ adjustments
@router.post(
    "/riders/{rider_id}/adjustments",
    tags=[TAG],
    summary="Request a rider adjustment",
    description=describe(
        "Ask for a correction of the rider's CASH in hand (after the deposit's POS shift closed: the closed drawer "
        "is never touched) or EARNINGS (a mispriced delivery, a bonus). Another person approves it.",
        who=f"{MANAGERS}, delivery managers",
        permission=Perm.RIDER_PAY_ADJUST_REQUEST,
        scope="outlet",
        rules="Non-zero, |amount| <= RIDER_ADJUSTMENT_MAX_PAISE (422). Not your own pay / cash (403 "
        "RIDER_REVIEW_SELF). A CASH correction of an entry whose POS shift is still OPEN -> 409 "
        "RIDER_ADJUSTMENT_USE_REVERSAL (reverse the deposit instead). It EXPIRES undecided after "
        f"RIDER_ADJUSTMENT_EXPIRY_DAYS (`expires_at`). {_KEY_RULE}",
        side_effects="Audited (`rider_pay.adjustment.request`). Nothing moves until it is approved.",
    ),
    operation_id="admin_rider_adjustments_request",
    response_model=Envelope[AdjustmentOut],
    status_code=201,
    responses=responses_for(
        *WRITE,
        E.RIDER_REVIEW_SELF,
        E.RIDER_ADJUSTMENT_USE_REVERSAL,
        E.IDEMPOTENCY_KEY_REUSED,
        E.IDEMPOTENCY_IN_PROGRESS,
    ),
)
@require_permissions(Perm.RIDER_PAY_ADJUST_REQUEST, outlet_param="outlet_id")
async def request_adjustment(
    outlet_id: uuid.UUID,
    rider_id: uuid.UUID,
    body: AdjustmentIn,
    idempotency_key: IdemKey,
    request: Request,
    uow: Uow,
    access: AdminAccess,
) -> dict[str, Any]:
    """Request a rider adjustment."""
    req = AdjustmentRequest(
        target=AdjustmentTarget(body.target),
        amount_paise=body.amount_paise,
        reason=body.reason,
        related_entry_id=body.related_entry_id,
    )
    data, replayed = await _desk(request, uow, access).request(
        outlet_id=outlet_id, rider_id=rider_id, key=idempotency_key, req=req
    )
    out = AdjustmentOut.model_validate(data).model_dump(mode="json")
    return ok(out, message="Already requested" if replayed else "Adjustment requested")


@router.get(
    "/rider-adjustments",
    tags=[TAG],
    summary="This outlet's rider adjustments",
    description=describe(
        "Adjustments newest first; `status=REQUESTED` is the approval queue.",
        who=f"{MANAGERS}, delivery managers, accountants",
        permission=Perm.RIDER_PAY_READ,
        scope="outlet",
        notes="**PERF:** ix_rider_adjustments_pending (partial) for REQUESTED.",
    ),
    operation_id="admin_rider_adjustments_list",
    response_model=Envelope[list[AdjustmentOut]],
    responses=responses_for(*READ),
)
@require_permissions(Perm.RIDER_PAY_READ, outlet_param="outlet_id")
async def adjustments(
    outlet_id: uuid.UUID,
    request: Request,
    uow: Uow,
    access: AdminAccess,
    status: AdjustmentStatus | None = None,
    limit: Annotated[int, Query(ge=1, le=ADJUSTMENT_LIST_MAX)] = 50,
) -> dict[str, Any]:
    """This outlet's rider adjustments."""
    rows = await _desk(request, uow, access).adjustments(outlet_id, status, limit)
    return ok([AdjustmentOut.model_validate(a, from_attributes=True).model_dump(mode="json") for a in rows])


_DECIDE_RULES = (
    "Not your own request (403 ADJUSTMENT_SELF_APPROVAL), not your own pay / cash (403 RIDER_REVIEW_SELF); `version` "
    "= the one you saw (409 STALE_VERSION); a decided request -> 409 ADJUSTMENT_NOT_PENDING (never twice: only the "
    "same Idempotency-Key replays the first answer); past `expires_at` -> 409 RIDER_ADJUSTMENT_EXPIRED. " + _KEY_RULE
)
_DECIDE_ERRORS = (
    *WRITE,
    E.ADJUSTMENT_SELF_APPROVAL,
    E.ADJUSTMENT_NOT_PENDING,
    E.RIDER_REVIEW_SELF,
    E.RIDER_ADJUSTMENT_EXPIRED,
    E.IDEMPOTENCY_KEY_REUSED,
    E.IDEMPOTENCY_IN_PROGRESS,
)


@router.post(
    "/rider-adjustments/{adjustment_id}/approve",
    tags=[TAG],
    summary="Approve a rider adjustment",
    description=describe(
        "Apply someone else's request: one row in the CASH or EARNINGS ledger and the rider's balance.",
        who=f"{MANAGERS}, accountants",
        permission=Perm.RIDER_PAY_ADJUST_APPROVE,
        scope="outlet",
        rules=f"{_DECIDE_RULES} A balance never goes below 0 (409 RIDER_ADJUSTMENT_INSUFFICIENT). |amount| above "
        "RIDER_ADJUSTMENT_LARGE_PAISE also needs rider_pay:adjust_approve_large (403 RIDER_ADJUSTMENT_LARGE).",
        side_effects="Ledger row + balance + status: one transaction. Event RiderAdjustmentApproved. Audited "
        "(`rider_pay.adjustment.approve`). **Locks:** the adjustment row, then the rider row.",
    ),
    operation_id="admin_rider_adjustments_approve",
    response_model=Envelope[AdjustmentOut],
    responses=responses_for(*_DECIDE_ERRORS, E.RIDER_ADJUSTMENT_INSUFFICIENT, E.RIDER_ADJUSTMENT_LARGE),
)
@require_permissions(Perm.RIDER_PAY_ADJUST_APPROVE, outlet_param="outlet_id")
async def approve_adjustment(
    outlet_id: uuid.UUID,
    adjustment_id: uuid.UUID,
    body: DecideIn,
    idempotency_key: IdemKey,
    request: Request,
    uow: Uow,
    access: AdminAccess,
) -> dict[str, Any]:
    """Approve a rider adjustment."""
    data, replayed = await _desk(request, uow, access).decide(
        outlet_id=outlet_id, adjustment_id=adjustment_id, version=body.version, key=idempotency_key, approve=True
    )
    out = AdjustmentOut.model_validate(data).model_dump(mode="json")
    return ok(out, message="Already approved" if replayed else "Adjustment approved")


@router.post(
    "/rider-adjustments/{adjustment_id}/reject",
    tags=[TAG],
    summary="Reject a rider adjustment",
    description=describe(
        "Refuse someone else's request; nothing moves.",
        who=f"{MANAGERS}, accountants",
        permission=Perm.RIDER_PAY_ADJUST_APPROVE,
        scope="outlet",
        rules=_DECIDE_RULES,
        side_effects="Audited (`rider_pay.adjustment.reject`).",
    ),
    operation_id="admin_rider_adjustments_reject",
    response_model=Envelope[AdjustmentOut],
    responses=responses_for(*_DECIDE_ERRORS),
)
@require_permissions(Perm.RIDER_PAY_ADJUST_APPROVE, outlet_param="outlet_id")
async def reject_adjustment(
    outlet_id: uuid.UUID,
    adjustment_id: uuid.UUID,
    body: DecideIn,
    idempotency_key: IdemKey,
    request: Request,
    uow: Uow,
    access: AdminAccess,
) -> dict[str, Any]:
    """Reject a rider adjustment."""
    data, replayed = await _desk(request, uow, access).decide(
        outlet_id=outlet_id, adjustment_id=adjustment_id, version=body.version, key=idempotency_key, approve=False
    )
    out = AdjustmentOut.model_validate(data).model_dump(mode="json")
    return ok(out, message="Already rejected" if replayed else "Adjustment rejected")
