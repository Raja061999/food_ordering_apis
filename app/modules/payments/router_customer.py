"""
PURPOSE:    Customer payment endpoint (6a): `POST /payments/razorpay/verify`, the Razorpay Checkout callback.
LAYER:      modules / payments (HTTP)
DEPENDS ON: payments.verification, auth.dependencies, api.docs
USED BY:    app.api.customer_app
"""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field

from app.api.docs import describe
from app.common.static_data.error_codes import ErrorCode as E
from app.core.middleware.errors import responses_for
from app.core.responses import Envelope, ok
from app.modules.auth.dependencies import CurrentCustomer
from app.modules.payments.verification import verify_checkout

router = APIRouter()
TAG = "Customer - Payments"
AUTH = (E.UNAUTHORIZED, E.TOKEN_INVALID, E.TOKEN_EXPIRED, E.TOKEN_REVOKED, E.WRONG_AUDIENCE)


class VerifyIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    saga_id: uuid.UUID
    razorpay_order_id: str = Field(min_length=1, max_length=64)
    razorpay_payment_id: str = Field(min_length=1, max_length=64)
    razorpay_signature: str = Field(min_length=1, max_length=128)


class VerifyOut(BaseModel):
    saga_id: uuid.UUID
    provider_status: str = Field(examples=["CAPTURED"])
    capture_recorded: bool = Field(description="true: the order is being placed now (no need to wait for the webhook)")


@router.post(
    "/payments/razorpay/verify",
    tags=[TAG],
    summary="Confirm a Razorpay payment from Checkout",
    description=describe(
        "The Razorpay Checkout success callback: the signature over `order_id|payment_id` is checked with the key "
        "secret, then the PROVIDER is asked for the payment (the client's word is never enough). Captured -> the "
        "order is placed now; poll `GET /checkout/{saga_id}` or repeat the checkout request with its key.",
        who="The customer who started the checkout (anyone else: 404)",
        rules="400 PAYMENT_SIGNATURE_INVALID: wrong signature, or an order id that is not this checkout's. "
        "Idempotent: verifying twice records the capture once (the consumer applies it exactly once).",
        notes="The provider's webhook does the same on its own; whichever arrives first places the order.",
    ),
    operation_id="customer_payments_razorpay_verify",
    response_model=Envelope[VerifyOut],
    responses=responses_for(
        *AUTH,
        E.NOT_FOUND,
        E.PAYMENT_SIGNATURE_INVALID,
        E.PAYMENT_GATEWAY_UNAVAILABLE,
        E.VALIDATION_ERROR,
        E.RATE_LIMITED,
    ),
)
async def verify(body: VerifyIn, request: Request, principal: CurrentCustomer) -> dict[str, Any]:
    """Verify a Checkout payment."""
    result = await verify_checkout(
        request.state.container,
        principal.subject_id,
        body.saga_id,
        body.razorpay_order_id,
        body.razorpay_payment_id,
        body.razorpay_signature,
    )
    return ok(VerifyOut(**result).model_dump(mode="json"))
