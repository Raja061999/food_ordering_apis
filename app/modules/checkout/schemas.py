"""
PURPOSE:    Request / response schemas for checkout.
LAYER:      modules / checkout (API contract)
DEPENDS ON: pydantic, static_data
USED BY:    checkout.router

SAFETY: requests forbid unknown fields and never carry a price: the client sends only the `pricing_hash` it was
        shown (a staleness check; the server always recomputes the price).
"""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from app.common.static_data.payment_methods import PaymentMethod


class CheckoutRequestBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    address_id: uuid.UUID | None = Field(default=None, description="One of your addresses; default address if omitted")
    payment_method: PaymentMethod = Field(
        examples=["COD"],
        description="COD; ONLINE when a payment gateway is configured; WALLET (6b: the wallet pays everything)",
    )
    use_wallet: bool = Field(
        default=False,
        description="6b: pay what the wallet holds first, the rest by `payment_method` (COD / ONLINE). A wallet "
        "covering everything makes it a WALLET order.",
    )
    pricing_hash: str = Field(
        min_length=64,
        max_length=64,
        pattern="^[0-9a-f]{64}$",
        description="`pricing.pricing_hash` from the GET /cart you showed the customer",
    )


class PlacedOrderOut(BaseModel):
    id: uuid.UUID
    status: str = Field(examples=["PENDING"])
    payment_method: str = Field(examples=["COD"])
    payable_paise: int = Field(description="What is still to pay after the wallet part (COD: at the door)")
    wallet_applied_paise: int = Field(default=0, description="6b: paid from the wallet")


class CheckoutOut(BaseModel):
    saga_id: uuid.UUID
    state: str = Field(examples=["COMPLETED"])
    order: PlacedOrderOut


class PaymentOut(BaseModel):
    intent_id: uuid.UUID
    status: str = Field(examples=["PENDING"], description="PENDING -> CAPTURED | FAILED | VOIDED")
    amount_paise: int
    pay_url: str = Field(description="Where the customer pays (5b-2: the mock provider's page)")
    expires_at: datetime = Field(description="After this the checkout is reconciled with the provider")


class CheckoutPendingOut(BaseModel):
    """202: an ONLINE checkout waiting for its payment (the same key returns this until it ends)."""

    saga_id: uuid.UUID
    state: str = Field(examples=["PAYMENT_PENDING"])
    payment: PaymentOut


class CheckoutStatusOut(BaseModel):
    saga_id: uuid.UUID
    state: str = Field(examples=["COMPLETED"], description="PRICED .. COMPLETED, or COMPENSATING / FAILED")
    failure: str | None = Field(examples=[None], description="Why it failed (COUPON_LIMIT_REACHED, CART_CHANGED, ...)")
    order_id: uuid.UUID | None
    payment: PaymentOut | None = Field(default=None, description="ONLINE checkouts: the payment intent")
