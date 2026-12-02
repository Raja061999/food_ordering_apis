"""
PURPOSE:    The customer's invoice endpoint (7c-2): the GST invoice of my order, once issued (online: at DELIVERED).
LAYER:      modules / invoices (HTTP)
DEPENDS ON: invoices (service, schemas), auth.dependencies, api.docs
USED BY:    app.api.customer_app
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends

from app.api.docs import describe
from app.common.static_data.error_codes import ErrorCode as E
from app.core.middleware.errors import responses_for
from app.core.responses import Envelope, ok
from app.core.uow import UnitOfWork
from app.modules.auth.dependencies import CurrentCustomer, get_request_uow
from app.modules.invoices.schemas import InvoiceOut
from app.modules.invoices.service import customer_invoice

router = APIRouter()
TAG = "Customer - Orders"
Uow = Annotated[UnitOfWork, Depends(get_request_uow)]


@router.get(
    "/orders/{order_id}/invoice",
    tags=[TAG],
    summary="My order's GST invoice",
    description=describe(
        "The tax invoice of my order: issued when the order is DELIVERED (a counter sale: when it is paid). Until "
        "then 404 INVOICE_NOT_ISSUED.",
        who="The customer who placed the order (anyone else: the same 404)",
        notes="JSON for now; a PDF follows with the reporting phase.",
    ),
    operation_id="customer_orders_invoice",
    response_model=Envelope[InvoiceOut],
    responses=responses_for(
        E.UNAUTHORIZED, E.TOKEN_INVALID, E.TOKEN_EXPIRED, E.TOKEN_REVOKED, E.INVOICE_NOT_ISSUED, E.RATE_LIMITED
    ),
)
async def my_invoice(order_id: uuid.UUID, principal: CurrentCustomer, uow: Uow) -> dict[str, Any]:
    """My order's invoice."""
    invoice = await customer_invoice(uow.session, principal.subject_id, order_id)
    return ok(InvoiceOut.of(invoice).model_dump(mode="json"))
