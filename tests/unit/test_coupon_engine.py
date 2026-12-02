"""CouponEngine: each Strategy, each eligibility handler (and the chain order), stacking rules, largest-remainder
allocation, and Hypothesis properties for the money invariants."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from app.common.static_data.coupons import UNIFORM_REASONS, CouponReason, CouponStatus, CouponType, ScopeType
from app.modules.coupons.engine import (
    CartLine,
    CartSnapshot,
    CouponEngine,
    CouponRule,
    CustomerContext,
    EligibilityHandler,
    HalfEvenRounding,
    HalfUpRounding,
    RoundingStrategy,
    allocate,
    default_chain,
    rounding_named,
)

NOW = datetime(2026, 10, 4, 12, 0, tzinfo=UTC)
OUTLET = uuid.UUID(int=1)
CAT_ROOT, CAT_CHILD = uuid.UUID(int=10), uuid.UUID(int=11)


def line(
    no: int, price: int, qty: int = 1, *, product: int | None = None, cats: tuple[uuid.UUID, ...] = ()
) -> CartLine:
    return CartLine(no, uuid.UUID(int=1000 + no), uuid.UUID(int=product or 2000 + no), frozenset(cats), qty, price)


def cart(*lines: CartLine, delivery: int = 0) -> CartSnapshot:
    return CartSnapshot(OUTLET, tuple(lines), delivery, NOW)


def rule(type_: CouponType = CouponType.PERCENT, **kw: Any) -> CouponRule:
    base: dict[str, Any] = {
        "id": uuid.uuid4(),
        "code": kw.pop("code", "TEST"),
        "type": type_.value,
        "status": CouponStatus.ACTIVE.value,
        "valid_from": NOW - timedelta(days=1),
        "valid_to": NOW + timedelta(days=1),
        "created_at": NOW,
    }
    if type_ is CouponType.PERCENT:
        base["percent_bps"] = 1000
    if type_ is CouponType.FLAT:
        base["flat_paise"] = 5000
    return CouponRule(**{**base, **kw})


ME = CustomerContext(uuid.UUID(int=99))
ENGINE = CouponEngine()


def one(c: CartSnapshot, r: CouponRule, who: CustomerContext = ME) -> tuple[int, int, CouponReason | None]:
    result = ENGINE.evaluate(c, r, who)
    reason = result.rejected[0].reason if result.rejected else None
    return result.item_discount_paise, result.delivery_discount_paise, reason


# ---------------------------------------------------------------- strategies
def test_percent_rounds_half_up_once_and_caps() -> None:
    assert one(cart(line(1, 999)), rule(percent_bps=1250))[0] == 125  # 124.875 -> 125
    assert one(cart(line(1, 1004)), rule(percent_bps=1250))[0] == 126  # 125.5 -> 126 (half up)
    assert one(cart(line(1, 1003)), rule(percent_bps=1250))[0] == 125  # 125.375 -> 125
    assert one(cart(line(1, 100_000)), rule(percent_bps=5000, max_discount_paise=10_000))[0] == 10_000
    assert one(cart(line(1, 300)), rule(percent_bps=10_000))[0] == 300  # 100 %: never above the subtotal


def test_flat_is_capped_by_the_eligible_subtotal_and_max() -> None:
    assert one(cart(line(1, 30_000)), rule(CouponType.FLAT, flat_paise=5000))[0] == 5000
    assert one(cart(line(1, 3000)), rule(CouponType.FLAT, flat_paise=5000))[0] == 3000
    assert one(cart(line(1, 30_000)), rule(CouponType.FLAT, flat_paise=5000, max_discount_paise=4000))[0] == 4000


def test_free_delivery_is_a_separate_component() -> None:
    assert one(cart(line(1, 20_000), delivery=3000), rule(CouponType.FREE_DELIVERY)) == (0, 3000, None)
    capped = rule(CouponType.FREE_DELIVERY, max_discount_paise=2000)
    assert one(cart(line(1, 20_000), delivery=3000), capped) == (0, 2000, None)
    assert one(cart(line(1, 20_000), delivery=0), rule(CouponType.FREE_DELIVERY)) == (0, 0, None)


def test_bogo_pairs_by_price_cheaper_unit_free() -> None:
    # docstring example: 3 x 300 + 1 x 100 -> [300, 300 | 300, 100] -> free 300 + 100
    assert one(cart(line(1, 300, 3), line(2, 100)), rule(CouponType.BOGO))[0] == 400
    assert one(cart(line(1, 500)), rule(CouponType.BOGO))[0] == 0  # single unit: pays full price
    assert one(cart(line(1, 500, 3)), rule(CouponType.BOGO))[0] == 500  # odd leftover pays
    result = ENGINE.evaluate(cart(line(1, 300, 3), line(2, 100)), rule(CouponType.BOGO), ME)
    assert result.line_allocations == {1: 300, 2: 100}  # allocated to the lines owning the free units


# ---------------------------------------------------------------- handlers (chain)
@pytest.mark.parametrize(
    ("overrides", "who", "reason"),
    [
        ({"status": CouponStatus.INACTIVE.value}, ME, CouponReason.INACTIVE),
        ({"targeted": True}, ME, CouponReason.NOT_ALLOWLISTED),
        ({"outlet_id": uuid.UUID(int=2)}, ME, CouponReason.WRONG_OUTLET),
        ({"valid_from": NOW + timedelta(hours=1)}, ME, CouponReason.NOT_YET_VALID),
        ({"valid_to": NOW}, ME, CouponReason.EXPIRED),
        ({"min_order_paise": 50_000}, ME, CouponReason.MIN_ORDER),
        ({"scopes": ((ScopeType.PRODUCT.value, uuid.uuid4()),)}, ME, CouponReason.NO_ELIGIBLE_ITEMS),
        ({"total_usage_limit": 5, "reserved_count": 3, "redeemed_count": 2}, ME, CouponReason.USAGE_LIMIT_REACHED),
        ({"per_user_limit": 1}, "used_once", CouponReason.PER_USER_LIMIT),
        ({"first_order_only": True}, "has_orders", CouponReason.FIRST_ORDER_ONLY),
    ],
)
def test_each_handler_rejects(overrides: dict[str, Any], who: Any, reason: CouponReason) -> None:
    r = rule(**overrides)
    context = (
        {
            "used_once": CustomerContext(ME.customer_id, uses={r.id: 1}),
            "has_orders": CustomerContext(ME.customer_id, prior_orders=2),
        }.get(who, ME)
        if isinstance(who, str)
        else who
    )
    assert one(cart(line(1, 20_000)), r, context)[2] is reason


def test_min_order_reports_the_shortfall() -> None:
    result = ENGINE.evaluate(cart(line(1, 20_000)), rule(min_order_paise=50_000), ME)
    assert dict(result.rejected[0].detail) == {"shortfall_paise": 30_000}


def test_uniform_rules_run_before_revealing_ones() -> None:
    """A coupon that is BOTH not-yet-valid/allowlisted-away AND below minimum must answer with the uniform reason."""
    sneaky = rule(targeted=True, min_order_paise=10**9, valid_to=NOW)
    assert one(cart(line(1, 100)), sneaky)[2] is CouponReason.NOT_ALLOWLISTED
    unreleased = rule(valid_from=NOW + timedelta(days=3), valid_to=NOW + timedelta(days=4), min_order_paise=10**9)
    assert one(cart(line(1, 100)), unreleased)[2] in UNIFORM_REASONS
    names: list[str] = []
    handler: EligibilityHandler | None = default_chain()
    while handler is not None:
        names.append(type(handler).__name__)
        handler = handler._next  # the chain order IS the contract under test
    assert names[:4] == ["ActiveHandler", "AllowlistHandler", "OutletHandler", "ValidityWindowHandler"]


def test_scope_by_category_includes_subcategories_and_targets_only_its_lines() -> None:
    r = rule(percent_bps=5000, scopes=((ScopeType.CATEGORY.value, CAT_ROOT),))
    c = cart(line(1, 1000, cats=(CAT_CHILD, CAT_ROOT)), line(2, 1000, cats=(uuid.UUID(int=12),)))
    result = ENGINE.evaluate(c, r, ME)
    assert result.item_discount_paise == 500 and result.line_allocations == {1: 500}  # line 2 untouched


# ---------------------------------------------------------------- stacking
def test_non_stackable_first_applies_alone() -> None:
    big = rule(percent_bps=1000, priority=10, stackable=False, code="BIG")
    small = rule(CouponType.FLAT, flat_paise=100, priority=1, stackable=True, code="SMALL")
    result = ENGINE.evaluate_stack(cart(line(1, 10_000)), [small, big], ME)
    assert [a.code for a in result.applied] == ["BIG"]
    assert [(r.code, r.reason) for r in result.rejected] == [("SMALL", CouponReason.NOT_STACKABLE)]


def test_stackable_coupons_apply_on_the_remaining_base_per_line() -> None:
    first = rule(percent_bps=5000, priority=10, stackable=True, code="HALF")
    second = rule(CouponType.FLAT, flat_paise=10_000, priority=5, stackable=True, code="FLAT100")
    result = ENGINE.evaluate_stack(cart(line(1, 8000)), [first, second], ME)
    assert [a.item_discount_paise for a in result.applied] == [4000, 4000]  # 2nd capped at what remains
    assert result.item_discount_paise == 8000


def test_stackable_first_then_non_stackable_is_rejected_and_cart_cap() -> None:
    a = rule(percent_bps=1000, priority=10, stackable=True, code="A")
    b = rule(percent_bps=1000, priority=5, stackable=False, code="B")
    result = ENGINE.evaluate_stack(cart(line(1, 10_000)), [a, b], ME)
    assert [x.code for x in result.applied] == ["A"] and result.rejected[0].reason is CouponReason.NOT_STACKABLE
    many = [rule(percent_bps=100, priority=p, stackable=True, code=f"C{p}") for p in range(5)]
    capped = CouponEngine(max_coupons=3).evaluate_stack(cart(line(1, 10_000)), many, ME)
    assert len(capped.applied) == 3 and {r.reason for r in capped.rejected} == {CouponReason.TOO_MANY_COUPONS}


def test_priority_ties_break_by_created_at_then_id() -> None:
    older = rule(percent_bps=1000, created_at=NOW - timedelta(days=2), code="OLD")
    newer = rule(percent_bps=2000, created_at=NOW - timedelta(days=1), code="NEW")
    assert ENGINE.evaluate_stack(cart(line(1, 1000)), [newer, older], ME).applied[0].code == "OLD"


# ---------------------------------------------------------------- allocation
def test_largest_remainder_allocation() -> None:
    assert allocate(100, {1: 1, 2: 1, 3: 1}, {1: 999, 2: 999, 3: 999}) == {1: 34, 2: 33, 3: 33}
    assert allocate(10, {1: 1, 2: 1}, {1: 3, 2: 100}) == {1: 3, 2: 7}  # caps respected, overflow redistributed
    assert sum(allocate(12_345, {1: 7, 2: 11, 3: 13}, {1: 10**6, 2: 10**6, 3: 10**6}).values()) == 12_345


# ---------------------------------------------------------------- properties (Hypothesis)
lines_strategy = st.lists(
    st.tuples(st.integers(1, 50_000), st.integers(1, 5), st.integers(0, 2)), min_size=1, max_size=6
)


@st.composite
def coupons(draw: st.DrawFn) -> CouponRule:
    kind = draw(st.sampled_from(list(CouponType)))
    kw: dict[str, Any] = {
        "code": draw(st.text("ABC", min_size=3, max_size=6)),
        "priority": draw(st.integers(0, 3)),
        "stackable": draw(st.booleans()),
        "max_discount_paise": draw(st.none() | st.integers(1, 100_000)),
        "created_at": NOW - timedelta(seconds=draw(st.integers(0, 1000))),
    }
    if kind is CouponType.PERCENT:
        kw["percent_bps"] = draw(st.integers(1, 10_000))
    if kind is CouponType.FLAT:
        kw["flat_paise"] = draw(st.integers(1, 200_000))
    if draw(st.booleans()):
        kw["scopes"] = ((ScopeType.CATEGORY.value, uuid.UUID(int=500 + draw(st.integers(0, 2)))),)
    return rule(kind, **kw)


@pytest.mark.parametrize("rounding", [HalfUpRounding(), HalfEvenRounding()], ids=lambda r: r.name)
@settings(max_examples=400, suppress_health_check=[HealthCheck.too_slow], deadline=None)
@given(raw_lines=lines_strategy, delivery=st.integers(0, 10_000), rules=st.lists(coupons(), min_size=1, max_size=3))
def test_money_invariants(
    rounding: RoundingStrategy,
    raw_lines: list[tuple[int, int, int]],
    delivery: int,
    rules: list[CouponRule],
) -> None:
    """Run for BOTH rounding strategies the `coupon.rounding_v2` flag can select."""
    c = cart(
        *[line(i, price, qty, cats=(uuid.UUID(int=500 + cat),)) for i, (price, qty, cat) in enumerate(raw_lines, 1)],
        delivery=delivery,
    )
    engine = CouponEngine(rounding, max_coupons=3)
    result = engine.evaluate_stack(c, rules, ME)
    assert result.rounding_strategy == rounding.name
    by_id = {r.id: r for r in rules}
    assert 0 <= result.item_discount_paise <= c.items_subtotal_paise  # never negative, never above the subtotal
    assert 0 <= result.delivery_discount_paise <= delivery  # never above the delivery fee
    for applied in result.applied:
        cap = by_id[applied.coupon_id].max_discount_paise
        assert applied.item_discount_paise >= 0 and applied.delivery_discount_paise >= 0
        if cap is not None:
            assert applied.item_discount_paise <= cap and applied.delivery_discount_paise <= cap
        assert sum(applied.line_allocations.values()) == applied.item_discount_paise  # exact allocation
        assert all(v > 0 for v in applied.line_allocations.values())  # no negative (or zero) entries
    amounts = {ln.line_no: ln.amount_paise for ln in c.lines}
    for no, total in result.line_allocations.items():
        assert 0 < total <= amounts[no]  # no line discounted below zero, even with stacking
    assert result == engine.evaluate_stack(c, list(reversed(rules)), ME)  # deterministic, input order irrelevant


@settings(max_examples=300, deadline=None)
@given(
    total=st.integers(0, 10**7),
    weights=st.lists(st.integers(0, 10**6), min_size=1, max_size=8),
    slack=st.lists(st.integers(0, 10**6), min_size=8, max_size=8),
)
def test_allocation_sums_exactly_and_never_negative(total: int, weights: list[int], slack: list[int]) -> None:
    w = {i + 1: x for i, x in enumerate(weights)}
    caps = {i + 1: x + slack[i] + 1 for i, x in enumerate(weights)}
    total = min(total, sum(caps.values()))
    result = allocate(total, w, caps)
    assert sum(result.values()) == total
    assert all(0 < v <= caps[k] for k, v in result.items())


def test_rounding_strategy_name_is_recorded() -> None:
    result = CouponEngine(HalfUpRounding()).evaluate(cart(line(1, 100)), rule(), ME)
    assert result.rounding_strategy == "half_up" and result.engine_version == "coupon-engine/1"
    assert CouponEngine(HalfEvenRounding()).evaluate(cart(line(1, 100)), rule(), ME).rounding_strategy == "half_even"


@pytest.mark.parametrize(
    ("numerator", "half_up", "half_even"),
    [(5005, 501, 500), (5015, 502, 502), (5006, 501, 501), (5004, 500, 500), (5, 1, 0), (15, 2, 2), (0, 0, 0)],
)
def test_rounding_strategies_differ_only_on_exact_halves(numerator: int, half_up: int, half_even: int) -> None:
    assert HalfUpRounding().divide(numerator, 10) == half_up
    assert HalfEvenRounding().divide(numerator, 10) == half_even


def test_half_even_discount_example() -> None:
    """50 % (5000 bps) of 1001 paise = 500.5 -> half_up 501, half_even 500 (the flag's whole effect)."""
    for rounding, expected in ((HalfUpRounding(), 501), (HalfEvenRounding(), 500)):
        result = CouponEngine(rounding).evaluate(cart(line(1, 1001)), rule(percent_bps=5000), ME)
        assert result.item_discount_paise == expected
    assert rounding_named("half_even").name == "half_even"
    with pytest.raises(KeyError):
        rounding_named("bankers")
