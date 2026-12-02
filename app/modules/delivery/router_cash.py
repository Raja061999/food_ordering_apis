"""
PURPOSE:    Rider COD cash at an outlet (9c-1, ADR 0043): the riders holding cash (most first, keyset-paged, with the
            outlet's totals), a rider's cash entries and per-shift figures, a deposit into the cashier's open POS
            drawer (SETTLE / PARTIAL, Idempotency-Key required) and the reversal of a deposit while that drawer is
            still open.
LAYER:      modules / delivery (HTTP)
DEPENDS ON: delivery (cash, schemas), rbac.dependencies, api.docs
USED BY:    app.api.admin_app

RULES: every route is checked at the OUTLET's scope; a rider (or entry) of another outlet is "not found" (404): the
cash belongs to the rider's home outlet and is handed in only there. The rider reads their own cash at
GET /rider/cash (router_rider), never through these routes.
"""

from __future__ import annotations

import base64
import binascii
import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, Query, Request

from app.api.docs import describe
from app.common.static_data.error_codes import ErrorCode as E
from app.common.static_data.permissions_catalogue import Permission as Perm
from app.common.static_data.rider_cash import CASH_LIST_MAX, SHIFT_LIST_MAX
from app.core.exceptions import InvalidInputError
from app.core.middleware.errors import responses_for
from app.core.responses import Envelope, ok
from app.core.uow import UnitOfWork
from app.modules.auth.dependencies import get_request_uow
from app.modules.delivery.cash import DepositRequest, RiderCashDesk
from app.modules.delivery.schemas import (
    CashDepositIn,
    CashDepositOut,
    CashEntryOut,
    CashReverseIn,
    HoldingRiderOut,
    OutletCashOut,
    OutletCashTotalsOut,
    ShiftCashOut,
)
from app.modules.rbac.dependencies import AdminAccess, require_permissions

router = APIRouter(prefix="/outlets/{outlet_id}")
TAG = "Admin - Rider cash"
AUTH = (E.UNAUTHORIZED, E.TOKEN_INVALID, E.TOKEN_EXPIRED, E.TOKEN_REVOKED, E.WRONG_AUDIENCE)
READ = (*AUTH, E.PERMISSION_DENIED, E.RATE_LIMITED, E.NOT_FOUND, E.VALIDATION_ERROR)
WRITE = (*READ, E.STALE_VERSION)
Uow = Annotated[UnitOfWork, Depends(get_request_uow)]


def _desk(request: Request, uow: UnitOfWork, access: AdminAccess) -> RiderCashDesk:
    return RiderCashDesk(uow, request.state.container, access.principal, access.permissions)


def _cursor(cash: int, rider_id: uuid.UUID) -> str:
    return base64.urlsafe_b64encode(f"{cash}:{rider_id}".encode()).decode()


def _uncursor(value: str | None) -> tuple[int, uuid.UUID] | None:
    if not value:
        return None
    try:
        cash, rid = base64.urlsafe_b64decode(value.encode()).decode().split(":", 1)
        return int(cash), uuid.UUID(rid)
    except (ValueError, binascii.Error):
        raise InvalidInputError("`after` is not a cursor from this list.") from None


@router.get(
    "/rider-cash",
    tags=[TAG],
    summary="Riders holding cash here",
    description=describe(
        "The outlet's riders holding cash-on-delivery, most first, and the outlet's totals (riders holding, cash out "
        "with riders, open shortfalls, held longer than RIDER_CASH_MAX_HOLD_HOURS).",
        who="Cashiers, outlet / delivery managers of this outlet (or head office, accountants)",
        permission=Perm.RIDER_CASH_READ,
        scope="outlet",
        notes="Keyset-paged: pass `next_cursor` as `after`. The totals cover ALL the outlet's riders, not the page. "
        "**PERF:** ix_riders_holding_cash (partial: riders with cash) + one aggregate over the outlet's riders.",
    ),
    operation_id="admin_rider_cash_holding",
    response_model=Envelope[OutletCashOut],
    responses=responses_for(*READ),
)
@require_permissions(Perm.RIDER_CASH_READ, outlet_param="outlet_id")
async def holding(
    outlet_id: uuid.UUID,
    request: Request,
    uow: Uow,
    access: AdminAccess,
    after: Annotated[str | None, Query(max_length=200)] = None,
    limit: Annotated[int, Query(ge=1, le=CASH_LIST_MAX)] = 50,
) -> dict[str, Any]:
    """Riders holding cash here."""
    rows, totals = await _desk(request, uow, access).holding(outlet_id, after=_uncursor(after), limit=limit)
    page = rows[:limit]
    riders = [
        HoldingRiderOut(
            rider_id=r[0],
            admin_user_id=r[1],
            name=r[2],
            cash_in_hand_paise=r[3],
            shortfall_open_paise=r[4],
            cash_held_since=r[5],
            on_duty=r[6],
        )
        for r in page
    ]
    out = OutletCashOut(
        riders=riders,
        totals=OutletCashTotalsOut(**totals),
        next_cursor=_cursor(page[-1][3], page[-1][0]) if len(rows) > limit else None,
    )
    return ok(out.model_dump(mode="json"))


@router.get(
    "/riders/{rider_id}/cash/entries",
    tags=[TAG],
    summary="A rider's cash entries",
    description=describe(
        "The rider's cash ledger, newest first: collections (HELD with the rider / DEPOSITED), deposits, variances, "
        "reversals. Amounts are the effect on the rider's cash in hand.",
        who="Cashiers, outlet / delivery managers of this outlet",
        permission=Perm.RIDER_CASH_READ,
        scope="outlet",
    ),
    operation_id="admin_rider_cash_entries",
    response_model=Envelope[list[CashEntryOut]],
    responses=responses_for(*READ),
)
@require_permissions(Perm.RIDER_CASH_READ, outlet_param="outlet_id")
async def entries(
    outlet_id: uuid.UUID,
    rider_id: uuid.UUID,
    request: Request,
    uow: Uow,
    access: AdminAccess,
    limit: Annotated[int, Query(ge=1, le=CASH_LIST_MAX)] = 50,
) -> dict[str, Any]:
    """A rider's cash entries."""
    rows = await _desk(request, uow, access).entries(outlet_id, rider_id, limit)
    return ok([CashEntryOut.of(e).model_dump(mode="json") for e in rows])


@router.get(
    "/riders/{rider_id}/cash/shifts",
    tags=[TAG],
    summary="A rider's cash per shift",
    description=describe(
        "Per rider shift, newest first: cash collected, deposited, variance and reversed. A shift owns everything "
        "from its start until the next shift starts, so cash handed in after going off duty counts for its shift.",
        who="Cashiers, outlet / delivery managers of this outlet",
        permission=Perm.RIDER_CASH_READ,
        scope="outlet",
        notes="**PERF:** one statement (ix_rider_shifts_rider, ix_rider_cash_ledger_rider).",
    ),
    operation_id="admin_rider_cash_shifts",
    response_model=Envelope[list[ShiftCashOut]],
    responses=responses_for(*READ),
)
@require_permissions(Perm.RIDER_CASH_READ, outlet_param="outlet_id")
async def shifts(
    outlet_id: uuid.UUID,
    rider_id: uuid.UUID,
    request: Request,
    uow: Uow,
    access: AdminAccess,
    limit: Annotated[int, Query(ge=1, le=SHIFT_LIST_MAX)] = 20,
) -> dict[str, Any]:
    """A rider's cash per shift."""
    rows = await _desk(request, uow, access).shifts(outlet_id, rider_id, limit)
    out = [
        ShiftCashOut(
            shift_id=r.id,
            started_at=r.started_at,
            ended_at=r.ended_at,
            collected_paise=r.collected_paise,
            collections=r.collections,
            deposited_paise=r.deposited_paise,
            variance_paise=r.variance_paise,
            reversed_paise=r.reversed_paise,
        ).model_dump(mode="json")
        for r in rows
    ]
    return ok(out)


@router.post(
    "/riders/{rider_id}/cash/deposits",
    tags=[TAG],
    summary="Take a rider's cash into your drawer",
    description=describe(
        "Count the rider's cash-on-delivery into YOUR open POS drawer. SETTLE: everything; the rider's balance goes "
        "to 0, a difference is recorded as a variance (short: an open shortfall for 9c-2; over: flagged for review, "
        "never credited). PARTIAL: some of it (0 < counted < balance), no variance.",
        who="Cashiers / outlet managers of this outlet with an open POS shift here",
        permission=Perm.RIDER_CASH_DEPOSIT,
        scope="outlet",
        rules="`Idempotency-Key` header REQUIRED (a retried tap returns the first answer, nothing twice). "
        "`expected_balance_paise` = the balance you were shown: 409 RIDER_CASH_BALANCE_CHANGED (with the current "
        "balance) when a delivery finished meanwhile. Not your own cash (403 RIDER_CASH_SELF_DEPOSIT). Your shift "
        "must be OPEN here (409 POS_SHIFT_REQUIRED). A SETTLE variance needs `reason_code` (422). 409 "
        "RIDER_CASH_NOTHING_HELD at a zero balance.",
        side_effects="Ledger DEPOSIT (+ VARIANCE) rows, a RIDER_CASH_DEPOSIT drawer movement (its own Z-report "
        "line, not sales), the rider's balance: ONE transaction. Events RiderCashDeposited (+ RiderCashVariance). "
        "Audited (`rider_cash.deposit`). **Locks:** rider row, then your POS shift (FOR SHARE).",
    ),
    operation_id="admin_rider_cash_deposit",
    response_model=Envelope[CashDepositOut],
    responses=responses_for(
        *WRITE,
        E.RIDER_CASH_BALANCE_CHANGED,
        E.RIDER_CASH_NOTHING_HELD,
        E.RIDER_CASH_SELF_DEPOSIT,
        E.RIDER_CASH_VARIANCE_REASON_REQUIRED,
        E.POS_SHIFT_REQUIRED,
        E.IDEMPOTENCY_KEY_REUSED,
    ),
)
@require_permissions(Perm.RIDER_CASH_DEPOSIT, outlet_param="outlet_id")
async def deposit(
    outlet_id: uuid.UUID,
    rider_id: uuid.UUID,
    body: CashDepositIn,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=8, max_length=80)],
    request: Request,
    uow: Uow,
    access: AdminAccess,
) -> dict[str, Any]:
    """Take a rider's cash into your drawer."""
    req = DepositRequest(
        counted_paise=body.counted_paise,
        expected_balance_paise=body.expected_balance_paise,
        mode=body.mode,
        reason_code=body.reason_code.value if body.reason_code else None,
        note=body.note,
    )
    data = await _desk(request, uow, access).deposit(
        outlet_id=outlet_id, rider_id=rider_id, key=idempotency_key, req=req
    )
    return ok(CashDepositOut.model_validate(data).model_dump(mode="json"), message="Cash taken in")


@router.post(
    "/rider-cash/entries/{entry_id}/reverse",
    tags=[TAG],
    summary="Reverse a rider cash deposit",
    description=describe(
        "Undo a deposit (and its variance) taken into a drawer that is STILL OPEN: the exact negative rows, the "
        "collections it settled back with the rider, the cash back out of the drawer.",
        who="Outlet managers of this outlet",
        permission=Perm.RIDER_CASH_REVERSE,
        scope="outlet",
        rules="Only a DEPOSIT (or a settle's own VARIANCE with no deposit), once (409 RIDER_CASH_NOT_REVERSIBLE: "
        "already reversed, not a deposit, its shift closed, or the drawer no longer holds the cash). After the "
        "shift closes it is an adjustment (9c-2). `reason` required.",
        side_effects="REVERSAL rows + a RIDER_CASH_REVERSAL drawer movement + the rider's balance: one transaction. "
        "Event RiderCashReversed. Audited (`rider_cash.reverse`).",
    ),
    operation_id="admin_rider_cash_reverse",
    response_model=Envelope[list[CashEntryOut]],
    responses=responses_for(*WRITE, E.RIDER_CASH_NOT_REVERSIBLE),
)
@require_permissions(Perm.RIDER_CASH_REVERSE, outlet_param="outlet_id")
async def reverse(
    outlet_id: uuid.UUID, entry_id: uuid.UUID, body: CashReverseIn, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Reverse a rider cash deposit."""
    rows = await _desk(request, uow, access).reverse(outlet_id=outlet_id, entry_id=entry_id, reason=body.reason)
    return ok([CashEntryOut.of(e).model_dump(mode="json") for e in rows], message="Deposit reversed")
