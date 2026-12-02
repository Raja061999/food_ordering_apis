"""
9c-1 units (no DB): the ONE capture path (transition table, captured amount, refusals) and the architecture rule
that nothing else marks an order's payment CAPTURED; the drawer formula (rider cash and COD handovers are their own
lines, in the expected cash, never sales); the Z-report keeps them out of sales / collected; the deposit's validation
(SETTLE / PARTIAL, the stale balance with the current one, the variance reason); the cash-limit override check;
the ledger kinds the migration's CHECK lists.
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.common.static_data.payment_methods import PaymentStatus
from app.common.static_data.pos import CashMovementKind as K
from app.common.static_data.rider_cash import DepositMode, RiderCashKind
from app.modules.delivery.cash import DepositRequest, RiderCashDesk
from app.modules.delivery.errors import (
    RiderCashBalanceChangedError,
    RiderCashNothingHeldError,
    VarianceReasonRequiredError,
)
from app.modules.payments.capture import PaymentNotCapturableError, capture_values
from app.modules.pos.drawer import drawer_lines
from app.modules.pos.shifts import ShiftFigures, report
from tests.conftest import make_settings

ROOT = Path(__file__).resolve().parents[2]


def order(status: str, captured: int = 0) -> Any:
    return SimpleNamespace(payment_status=status, captured_paise=captured)


# ---------------------------------------------------------------- the one capture path
def test_capture_moves_pending_to_captured_and_adds_the_cash_to_captured() -> None:
    assert capture_values(order("PENDING", 5_000), 20_000) == {"payment_status": "CAPTURED", "captured_paise": 25_000}
    # a COD order whose wallet part was refunded while PENDING keeps its refund history
    assert capture_values(order("PARTIALLY_REFUNDED", 5_000), 100)["payment_status"] == "PARTIALLY_REFUNDED"
    assert capture_values(order("REFUNDED", 5_000), 100)["payment_status"] == "PARTIALLY_REFUNDED"
    assert capture_values(order("PENDING"), 0) == {"payment_status": "CAPTURED", "captured_paise": 0}  # the counter
    for status in ("CAPTURED", "FAILED", "VOIDED", "CREATED", "AUTHORIZED"):
        with pytest.raises(PaymentNotCapturableError):
            capture_values(order(status), 100)  # never captured twice, never from a dead payment
    with pytest.raises(ValueError, match="never takes money back"):
        capture_values(order("PENDING"), -1)


def test_nothing_but_payments_capture_marks_an_existing_order_captured() -> None:
    """The architecture rule: ONE path. Creation (orders.builder) sets the INITIAL status; intents are not orders."""
    pattern = re.compile(
        r"(\.payment_status\s*=\s*PaymentStatus\.CAPTURED|\"payment_status\":\s*PaymentStatus\.CAPTURED)"
    )
    offenders = [
        str(p.relative_to(ROOT))
        for p in (ROOT / "app").rglob("*.py")
        if pattern.search(p.read_text()) and p.name != "capture.py"
    ]
    assert offenders == []
    assert PaymentStatus.CAPTURED.value in (ROOT / "app/modules/payments/capture.py").read_text()


# ---------------------------------------------------------------- the drawer
def test_the_drawer_formula_counts_rider_cash_and_cod_handovers_as_their_own_lines() -> None:
    lines = drawer_lines(
        100_000,
        40_000,
        {
            K.CASH_IN.value: 5_000,
            K.CASH_OUT.value: 2_000,
            K.RIDER_CASH_DEPOSIT.value: 30_000,
            K.RIDER_CASH_REVERSAL.value: 10_000,
            K.COD_HANDOVER.value: 7_000,
        },
    )
    assert lines["rider_cash_paise"] == 20_000 and lines["cod_handover_paise"] == 7_000
    assert lines["expected_cash_paise"] == 100_000 + 40_000 + 5_000 - 2_000 + 20_000 + 7_000
    assert drawer_lines(0, 0, {})["expected_cash_paise"] == 0


def test_the_z_report_keeps_rider_cash_out_of_sales_and_collected_but_in_the_drawer() -> None:
    shift = SimpleNamespace(
        id=uuid.uuid4(),
        outlet_id=uuid.uuid4(),
        cashier_id=uuid.uuid4(),
        opening_float_paise=50_000,
        opened_at=datetime.now(UTC),
    )
    figures = ShiftFigures(
        bills={},
        sales={"grand_total_paise": 0},
        tenders={},
        cash_in_paise=0,
        cash_out_paise=0,
        pending_payments=0,
        invoices={"count": 0, "first": None, "last": None},
        rider_cash_deposit_paise=12_000,
        rider_cash_reversal_paise=2_000,
    )
    z = report(shift, figures, kind="Z", as_of=datetime.now(UTC), counted_cash_paise=60_000)  # type: ignore[arg-type]
    assert z["collected_paise"] == 0 and z["sales"] == {"grand_total_paise": 0}
    d = z["drawer"]
    assert (d["rider_cash_deposits_paise"], d["rider_cash_reversals_paise"], d["rider_cash_paise"]) == (
        12_000,
        2_000,
        10_000,
    )
    assert d["expected_cash_paise"] == 60_000 and d["variance_paise"] == 0


# ---------------------------------------------------------------- the deposit's rules
def desk() -> RiderCashDesk:
    container = SimpleNamespace(settings=make_settings())
    return RiderCashDesk(None, container, None, None)  # type: ignore[arg-type]  # _checked() is pure


def test_settle_and_partial_validation_against_the_locked_balance() -> None:
    d = desk()
    settle = DepositRequest(10_000, 10_000, DepositMode.SETTLE)
    assert d._checked(10_000, settle) == (10_000, 0)
    assert d._checked(10_000, DepositRequest(9_000, 10_000, DepositMode.SETTLE, "CASH_LOST")) == (9_000, -1_000)
    assert d._checked(10_000, DepositRequest(0, 10_000, DepositMode.SETTLE, "CASH_LOST")) == (0, -10_000)
    with pytest.raises(VarianceReasonRequiredError):
        d._checked(10_000, DepositRequest(9_000, 10_000, DepositMode.SETTLE))
    with pytest.raises(RiderCashBalanceChangedError) as stale:
        d._checked(12_000, settle)
    assert stale.value.data == {"cash_in_hand_paise": 12_000}  # the cashier sees the current balance
    with pytest.raises(RiderCashNothingHeldError):
        d._checked(0, settle)
    assert d._checked(10_000, DepositRequest(4_000, 10_000, DepositMode.PARTIAL)) == (4_000, 0)
    for counted in (0, 10_000, 11_000):  # PARTIAL is strictly between 0 and the balance
        with pytest.raises(Exception, match="PARTIAL"):
            d._checked(10_000, DepositRequest(counted, 10_000, DepositMode.PARTIAL))


def test_the_ledger_kinds_and_the_migration_check_agree() -> None:
    """0045 created the 9c-1 kinds; 0046 (9c-2a) swapped the CHECK to the full current list."""
    first = {"COLLECTION", "DEPOSIT", "REVERSAL", "VARIANCE"}
    migration = (ROOT / "alembic/versions/0045_rider_cash_9c_1.py").read_text()
    assert "kind IN ('" + "', '".join(sorted(first)) + "')" in migration
    latest = (ROOT / "alembic/versions/0046_rider_pay_9c_2a.py").read_text()
    assert f"KINDS = {tuple(sorted(k.value for k in RiderCashKind))}".replace('"', "'") in latest.replace('"', "'")
