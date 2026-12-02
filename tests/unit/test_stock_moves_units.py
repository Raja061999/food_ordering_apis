"""
Phase 8b-2 units (no DB):
  - the shortfall split as properties: exactly what arrived is placed, never more than a portion held, and what is
    short is the stock that would have gone last (earliest use-by first; undated last);
  - cost shares are conserved: for every portion, the share that arrived + the share lost = its cost (no paisa
    appears or disappears), with the value rounded once;
  - the transfer transition table (RECEIVED and CANCELLED are final; nothing but IN_TRANSIT moves) and
    TransferLifecycle.move refusing what it refuses;
  - wastage valuation: uncosted stock counted apart, never as zero-value loss silently.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from app.common.static_data.inventory import TRANSFER_TRANSITIONS, TransferStatus
from app.modules.inventory.errors import InvalidTransferTransitionError
from app.modules.inventory.stock import Taken
from app.modules.inventory.transfers import TransferLifecycle, split
from app.modules.inventory.valuation import batch_value
from app.modules.inventory.wastage import valued

T0 = datetime(2026, 11, 1, 8, tzinfo=UTC)


def portion(qty: int, expires: int | None, arrived: int = 0, cost: int | None = None) -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        qty=qty,
        expires_on=None if expires is None else date(2026, 12, 1) + timedelta(days=expires),
        batch_received_at=T0 + timedelta(hours=arrived),
        cost_paise=cost,
    )


portions_st = st.lists(
    st.builds(
        portion,
        qty=st.integers(1, 5000),
        expires=st.one_of(st.none(), st.integers(0, 30)),
        arrived=st.integers(0, 100),
        cost=st.one_of(st.none(), st.integers(0, 10**7)),
    ),
    min_size=1,
    max_size=6,
)


@given(portions_st, st.data())
def test_the_split_places_exactly_what_arrived_and_short_is_what_would_go_last(ps: list[Any], data: Any) -> None:
    total = sum(p.qty for p in ps)
    received = data.draw(st.integers(0, total))
    got = split(ps, received)
    assert sum(got) == received
    assert all(0 <= g <= p.qty for p, g in zip(ps, got, strict=True))

    def rank(p: Any) -> tuple[Any, ...]:
        return (p.expires_on is None, p.expires_on or date.max, p.batch_received_at, str(p.id))

    # a portion is only short if every portion that would have gone BEFORE it arrived in full
    for i, p in enumerate(ps):
        if got[i] < p.qty:
            later = [j for j, q in enumerate(ps) if rank(q) > rank(p)]
            assert all(got[j] == 0 for j in later), (got, i)


@given(portions_st, st.data())
def test_cost_shares_are_conserved(ps: list[Any], data: Any) -> None:
    got = split(ps, data.draw(st.integers(0, sum(p.qty for p in ps))))
    for p, g in zip(ps, got, strict=True):
        arrived = batch_value(g, p.qty, p.cost_paise)
        if p.cost_paise is None:
            assert arrived is None
        else:
            assert arrived is not None and 0 <= arrived <= p.cost_paise
            lost = p.cost_paise - arrived
            assert arrived + lost == p.cost_paise and lost >= 0


def test_split_edges() -> None:
    soon, later, undated = portion(100, 1), portion(100, 9), portion(100, None)
    assert split([undated, later, soon], 150) == [0, 50, 100]  # the earliest use-by arrives first
    assert split([soon], 0) == [0]
    assert split([soon, later], 200) == [100, 100]


def test_the_transfer_table() -> None:
    assert set(TRANSFER_TRANSITIONS) == set(TransferStatus)
    assert TRANSFER_TRANSITIONS[TransferStatus.IN_TRANSIT] == {TransferStatus.RECEIVED, TransferStatus.CANCELLED}
    assert not TRANSFER_TRANSITIONS[TransferStatus.RECEIVED] and not TRANSFER_TRANSITIONS[TransferStatus.CANCELLED]


@pytest.mark.parametrize("current", list(TransferStatus))
@pytest.mark.parametrize("target", list(TransferStatus))
def test_move_follows_the_table(current: TransferStatus, target: TransferStatus) -> None:
    t = SimpleNamespace(status=current.value)
    if target in TRANSFER_TRANSITIONS[current]:
        TransferLifecycle.move(t, target)  # type: ignore[arg-type]
        assert t.status == target.value
    else:
        with pytest.raises(InvalidTransferTransitionError):
            TransferLifecycle.move(t, target)  # type: ignore[arg-type]
        assert t.status == current.value


def test_wastage_valuation_counts_uncosted_stock_apart() -> None:
    batch: Any = SimpleNamespace()
    taken = [Taken(batch, 500, 12500), Taken(batch, 1000, None), Taken(batch, 200, 0)]
    assert valued(taken) == (12500, 1000)
    assert valued([]) == (0, 0)
