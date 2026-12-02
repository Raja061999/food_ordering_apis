"""5c pure parts: the order State classes vs the transition table, the ONE status writer (architecture), the coupon
engine's post-redemption mode, the derived refund due (never accumulated, property-tested), the stock delta, the
revision diff, the PII erasure allowlist, the order event payloads (no PII) and the preview rate-limit group."""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

from hypothesis import given, settings
from hypothesis import strategies as st

from app.common.pii import ERASURE_ALLOWLIST
from app.common.static_data.coupons import CouponReason
from app.common.static_data.order_status import ORDER_TRANSITIONS, OrderStatus
from app.core.middleware.rate_limit import RouteGroup, resolve_group
from app.db_models import metadata
from app.modules.checkout.stock import StockLine, stock_delta
from app.modules.coupons.engine import CartLine, CartSnapshot, CouponEngine, CouponRule, CustomerContext, EvaluationMode
from app.modules.orders.events import order_cancelled, order_modified
from app.modules.orders.models import Order, OrderItem
from app.modules.orders.money import refund_due_after_cancel, refund_due_after_modify
from app.modules.orders.revisions import diff
from app.modules.orders.states import STATES, CancelledState, PendingState

ROOT = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 10, 25, 12, 0, tzinfo=UTC)


# ---------------------------------------------------------------- State
def test_every_status_has_exactly_one_state_and_only_pending_lets_the_customer_act() -> None:
    assert set(STATES) == set(OrderStatus)
    for status, state in STATES.items():
        assert state.status is status and state.allowed_transitions == ORDER_TRANSITIONS[status]
    assert [s for s, st_ in STATES.items() if st_.can_customer_modify] == [OrderStatus.PENDING]
    assert [s for s, st_ in STATES.items() if st_.can_customer_cancel] == [OrderStatus.PENDING]
    assert OrderStatus.CANCELLED in PendingState().allowed_transitions
    assert set(CancelledState().on_enter_values("OTHER")) == {"cancelled_at", "cancel_reason"}


def test_only_the_state_machine_writes_order_status_after_placement() -> None:
    """ONE status path (5c Part 0 item 3): UPDATE orders ... status only in orders/states.py; the builder writes
    the first status (PENDING) of a NEW order; nothing assigns `<order>.status = ...`."""
    writers: dict[str, list[str]] = {"update(Order)": [], ".status = ": [], "Order(status": []}
    for path in (ROOT / "app").rglob("*.py"):
        text = path.read_text()
        rel = str(path.relative_to(ROOT))
        if re.search(r"update\(Order\)", text):
            writers["update(Order)"].append(rel)
        if re.search(r"\border\.status\s*=[^=]", text):
            writers[".status = "].append(rel)
        if re.search(r"status=OrderStatus\.", text):
            writers["Order(status"].append(rel)
    assert writers == {
        "update(Order)": ["app/modules/orders/states.py"],
        ".status = ": [],
        "Order(status": ["app/modules/orders/builder.py"],
    }


# ---------------------------------------------------------------- coupon: post-redemption mode
def _rule(**kw: object) -> CouponRule:
    base: dict[str, object] = {
        "id": uuid.uuid4(),
        "code": "TENOFF",
        "type": "PERCENT",
        "status": "ACTIVE",
        "valid_from": NOW - timedelta(days=1),
        "valid_to": NOW + timedelta(days=1),
        "created_at": NOW - timedelta(days=2),
        "percent_bps": 1000,
    }
    base.update(kw)
    return CouponRule(**base)  # type: ignore[arg-type]


def _cart(*amounts: int) -> CartSnapshot:
    lines = tuple(
        CartLine(n, uuid.uuid4(), uuid.uuid4(), frozenset(), 1, amount) for n, amount in enumerate(amounts, start=1)
    )
    return CartSnapshot(uuid.uuid4(), lines, 4000, NOW)


def test_post_redemption_skips_status_time_limits_allowlist_and_first_order() -> None:
    cart = _cart(19900)
    used = CustomerContext(uuid.uuid4(), frozenset(), {}, prior_orders=1)
    tricky = [
        _rule(status="INACTIVE"),
        _rule(valid_to=NOW - timedelta(minutes=1)),
        _rule(total_usage_limit=1, redeemed_count=1),
        _rule(per_user_limit=1),
        _rule(targeted=True),
        _rule(first_order_only=True),
    ]
    for rule in tricky:
        customer = CustomerContext(used.customer_id, frozenset(), {rule.id: 1}, prior_orders=1)
        assert not CouponEngine().evaluate(cart, rule, customer).applied, rule  # checkout mode refuses
        post = CouponEngine(mode=EvaluationMode.POST_REDEMPTION).evaluate(cart, rule, customer)
        assert post.applied and post.item_discount_paise == 1990, rule  # the order's own use: still applies


def test_post_redemption_still_checks_the_cart_dependent_rules() -> None:
    engine = CouponEngine(mode=EvaluationMode.POST_REDEMPTION)
    customer = CustomerContext(uuid.uuid4())
    below = engine.evaluate(_cart(5000), _rule(min_order_paise=24000), customer)
    assert [r.reason for r in below.rejected] == [CouponReason.MIN_ORDER]
    other = uuid.uuid4()
    scoped = engine.evaluate(_cart(5000), _rule(scopes=(("VARIANT", other),)), customer)
    assert [r.reason for r in scoped.rejected] == [CouponReason.NO_ELIGIBLE_ITEMS]
    capped = engine.evaluate(_cart(50000), _rule(max_discount_paise=3000), customer)
    assert capped.item_discount_paise == 3000  # the cap is re-applied by the strategy


# ---------------------------------------------------------------- derived refund due
@settings(max_examples=300, deadline=None)
@given(
    captured=st.integers(min_value=1, max_value=500_000),
    payables=st.lists(st.integers(min_value=0, max_value=500_000), min_size=1, max_size=8),
    issued=st.integers(min_value=0, max_value=500_000),
)
def test_refund_due_is_derived_from_the_last_state_never_accumulated(
    captured: int, payables: list[int], issued: int
) -> None:
    issued = min(issued, captured)
    paid = captured - issued
    allowed = [p for p in payables if p <= paid]  # D1: a paid order never costs more than what is still held
    due = 0
    for payable in allowed:
        due = refund_due_after_modify(captured, payable, issued)  # recomputed from scratch on every modify
        assert 0 <= due <= captured - issued
        assert due + issued + payable == captured or (payable >= captured - issued and due == 0)
    if allowed:
        assert due == captured - issued - allowed[-1]  # only the LAST state matters: no double counting
    assert refund_due_after_cancel(captured, issued) == captured - issued


def test_stock_delta_is_per_variant_in_id_order_without_zeros() -> None:
    a, b, c = sorted((uuid.uuid4() for _ in range(3)), key=str)
    old = [StockLine(c, 2), StockLine(a, 1)]
    new = [StockLine(a, 1), StockLine(b, 3), StockLine(c, 1)]
    assert stock_delta(old, new) == [StockLine(b, 3), StockLine(c, -1)]
    assert stock_delta(old, []) == [StockLine(a, -1), StockLine(c, -2)]  # cancel gives everything back


def test_revision_diff_reports_lines_totals_address_and_coupon() -> None:
    def state(lines: list[tuple[str, int, int]], payable: int, city: str, coupon: int | None) -> dict[str, object]:
        return {
            "lines": [
                {"variant_id": v, "name": v, "label": "", "qty": q, "unit_price_paise": u, "total_paise": q * u}
                for v, q, u in lines
            ],
            "totals": {"payable_paise": payable, "items_subtotal_paise": payable},
            "address": {"city": city},
            "coupon": None if coupon is None else {"code": "T", "item_discount_paise": coupon},
        }

    before = state([("a", 1, 100), ("b", 1, 50)], 150, "Bengaluru", 10)
    after = state([("a", 2, 100), ("c", 1, 70)], 270, "Mysuru", None)
    d = diff(before, after)
    assert [x["variant_id"] for x in d["lines_added"]] == ["c"]
    assert [x["variant_id"] for x in d["lines_removed"]] == ["b"]
    assert d["lines_changed"] == [{"variant_id": "a", "name": "a", "qty": [1, 2], "unit_price_paise": [100, 100]}]
    assert d["totals"]["payable_paise"] == {"before": 150, "after": 270, "delta": 120}
    assert d["address_changed"] is True and d["coupon"]["after"] is None


# ---------------------------------------------------------------- PII + events
def test_erasure_allowlist_is_exactly_the_columns_marked_pii() -> None:
    marked = {
        name: frozenset(c.name for c in metadata.tables[name].columns if c.info.get("pii"))
        for name in ("orders", "order_revisions", "rider_cash_ledger")
    }
    assert marked == dict(ERASURE_ALLOWLIST)
    assert ERASURE_ALLOWLIST["order_revisions"] == {"address", "delivery_location"}


def _order() -> tuple[Order, list[OrderItem]]:
    order = Order(
        id=uuid.uuid4(),
        customer_id=uuid.uuid4(),
        outlet_id=uuid.uuid4(),
        status="PENDING",
        payment_method="ONLINE",
        payable_paise=24900,
        refund_due_paise=5000,
        coupon_id=None,
        version=3,
        customer_name="Priya Sharma",
        address={"line1": "Flat 4B"},
    )
    items = [OrderItem(variant_id=uuid.uuid4(), qty=2)]
    return order, items


def test_order_event_payloads_carry_the_version_and_no_pii() -> None:
    order, items = _order()
    modified = order_modified(order, items, 2)
    cancelled = order_cancelled(order, "OTHER")
    assert modified.aggregate_version == cancelled.aggregate_version == 3 == order.version
    assert set(modified.payload) == {
        "order_id",
        "outlet_id",
        "version",
        "revision",
        "status",
        "payment_method",
        "payable_paise",
        "refund_due_paise",
        "coupon_id",
        "lines",
    }
    assert set(cancelled.payload) == {
        "order_id",
        "outlet_id",
        "version",
        "status",
        "reason",
        "payment_method",
        "refund_due_paise",
        "coupon_id",
    }
    rendered = f"{modified.payload}{cancelled.payload}"
    assert "Priya" not in rendered and "Flat 4B" not in rendered and str(order.customer_id) not in rendered


def test_modify_preview_has_its_own_rate_limit_group() -> None:
    assert resolve_group(f"/api/v1/customer/orders/{uuid.uuid4()}/modify-preview") is RouteGroup.PREVIEW
    assert resolve_group(f"/api/v1/customer/orders/{uuid.uuid4()}/modify") is RouteGroup.DEFAULT
