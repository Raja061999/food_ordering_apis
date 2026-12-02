"""
7a units (no DB): the KOT State pattern (one class per status, the transition table, terminal states), the ONE
writer of kots.status, the order-follows-kitchen rule (property-tested), the strategies registry, event payloads
(pinned keys, no PII), staff request validation and enum-vs-column lengths.
"""

from __future__ import annotations

import re
import uuid
from datetime import date
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError
from sqlalchemy import String

from app.common.static_data.commands import KITCHEN_COMMANDS, CommandKind
from app.common.static_data.kitchen import (
    KOT_TRANSITIONS,
    OPEN_KOT_STATUSES,
    AssignStrategy,
    KotEvent,
    KotStatus,
    RejectReason,
)
from app.common.static_data.order_status import ORDER_TRANSITIONS, OrderStatus
from app.modules.kitchen.assignment import STRATEGIES, assignment_strategy
from app.modules.kitchen.commands import COMMANDS
from app.modules.kitchen.events import kot_event
from app.modules.kitchen.models import CommandLog, Kot, KotItem
from app.modules.kitchen.states import STATES, kot_state
from app.modules.kitchen.tickets import KITCHEN_ACTIVE, kitchen_targets
from app.modules.orders.events import order_confirmed, order_rejected, order_status_changed
from app.modules.orders.models import Order, OrderItem
from app.modules.orders.router_admin import MoveIn, RejectIn, StaffCancelIn
from tests.conftest import make_settings

ROOT = Path(__file__).resolve().parents[2]


# ---------------------------------------------------------------- State pattern
def test_every_kot_status_has_exactly_one_state_class_and_terminals_are_final() -> None:
    assert set(STATES) == set(KotStatus) == set(KOT_TRANSITIONS)
    assert {s for s, nxt in KOT_TRANSITIONS.items() if not nxt} == {KotStatus.DONE, KotStatus.VOID}
    assert {s for s, st_ in STATES.items() if st_.is_open} == OPEN_KOT_STATUSES
    assert KotStatus.VOID not in KOT_TRANSITIONS[KotStatus.DONE]  # a cooked ticket is never voided
    for status in KotStatus:
        assert kot_state(Kot(status=status.value)).status is status


@given(st.lists(st.integers(min_value=0, max_value=10), max_size=6))
def test_any_walk_of_the_kot_table_ends_within_two_steps(choices: list[int]) -> None:
    status = KotStatus.QUEUED
    steps = 0
    for pick in choices:
        options = sorted(KOT_TRANSITIONS[status])
        if not options:
            break
        status = options[pick % len(options)]
        steps += 1
    assert steps <= 2 and (status in OPEN_KOT_STATUSES) == bool(KOT_TRANSITIONS[status])


def test_only_the_kot_state_machine_writes_kot_status() -> None:
    """ONE status path for tickets: UPDATE kots only in kitchen/states.py; nothing assigns `<kot>.status = ...`."""
    writers: dict[str, list[str]] = {"update(Kot)": [], ".status = ": []}
    for path in (ROOT / "app").rglob("*.py"):
        text = path.read_text()
        rel = str(path.relative_to(ROOT))
        if re.search(r"update\(Kot\)", text):
            writers["update(Kot)"].append(rel)
        if re.search(r"\bkot\.status\s*=[^=]", text):
            writers[".status = "].append(rel)
    assert writers == {"update(Kot)": ["app/modules/kitchen/states.py"], ".status = ": []}


# ---------------------------------------------------------------- the order follows the kitchen (property)
counts_strategy = st.dictionaries(st.sampled_from(list(KotStatus)), st.integers(min_value=0, max_value=4))


@settings(max_examples=400)
@given(st.sampled_from(list(OrderStatus)), counts_strategy)
def test_kitchen_targets_are_a_legal_path_and_follow_the_rule(
    status: OrderStatus, counts: dict[KotStatus, int]
) -> None:
    targets = kitchen_targets(status, counts)
    current = status
    for target in targets:  # every step is an edge of the ONE order table
        assert target in ORDER_TRANSITIONS[current], (status, counts, targets)
        current = target
    if status not in KITCHEN_ACTIVE:
        assert targets == []
        return
    open_tickets = counts.get(KotStatus.QUEUED, 0) + counts.get(KotStatus.IN_PROGRESS, 0)
    started = counts.get(KotStatus.IN_PROGRESS, 0) + counts.get(KotStatus.DONE, 0)
    assert (OrderStatus.READY in targets) == (open_tickets == 0 and counts.get(KotStatus.DONE, 0) > 0)
    assert (OrderStatus.PREPARING in targets) == (status == OrderStatus.CONFIRMED and started > 0)


def test_kitchen_targets_examples() -> None:
    confirmed, preparing = OrderStatus.CONFIRMED, OrderStatus.PREPARING
    assert kitchen_targets(confirmed, {KotStatus.QUEUED: 2}) == []
    assert kitchen_targets(confirmed, {KotStatus.IN_PROGRESS: 1, KotStatus.QUEUED: 1}) == [preparing]
    assert kitchen_targets(confirmed, {KotStatus.DONE: 1}) == [preparing, OrderStatus.READY]  # via PREPARING
    assert kitchen_targets(preparing, {KotStatus.DONE: 1, KotStatus.VOID: 3}) == [OrderStatus.READY]  # voids: ignored
    assert kitchen_targets(preparing, {KotStatus.VOID: 2}) == []  # nothing cooked: staff decides
    assert kitchen_targets(OrderStatus.READY, {KotStatus.DONE: 2}) == []  # moved by hand already


# ---------------------------------------------------------------- strategies, commands, settings
def test_every_strategy_and_command_is_registered() -> None:
    assert set(STRATEGIES) == set(AssignStrategy)
    assert set(COMMANDS) == KITCHEN_COMMANDS
    assert assignment_strategy(make_settings()).name is AssignStrategy.LEAST_LOAD  # the default
    assert assignment_strategy(make_settings(KITCHEN_ASSIGN_STRATEGY="skill_match")).name is AssignStrategy.SKILL_MATCH
    with pytest.raises(ValidationError):
        make_settings(KITCHEN_ASSIGN_STRATEGY="random")


# ---------------------------------------------------------------- events: pinned keys, no PII
def _order() -> tuple[Order, list[OrderItem]]:
    order = Order(
        id=uuid.uuid4(),
        customer_id=uuid.uuid4(),
        outlet_id=uuid.uuid4(),
        status="CONFIRMED",
        payment_method="COD",
        refund_due_paise=0,
        coupon_id=None,
        version=2,
        customer_name="Priya Sharma",
        address={"line1": "Flat 4B"},
        reject_reason=None,
        channel="ONLINE",
        fulfilment="DELIVERY",
        table_no=None,
    )
    return order, [OrderItem(variant_id=uuid.uuid4(), qty=1)]


def test_7a_order_event_payloads_are_pinned_and_carry_no_pii() -> None:
    order, items = _order()
    confirmed = order_confirmed(order, items)
    rejected = order_rejected(order)
    moved = order_status_changed(order, "PENDING")
    assert confirmed.aggregate_version == rejected.aggregate_version == moved.aggregate_version == 2
    assert set(confirmed.payload) == {
        "order_id",
        "outlet_id",
        "version",
        "status",
        "channel",
        "fulfilment",
        "table_no",
        "lines",
    }
    assert set(rejected.payload) == {
        "order_id",
        "outlet_id",
        "version",
        "status",
        "reason",
        "payment_method",
        "refund_due_paise",
        "coupon_id",
    }
    assert set(moved.payload) == {"order_id", "outlet_id", "version", "from_status", "status"}
    rendered = f"{confirmed.payload}{rejected.payload}{moved.payload}"
    assert "Priya" not in rendered and "Flat 4B" not in rendered and str(order.customer_id) not in rendered


def test_kot_event_payload_is_pinned_and_has_lines_only_on_creation() -> None:
    kot = Kot(
        id=uuid.uuid4(),
        outlet_id=uuid.uuid4(),
        order_id=uuid.uuid4(),
        station_code="MAIN",
        business_date=date(2026, 10, 26),
        kot_no=7,
        status="QUEUED",
        priority=0,
        chef_id=None,
        print_count=1,
        version=1,
    )
    created = kot_event(kot, KotEvent.CREATED, [KotItem(line_no=1, name="Cola", label="300 ml", qty=2)])
    started = kot_event(kot, KotEvent.STARTED)
    base = {
        "kot_id",
        "outlet_id",
        "order_id",
        "station_code",
        "business_date",
        "kot_no",
        "status",
        "priority",
        "chef_id",
        "print_count",
        "version",
    }
    assert set(created.payload) == base | {"lines"} and set(started.payload) == base
    assert created.topic == "foodapp.kot.events.v1" and created.aggregate_id == str(kot.id)


# ---------------------------------------------------------------- staff requests
def test_staff_requests_refuse_what_is_not_theirs() -> None:
    with pytest.raises(ValidationError):
        RejectIn(reason=RejectReason.ACCEPT_TIMEOUT)  # the job's reason
    with pytest.raises(ValidationError):
        MoveIn(to=OrderStatus.CONFIRMED)  # accept has its own endpoint
    with pytest.raises(ValidationError):
        StaffCancelIn.model_validate({"reason": "CUSTOMER_CHANGED_MIND"})  # a customer's reason
    with pytest.raises(ValidationError):
        RejectIn.model_validate({"reason": "OUTLET_BUSY", "extra": 1})  # extra fields forbidden
    assert MoveIn(to=OrderStatus.DELIVERED).to is OrderStatus.DELIVERED


def test_every_7a_enum_value_fits_its_column() -> None:
    pairs = [
        (Kot.__table__.c.status, KotStatus),
        (Order.__table__.c.reject_reason, RejectReason),
        (CommandLog.__table__.c.kind, CommandKind),
    ]
    for column, enum in pairs:
        assert isinstance(column.type, String) and column.type.length is not None, column
        assert len(max(enum, key=len)) <= column.type.length, column
