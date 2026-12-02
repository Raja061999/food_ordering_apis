"""
Hypothesis invariants of the pricing engine over random carts, tax modes, places of supply, addresses, fees,
thresholds and coupons:
  - every amount is an int, never negative; the engine is deterministic (same snapshot -> same breakdown + hash)
  - per line: discount <= gross; inclusive taxable + tax == net; exclusive total == net + tax
  - heads: intra-state CGST + SGST == tax with SGST - CGST in {0, 1} and no IGST; inter-state IGST only
  - unavailable lines: no discount, no tax, total 0, excluded from every total
  - grand total == sum(available line totals) + sum(fee totals); payable == grand total (no wallet yet)
  - tax totals == sum of line + fee heads; item discount == coupon item discount <= items subtotal
  - checkout_ready <=> no blocking issue; totals_complete <=> no NO_ADDRESS / NOT_SERVICEABLE / TAX_CONFIG_MISSING
"""

from __future__ import annotations

from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st

from app.common.static_data.pricing import BlockingIssue, PlaceOfSupplyRule, SupplyKind, TaxMode, ThresholdBase
from app.pricing.breakdown import PriceBreakdown, TaxAmounts
from app.pricing.engine import PricingEngine
from app.pricing.snapshot import DeliveryContext, FeeConfig, PricingSnapshot
from tests.unit.pricing_factory import NO_ADDRESS, coupon, line, rule, snap

ENGINE = PricingEngine()
RATES = st.sampled_from([0, 500, 1200, 1800, 2800])


@st.composite
def snapshots(draw: st.DrawFn) -> PricingSnapshot:
    n = draw(st.integers(0, 8))
    lines = tuple(
        line(
            i + 1,
            draw(st.integers(1, 200_000)),
            qty=draw(st.integers(1, 20)),
            rate=draw(st.one_of(RATES, st.just(None))) if draw(st.integers(0, 20)) == 0 else draw(RATES),
            available=draw(st.integers(0, 5)) > 0,
        )
        for i in range(n)
    )
    has_address = draw(st.booleans())
    serviceable = has_address and draw(st.integers(0, 4)) > 0
    delivery = (
        DeliveryContext(
            True,
            serviceable,
            zone_fee_paise=draw(st.integers(0, 10_000)) if serviceable else 0,
            zone_min_order_paise=draw(st.integers(0, 50_000)) if serviceable else 0,
            destination_state=draw(st.sampled_from(["29", "27", "33"])),
        )
        if has_address
        else NO_ADDRESS
    )
    kind = draw(st.sampled_from(["NONE", "PERCENT", "FLAT", "FREE_DELIVERY", "BOGO"]))
    attached = None
    if kind != "NONE":
        terms: dict[str, Any] = {"type": kind, "percent_bps": None, "min_order_paise": draw(st.integers(0, 60_000))}
        if kind == "PERCENT":
            terms["percent_bps"] = draw(st.integers(1, 10_000))
            terms["max_discount_paise"] = draw(st.one_of(st.none(), st.integers(1, 50_000)))
        elif kind == "FLAT":
            terms["flat_paise"] = draw(st.integers(1, 300_000))
        attached = coupon(rule(**terms))
    return snap(
        *lines,
        outlet_open=draw(st.booleans()),
        tax_mode=draw(st.sampled_from(list(TaxMode))),
        place_rule=draw(st.sampled_from(list(PlaceOfSupplyRule))),
        packaging_fee_paise=draw(st.integers(0, 5_000)),
        packaging=FeeConfig(draw(RATES), "996331"),
        delivery_fee=FeeConfig(draw(RATES), "996331"),
        delivery=delivery,
        free_delivery_threshold_paise=draw(st.integers(0, 100_000)),
        min_order_base=draw(st.sampled_from(list(ThresholdBase))),
        free_delivery_base=draw(st.sampled_from(list(ThresholdBase))),
        rounding=draw(st.sampled_from(["half_up", "half_even"])),
        coupon=attached,
    )


def _check_tax(t: TaxAmounts, net: int, mode: TaxMode, supply: SupplyKind | None) -> None:
    for v in (t.taxable_paise, t.cgst_paise, t.sgst_paise, t.igst_paise):
        assert isinstance(v, int) and v >= 0
    if mode is TaxMode.INCLUSIVE:
        assert t.taxable_paise + t.tax_paise == net
    else:
        assert t.taxable_paise == net
    if supply is SupplyKind.INTER_STATE:
        assert t.cgst_paise == t.sgst_paise == 0
    else:
        assert t.igst_paise == 0 and t.sgst_paise - t.cgst_paise in (0, 1)


@settings(max_examples=400, deadline=None)
@given(snapshots())
def test_invariants(s: PricingSnapshot) -> None:
    b: PriceBreakdown = ENGINE.price(s)
    assert ENGINE.price(s) == b  # deterministic, hash included

    for ln, src in zip(b.lines, s.lines, strict=True):
        assert ln.gross_paise == src.unit_price_paise * src.qty
        assert 0 <= ln.discount_paise <= ln.gross_paise and ln.net_paise == ln.gross_paise - ln.discount_paise
        if not ln.available:
            assert (ln.discount_paise, ln.tax, ln.total_paise) == (0, None, 0)
            continue
        if ln.tax is not None:
            _check_tax(ln.tax, ln.net_paise, s.tax_mode, b.supply_kind)
            extra = ln.tax.tax_paise if s.tax_mode is TaxMode.EXCLUSIVE else 0
            assert ln.total_paise == ln.net_paise + extra
    for fee in b.fees:
        assert 0 <= fee.discount_paise <= fee.gross_paise
        if fee.tax is not None:
            _check_tax(fee.tax, fee.net_paise, s.tax_mode, b.supply_kind)

    available = [ln for ln in b.lines if ln.available]
    assert b.items_subtotal_paise == sum(ln.gross_paise for ln in available)
    assert b.item_discount_paise == sum(ln.discount_paise for ln in available) <= b.items_subtotal_paise
    if b.coupon is not None:
        assert b.coupon.item_discount_paise == (b.item_discount_paise if b.coupon.applicable else 0)
    assert b.grand_total_paise == sum(ln.total_paise for ln in available) + sum(f.total_paise for f in b.fees)
    assert b.grand_total_paise >= 0 and b.payable_paise == b.grand_total_paise and b.wallet_applied_paise == 0
    heads = [ln.tax for ln in available if ln.tax] + [f.tax for f in b.fees if f.tax]
    assert b.tax.cgst_paise == sum(t.cgst_paise for t in heads)
    assert b.tax.sgst_paise == sum(t.sgst_paise for t in heads)
    assert b.tax.igst_paise == sum(t.igst_paise for t in heads)

    found = {i.code for i in b.blocking_issues}
    assert b.checkout_ready == (not found)
    incomplete = {BlockingIssue.NO_ADDRESS, BlockingIssue.NOT_SERVICEABLE, BlockingIssue.TAX_CONFIG_MISSING}
    assert b.totals_complete == (not found & incomplete)
    assert (BlockingIssue.UNAVAILABLE_ITEM in found) == any(not src.available for src in s.lines)
    assert (BlockingIssue.OUTLET_CLOSED in found) == (not s.outlet_open)
    if not available:
        assert b.grand_total_paise == 0
