"""
PURPOSE:    Rider payouts at an outlet (9c-2b-1, ADR 0045): a rider's payout account (set / read), payout batches
            (draft / list / read / approve / cancel).
LAYER:      modules / delivery (HTTP)
DEPENDS ON: delivery (payouts, pay_schemas), rbac.dependencies, api.docs
USED BY:    app.api.admin_app

RULES: every route is checked at the OUTLET's scope; a rider / batch of another outlet is "not found" (404): pay
belongs to the rider's home outlet. The full account number is accepted by the PUT, handed once to the bank
(9c-2b-2: beneficiary registration) and never stored, logged or returned. Sending approved lines is the
`rider-payouts` consumer's and the delivery.payouts_send job's (payout_sender), never a request's. A rider reads
their own payouts at GET /rider/payouts.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, Query, Request

from app.api.docs import describe
from app.common.static_data.error_codes import ErrorCode as E
from app.common.static_data.permissions_catalogue import Permission as Perm
from app.common.static_data.rider_pay import PAYOUT_LIST_MAX, PayoutBatchStatus
from app.core.exceptions import NotFoundError
from app.core.middleware.errors import responses_for
from app.core.responses import Envelope, ok
from app.core.uow import UnitOfWork
from app.modules.auth.dependencies import get_request_uow
from app.modules.delivery.models import RiderPayoutAccount
from app.modules.delivery.pay_schemas import (
    AccountIn,
    AccountOut,
    PayoutBatchDetailOut,
    PayoutBatchOut,
    PayoutCancelIn,
    PayoutDecideIn,
    PayoutDraftOut,
    PayoutLineOut,
)
from app.modules.delivery.payouts import AccountRequest, RiderPayouts
from app.modules.rbac.dependencies import AdminAccess, require_permissions

router = APIRouter(prefix="/outlets/{outlet_id}")
TAG = "Admin - Rider payouts"
AUTH = (E.UNAUTHORIZED, E.TOKEN_INVALID, E.TOKEN_EXPIRED, E.TOKEN_REVOKED, E.WRONG_AUDIENCE)
READ = (*AUTH, E.PERMISSION_DENIED, E.RATE_LIMITED, E.NOT_FOUND, E.VALIDATION_ERROR)
WRITE = (*READ, E.STALE_VERSION)
KEYED = (E.IDEMPOTENCY_KEY_REUSED, E.IDEMPOTENCY_IN_PROGRESS)
Uow = Annotated[UnitOfWork, Depends(get_request_uow)]
IdemKey = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=200)]
MANAGERS = "Outlet managers of this outlet, accountants (or head office)"
_KEY_RULE = (
    "**Idempotency-Key header is required** (8-80 chars `A-Z a-z 0-9 _ -`): the same key + the same body replays the "
    "first answer and writes nothing; the same key + another body -> 409 IDEMPOTENCY_KEY_REUSED."
)


def _payouts(request: Request, uow: UnitOfWork, access: AdminAccess) -> RiderPayouts:
    return RiderPayouts(uow, request.state.container, access.principal, access.permissions)


def _account_out(p: RiderPayouts, a: RiderPayoutAccount) -> dict[str, Any]:
    out = AccountOut(
        rider_id=a.rider_id,
        holder_name=a.holder_name,
        ifsc=a.ifsc,
        last4=a.last4,
        changed_by=a.changed_by,
        changed_at=a.changed_at,
        payable_from=p.on_hold_until(a),
        registered=a.beneficiary_ref is not None,
        failed_at=a.failed_at,
        failure_code=a.failure_code,
        version=a.version,
    )
    return out.model_dump(mode="json")


# ================================================================ payout accounts
@router.put(
    "/riders/{rider_id}/payout-account",
    tags=[TAG],
    summary="Set a rider's payout account",
    description=describe(
        "Create or replace where the rider's payouts go: the holder's name, the IFSC and the account number. The bank "
        "registers the account first; only its reference and the LAST 4 digits are kept: the number is checked "
        "(9-18 digits), handed to the bank once and dropped, never stored, logged or returned.",
        who=MANAGERS,
        permission=Perm.RIDER_PAY_PAYOUT_ACCOUNT,
        scope="outlet",
        rules="Never your own account (403 RIDER_REVIEW_SELF; the database refuses it too). EVERY set or change "
        "starts a hold: drafts skip the rider (ACCOUNT_ON_HOLD) until `payable_from` (RIDER_PAYOUT_ACCOUNT_HOLD_HOURS "
        "later), because a redirected account is the classic payout fraud. A draft already made keeps the account it "
        "snapshotted. The bank down / slow -> 503 RIDER_PAYOUT_BANK_UNAVAILABLE; the bank refuses the account -> "
        "422 RIDER_PAYOUT_ACCOUNT_REJECTED (`data.bank_code`); nothing is saved either way. A new set also clears an "
        "earlier refused transfer (ACCOUNT_FAILED).",
        side_effects="One call to the payout bank (beneficiary registration, before any write; at most "
        "PAYOUT_BANK_TIMEOUT_S). Audited (`rider_pay.payout_account.set`: IFSC, last 4 and whether it is "
        "registered, never the name or the number).",
        notes="**PERF:** one upsert (INSERT ... ON CONFLICT) + 2 reads, plus the bank call.",
    ),
    operation_id="admin_rider_payout_account_set",
    response_model=Envelope[AccountOut],
    responses=responses_for(
        *WRITE, E.RIDER_REVIEW_SELF, E.RIDER_PAYOUT_BANK_UNAVAILABLE, E.RIDER_PAYOUT_ACCOUNT_REJECTED
    ),
)
@require_permissions(Perm.RIDER_PAY_PAYOUT_ACCOUNT, outlet_param="outlet_id")
async def set_payout_account(
    outlet_id: uuid.UUID, rider_id: uuid.UUID, body: AccountIn, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Set a rider's payout account."""
    p = _payouts(request, uow, access)
    req = AccountRequest(holder_name=body.holder_name, ifsc=body.ifsc, account_number=body.account_number)
    account = await p.set_account(outlet_id=outlet_id, rider_id=rider_id, req=req)
    return ok(_account_out(p, account), message="Payout account saved")


@router.get(
    "/riders/{rider_id}/payout-account",
    tags=[TAG],
    summary="A rider's payout account",
    description=describe(
        "Where the rider's payouts go (IFSC, holder, last 4 digits) and from when a draft may pay it.",
        who=f"{MANAGERS}, delivery managers",
        permission=Perm.RIDER_PAY_READ,
        scope="outlet",
        rules="404 when the rider has none.",
        notes="**PERF:** 2 primary-key reads.",
    ),
    operation_id="admin_rider_payout_account_get",
    response_model=Envelope[AccountOut],
    responses=responses_for(*READ),
)
@require_permissions(Perm.RIDER_PAY_READ, outlet_param="outlet_id")
async def payout_account(
    outlet_id: uuid.UUID, rider_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """A rider's payout account."""
    p = _payouts(request, uow, access)
    account = await p.account(outlet_id, rider_id)
    if account is None:
        raise NotFoundError("This rider has no payout account")
    return ok(_account_out(p, account))


# ================================================================ batches
@router.post(
    "/rider-payouts",
    tags=[TAG],
    summary="Draft a payout batch",
    description=describe(
        "A payout of every rider of this outlet whose earnings balance is at least RIDER_PAYOUT_MIN_PAISE, for the "
        "WHOLE balance, to the account each one has. The money leaves the balances NOW (a PAYOUT entry each), so "
        "nothing can deduct or adjust it away while it waits; cancelling (or expiry) gives it back. Each rider's pay "
        "period closes (the deduction cap starts again from 0). Another person approves the draft.",
        who=MANAGERS,
        permission=Perm.RIDER_PAY_PAYOUT_DRAFT,
        scope="outlet",
        rules="One draft per outlet at a time (409 RIDER_PAYOUT_DRAFT_EXISTS). Riders with no account, one set / "
        "changed within RIDER_PAYOUT_ACCOUNT_HOLD_HOURS, one the bank never registered (entered before the bank "
        "step) or one the bank refused a transfer to are returned in `skipped` with the reason and keep their "
        "balance. Nobody "
        "payable -> 409 RIDER_PAYOUT_NOTHING_TO_PAY (with `skipped`). At most 500 riders per batch (the rest: the "
        "next batch). The draft EXPIRES unapproved after RIDER_PAYOUT_DRAFT_EXPIRY_HOURS. Inactive riders are paid "
        f"too (they are still owed). {_KEY_RULE}",
        side_effects="Lines + PAYOUT ledger rows + balances / new pay periods + the batch: one transaction. Event "
        "RiderPayoutDrafted. Audited (`rider_pay.payout.draft`). **Locks:** the outlet's draft slot (the batch "
        "row's unique index), then the riders (id order, all at once).",
        notes="**PERF:** constant statement count whatever the number of riders (set-based writes).",
    ),
    operation_id="admin_rider_payouts_draft",
    response_model=Envelope[PayoutDraftOut],
    status_code=201,
    responses=responses_for(*WRITE, *KEYED, E.RIDER_PAYOUT_DRAFT_EXISTS, E.RIDER_PAYOUT_NOTHING_TO_PAY),
)
@require_permissions(Perm.RIDER_PAY_PAYOUT_DRAFT, outlet_param="outlet_id")
async def draft_payout(
    outlet_id: uuid.UUID, idempotency_key: IdemKey, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Draft a payout batch."""
    data, replayed = await _payouts(request, uow, access).draft(outlet_id=outlet_id, key=idempotency_key)
    out = PayoutDraftOut.model_validate(data).model_dump(mode="json")
    return ok(out, message="Already drafted" if replayed else "Payout drafted")


@router.get(
    "/rider-payouts",
    tags=[TAG],
    summary="This outlet's payout batches",
    description=describe(
        "Payout batches newest first; `status=DRAFT` is the approval queue (at most one).",
        who=f"{MANAGERS}, delivery managers",
        permission=Perm.RIDER_PAY_READ,
        scope="outlet",
        notes="**PERF:** ix_rider_payout_batches_outlet (one statement).",
    ),
    operation_id="admin_rider_payouts_list",
    response_model=Envelope[list[PayoutBatchOut]],
    responses=responses_for(*READ),
)
@require_permissions(Perm.RIDER_PAY_READ, outlet_param="outlet_id")
async def payout_batches(
    outlet_id: uuid.UUID,
    request: Request,
    uow: Uow,
    access: AdminAccess,
    status: PayoutBatchStatus | None = None,
    limit: Annotated[int, Query(ge=1, le=PAYOUT_LIST_MAX)] = 20,
) -> dict[str, Any]:
    """This outlet's payout batches."""
    rows = await _payouts(request, uow, access).batches(outlet_id, status, limit)
    return ok([PayoutBatchOut.model_validate(b, from_attributes=True).model_dump(mode="json") for b in rows])


@router.get(
    "/rider-payouts/{batch_id}",
    tags=[TAG],
    summary="A payout batch and its lines",
    description=describe(
        "The batch and every line: the rider, the amount, the account it goes to (IFSC, last 4, holder) and when that "
        "account last changed before the draft (look twice at a recent change before approving).",
        who=f"{MANAGERS}, delivery managers",
        permission=Perm.RIDER_PAY_READ,
        scope="outlet",
        notes="**PERF:** 2 statements (uq_rider_payout_lines_batch_rider).",
    ),
    operation_id="admin_rider_payouts_get",
    response_model=Envelope[PayoutBatchDetailOut],
    responses=responses_for(*READ),
)
@require_permissions(Perm.RIDER_PAY_READ, outlet_param="outlet_id")
async def payout_batch(
    outlet_id: uuid.UUID, batch_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """A payout batch and its lines."""
    batch, lines = await _payouts(request, uow, access).batch(outlet_id, batch_id)
    base = PayoutBatchOut.model_validate(batch, from_attributes=True).model_dump()
    out = PayoutBatchDetailOut(**base, lines=[PayoutLineOut.model_validate(dict(r._mapping)) for r in lines])
    return ok(out.model_dump(mode="json"))


_DECIDE_RULES = (
    "`version` = the one you saw (409 STALE_VERSION); a decided batch -> 409 RIDER_PAYOUT_NOT_DRAFT (only the same "
    "Idempotency-Key replays the first answer). " + _KEY_RULE
)


@router.post(
    "/rider-payouts/{batch_id}/approve",
    tags=[TAG],
    summary="Approve a payout batch",
    description=describe(
        "Approve someone else's draft. The money already left the balances at the draft; the approval starts the "
        "sending: the `rider-payouts` consumer sends each line to the bank (the line's id is the transfer key, so a "
        "line is never paid twice), and the delivery.payouts_send job sends whatever it could not. Follow the lines "
        "at GET /rider-payouts/{batch_id} (SENDING -> PAID / FAILED); the batch is COMPLETED once the bank answered "
        "for every line. A FAILED line's money goes back to the rider's balance.",
        who=MANAGERS,
        permission=Perm.RIDER_PAY_PAYOUT_APPROVE,
        scope="outlet",
        rules=f"Not your own draft (403 RIDER_PAYOUT_SELF_APPROVAL; the database refuses it too), not a batch that "
        "pays you (403 RIDER_REVIEW_SELF). Past `expires_at` -> 409 RIDER_PAYOUT_EXPIRED. A total above "
        "RIDER_PAYOUT_LARGE_BATCH_PAISE also needs `rider_pay:payout_approve_large` (403 RIDER_PAYOUT_LARGE). "
        f"{_DECIDE_RULES}",
        side_effects="The batch and its lines APPROVED: one transaction. Event RiderPayoutApproved. Audited "
        "(`rider_pay.payout.approve`). **Locks:** the batch row.",
    ),
    operation_id="admin_rider_payouts_approve",
    response_model=Envelope[PayoutBatchOut],
    responses=responses_for(
        *WRITE,
        *KEYED,
        E.RIDER_PAYOUT_NOT_DRAFT,
        E.RIDER_PAYOUT_EXPIRED,
        E.RIDER_PAYOUT_SELF_APPROVAL,
        E.RIDER_PAYOUT_LARGE,
        E.RIDER_REVIEW_SELF,
    ),
)
@require_permissions(Perm.RIDER_PAY_PAYOUT_APPROVE, outlet_param="outlet_id")
async def approve_payout(
    outlet_id: uuid.UUID,
    batch_id: uuid.UUID,
    body: PayoutDecideIn,
    idempotency_key: IdemKey,
    request: Request,
    uow: Uow,
    access: AdminAccess,
) -> dict[str, Any]:
    """Approve a payout batch."""
    data, replayed = await _payouts(request, uow, access).decide(
        outlet_id=outlet_id, batch_id=batch_id, version=body.version, key=idempotency_key, approve=True
    )
    out = PayoutBatchOut.model_validate(data).model_dump(mode="json")
    return ok(out, message="Already approved" if replayed else "Payout approved")


@router.post(
    "/rider-payouts/{batch_id}/cancel",
    tags=[TAG],
    summary="Cancel a payout draft",
    description=describe(
        "Cancel a draft: every line's money goes back to its rider's balance (a PAYOUT_REVERSAL entry each), in the "
        "rider's current pay period.",
        who=MANAGERS,
        permission=Perm.RIDER_PAY_PAYOUT_DRAFT,
        scope="outlet",
        rules=f"A DRAFT only (an approved batch cannot be cancelled here). A note is required. {_DECIDE_RULES}",
        side_effects="Reversal rows + balances + lines REVERSED + the batch CANCELLED: one transaction. Event "
        "RiderPayoutCancelled. Audited (`rider_pay.payout.cancel`). **Locks:** the batch row, then the riders (id "
        "order).",
    ),
    operation_id="admin_rider_payouts_cancel",
    response_model=Envelope[PayoutBatchOut],
    responses=responses_for(*WRITE, *KEYED, E.RIDER_PAYOUT_NOT_DRAFT, E.RIDER_PAYOUT_EXPIRED),
)
@require_permissions(Perm.RIDER_PAY_PAYOUT_DRAFT, outlet_param="outlet_id")
async def cancel_payout(
    outlet_id: uuid.UUID,
    batch_id: uuid.UUID,
    body: PayoutCancelIn,
    idempotency_key: IdemKey,
    request: Request,
    uow: Uow,
    access: AdminAccess,
) -> dict[str, Any]:
    """Cancel a payout draft."""
    data, replayed = await _payouts(request, uow, access).decide(
        outlet_id=outlet_id,
        batch_id=batch_id,
        version=body.version,
        key=idempotency_key,
        approve=False,
        note=body.note,
    )
    out = PayoutBatchOut.model_validate(data).model_dump(mode="json")
    return ok(out, message="Already cancelled" if replayed else "Payout cancelled")
