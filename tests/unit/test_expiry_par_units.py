"""
Phase 8c-2 units (no DB):
  - the reorder target: the par level when set (PAR), else SUGGESTION_TARGET_FACTOR x the reorder level
    (HEURISTIC); the need never negative and exactly target - available - on order (Hypothesis);
  - a deduction plan with `last` batches (cooking's last resort): every usable batch first, in rule order, and an
    expired one only for what the usable ones could not cover;
  - expiry stages only rank forward;
  - the par-level body: omitted vs null are different (kept vs cleared).
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from app.common.static_data.inventory import DeductionRule, ExpiryStage, TargetSource
from app.common.static_data.purchasing import SUGGESTION_TARGET_FACTOR
from app.modules.inventory.schemas import ReorderIn
from app.modules.inventory.strategies import STRATEGIES, InsufficientBatchesError
from app.modules.purchasing.suggestions import suggest, target_of

T0 = datetime(2026, 11, 12, tzinfo=UTC)


@given(
    st.integers(0, 10**7),
    st.integers(0, 10**6),
    st.integers(0, 10**7),
    st.one_of(st.none(), st.integers(0, 10**7)),
    st.one_of(st.none(), st.integers(1, 10**5)),
)
def test_the_target_is_the_par_or_the_heuristic_and_the_need_never_negative(
    available: int, reorder: int, on_order: int, par_extra: int | None, pack: int | None
) -> None:
    par = None if par_extra is None else reorder + par_extra  # the CHECK: par >= reorder
    target, source = target_of(reorder, par)
    assert (target, source) == ((par, TargetSource.PAR) if par is not None else (2 * reorder, TargetSource.HEURISTIC))
    assert SUGGESTION_TARGET_FACTOR == 2
    need, packs = suggest(available, reorder, on_order, pack, par)
    assert need == max(0, target - available - on_order)
    if pack is not None:
        assert (packs is not None and packs * pack >= need > (packs - 1) * pack) or need == packs == 0


def _b(qty: int, days: int | None, received: int = 0) -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        qty_remaining=qty,
        expires_on=None if days is None else date(2026, 11, 12) + timedelta(days=days),
        received_at=T0 + timedelta(hours=received),
    )


def test_expired_batches_go_last_and_only_for_what_usable_ones_cannot_cover() -> None:
    fefo = STRATEGIES[DeductionRule.FEFO]
    stale_a, stale_b = _b(100, -3), _b(100, -1)  # FEFO alone would take these first (earliest expiry)
    fresh, later = _b(60, 2), _b(30, 9)
    plan = fefo.plan([later, fresh], 120, last=[stale_b, stale_a])
    assert [(b, q) for b, q in plan] == [(fresh, 60), (later, 30), (stale_a, 30)]
    assert fefo.plan([fresh], 50, last=[stale_a]) == [(fresh, 50)]  # covered: no expired batch touched
    with pytest.raises(InsufficientBatchesError):
        fefo.plan([fresh], 61)  # EXCLUDE: no last resort


def test_expiry_stages_rank_forward() -> None:
    assert [s.rank for s in (ExpiryStage.NONE, ExpiryStage.SOON, ExpiryStage.EXPIRED)] == [0, 1, 2]


def test_par_level_omitted_is_kept_and_null_is_cleared() -> None:
    assert "par_level" not in ReorderIn.model_validate({"reorder_level": 5}).model_fields_set
    cleared = ReorderIn.model_validate({"reorder_level": 5, "par_level": None})
    assert "par_level" in cleared.model_fields_set and cleared.par_level is None
