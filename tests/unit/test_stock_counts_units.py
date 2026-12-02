"""
Phase 8c-1 units (no DB):
  - the count transition table: POSTED and CANCELLED are final, nothing reaches POSTED without SUBMITTED, and
    CountLifecycle.move / check refuse what the table refuses;
  - found stock's cost (value_at_rate) as properties: it agrees with batch_value inside a batch, never decreases as
    more is found, is exact for whole multiples and is rounded once;
  - four eyes: exactly above the limit, or any difference of unknown cost;
  - the blind count: while OPEN no line shows the system quantity or the variance; from SUBMITTED on they show;
  - a recount body with an item twice is refused.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from fractions import Fraction
from types import SimpleNamespace
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError

from app.common.static_data.inventory import COUNT_TRANSITIONS, CountStatus
from app.modules.inventory.counts import CountLifecycle, needs_review
from app.modules.inventory.errors import InvalidCountTransitionError
from app.modules.inventory.schemas import CountDetailOut, CountRecordIn
from app.modules.inventory.valuation import batch_value, value_at_rate

T0 = datetime(2026, 11, 10, 8, tzinfo=UTC)


# ================================================================ transitions
def test_posted_and_cancelled_are_final_and_posting_needs_a_submit() -> None:
    assert COUNT_TRANSITIONS[CountStatus.POSTED] == frozenset()
    assert COUNT_TRANSITIONS[CountStatus.CANCELLED] == frozenset()
    assert CountStatus.POSTED not in COUNT_TRANSITIONS[CountStatus.OPEN]
    reach = {s for targets in COUNT_TRANSITIONS.values() for s in targets}
    assert CountStatus.OPEN not in reach  # nothing goes back to counting
    assert set(COUNT_TRANSITIONS) == set(CountStatus)


@pytest.mark.parametrize("current", list(CountStatus))
@pytest.mark.parametrize("to", list(CountStatus))
def test_lifecycle_moves_only_what_the_table_allows(current: CountStatus, to: CountStatus) -> None:
    count: Any = SimpleNamespace(status=current.value)
    if to in COUNT_TRANSITIONS[current]:
        CountLifecycle.move(count, to)
        assert count.status == to.value
    else:
        with pytest.raises(InvalidCountTransitionError):
            CountLifecycle.move(count, to)
        assert count.status == current.value


# ================================================================ found stock's cost
received = st.integers(min_value=1, max_value=1_000_000)
cost = st.integers(min_value=0, max_value=10_000_000_000)


@given(received, cost, st.data())
def test_value_at_rate_agrees_with_batch_value_inside_a_batch(rec: int, c: int, data: st.DataObject) -> None:
    qty = data.draw(st.integers(min_value=0, max_value=rec))
    assert value_at_rate(qty, c, rec) == batch_value(qty, rec, c)


@given(received, cost, st.integers(min_value=0, max_value=5_000_000), st.integers(min_value=0, max_value=5_000_000))
def test_more_found_never_costs_less_and_is_rounded_once(rec: int, c: int, a: int, b: int) -> None:
    lo, hi = sorted((a, b))
    assert value_at_rate(lo, c, rec) <= value_at_rate(hi, c, rec)
    exact = Fraction(hi * c, rec)  # exact (a float loses paise at these sizes)
    assert abs(value_at_rate(hi, c, rec) - exact) <= Fraction(1, 2)  # half up, once: at most half a paisa off


@given(received, cost, st.integers(min_value=0, max_value=50))
def test_whole_multiples_of_a_batch_cost_exactly(rec: int, c: int, n: int) -> None:
    assert value_at_rate(n * rec, c, rec) == n * c


def test_value_at_rate_refuses_nonsense() -> None:
    for args in ((-1, 100, 10), (1, 100, 0), (1, -1, 10)):
        with pytest.raises(ValueError, match="received"):
            value_at_rate(*args)


# ================================================================ four eyes
def test_four_eyes_exactly_above_the_limit_or_on_unknown_cost() -> None:
    assert not needs_review(150_000, 50_000, 0, 200_000)  # at the limit: one person may post it
    assert needs_review(150_000, 50_001, 0, 200_000)
    assert needs_review(0, 0, 1, 200_000)  # a gram nobody knows the cost of: its value is unbounded
    assert not needs_review(0, 0, 0, 0)
    assert needs_review(1, 0, 0, 0)


# ================================================================ the blind count
def _count(status: CountStatus) -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        outlet_id=uuid.uuid4(),
        status=status.value,
        full=True,
        note=None,
        opened_by=uuid.uuid4(),
        created_at=T0,
        submitted_by=None,
        submitted_at=None,
        posted_by=None,
        posted_at=None,
        cancelled_by=None,
        cancel_reason=None,
        loss_value_paise=None,
        gain_value_paise=None,
        needs_review=None,
        version=1,
    )


def _line(counted: int | None, system: int | None) -> tuple[Any, Any]:
    item = SimpleNamespace(id=uuid.uuid4(), code="RICE", name="Rice", unit="g")
    line = SimpleNamespace(
        counted_qty=counted,
        system_qty=system,
        counted_at=T0 if counted is not None else None,
        applied_qty=None,
        value_paise=None,
        unvalued_qty=None,
    )
    return line, item


def test_an_open_count_hides_the_system_quantity_then_shows_it() -> None:
    lines = [_line(950, 1000), _line(None, None)]
    blind = CountDetailOut.build(_count(CountStatus.OPEN), lines)
    assert [(ln.counted_qty, ln.system_qty, ln.variance_qty) for ln in blind.lines] == [(950, None, None)] * 1 + [
        (None, None, None)
    ]
    assert blind.counted_lines == 1
    review = CountDetailOut.build(_count(CountStatus.SUBMITTED), lines[:1])
    assert [(ln.system_qty, ln.variance_qty) for ln in review.lines] == [(1000, -50)]


def test_a_recount_body_names_each_item_once() -> None:
    same = str(uuid.uuid4())
    with pytest.raises(ValidationError, match="each item once"):
        CountRecordIn.model_validate(
            {"lines": [{"item_id": same, "counted_qty": 1}, {"item_id": same, "counted_qty": 2}]}
        )
