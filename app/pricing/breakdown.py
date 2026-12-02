"""
PURPOSE:    The pricing OUTPUT: PriceBreakdown and its parts. Immutable; integer paise only.
LAYER:      pricing (domain, pure)
DEPENDS ON: static_data.pricing
USED BY:    pricing.builder, modules.cart (schemas / router), tests
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from app.common.static_data.pricing import BlockingIssue, SupplyKind, TaxMode


@dataclass(frozen=True, slots=True)
class TaxAmounts:
    """GST on one line or fee. Intra-state: cgst + sgst (cgst = tax // 2, sgst = the rest). Inter-state: igst."""

    rate_bps: int
    taxable_paise: int
    cgst_paise: int = 0
    sgst_paise: int = 0
    igst_paise: int = 0

    @property
    def tax_paise(self) -> int:
        return self.cgst_paise + self.sgst_paise + self.igst_paise


@dataclass(frozen=True, slots=True)
class LineResult:
    line_no: int
    variant_id: uuid.UUID
    product_id: uuid.UUID
    name: str
    label: str
    qty: int
    unit_price_paise: int
    gross_paise: int  # unit x qty (0 counted in totals when unavailable)
    discount_paise: int
    net_paise: int  # gross - discount: the amount tax is computed on (tax AFTER discount)
    available: bool
    unavailable_reason: str | None
    hsn: str | None
    tax: TaxAmounts | None  # None: unavailable, or no tax config
    total_paise: int  # what the customer pays for the line (inclusive: net; exclusive: net + tax)


@dataclass(frozen=True, slots=True)
class FeeLine:
    kind: str  # PACKAGING | DELIVERY
    sac: str | None
    gross_paise: int
    discount_paise: int  # coupon free delivery and/or the free-delivery threshold
    net_paise: int
    tax: TaxAmounts | None
    total_paise: int
    waived_reason: str | None = None  # e.g. FREE_DELIVERY_THRESHOLD


@dataclass(frozen=True, slots=True)
class CouponResult:
    """The attached coupon, re-evaluated: it STAYS attached when not applicable (applicable=false + masked reason)."""

    code: str
    applicable: bool
    reason: str | None  # masked like the validate endpoint (COUPON_INVALID for the uniform reasons)
    detail: Mapping[str, int]
    item_discount_paise: int
    delivery_discount_paise: int  # what actually came off the delivery fee


@dataclass(frozen=True, slots=True)
class Issue:
    code: BlockingIssue
    detail: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class TaxTotals:
    taxable_paise: int
    cgst_paise: int
    sgst_paise: int
    igst_paise: int

    @property
    def tax_paise(self) -> int:
        return self.cgst_paise + self.sgst_paise + self.igst_paise


@dataclass(frozen=True, slots=True)
class PriceBreakdown:
    lines: tuple[LineResult, ...]
    fees: tuple[FeeLine, ...]
    items_subtotal_paise: int  # gross of AVAILABLE lines (before discount)
    item_discount_paise: int
    delivery_discount_paise: int
    tax: TaxTotals
    grand_total_paise: int  # sum of available line totals + fee totals; NO round-off
    wallet_applied_paise: int  # 0 until Phase 6
    payable_paise: int
    tax_mode: TaxMode
    supply_kind: SupplyKind | None
    place_of_supply_state: str | None
    place_of_supply_assumed: bool  # no address: the outlet's state was assumed
    rounding_strategy: str
    coupon: CouponResult | None
    free_delivery_shortfall_paise: int
    blocking_issues: tuple[Issue, ...]
    totals_complete: bool  # false: no address / not serviceable / missing tax config
    checkout_ready: bool  # no blocking issue
    pricing_hash: str
