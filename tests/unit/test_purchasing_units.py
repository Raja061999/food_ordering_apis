"""
Phase 8b-1 units (no DB):
  - the purchase-order transition table: no way to approve, receive or cancel past the rules (every path to goods goes
    through SUBMITTED -> APPROVED, terminal states are final, cancel only before goods, close only after some);
  - PoLifecycle.move refuses what the table refuses;
  - batch valuation as properties (a full batch is worth its cost, an empty one 0, monotone, never above the cost,
    integers only);
  - the reorder suggestion (never negative, packs cover the need with less than one pack spare);
  - the receipt hash ignores key order (the same body = the same Idempotency-Key answer).
"""

from __future__ import annotations

from collections import deque
from types import SimpleNamespace

import pytest
from hypothesis import given
from hypothesis import strategies as st

from app.common.static_data.purchasing import (
    ON_ORDER_PO_STATUSES,
    PO_TRANSITIONS,
    RECEIVABLE_PO_STATUSES,
    SUGGESTION_TARGET_FACTOR,
    TERMINAL_PO_STATUSES,
    PoStatus,
)
from app.modules.inventory.valuation import batch_value
from app.modules.purchasing.errors import InvalidPoTransitionError
from app.modules.purchasing.orders import PoLifecycle
from app.modules.purchasing.receiving import body_hash
from app.modules.purchasing.suggestions import suggest

S = PoStatus


def _reachable_without(start: PoStatus, banned: PoStatus) -> set[PoStatus]:
    seen, todo = {start}, deque([start])
    while todo:
        for nxt in PO_TRANSITIONS[todo.popleft()]:
            if nxt != banned and nxt not in seen:
                seen.add(nxt)
                todo.append(nxt)
    return seen


def test_the_table_covers_every_status_and_terminals_are_final() -> None:
    assert set(PO_TRANSITIONS) == set(PoStatus)
    assert {S.RECEIVED, S.CLOSED, S.REJECTED, S.CANCELLED} == TERMINAL_PO_STATUSES
    assert RECEIVABLE_PO_STATUSES <= ON_ORDER_PO_STATUSES
    assert not ON_ORDER_PO_STATUSES & TERMINAL_PO_STATUSES


def test_no_goods_without_approval() -> None:
    """Remove APPROVED from the graph: nothing that takes goods is reachable from a DRAFT any more."""
    reachable = _reachable_without(S.DRAFT, S.APPROVED)
    assert not reachable & {S.PARTIALLY_RECEIVED, S.RECEIVED, S.CLOSED}
    assert S.APPROVED in PO_TRANSITIONS[S.SUBMITTED] and S.APPROVED not in PO_TRANSITIONS[S.DRAFT]


def test_cancel_only_before_goods_close_only_after() -> None:
    can_cancel = {s for s, nxt in PO_TRANSITIONS.items() if S.CANCELLED in nxt}
    assert can_cancel == {S.DRAFT, S.SUBMITTED, S.APPROVED}
    assert {s for s, nxt in PO_TRANSITIONS.items() if S.CLOSED in nxt} == {S.PARTIALLY_RECEIVED}


@pytest.mark.parametrize("current", list(PoStatus))
@pytest.mark.parametrize("target", list(PoStatus))
def test_move_follows_the_table(current: PoStatus, target: PoStatus) -> None:
    po = SimpleNamespace(status=current.value)
    if target in PO_TRANSITIONS[current]:
        PoLifecycle.move(po, target)  # type: ignore[arg-type]
        assert po.status == target.value
    else:
        with pytest.raises(InvalidPoTransitionError):
            PoLifecycle.move(po, target)  # type: ignore[arg-type]
        assert po.status == current.value


batch = st.integers(1, 10_000_000).flatmap(
    lambda received: st.tuples(st.just(received), st.integers(0, received), st.integers(0, 10**12))
)


@given(batch)
def test_a_batch_is_worth_its_share_of_the_cost(b: tuple[int, int, int]) -> None:
    received, remaining, cost = b
    value = batch_value(remaining, received, cost)
    assert isinstance(value, int) and 0 <= value <= cost
    assert batch_value(received, received, cost) == cost
    assert batch_value(0, received, cost) == 0
    # within half a paisa of the exact share (rounded once, half up)
    assert abs(2 * value * received - 2 * remaining * cost) <= received
    if remaining:
        less = batch_value(remaining - 1, received, cost)
        assert less is not None and less <= value  # monotone: taking stock never adds value


def test_valuation_edges() -> None:
    assert batch_value(5, 10, None) is None  # opening / adjustment stock: cost unknown
    assert batch_value(1, 3, 100) == 33 and batch_value(2, 3, 100) == 67  # 33.33 / 66.67 -> nearest
    assert batch_value(1, 2, 1) == 1  # half up
    for bad in ((11, 10, 100), (-1, 10, 100), (1, 0, 100), (1, 10, -1)):
        with pytest.raises(ValueError):
            batch_value(*bad)


@given(
    st.integers(0, 10**7),
    st.integers(0, 10**7),
    st.integers(0, 10**7),
    st.one_of(st.none(), st.integers(1, 10**6)),
)
def test_a_suggestion_covers_the_need_with_less_than_a_pack_spare(
    available: int, reorder: int, on_order: int, pack: int | None
) -> None:
    need, packs = suggest(available, reorder, on_order, pack)
    assert need == max(0, SUGGESTION_TARGET_FACTOR * reorder - available - on_order)
    if pack is None:
        assert packs is None
    else:
        assert packs is not None and packs >= 0
        assert packs * pack >= need > (packs - 1) * pack or (need == 0 and packs == 0)


def test_the_receipt_hash_ignores_key_order() -> None:
    a = {"lines": [{"po_line_id": "x", "packs": 2}], "note": None}
    b = {"note": None, "lines": [{"packs": 2, "po_line_id": "x"}]}
    assert body_hash(a) == body_hash(b)
    assert body_hash(a) != body_hash({**a, "note": "other"})
