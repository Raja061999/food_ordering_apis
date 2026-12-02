"""Delivery units (Phase 9a): the State table, the strategies' registry and SQL, the derived handover code, and the
architecture rule that only DeliveryStateMachine writes deliveries.status."""

from __future__ import annotations

import ast
import json
import uuid
from pathlib import Path

from app.common.static_data.delivery import (
    ACTIVE_DELIVERY,
    DELIVERY_TRANSITIONS,
    RIDER_HOLDING,
    DeliveryStatus,
    RiderAssign,
)
from app.modules.delivery.otp import code_matches, delivery_code
from app.modules.delivery.states import STATES
from app.modules.delivery.strategies import STRATEGIES, candidates_sql
from tests.conftest import make_settings

ROOT = Path(__file__).resolve().parents[2] / "app"


def test_every_status_has_exactly_one_state_and_finished_ones_are_terminal() -> None:
    assert set(STATES) == set(DeliveryStatus)
    for status, state in STATES.items():
        assert state.status == status
        assert state.is_active == (status in ACTIVE_DELIVERY)
        assert state.holds_rider == (status in RIDER_HOLDING)
        if not state.is_active:
            assert DELIVERY_TRANSITIONS[status] == frozenset()


def test_a_picked_up_delivery_can_no_longer_be_cancelled_or_reassigned() -> None:
    assert DELIVERY_TRANSITIONS[DeliveryStatus.PICKED_UP] == {DeliveryStatus.DELIVERED, DeliveryStatus.FAILED}
    assert DeliveryStatus.CANCELLED not in DELIVERY_TRANSITIONS[DeliveryStatus.PICKED_UP]


def test_every_strategy_is_registered_with_its_order() -> None:
    assert set(STRATEGIES) == set(RiderAssign)
    assert "p.location <-> o.location" in STRATEGIES[RiderAssign.NEAREST].order_by
    assert STRATEGIES[RiderAssign.LEAST_LOAD].order_by.startswith("r.active_count")
    assert "left(p.geohash, :precision) = ANY(:cells)" in candidates_sql("r.id", prefilter=True)
    assert ":cells" not in candidates_sql("r.id", prefilter=False)


def test_the_handover_code_is_derived_per_attempt_and_survives_a_key_rotation() -> None:
    settings = make_settings()
    delivery = uuid.uuid4()
    code = delivery_code(settings, delivery, 1)
    assert len(code) == 4 and code.isdigit() and code == delivery_code(settings, delivery, 1)
    assert code_matches(settings, delivery, 1, code)
    assert not code_matches(settings, delivery, 1, f"{(int(code) + 1) % 10000:04d}")
    # rotation: a NEW active key; the code shown before the rotation still verifies (old key still configured)
    peppers = settings.otp_peppers()
    rotated = make_settings(OTP_PEPPER_KEYS=json.dumps({**peppers, "k-new": "n" * 40}), OTP_PEPPER_ACTIVE_ID="k-new")
    assert code_matches(rotated, delivery, 1, code)


def test_only_the_state_machine_writes_delivery_status() -> None:
    """Architecture: no `.status =` assignment and no `update(Delivery)` in the delivery module outside states.py
    (creation sets the first status in the constructor; every later change is the machine's compare-and-set)."""
    offenders = []
    for path in sorted((ROOT / "modules" / "delivery").glob("*.py")):
        if path.name in {"states.py", "models.py"}:
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Assign | ast.AugAssign):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                offenders += [
                    f"{path.name}:{node.lineno}" for t in targets if isinstance(t, ast.Attribute) and t.attr == "status"
                ]
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "update"
                and node.args
                and isinstance(node.args[0], ast.Name)
                and node.args[0].id == "Delivery"
            ):
                offenders.append(f"{path.name}:{node.lineno} update(Delivery)")
    assert offenders == []
