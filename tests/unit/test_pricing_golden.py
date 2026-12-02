"""
Golden carts (a)-(h): every amount worked out by hand in the comments. Defaults (pricing_factory): INCLUSIVE GST,
place of supply = DESTINATION, outlet in 29, packaging 1000 at 5 %, zone delivery fee 4000 at 5 %, free delivery from
49900 on the post-discount subtotal. Inclusive tax = amount x rate / (10000 + rate) in bps, rounded half-up per line.
"""

from __future__ import annotations

from app.common.static_data.pricing import BlockingIssue, PlaceOfSupplyRule, SupplyKind, TaxMode, ThresholdBase
from app.pricing.breakdown import PriceBreakdown, TaxAmounts
from app.pricing.engine import PricingEngine
from tests.unit.pricing_factory import NO_ADDRESS, address, coupon, line, replace, rule, snap

ENGINE = PricingEngine()


def fees(b: PriceBreakdown) -> dict[str, tuple[int, int, int, TaxAmounts | None]]:
    """kind -> (gross, discount, total, tax)"""
    return {f.kind: (f.gross_paise, f.discount_paise, f.total_paise, f.tax) for f in b.fees}


def issues(b: PriceBreakdown) -> list[BlockingIssue]:
    return [i.code for i in b.blocking_issues]


# (a) intra-state, inclusive: 2 x 15000
BASE = snap(line(1, 15000, qty=2))


def test_a_intra_state_inclusive() -> None:
    b = ENGINE.price(BASE)
    (ln,) = b.lines
    # line: 30000 x 500 / 10500 = 1428.57 -> 1429; taxable 30000 - 1429 = 28571; CGST 1429 // 2 = 714, SGST 715
    assert ln.tax == TaxAmounts(rate_bps=500, taxable_paise=28571, cgst_paise=714, sgst_paise=715)
    assert ln.total_paise == 30000  # inclusive: the price already holds the tax
    # packaging: 1000 x 500 / 10500 = 47.62 -> 48 (24 + 24); delivery: 4000 x 500 / 10500 = 190.48 -> 190 (95 + 95)
    assert fees(b)["PACKAGING"] == (1000, 0, 1000, TaxAmounts(500, 952, 24, 24))
    assert fees(b)["DELIVERY"] == (4000, 0, 4000, TaxAmounts(500, 3810, 95, 95))
    # grand total 30000 + 1000 + 4000 = 35000 (no round-off); tax 1429 + 48 + 190 = 1667 = CGST 833 + SGST 834
    assert (b.grand_total_paise, b.payable_paise, b.wallet_applied_paise) == (35000, 35000, 0)
    assert (b.tax.cgst_paise, b.tax.sgst_paise, b.tax.igst_paise, b.tax.tax_paise) == (833, 834, 0, 1667)
    assert b.tax.taxable_paise == 28571 + 952 + 3810 == 35000 - 1667
    assert (b.supply_kind, b.place_of_supply_state, b.place_of_supply_assumed) == (SupplyKind.INTRA_STATE, "29", False)
    assert b.free_delivery_shortfall_paise == 49900 - 30000 == 19900
    assert b.checkout_ready and b.totals_complete and b.blocking_issues == ()


def test_b_inter_state_destination() -> None:
    # (b) same cart delivered to Maharashtra (27): place of supply = 27 != 29 -> IGST, the same tax AMOUNT per line
    b = ENGINE.price(replace(BASE, delivery=address("27")))
    assert b.lines[0].tax == TaxAmounts(rate_bps=500, taxable_paise=28571, igst_paise=1429)
    assert (b.tax.cgst_paise, b.tax.sgst_paise, b.tax.igst_paise) == (0, 0, 1429 + 48 + 190)
    assert (b.supply_kind, b.place_of_supply_state, b.grand_total_paise) == (SupplyKind.INTER_STATE, "27", 35000)


def test_c_outlet_rule_keeps_intra_state() -> None:
    # (c) same as (b) with PLACE_OF_SUPPLY_RULE=OUTLET: place of supply = the outlet (29) -> CGST + SGST as in (a)
    b = ENGINE.price(replace(BASE, delivery=address("27"), place_rule=PlaceOfSupplyRule.OUTLET))
    assert (b.supply_kind, b.place_of_supply_state) == (SupplyKind.INTRA_STATE, "29")
    assert (b.tax.cgst_paise, b.tax.sgst_paise, b.tax.igst_paise) == (833, 834, 0)
    assert b.pricing_hash != ENGINE.price(replace(BASE, delivery=address("27"))).pricing_hash


def test_d_exclusive_mode() -> None:
    # (d) EXCLUSIVE: tax on top. line 30000 x 5 % = 1500 (750 + 750) -> 31500;
    #     packaging 50 -> 1050; delivery 200 -> 4200
    b = ENGINE.price(replace(BASE, tax_mode=TaxMode.EXCLUSIVE))
    assert b.lines[0].tax == TaxAmounts(500, 30000, 750, 750) and b.lines[0].total_paise == 31500
    assert fees(b)["PACKAGING"][2:] == (1050, TaxAmounts(500, 1000, 25, 25))
    assert fees(b)["DELIVERY"][2:] == (4200, TaxAmounts(500, 4000, 100, 100))
    assert b.grand_total_paise == 31500 + 1050 + 4200 == 36750
    assert b.tax.tax_paise == 1750 and b.tax.taxable_paise == 35000


def test_e_percent_coupon_then_tax_on_the_discounted_value() -> None:
    # (e) 10 % off: biryani 1 x 19900 (5 %) + cola 2 x 5000 (18 %); subtotal 29900 -> discount 2990
    #     allocated pro rata: 19900 x 2990 / 29900 = 1990, 10000 x 2990 / 29900 = 1000 (exact)
    s = snap(line(1, 19900), line(2, 5000, qty=2, rate=1800), coupon=coupon(rule(percent_bps=1000)))
    b = ENGINE.price(s)
    one, two = b.lines
    assert (one.discount_paise, one.net_paise, two.discount_paise, two.net_paise) == (1990, 17910, 1000, 9000)
    # GST AFTER discount: 17910 x 500 / 10500 = 852.86 -> 853 (426 + 427); 9000 x 1800 / 11800 = 1372.88 -> 1373
    assert one.tax == TaxAmounts(500, 17057, 426, 427)
    assert two.tax == TaxAmounts(1800, 7627, 686, 687)
    assert b.coupon is not None and b.coupon.applicable and b.coupon.item_discount_paise == 2990
    # post-discount 26910 < 49900: delivery charged (190 tax), shortfall 49900 - 26910 = 22990
    assert b.free_delivery_shortfall_paise == 22990 and fees(b)["DELIVERY"][1] == 0
    assert (b.items_subtotal_paise, b.item_discount_paise) == (29900, 2990)
    assert b.grand_total_paise == 17910 + 9000 + 1000 + 4000 == 31910
    assert b.tax.tax_paise == 853 + 1373 + 48 + 190 == 2464


def test_f_free_delivery_threshold_and_its_base() -> None:
    # (f1) 2 x 25000 = 50000 >= 49900: delivery waived (discount 4000, net 0, tax 0)
    b = ENGINE.price(snap(line(1, 25000, qty=2)))
    assert fees(b)["DELIVERY"] == (4000, 4000, 0, TaxAmounts(500, 0, 0, 0))
    assert b.lines[0].tax == TaxAmounts(500, 47619, 1190, 1191)  # 50000 x 500 / 10500 = 2380.95 -> 2381
    assert fees(b)["DELIVERY"][0] - fees(b)["DELIVERY"][1] == 0 and b.delivery_discount_paise == 4000
    assert b.grand_total_paise == 50000 + 1000 + 0 == 51000 and b.free_delivery_shortfall_paise == 0
    assert next(f for f in b.fees if f.kind == "DELIVERY").waived_reason == "FREE_DELIVERY_THRESHOLD"

    # (f2) a flat 500 coupon: POST-discount base 49500 < 49900 -> delivery charged again, shortfall 400
    flat = coupon(rule("FLAT5", type="FLAT", percent_bps=None, flat_paise=500))
    post = ENGINE.price(snap(line(1, 25000, qty=2), coupon=flat))
    assert fees(post)["DELIVERY"][:3] == (4000, 0, 4000) and post.free_delivery_shortfall_paise == 400
    assert post.grand_total_paise == 49500 + 1000 + 4000 == 54500
    # (f3) FREE_DELIVERY_BASE=PRE_DISCOUNT: base 50000 -> waived despite the coupon
    pre = ENGINE.price(snap(line(1, 25000, qty=2), coupon=flat, free_delivery_base=ThresholdBase.PRE_DISCOUNT))
    assert fees(pre)["DELIVERY"][:3] == (4000, 4000, 0) and pre.grand_total_paise == 49500 + 1000 == 50500


def test_g_unavailable_line_excluded_and_min_order_shortfall() -> None:
    # (g) biryani 19900 available + 34900 unavailable; zone minimum 25000 on the PRE-discount subtotal of the
    #     AVAILABLE lines: 19900 -> MIN_ORDER shortfall 5100. The unavailable line counts nowhere.
    s = snap(
        line(1, 19900),
        line(2, 34900, available=False, unavailable_reason="UNAVAILABLE_AT_OUTLET"),
        delivery=address(min_order=25000),
    )
    b = ENGINE.price(s)
    one, two = b.lines
    assert one.tax == TaxAmounts(500, 18952, 474, 474)  # 19900 x 500 / 10500 = 947.62 -> 948
    assert (two.available, two.tax, two.total_paise, two.unavailable_reason) == (
        False,
        None,
        0,
        "UNAVAILABLE_AT_OUTLET",
    )
    assert b.items_subtotal_paise == 19900 and b.grand_total_paise == 19900 + 1000 + 4000 == 24900
    assert issues(b) == [BlockingIssue.UNAVAILABLE_ITEM, BlockingIssue.MIN_ORDER]  # BLOCKING_PRIORITY (8c-3b)
    detail = {i.code: dict(i.detail) for i in b.blocking_issues}
    assert detail[BlockingIssue.MIN_ORDER] == {"min_order_paise": 25000, "shortfall_paise": 5100}
    assert detail[BlockingIssue.UNAVAILABLE_ITEM]["line_nos"] == [2]
    assert b.totals_complete and not b.checkout_ready  # the totals are final; checkout is blocked


def test_h_no_address() -> None:
    # (h) no address: delivery fee 0, NO_ADDRESS, place of supply ASSUMED = the outlet's state, totals not final
    b = ENGINE.price(replace(BASE, delivery=NO_ADDRESS))
    assert fees(b)["DELIVERY"][:3] == (0, 0, 0)
    assert issues(b) == [BlockingIssue.NO_ADDRESS]
    assert (b.place_of_supply_state, b.place_of_supply_assumed, b.supply_kind) == ("29", True, SupplyKind.INTRA_STATE)
    assert b.grand_total_paise == 31000 and not b.totals_complete and not b.checkout_ready
    assert b.free_delivery_shortfall_paise == 0  # no fee to waive yet
