"""
PURPOSE:    Admin payment endpoints (6a): verify one payment with the provider (`payment:verify`, audited) and list
            refunds (`payment:read`).
LAYER:      modules / payments (HTTP)
DEPENDS ON: payments.verification, rbac.dependencies, api.docs
USED BY:    app.api.admin_app
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field

from app.api.docs import describe
from app.common.static_data.checkout import RefundStatus
from app.common.static_data.error_codes import ErrorCode as E
from app.common.static_data.permissions_catalogue import Permission as Perm
from app.core.middleware.errors import responses_for
from app.core.responses import Envelope, ok
from app.core.uow import UnitOfWork
from app.modules.auth.dependencies import get_request_uow
from app.modules.payments.verification import PaymentAdminService
from app.modules.rbac.dependencies import AdminAccess, require_permissions

router = APIRouter(prefix="/payments")
TAG = "Admin - Payments"
AUTH = (E.UNAUTHORIZED, E.TOKEN_INVALID, E.TOKEN_EXPIRED, E.TOKEN_REVOKED, E.WRONG_AUDIENCE)
READ = (*AUTH, E.PERMISSION_DENIED, E.RATE_LIMITED)
STAFF = "Staff with the permission (global grant)"
Uow = Annotated[UnitOfWork, Depends(get_request_uow)]


class VerifyOut(BaseModel):
    intent_id: uuid.UUID
    ours: str = Field(examples=["PENDING"], description="Our intent status before the check")
    provider: str = Field(examples=["CAPTURED"])
    action: str = Field(examples=["capture_recorded"], description="none | capture_recorded | failure_recorded")


class RefundOut(BaseModel):
    id: uuid.UUID
    kind: str
    order_id: uuid.UUID | None
    order_version: int | None
    payment_intent_id: uuid.UUID
    amount_paise: int
    status: str
    provider_ref: str | None
    failure_code: str | None
    attempts: int
    created_at: datetime
    settled_at: datetime | None


@router.post(
    "/{intent_id}/verify",
    tags=[TAG],
    summary="Verify a payment with the provider",
    description=describe(
        "Asks the provider for this payment and reconciles ours with it: captured there but not here -> the capture "
        "is recorded (the order is placed, or the money flagged for refund if the checkout gave up); failed there "
        "while pending here -> the failure is recorded; otherwise nothing changes. For a lost webhook or a "
        "support call.",
        who=STAFF,
        permission=Perm.PAYMENT_VERIFY,
        side_effects="audit `payment.verify` (before / after of our intent); at most one outbox payment event.",
    ),
    operation_id="admin_payments_verify",
    response_model=Envelope[VerifyOut],
    responses=responses_for(*READ, E.NOT_FOUND, E.PAYMENT_GATEWAY_UNAVAILABLE),
)
@require_permissions(Perm.PAYMENT_VERIFY)
async def verify(intent_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """Verify a payment."""
    result = await PaymentAdminService(uow, request.state.container, access.principal).verify(intent_id=intent_id)
    return ok(VerifyOut(**result).model_dump(mode="json"))


@router.get(
    "/refunds",
    tags=[TAG],
    summary="Refunds",
    description=describe(
        "Refunds, newest first: one per (order, order version) after a modify / cancel, or per late capture.",
        who=STAFF,
        permission=Perm.PAYMENT_READ,
        rules="`status` filters (REQUESTED / PROCESSING / SUCCEEDED / FAILED); `limit` 1-200.",
    ),
    operation_id="admin_payments_refunds",
    response_model=Envelope[list[RefundOut]],
    responses=responses_for(*READ, E.VALIDATION_ERROR),
)
@require_permissions(Perm.PAYMENT_READ)
async def refunds(
    request: Request,
    uow: Uow,
    access: AdminAccess,
    status: RefundStatus | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> dict[str, Any]:
    """List refunds."""
    rows = await PaymentAdminService(uow, request.state.container, access.principal).refunds(status=status, limit=limit)
    return ok([RefundOut.model_validate(r, from_attributes=True).model_dump(mode="json") for r in rows])
