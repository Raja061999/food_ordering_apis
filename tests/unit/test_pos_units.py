"""
7c-1 units (no DB): the POS command registry and the bill table, the ONE writer of pos_bills.status, the POS order
Builder / Director (born CONFIRMED, no address / saga / payment yet), and counter pricing as a property: a cashier's
discount is allocated across the lines exactly, GST is on the discounted amount, no delivery fee ever, packaging only
for TAKEAWAY, the place of supply is the outlet's own state.
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from app.common.static_data.commands import POS_COMMANDS
from app.common.static_data.pos import BILL_TRANSITIONS, EDITABLE, BillStatus, Fulfilment
from app.modules.cart.schemas import PricingOut
from app.modules.orders.builder import IncompleteOrderError, OrderBuilder, OrderDirector
from app.modules.pos.commands import COMMANDS, VoidBill
from app.modules.pos.pricing import ENGINE, counter_snapshot
from app.pricing.snapshot import LineInput
from tests.conftest import make_settings

ROOT = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 10, 27, 12, tzinfo=UTC)
SETTINGS = make_settings()


def test_every_pos_command_is_registered_and_a_void_is_final() -> None:
    assert set(COMMANDS) == POS_COMMANDS
    assert VoidBill.undoable is False and all(c.undoable for k, c in COMMANDS.items() if c is not VoidBill)
    assert BILL_TRANSITIONS[BillStatus.VOID] == frozenset() and {BillStatus.OPEN} == EDITABLE
    # no way back to editing once the kitchen has it; 7c-2: paid (final) or voided before any payment
    assert BILL_TRANSITIONS[BillStatus.SENT] == {BillStatus.PAID, BillStatus.VOID}
    assert BILL_TRANSITIONS[BillStatus.PAID] == frozenset()


def test_only_the_bill_state_module_writes_pos_bill_status() -> None:
    writers = [
        str(p.relative_to(ROOT))
        for p in (ROOT / "app").rglob("*.py")
        if re.search(r"\bbill\.status\s*=[^=]", p.read_text())
    ]
    assert writers == ["app/modules/pos/states.py"]


def _line(n: int, price: int, qty: int) -> LineInput:
    return LineInput(
        line_no=n,
        variant_id=uuid.uuid4(),
        product_id=uuid.uuid4(),
        category_ids=frozenset({uuid.uuid4()}),
        name=f"Dish {n}",
        label="1 plate",
        qty=qty,
        unit_price_paise=price,
        tax_rate_bps=500,
        hsn="996331",
    )


def _price(lines: tuple[LineInput, ...], fulfilment: Fulfilment, bps: int):  # type: ignore[no-untyped-def]
    snap = counter_snapshot(
        SETTINGS,
        bill_id=uuid.uuid4(),
        outlet_id=uuid.uuid4(),
        outlet_state="29",
        outlet_gstin="29ABCDE1234F1Z5",
        outlet_active=True,
        now=NOW,
        lines=lines,
        fulfilment=fulfilment,
        discount_bps=bps,
    )
    return ENGINE.price(snap)


@settings(max_examples=300)
@given(
    st.lists(st.tuples(st.integers(100, 100_000), st.integers(1, 20)), min_size=1, max_size=8),
    st.sampled_from([Fulfilment.TAKEAWAY, Fulfilment.DINE_IN]),
    st.integers(0, 2000),
)
def test_counter_pricing_property(raw: list[tuple[int, int]], fulfilment: Fulfilment, bps: int) -> None:
    lines = tuple(_line(i, price, qty) for i, (price, qty) in enumerate(raw, start=1))
    b = _price(lines, fulfilment, bps)
    gross = sum(price * qty for price, qty in raw)
    assert b.items_subtotal_paise == gross
    assert b.item_discount_paise == (gross * bps + 5000) // 10000  # half up (the recorded rounding)
    assert sum(ln.discount_paise for ln in b.lines) == b.item_discount_paise  # allocated exactly, no paisa lost
    assert all(0 <= ln.discount_paise <= ln.gross_paise for ln in b.lines)
    fees = {f.kind: f for f in b.fees}
    assert fees["DELIVERY"].net_paise == 0  # never a delivery fee at the counter
    assert (fees["PACKAGING"].net_paise > 0) == (fulfilment is Fulfilment.TAKEAWAY and SETTINGS.PACKAGING_FEE_PAISE > 0)
    assert (b.place_of_supply_state, b.supply_kind.value, b.place_of_supply_assumed) == ("29", "INTRA_STATE", False)
    assert b.blocking_issues == () and b.checkout_ready
    assert b.tax.igst_paise == 0 and b.tax.cgst_paise >= 0 and b.tax.sgst_paise >= 0  # intra-state: CGST + SGST only


def _pricing_dict() -> dict:  # type: ignore[type-arg]
    b = _price((_line(1, 5000, 2),), Fulfilment.TAKEAWAY, 1000)
    return PricingOut.of(b).model_dump(mode="json")


def test_the_pos_director_builds_a_confirmed_walk_in_order() -> None:
    pricing = _pricing_dict()
    bill_id, cashier = uuid.uuid4(), uuid.uuid4()
    order, items, log = OrderDirector.build_pos_order(
        uuid.uuid4(),
        outlet={"id": uuid.uuid4(), "gstin": "29ABCDE1234F1Z5", "state": "29"},
        pricing=pricing,
        bill_id=bill_id,
        fulfilment=Fulfilment.DINE_IN,
        table_no="T4",
        cashier_id=cashier,
        customer_name=None,
    )
    assert (order.status, order.channel, order.fulfilment, order.table_no) == ("CONFIRMED", "POS", "DINE_IN", "T4")
    assert order.customer_id is None and order.address is None and order.checkout_saga_id is None
    assert order.payment_method is None and order.captured_paise == 0 and order.coupon_id is None
    assert order.customer_name == "Walk-in customer" and order.pos_bill_id == bill_id and order.version == 1
    assert order.item_discount_paise == pricing["item_discount_paise"] and len(items) == 1
    assert (log.from_status, log.to_status, log.actor_type, log.actor_id) == (None, "CONFIRMED", "ADMIN", cashier)
    with pytest.raises(IncompleteOrderError, match="pricing"):
        OrderBuilder(uuid.uuid4()).from_outlet(uuid.uuid4(), "g", "29").at_counter(
            bill_id=bill_id, fulfilment=Fulfilment.TAKEAWAY, table_no=None, cashier_id=cashier
        ).build()
