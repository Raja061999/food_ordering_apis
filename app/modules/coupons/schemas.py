"""
PURPOSE:    Request/response schemas for coupons (admin CRUD, scopes, allowlist, report; customer list + validate).
LAYER:      modules / coupons (API contract)
DEPENDS ON: pydantic, static_data.coupons
USED BY:    modules.coupons.router_admin, router_customer

MONEY: every amount is an integer in paise and every percentage an integer in BASIS POINTS (StrictInt: a JSON float
       such as 10.5 or 1000.0, or a numeric string, is rejected with 422 instead of being silently coerced).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any, Self

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StringConstraints,
    model_validator,
)

from app.common.static_data.coupons import (
    BPS_DENOMINATOR,
    MAX_CART_LINES,
    MAX_LINE_QTY,
    CouponStatus,
    CouponType,
    ScopeType,
)

Code = Annotated[str, StringConstraints(strip_whitespace=True, to_upper=True, pattern=r"^[A-Za-z0-9_-]{3,32}$")]
Paise = Annotated[StrictInt, Field(ge=0, le=100_000_000)]
PositivePaise = Annotated[StrictInt, Field(gt=0, le=100_000_000)]
Bps = Annotated[StrictInt, Field(ge=1, le=BPS_DENOMINATOR, description="Basis points: 1 = 0.01 %, 10000 = 100 %")]
Limit = Annotated[StrictInt, Field(gt=0, le=100_000_000)]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=120)]
Description = Annotated[str, StringConstraints(strip_whitespace=True, max_length=1000)]
Priority = Annotated[StrictInt, Field(ge=-1000, le=1000, description="Higher applies first when stacking")]


def type_value_problem(coupon_type: str, percent_bps: int | None, flat_paise: int | None) -> str | None:
    """The per-type rule (mirrors the DB CHECK `type_values`); None when consistent."""
    if coupon_type == CouponType.PERCENT:
        if percent_bps is None or flat_paise is not None:
            return "PERCENT needs percent_bps (1..10000) and no flat_paise"
    elif coupon_type == CouponType.FLAT:
        if flat_paise is None or percent_bps is not None:
            return "FLAT needs flat_paise (> 0) and no percent_bps"
    elif percent_bps is not None or flat_paise is not None:
        return f"{coupon_type} takes neither percent_bps nor flat_paise"
    return None


class _Request(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CouponCreateRequest(_Request):
    """A new coupon (DRAFT until activated)."""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "examples": [
                {
                    "name": "20% off, up to Rs 100",
                    "type": "PERCENT",
                    "percent_bps": 2000,
                    "max_discount_paise": 10000,
                    "min_order_paise": 30000,
                    "valid_from": "2026-10-01T00:00:00+05:30",
                    "valid_to": "2026-11-01T00:00:00+05:30",
                    "total_usage_limit": 1000,
                    "per_user_limit": 1,
                }
            ]
        },
    )

    code: Code | None = Field(
        default=None,
        description="Omit to get a server-generated 10-character code (unambiguous alphabet). Case-insensitive.",
    )
    name: Name
    description: Description = ""
    type: CouponType
    percent_bps: Bps | None = None
    flat_paise: PositivePaise | None = None
    max_discount_paise: PositivePaise | None = Field(default=None, description="Cap on this coupon's discount")
    min_order_paise: Paise = Field(default=0, description="Minimum items subtotal (before discounts)")
    valid_from: AwareDatetime
    valid_to: AwareDatetime
    total_usage_limit: Limit | None = None
    per_user_limit: Limit | None = None
    stackable: StrictBool = False
    priority: Priority = 0
    outlet_id: uuid.UUID | None = Field(default=None, description="null = every outlet (needs a GLOBAL grant)")
    targeted: StrictBool = Field(default=False, description="Only allowlisted customers can use or see it")
    first_order_only: StrictBool = False

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        problem = type_value_problem(self.type, self.percent_bps, self.flat_paise)
        if problem:
            raise ValueError(problem)
        if self.valid_to <= self.valid_from:
            raise ValueError("valid_to must be after valid_from")
        return self


class CouponUpdateRequest(_Request):
    """Partial update. `type` and `outlet_id` are fixed at creation (create a new coupon instead)."""

    version: StrictInt = Field(description="The `version` you read (optimistic lock; 409 STALE_VERSION if changed)")
    code: Code | None = None
    name: Name | None = None
    description: Description | None = None
    percent_bps: Bps | None = None
    flat_paise: PositivePaise | None = None
    max_discount_paise: PositivePaise | None = None
    min_order_paise: Paise | None = None
    valid_from: AwareDatetime | None = None
    valid_to: AwareDatetime | None = None
    total_usage_limit: Limit | None = None
    per_user_limit: Limit | None = None
    stackable: StrictBool | None = None
    priority: Priority | None = None
    targeted: StrictBool | None = None
    first_order_only: StrictBool | None = None


class VersionRequest(_Request):
    version: StrictInt


class ScopeIn(_Request):
    scope_type: ScopeType
    target_id: uuid.UUID


class ScopesRequest(_Request):
    """Replaces the whole scope list. Empty list = every item is eligible."""

    version: StrictInt
    scopes: list[ScopeIn] = Field(default_factory=list, max_length=200)


class AllowlistRequest(_Request):
    customer_ids: list[uuid.UUID] = Field(min_length=1, max_length=500)


class CouponOut(BaseModel):
    id: uuid.UUID
    code: str
    name: str
    description: str
    type: CouponType
    percent_bps: int | None
    flat_paise: int | None
    max_discount_paise: int | None
    min_order_paise: int
    valid_from: datetime
    valid_to: datetime
    total_usage_limit: int | None
    per_user_limit: int | None
    reserved_count: int = Field(description="Uses currently held by checkouts")
    redeemed_count: int = Field(description="Uses consumed by paid orders")
    stackable: bool
    priority: int
    status: CouponStatus
    outlet_id: uuid.UUID | None
    targeted: bool
    first_order_only: bool
    version: int
    created_at: datetime
    updated_at: datetime


class ScopeOut(BaseModel):
    scope_type: ScopeType
    target_id: uuid.UUID


class AllowlistOut(BaseModel):
    customer_id: uuid.UUID
    phone_masked: str
    added_at: datetime


class ReportDayOut(BaseModel):
    day: str = Field(description="Calendar day in Asia/Kolkata (YYYY-MM-DD)")
    redemptions: int
    discount_paise: int


class ReportTopOut(BaseModel):
    code: str
    redemptions: int
    discount_paise: int
    any_over_limit: bool = Field(description="At least one paid order was honoured beyond the limit")


class ReportOut(BaseModel):
    since: datetime
    until: datetime
    total_redemptions: int
    total_discount_paise: int
    by_day: list[ReportDayOut]
    top_coupons: list[ReportTopOut]


# ---------------------------------------------------------------- customer
class PublicCouponOut(BaseModel):
    """What a customer may see about an available coupon (no counters, no allowlist)."""

    code: str
    name: str
    description: str
    type: CouponType
    percent_bps: int | None
    flat_paise: int | None
    max_discount_paise: int | None
    min_order_paise: int
    valid_to: datetime
    stackable: bool
    outlet_id: uuid.UUID | None = Field(description="null = valid at every outlet")
    targeted: bool = Field(description="true = offered to you personally")


class CartItemIn(_Request):
    variant_id: uuid.UUID
    qty: Annotated[StrictInt, Field(ge=1, le=MAX_LINE_QTY)]


class ValidateRequest(_Request):
    """Codes + the cart they should apply to. Prices are NOT sent: the server prices the cart itself."""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "examples": [
                {
                    "outlet_id": "0192f6c4-0000-7000-8000-000000000001",
                    "items": [{"variant_id": "0192f6c4-0000-7000-8000-0000000000aa", "qty": 2}],
                    "codes": ["SAVE20"],
                }
            ]
        },
    )

    outlet_id: uuid.UUID
    items: list[CartItemIn] = Field(min_length=1, max_length=MAX_CART_LINES)
    codes: list[Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=32)]] = Field(
        min_length=1, max_length=10
    )
    lat: Annotated[float, Field(ge=-90, le=90)] | None = Field(default=None, description="Delivery point (fee)")
    lng: Annotated[float, Field(ge=-180, le=180)] | None = None


class LineDiscountOut(BaseModel):
    line_no: int = Field(description="1-based position in `items`")
    variant_id: uuid.UUID
    discount_paise: int


class AppliedOut(BaseModel):
    code: str
    item_discount_paise: int
    delivery_discount_paise: int
    total_paise: int
    lines: list[LineDiscountOut]


class RejectedOut(BaseModel):
    code: str
    reason: str = Field(description="COUPON_INVALID (uniform) or a specific reason such as MIN_ORDER / EXPIRED")
    message: str
    detail: dict[str, Any] = Field(default_factory=dict, description="e.g. {shortfall_paise} for MIN_ORDER")


class ValidateOut(BaseModel):
    """Same shape for every outcome (valid or not)."""

    valid: bool = Field(description="true when every submitted code applied")
    items_subtotal_paise: int
    delivery_fee_paise: int
    item_discount_paise: int
    delivery_discount_paise: int
    total_discount_paise: int
    payable_paise: int
    applied: list[AppliedOut]
    rejected: list[RejectedOut]
    engine_version: str
    rounding_strategy: str
