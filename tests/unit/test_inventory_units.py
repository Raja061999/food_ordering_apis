"""
Phase 8a units (no DB): the deduction strategies as properties (a plan takes exactly what was asked, never more than a
batch holds, in the rule's order: FEFO = use-by date first, undated last; FIFO = receipt order), the refusal when the
batches are short, the recipe arithmetic (a combo = its components' recipes x their quantities, untracked lines add
nothing), and the hold key of an online / a counter order.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from app.common.static_data.inventory import DeductionRule
from app.modules.checkout.stock import StockLine
from app.modules.inventory.recipes import combine
from app.modules.inventory.stock import hold_key
from app.modules.inventory.strategies import STRATEGIES, FefoStrategy, FifoStrategy, InsufficientBatchesError

T0 = datetime(2026, 11, 1, 8, tzinfo=UTC)


@dataclass
class Batch:
    id: uuid.UUID
    qty_remaining: int
    expires_on: date | None
    received_at: datetime


batch_st = st.builds(
    Batch,
    id=st.uuids(),
    qty_remaining=st.integers(0, 500),
    expires_on=st.one_of(st.none(), st.dates(date(2026, 11, 1), date(2027, 3, 1))),
    received_at=st.integers(0, 10_000).map(lambda m: T0 + timedelta(minutes=m)),
)


@settings(max_examples=300, deadline=None)
@given(batches=st.lists(batch_st, max_size=8), share=st.floats(0, 1), rule=st.sampled_from(list(DeductionRule)))
def test_a_plan_takes_exactly_the_quantity_in_the_rules_order(
    batches: list[Batch], share: float, rule: DeductionRule
) -> None:
    total = sum(b.qty_remaining for b in batches)
    qty = int(total * share)
    strategy = STRATEGIES[rule]
    plan = strategy.plan(batches, qty)
    assert sum(take for _, take in plan) == qty
    assert all(0 < take <= b.qty_remaining for b, take in plan)
    assert len({b.id for b, _ in plan}) == len(plan)  # each batch at most once
    ordered = strategy.order([b for b in batches if b.qty_remaining > 0])
    assert [b.id for b, _ in plan] == [b.id for b in ordered[: len(plan)]]  # a prefix of the rule's order
    assert all(take == b.qty_remaining for b, take in plan[:-1])  # every batch but the last is emptied
    if rule is DeductionRule.FEFO:
        dated = [b.expires_on for b in ordered if b.expires_on is not None]
        assert dated == sorted(dated) and all(b.expires_on is None for b in ordered[len(dated) :])
    else:
        assert [b.received_at for b in ordered] == sorted(b.received_at for b in ordered)


def test_short_batches_are_refused_and_empty_ones_skipped() -> None:
    a = Batch(uuid.uuid4(), 0, date(2026, 11, 2), T0)
    b = Batch(uuid.uuid4(), 100, date(2026, 11, 9), T0)
    c = Batch(uuid.uuid4(), 50, None, T0 - timedelta(days=3))
    assert [(x.id, n) for x, n in FefoStrategy().plan([c, b, a], 120)] == [(b.id, 100), (c.id, 20)]
    assert [(x.id, n) for x, n in FifoStrategy().plan([b, c, a], 120)] == [(c.id, 50), (b.id, 70)]
    with pytest.raises(InsufficientBatchesError):
        FefoStrategy().plan([b, c], 151)
    assert FefoStrategy().plan([], 0) == []


def test_recipes_combos_and_untracked_lines() -> None:
    biryani, raita, combo, cola = (uuid.uuid4() for _ in range(4))
    rice, chicken, curd = (uuid.uuid4() for _ in range(3))
    recipes = {biryani: [(rice, 150), (chicken, 100)], raita: [(curd, 80)]}
    combos = {combo: [(biryani, 1), (raita, 2)]}  # a combo without its own recipe
    lines = [StockLine(biryani, 2), StockLine(combo, 1), StockLine(cola, 5)]  # cola: no recipe, not tracked
    assert combine(lines, recipes, combos) == {rice: 450, chicken: 300, curd: 160}
    assert combine([StockLine(cola, 3)], recipes, combos) == {}


def test_hold_keys() -> None:
    saga, bill = uuid.uuid4(), uuid.uuid4()
    online: Any = SimpleNamespace(channel="ONLINE", checkout_saga_id=saga, pos_bill_id=None)
    counter: Any = SimpleNamespace(channel="POS", checkout_saga_id=None, pos_bill_id=bill)
    assert hold_key(online) == f"checkout:{saga}" and hold_key(counter) == f"pos:{bill}"
