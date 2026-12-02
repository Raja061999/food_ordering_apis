"""
PURPOSE:    Admin wallet endpoints (6b): a customer's wallet (`wallet:read`), staff adjustments with maker-checker
            approval (request: `wallet:adjust_request`; approve / reject: `wallet:adjust_approve`, never by the
            requester), pending adjustments (`wallet:read`).
LAYER:      modules / wallet (HTTP)
DEPENDS ON: wallet (adjustments, service, schemas), rbac.dependencies, api.docs
USED BY:    app.api.admin_app
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request, status

from app.api.docs import describe
from app.common.static_data.error_codes import ErrorCode as E
from app.common.static_data.permissions_catalogue import Permission as Perm
from app.core.middleware.errors import responses_for
from app.core.responses import Envelope, ok
from app.core.uow import UnitOfWork
from app.modules.auth.dependencies import get_request_uow
from app.modules.rbac.dependencies import AdminAccess, require_permissions
from app.modules.wallet.adjustments import WalletAdjustmentService
from app.modules.wallet.schemas import AdjustmentIn, AdjustmentOut, DecisionIn, WalletOut
from app.modules.wallet.service import PAGE_MAX, wallet_view

router = APIRouter(prefix="/wallets")
TAG = "Admin - Wallets"
AUTH = (E.UNAUTHORIZED, E.TOKEN_INVALID, E.TOKEN_EXPIRED, E.TOKEN_REVOKED, E.WRONG_AUDIENCE)
READ = (*AUTH, E.PERMISSION_DENIED, E.RATE_LIMITED)
STAFF = "Staff with the permission (global grant)"
Uow = Annotated[UnitOfWork, Depends(get_request_uow)]


def _service(request: Request, uow: UnitOfWork, access: AdminAccess) -> WalletAdjustmentService:
    return WalletAdjustmentService(uow, request.state.container, access.principal)


@router.get(
    "/adjustments",
    tags=[TAG],
    summary="Adjustments waiting for approval",
    description=describe("Requested staff credits / debits, oldest first.", who=STAFF, permission=Perm.WALLET_READ),
    operation_id="admin_wallets_adjustments_pending",
    response_model=Envelope[list[AdjustmentOut]],
    responses=responses_for(*READ, E.VALIDATION_ERROR),
)
@require_permissions(Perm.WALLET_READ)
async def pending(
    request: Request, uow: Uow, access: AdminAccess, limit: Annotated[int, Query(ge=1, le=200)] = 50
) -> dict[str, Any]:
    """Pending adjustments."""
    rows = await _service(request, uow, access).pending(limit=limit)
    return ok([AdjustmentOut.of(r).model_dump(mode="json") for r in rows])


@router.get(
    "/{customer_id}",
    tags=[TAG],
    summary="A customer's wallet",
    description=describe("Balance and movements, newest first.", who=STAFF, permission=Perm.WALLET_READ),
    operation_id="admin_wallets_get",
    response_model=Envelope[WalletOut],
    responses=responses_for(*READ, E.VALIDATION_ERROR),
)
@require_permissions(Perm.WALLET_READ)
async def get_wallet(
    customer_id: uuid.UUID,
    request: Request,
    uow: Uow,
    access: AdminAccess,
    limit: Annotated[int, Query(ge=1, le=PAGE_MAX)] = 20,
    cursor: Annotated[str | None, Query(max_length=200)] = None,
) -> dict[str, Any]:
    """A customer's wallet."""
    view = await wallet_view(uow.session, request.state.container.settings, customer_id, limit=limit, cursor=cursor)
    return ok(view.model_dump(mode="json"))


@router.post(
    "/{customer_id}/adjustments",
    tags=[TAG],
    status_code=status.HTTP_201_CREATED,
    summary="Request a wallet credit / debit",
    description=describe(
        "Requests a staff credit (+) or debit (-) of the customer's wallet. Nothing moves until ANOTHER staff member "
        "approves it (maker-checker).",
        who=STAFF,
        permission=Perm.WALLET_ADJUST_REQUEST,
        rules="Non-zero, |amount| <= `WALLET_ADJUSTMENT_MAX_PAISE`; a reason of 5-200 characters.",
        side_effects="audit `wallet.adjustment.request`.",
    ),
    operation_id="admin_wallets_adjustment_request",
    response_model=Envelope[AdjustmentOut],
    responses=responses_for(*READ, E.NOT_FOUND, E.VALIDATION_ERROR),
)
@require_permissions(Perm.WALLET_ADJUST_REQUEST)
async def request_adjustment(
    customer_id: uuid.UUID, body: AdjustmentIn, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Request an adjustment."""
    row = await _service(request, uow, access).request(
        customer_id=customer_id, amount_paise=body.amount_paise, reason=body.reason
    )
    return ok(AdjustmentOut.of(row).model_dump(mode="json"), message="Adjustment requested")


def _decision_doc(verb: str) -> str:
    return describe(
        f"{verb} a requested adjustment"
        + (": posts one ADJUSTMENT ledger entry (the wallet moves now)." if verb == "Approve" else "."),
        who="Staff with the permission, NOT the requester",
        permission=Perm.WALLET_ADJUST_APPROVE,
        rules="403 ADJUSTMENT_SELF_APPROVAL for the requester; 409 ADJUSTMENT_NOT_PENDING when already decided; "
        "409 STALE_VERSION when `version` is not the current one"
        + ("; 409 INSUFFICIENT_WALLET_BALANCE for a debit the wallet cannot cover." if verb == "Approve" else "."),
        side_effects=f"audit `wallet.adjustment.{verb.lower()}`.",
    )


DECIDE = responses_for(
    *READ,
    E.NOT_FOUND,
    E.ADJUSTMENT_SELF_APPROVAL,
    E.ADJUSTMENT_NOT_PENDING,
    E.STALE_VERSION,
    E.INSUFFICIENT_WALLET_BALANCE,
    E.WALLET_LIMIT_EXCEEDED,
    E.WALLET_BUSY,
    E.VALIDATION_ERROR,
)


@router.post(
    "/adjustments/{adjustment_id}/approve",
    tags=[TAG],
    summary="Approve a wallet adjustment",
    description=_decision_doc("Approve"),
    operation_id="admin_wallets_adjustment_approve",
    response_model=Envelope[AdjustmentOut],
    responses=DECIDE,
)
@require_permissions(Perm.WALLET_ADJUST_APPROVE)
async def approve(
    adjustment_id: uuid.UUID, body: DecisionIn, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Approve."""
    row = await _service(request, uow, access).approve(adjustment_id=adjustment_id, version=body.version)
    return ok(AdjustmentOut.of(row).model_dump(mode="json"), message="Adjustment approved")


@router.post(
    "/adjustments/{adjustment_id}/reject",
    tags=[TAG],
    summary="Reject a wallet adjustment",
    description=_decision_doc("Reject"),
    operation_id="admin_wallets_adjustment_reject",
    response_model=Envelope[AdjustmentOut],
    responses=DECIDE,
)
@require_permissions(Perm.WALLET_ADJUST_APPROVE)
async def reject(
    adjustment_id: uuid.UUID, body: DecisionIn, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Reject."""
    row = await _service(request, uow, access).reject(adjustment_id=adjustment_id, version=body.version)
    return ok(AdjustmentOut.of(row).model_dump(mode="json"), message="Adjustment rejected")
