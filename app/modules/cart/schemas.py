"""
PURPOSE:    Request/response schemas for the customer cart and guest carts: lines + availability (5a-1) and the priced
            breakdown (5a-2). Every amount is integer paise; rates are basis points (500 = 5 %).
LAYER:      modules / cart (API contract)
DEPENDS ON: pydantic, static_data.cart
USED BY:    modules.cart.router

SAFETY: requests forbid unknown fields; a request can never carry a price (prices are always read server-side).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from app.common.static_data.cart import LineUnavailableReason
from app.modules.cart.service import CartView
from app.pricing.breakdown import FeeLine, LineResult, PriceBreakdown, TaxAmounts

Qty = Annotated[int, Field(ge=1, le=999, examples=[2])]  # the per-line cap (setting) is enforced by the service


class _Request(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AddItemRequest(_Request):
    """Add a variant (quantities add up, capped per line)."""

    outlet_id: uuid.UUID
    variant_id: uuid.UUID
    qty: Qty = 1
    replace_cart: bool = Field(
        default=False, description="The cart holds items of ANOTHER outlet: empty it (and drop its coupon) first"
    )


class SetQtyRequest(_Request):
    """Set a line's quantity. `version` = the cart version you last saw (optimistic lock: stale -> 409)."""

    qty: Qty
    version: int = Field(ge=1)


class ApplyCouponRequest(_Request):
    code: Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=32)] = Field(
        examples=["WELCOME50"]
    )


class LineOut(BaseModel):
    variant_id: uuid.UUID
    product_id: uuid.UUID
    product_name: str
    variant_label: str
    qty: int
    available: bool
    reason: LineUnavailableReason | None = Field(default=None, description="Why the line cannot be ordered now")


class CouponRefOut(BaseModel):
    """The attached coupon. It STAYS attached when it stops applying: `applicable=false` + the masked reason."""

    code: str
    evaluated: bool = Field(description="true once re-evaluated against the priced cart (any cart with items)")
    applicable: bool | None = Field(default=None, description="null = not evaluated (empty cart)")
    reason: str | None = Field(
        default=None, description="Why not applicable; masked like /coupons/validate (COUPON_INVALID)"
    )
    detail: dict[str, int] = Field(default_factory=dict, examples=[{"shortfall_paise": 5000}])
    item_discount_paise: int = 0
    delivery_discount_paise: int = 0


class AddressRefOut(BaseModel):
    id: uuid.UUID
    serviceable: bool | None = Field(description="Does the cart's outlet deliver here? null = cart has no outlet")


class TaxOut(BaseModel):
    """GST on one line or fee. Intra-state: CGST + SGST (CGST = tax // 2). Inter-state: IGST."""

    rate_bps: int = Field(examples=[500])
    taxable_paise: int
    cgst_paise: int
    sgst_paise: int
    igst_paise: int
    tax_paise: int

    @classmethod
    def of(cls, t: TaxAmounts | None) -> TaxOut | None:
        if t is None:
            return None
        return cls(
            rate_bps=t.rate_bps,
            taxable_paise=t.taxable_paise,
            cgst_paise=t.cgst_paise,
            sgst_paise=t.sgst_paise,
            igst_paise=t.igst_paise,
            tax_paise=t.tax_paise,
        )


class PricedLineOut(BaseModel):
    line_no: int
    variant_id: uuid.UUID
    product_id: uuid.UUID
    name: str
    label: str
    qty: int
    unit_price_paise: int
    gross_paise: int = Field(description="unit x qty")
    discount_paise: int = Field(description="This line's share of the coupon's item discount")
    net_paise: int = Field(description="gross - discount: GST is computed on this")
    hsn: str | None
    tax: TaxOut | None = Field(description="null: unavailable line, or no tax configuration")
    total_paise: int = Field(description="What the line costs; 0 for an unavailable line (excluded from totals)")
    available: bool
    unavailable_reason: str | None

    @classmethod
    def of(cls, line: LineResult) -> PricedLineOut:
        return cls(
            line_no=line.line_no,
            variant_id=line.variant_id,
            product_id=line.product_id,
            name=line.name,
            label=line.label,
            qty=line.qty,
            unit_price_paise=line.unit_price_paise,
            gross_paise=line.gross_paise,
            discount_paise=line.discount_paise,
            net_paise=line.net_paise,
            hsn=line.hsn,
            tax=TaxOut.of(line.tax),
            total_paise=line.total_paise,
            available=line.available,
            unavailable_reason=line.unavailable_reason,
        )


class FeeOut(BaseModel):
    """A fee is its own GST line (own slab, own SAC, own rounding)."""

    kind: str = Field(examples=["DELIVERY"])
    sac: str | None
    gross_paise: int
    discount_paise: int
    net_paise: int
    tax: TaxOut | None
    total_paise: int
    waived_reason: str | None = Field(examples=["FREE_DELIVERY_THRESHOLD"])

    @classmethod
    def of(cls, fee: FeeLine) -> FeeOut:
        return cls(
            kind=fee.kind,
            sac=fee.sac,
            gross_paise=fee.gross_paise,
            discount_paise=fee.discount_paise,
            net_paise=fee.net_paise,
            tax=TaxOut.of(fee.tax),
            total_paise=fee.total_paise,
            waived_reason=fee.waived_reason,
        )


class BlockingIssueOut(BaseModel):
    code: str = Field(examples=["MIN_ORDER"])
    detail: dict[str, Any] = Field(default_factory=dict, examples=[{"min_order_paise": 20000, "shortfall_paise": 5000}])


class PricingOut(BaseModel):
    """
    The server-computed price (pricing engine, ADR 0018 / 0019). `checkout_ready=false` while any blocking issue
    exists; `totals_complete=false` when the totals cannot be final yet (no address, not serviceable, missing tax
    configuration). `pricing_hash` is a staleness check (5b recomputes the price; never trusts this one).
    """

    lines: list[PricedLineOut]
    fees: list[FeeOut]
    items_subtotal_paise: int = Field(description="Available lines, before discount")
    item_discount_paise: int
    delivery_discount_paise: int
    taxable_paise: int
    cgst_paise: int
    sgst_paise: int
    igst_paise: int
    tax_paise: int
    grand_total_paise: int = Field(description="No round-off")
    wallet_applied_paise: int = Field(description="0 until wallets (Phase 6)")
    payable_paise: int
    tax_mode: str = Field(examples=["INCLUSIVE"])
    supply_kind: str | None = Field(examples=["INTRA_STATE"])
    place_of_supply_state: str | None = Field(examples=["29"])
    place_of_supply_assumed: bool = Field(description="true: no address yet, the outlet's state was assumed")
    rounding_strategy: str = Field(examples=["half_up"])
    free_delivery_shortfall_paise: int = Field(description="Add this much to get free delivery (0 = n/a)")
    blocking_issues: list[BlockingIssueOut]
    totals_complete: bool
    checkout_ready: bool
    pricing_hash: str

    @classmethod
    def of(cls, b: PriceBreakdown) -> PricingOut:
        return cls(
            lines=[PricedLineOut.of(line) for line in b.lines],
            fees=[FeeOut.of(fee) for fee in b.fees],
            items_subtotal_paise=b.items_subtotal_paise,
            item_discount_paise=b.item_discount_paise,
            delivery_discount_paise=b.delivery_discount_paise,
            taxable_paise=b.tax.taxable_paise,
            cgst_paise=b.tax.cgst_paise,
            sgst_paise=b.tax.sgst_paise,
            igst_paise=b.tax.igst_paise,
            tax_paise=b.tax.tax_paise,
            grand_total_paise=b.grand_total_paise,
            wallet_applied_paise=b.wallet_applied_paise,
            payable_paise=b.payable_paise,
            tax_mode=str(b.tax_mode),
            supply_kind=str(b.supply_kind) if b.supply_kind else None,
            place_of_supply_state=b.place_of_supply_state,
            place_of_supply_assumed=b.place_of_supply_assumed,
            rounding_strategy=b.rounding_strategy,
            free_delivery_shortfall_paise=b.free_delivery_shortfall_paise,
            blocking_issues=[BlockingIssueOut(code=str(i.code), detail=dict(i.detail)) for i in b.blocking_issues],
            totals_complete=b.totals_complete,
            checkout_ready=b.checkout_ready,
            pricing_hash=b.pricing_hash,
        )


class CartOut(BaseModel):
    """The cart: lines with availability, and the priced breakdown once it has items (`pricing`, 5a-2)."""

    id: uuid.UUID | None = Field(description="null = no cart yet (the first add creates it)")
    version: int | None
    outlet_id: uuid.UUID | None
    expires_at: datetime | None
    lines: list[LineOut]
    line_count: int
    available_line_count: int
    coupon: CouponRefOut | None
    address: AddressRefOut | None = Field(default=None, description="The address priced against (given or default)")
    priced: bool = Field(description="true when `pricing` is present (the cart has items)")
    pricing: PricingOut | None = None

    @classmethod
    def dump(cls, view: CartView) -> dict[str, Any]:
        cart = view.cart
        lines = [LineOut.model_validate(line, from_attributes=True) for line in view.lines]
        pricing = view.pricing
        coupon = None
        if view.coupon_code:
            c = pricing.coupon if pricing else None
            coupon = CouponRefOut(
                code=view.coupon_code,
                evaluated=c is not None,
                applicable=c.applicable if c else None,
                reason=c.reason if c else None,
                detail=dict(c.detail) if c else {},
                item_discount_paise=c.item_discount_paise if c else 0,
                delivery_discount_paise=c.delivery_discount_paise if c else 0,
            )
        return cls(
            id=cart.id if cart else None,
            version=cart.version if cart else None,
            outlet_id=cart.outlet_id if cart else None,
            expires_at=cart.expires_at if cart else None,
            lines=lines,
            line_count=len(lines),
            available_line_count=sum(1 for line in lines if line.available),
            coupon=coupon,
            address=AddressRefOut(**view.address) if view.address else None,
            priced=pricing is not None,
            pricing=PricingOut.of(pricing) if pricing else None,
        ).model_dump(mode="json")


class GuestCartCreatedOut(BaseModel):
    """The guest token is shown ONCE: send it as the `X-Guest-Cart` header from now on."""

    guest_token: str = Field(description="256-bit secret; only its sha256 is stored. Never put it in a URL.")
    cart: CartOut


class CouponApplyOut(BaseModel):
    """Same shape for every outcome (anti-enumeration): `rejection` uses the validate endpoint's masking."""

    applied: bool
    coupon: dict[str, str] | None
    rejection: dict[str, Any] | None
    version: int


class MergeReportOut(BaseModel):
    adopted: bool
    added_lines: int
    summed_lines: int
    capped_lines: int
    skipped_outlet_mismatch: int
    skipped_line_cap: int
    coupon: str = Field(description="kept_customer | adopted_guest | none")


class MergeOut(BaseModel):
    report: MergeReportOut
    cart: CartOut
