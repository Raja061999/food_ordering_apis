"""
PURPOSE:    Admin invoice endpoints (7c-2): an outlet's GST invoices per financial year (newest first) and one invoice.
LAYER:      modules / invoices (HTTP)
DEPENDS ON: invoices (service, schemas), rbac.dependencies, api.docs
USED BY:    app.api.admin_app

RULE: checked at the outlet's scope (`outlet_param="outlet_id"`): another outlet's invoice is "not found". Read with
      `order:read` (cashiers, managers, accountants: every role that may see the orders behind them).
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query

from app.api.docs import describe
from app.common.static_data.error_codes import ErrorCode as E
from app.common.static_data.permissions_catalogue import Permission as Perm
from app.core.middleware.errors import responses_for
from app.core.responses import Envelope, ok
from app.core.uow import UnitOfWork
from app.modules.auth.dependencies import get_request_uow
from app.modules.invoices.schemas import InvoiceOut, InvoiceSummaryOut
from app.modules.invoices.service import outlet_invoice, outlet_invoices
from app.modules.rbac.dependencies import AdminAccess, require_permissions

router = APIRouter(prefix="/outlets/{outlet_id}/invoices")
TAG = "Admin - Invoices"
READ = (E.UNAUTHORIZED, E.TOKEN_INVALID, E.TOKEN_EXPIRED, E.TOKEN_REVOKED, E.WRONG_AUDIENCE, E.PERMISSION_DENIED)
WHO = "Cashiers, managers and accountants of this outlet (or head office)"
Uow = Annotated[UnitOfWork, Depends(get_request_uow)]
FinancialYear = Annotated[str, Query(pattern=r"^[0-9]{4}-[0-9]{2}$", examples=["2026-27"])]


@router.get(
    "",
    tags=[TAG],
    summary="An outlet's invoices",
    description=describe(
        "The outlet's GST invoices of one financial year (April - March), newest first. Keyset paging: pass the "
        "last `seq` you saw as `before_seq`.",
        who=WHO,
        permission=Perm.ORDER_READ,
        scope="outlet",
        rules="Numbers are gap-free per outlet per financial year: `seq` 1, 2, 3 ... with no holes.",
    ),
    operation_id="admin_invoices_list",
    response_model=Envelope[list[InvoiceSummaryOut]],
    responses=responses_for(*READ, E.VALIDATION_ERROR, E.RATE_LIMITED),
)
@require_permissions(Perm.ORDER_READ, outlet_param="outlet_id")
async def list_invoices(
    outlet_id: uuid.UUID,
    financial_year: FinancialYear,
    uow: Uow,
    access: AdminAccess,
    before_seq: Annotated[int | None, Query(ge=1)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> dict[str, Any]:
    """List invoices."""
    rows = await outlet_invoices(uow.session, outlet_id, financial_year, before_seq=before_seq, limit=limit)
    return ok([InvoiceSummaryOut.of(i).model_dump(mode="json") for i in rows])


@router.get(
    "/{invoice_id}",
    tags=[TAG],
    summary="One invoice",
    description=describe(
        "The GST tax invoice: seller (GSTIN, FSSAI, address as at issue), place of supply, lines with HSN / SAC and "
        "their CGST / SGST / IGST, totals and how it was paid. Never changes once issued.",
        who=WHO,
        permission=Perm.ORDER_READ,
        scope="outlet",
    ),
    operation_id="admin_invoices_get",
    response_model=Envelope[InvoiceOut],
    responses=responses_for(*READ, E.INVOICE_NOT_ISSUED, E.RATE_LIMITED),
)
@require_permissions(Perm.ORDER_READ, outlet_param="outlet_id")
async def get_invoice(outlet_id: uuid.UUID, invoice_id: uuid.UUID, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """One invoice."""
    return ok(InvoiceOut.of(await outlet_invoice(uow.session, outlet_id, invoice_id)).model_dump(mode="json"))
