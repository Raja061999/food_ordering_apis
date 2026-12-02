"""
Pricing rules at the engine level: GST rounding edges, place of supply, TAX_CONFIG_MISSING (never 0 %), closed
outlet, NOT_SERVICEABLE, the attached coupon staying attached when not applicable (masked reason), the pipeline
order, Builder refusing an incomplete breakdown, and the pricing_hash contract (golden value).
"""

from __future__ import annotations

import pytest

from app.common.static_data.pricing import HASH_SCHEMA_VERSION, BlockingIssue, PlaceOfSupplyRule, SupplyKind, TaxMode
from app.common.static_data.tax_slabs import TAX_RULES, ItemTaxClass
from app.pricing.builder import IncompleteBreakdownError, PriceBreakdownBuilder
from app.pricing.calculators import (
    CouponStep,
    DeliveryFeeStep,
    LineSubtotalsStep,
    PackagingFeeStep,
    TaxStep,
    TotalsStep,
)
from app.pricing.engine import PricingEngine
from app.pricing.pipeline import PIPELINE, build_pipeline
from app.pricing.snapshot import FeeConfig
from app.pricing.tax import half_up, line_tax, place_of_supply, tax_on
from tests.unit.pricing_factory import NOW, address, coupon, line, replace, rule, snap, vid

ENGINE = PricingEngine()


def codes(s: object) -> list[BlockingIssue]:
    return [i.code for i in ENGINE.price(s).blocking_issues]  # type: ignore[arg-type]


# ------------------------------------------------------------------ tax arithmetic
@pytest.mark.parametrize(
    ("amount", "rate", "mode", "tax"),
    [
        (21, 5000, TaxMode.EXCLUSIVE, 11),  # 10.5 -> 11 (half UP, not to even)
        (48, 2800, TaxMode.INCLUSIVE, 11),  # 48 x 2800 / 12800 = 10.5 -> 11
        (16, 2800, TaxMode.INCLUSIVE, 4),  # 3.5 -> 4
        (30000, 500, TaxMode.INCLUSIVE, 1429),  # 1428.57
        (100, 0, TaxMode.INCLUSIVE, 0),  # exempt
        (0, 1800, TaxMode.EXCLUSIVE, 0),
    ],
)
def test_tax_on_rounds_half_up_once(amount: int, rate: int, mode: TaxMode, tax: int) -> None:
    assert tax_on(amount, rate, mode) == tax


def test_half_up() -> None:
    assert [half_up(n, 10) for n in (14, 15, 16, 25, 0)] == [1, 2, 2, 3, 0]


def test_the_tax_amount_is_split_not_the_rate() -> None:
    # 1429 is odd: CGST 714 + SGST 715 add up to the line's tax; splitting the RATE (2.5 % + 2.5 %) would give
    # 714.29 -> 714 twice = 1428 and lose a paisa
    t = line_tax(30000, 500, TaxMode.INCLUSIVE, SupplyKind.INTRA_STATE)
    assert (t.cgst_paise, t.sgst_paise, t.tax_paise) == (714, 715, 1429)


def test_place_of_supply_table() -> None:
    d, o = PlaceOfSupplyRule.DESTINATION, PlaceOfSupplyRule.OUTLET
    assert place_of_supply(d, "29", "29") == ("29", SupplyKind.INTRA_STATE, False)
    assert place_of_supply(d, "29", "27") == ("27", SupplyKind.INTER_STATE, False)
    assert place_of_supply(d, "29", None) == ("29", SupplyKind.INTRA_STATE, True)  # assumed
    assert place_of_supply(o, "29", "27") == ("29", SupplyKind.INTRA_STATE, False)


# ------------------------------------------------------------------ blocking issues
def test_every_tax_class_has_a_rule() -> None:
    """Guard: products.tax_class is NOT NULL + CHECKed against ItemTaxClass, so TAX_CONFIG_MISSING is unreachable from
    the DB only while every class maps to a rule. A new class without a rule fails HERE, not at a customer's cart."""
    assert set(ItemTaxClass) <= set(TAX_RULES)


def test_missing_line_tax_config_blocks_and_is_never_zero_percent() -> None:
    b = ENGINE.price(snap(line(1, 10000), line(2, 5000, rate=None)))
    assert [i.code for i in b.blocking_issues] == [BlockingIssue.TAX_CONFIG_MISSING]
    assert dict(b.blocking_issues[0].detail) == {"missing": ["LINE:2"]}
    assert b.lines[1].tax is None  # NOT a 0 % tax line
    assert not b.totals_complete and not b.checkout_ready


def test_missing_outlet_state_or_fee_config_blocks() -> None:
    assert codes(snap(line(1, 10000), outlet_state=None)) == [BlockingIssue.TAX_CONFIG_MISSING]
    no_gstin = ENGINE.price(snap(line(1, 10000), outlet_gstin=None))
    assert dict(no_gstin.blocking_issues[0].detail) == {"missing": ["OUTLET_GSTIN"]}
    assert no_gstin.lines[0].tax is None and no_gstin.supply_kind is None  # never taxed at 0 %
    no_fee_rate = snap(line(1, 10000), packaging=FeeConfig(None, None))
    b = ENGINE.price(no_fee_rate)
    assert dict(b.blocking_issues[0].detail) == {"missing": ["FEE:PACKAGING"]}
    # a fee that is not charged needs no config (a waived delivery fee with no rate is fine)
    waived = snap(line(1, 25000, qty=2), delivery_fee=FeeConfig(None, None))
    assert codes(waived) == []


def test_closed_outlet_and_not_serviceable() -> None:
    assert codes(snap(line(1, 10000), outlet_open=False)) == [BlockingIssue.OUTLET_CLOSED]
    b = ENGINE.price(snap(line(1, 10000), delivery=address(serviceable=False)))
    assert [i.code for i in b.blocking_issues] == [BlockingIssue.NOT_SERVICEABLE]
    assert next(f for f in b.fees if f.kind == "DELIVERY").gross_paise == 0 and not b.totals_complete


def test_empty_cart() -> None:
    b = ENGINE.price(snap())
    assert [i.code for i in b.blocking_issues] == [BlockingIssue.CART_EMPTY]
    assert b.grand_total_paise == 0  # no packaging or delivery fee without an available line


# ------------------------------------------------------------------ coupon re-evaluation
def test_ineligible_coupon_stays_attached_with_its_specific_reason() -> None:
    b = ENGINE.price(snap(line(1, 10000), coupon=coupon(rule(min_order_paise=20000))))
    assert b.coupon is not None
    assert (b.coupon.code, b.coupon.applicable, b.coupon.reason) == ("SAVE10", False, "MIN_ORDER")
    assert dict(b.coupon.detail) == {"shortfall_paise": 10000}
    assert b.item_discount_paise == 0 and b.checkout_ready  # a dead coupon does not block checkout


@pytest.mark.parametrize(
    "dead",
    [
        rule(status="INACTIVE"),
        rule(outlet_id=vid(999)),  # another outlet
        rule(valid_from=NOW.replace(year=2027)),  # not yet valid
        rule(targeted=True),  # not allowlisted
    ],
    ids=["inactive", "wrong_outlet", "not_yet_valid", "not_allowlisted"],
)
def test_uniform_reasons_are_masked_like_validate(dead: object) -> None:
    b = ENGINE.price(snap(line(1, 10000), coupon=coupon(dead)))  # type: ignore[arg-type]
    assert b.coupon is not None
    assert (b.coupon.applicable, b.coupon.reason, dict(b.coupon.detail)) == (False, "COUPON_INVALID", {})


def test_unavailable_lines_are_not_discounted() -> None:
    s = snap(line(1, 10000), line(2, 90000, available=False), coupon=coupon(rule(percent_bps=5000)))
    b = ENGINE.price(s)
    assert [ln.discount_paise for ln in b.lines] == [5000, 0]


def test_free_delivery_coupon_takes_the_zone_fee() -> None:
    fd = coupon(rule("FREEDEL", type="FREE_DELIVERY", percent_bps=None))
    b = ENGINE.price(snap(line(1, 10000), coupon=fd))
    delivery = next(f for f in b.fees if f.kind == "DELIVERY")
    assert (delivery.gross_paise, delivery.discount_paise, delivery.total_paise, delivery.waived_reason) == (
        4000,
        4000,
        0,
        None,
    )
    assert b.coupon is not None and b.coupon.delivery_discount_paise == 4000


# ------------------------------------------------------------------ Decorator order + Builder
def test_the_order_is_defined_once() -> None:
    assert (LineSubtotalsStep, CouponStep, PackagingFeeStep, DeliveryFeeStep, TaxStep, TotalsStep) == PIPELINE


def test_build_rejects_an_incomplete_breakdown() -> None:
    without_tax = tuple(s for s in PIPELINE if s is not TaxStep)
    with pytest.raises(IncompleteBreakdownError, match="TAX"):
        PricingEngine(build_pipeline(without_tax)).price(snap(line(1, 100)))  # TotalsStep requires TAX
    builder = PriceBreakdownBuilder(snap(line(1, 100)))
    with pytest.raises(IncompleteBreakdownError, match="missing: LINES, COUPON, PACKAGING, DELIVERY, TAX, TOTALS"):
        builder.build("x")


def test_a_misordered_pipeline_fails_loudly() -> None:
    swapped = (LineSubtotalsStep, PackagingFeeStep, DeliveryFeeStep, CouponStep, TaxStep, TotalsStep)
    with pytest.raises(IncompleteBreakdownError, match="COUPON"):
        PricingEngine(build_pipeline(swapped)).price(snap(line(1, 100)))


# ------------------------------------------------------------------ pricing_hash
GOLDEN_HASH = "7271e2e13e024bbc97d5b0bc2f167c7b1b7c224505584c6bd72897cb3bd4b0a6"


def test_hash_golden_value() -> None:
    """Changing what is hashed, or how, must bump HASH_SCHEMA_VERSION and update this value deliberately."""
    assert HASH_SCHEMA_VERSION == 1
    assert ENGINE.price(snap(line(1, 15000, qty=2), coupon=coupon())).pricing_hash == GOLDEN_HASH


def test_hash_tracks_amount_inputs_but_not_the_clock() -> None:
    base = snap(line(1, 15000, qty=2), coupon=coupon())
    h = ENGINE.price(base).pricing_hash
    assert ENGINE.price(replace(base, now=NOW.replace(minute=59))).pricing_hash == h  # clock alone: same price
    assert ENGINE.price(replace(base, lines=(line(1, 15001, qty=2),))).pricing_hash != h  # price
    assert ENGINE.price(replace(base, lines=(line(1, 15000, qty=3),))).pricing_hash != h  # qty
    assert ENGINE.price(replace(base, delivery=address("27"))).pricing_hash != h  # tax heads
    assert ENGINE.price(replace(base, outlet_open=False)).pricing_hash != h
    assert ENGINE.price(replace(base, rounding="half_even")).pricing_hash != h
    expired = replace(base, now=NOW.replace(year=2027))  # the clock matters through the coupon OUTCOME
    assert ENGINE.price(expired).pricing_hash != h
    # coupon usage by others: same outcome -> same hash
    busy = replace(base, coupon=coupon(rule(reserved_count=7, redeemed_count=3)))
    assert ENGINE.price(busy).pricing_hash == h
