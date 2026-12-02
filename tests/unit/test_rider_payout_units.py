"""
Rider payouts without a database (Phase 9c-2b-1, ADR 0045):
  - the plan: who a draft pays (the whole balance) and who it skips (NO_ACCOUNT / ACCOUNT_NOT_REGISTERED /
    ACCOUNT_FAILED / ACCOUNT_ON_HOLD), and why;
  - a batch is decided once (DRAFT -> APPROVED / CANCELLED with a person, EXPIRED with nobody);
  - the account input: IFSC normalised and checked, the account number 9-18 digits, only its last 4 kept;
  - the static data, the grants and the roles agree with migrations 0047 / 0048; the verifier's batch -> line
    status map is BATCH_LINE_STATUS;
  - the draft writes the PAYOUT rows BEFORE it moves the riders to their next period (the trigger stamps the closing
    period), and no log line / event of the payout path carries an account detail or the holder's name.
"""

from __future__ import annotations

import ast
import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from app.common.static_data.default_roles import DEFAULT_ROLES, Role
from app.common.static_data.permissions_catalogue import Permission as Perm
from app.common.static_data.rider_pay import (
    BATCH_LINE_STATUS,
    EarningKind,
    PayoutBatchStatus,
    PayoutLineStatus,
)
from app.modules.delivery.events import payout_batch_event
from app.modules.delivery.models import RiderPayoutBatch
from app.modules.delivery.pay_jobs import CHECKS
from app.modules.delivery.pay_schemas import AccountIn
from app.modules.delivery.payouts import Candidate, plan_payout

ROOT = Path(__file__).resolve().parents[2]
MIGRATION = ROOT / "alembic/versions/0047_rider_payouts_9c_2b_1.py"
BANK_MIGRATION = ROOT / "alembic/versions/0048_rider_payout_bank_9c_2b_2.py"
PAYOUTS = ROOT / "app/modules/delivery/payouts.py"
B = PayoutBatchStatus
ACCOUNT = {
    "ifsc": "HDFC0001234",
    "last4": "6789",
    "holder_name": "A Rider",
    "changed_at": datetime(2026, 1, 1, tzinfo=UTC),
    "beneficiary_ref": "mock_ben_1",
}


def cand(
    balance: int, *, account: bool = True, settled: bool = True, registered: bool = True, failed: bool = False
) -> Candidate:
    acc = {**ACCOUNT, "beneficiary_ref": "mock_ben_1" if registered else None} if account else None
    return Candidate(uuid.uuid4(), uuid.uuid4(), balance, acc, settled, failed)


# ---------------------------------------------------------------- the plan
def test_a_draft_pays_whole_balances_to_settled_accounts_and_says_why_it_skips_the_rest() -> None:
    paid, no_account, on_hold, small = cand(25_000), cand(40_000, account=False), cand(12_000, settled=False), cand(99)
    # 9c-2b-2: entered before the bank step (no reference), or refused by the bank: never sent again as it is.
    # Both outrank the hold (entering the account again is what the manager must do, the hold follows from that)
    legacy, refused = cand(30_000, registered=False, settled=False), cand(15_000, failed=True, settled=False)
    plan = plan_payout([paid, no_account, on_hold, small, legacy, refused], min_paise=10_000)
    assert [c.rider_id for c in plan.lines] == [paid.rider_id]
    assert plan.total_paise == 25_000  # the WHOLE balance, never a part
    assert plan.skipped == [
        {"rider_id": no_account.rider_id, "balance_paise": 40_000, "reason": "NO_ACCOUNT"},
        {"rider_id": on_hold.rider_id, "balance_paise": 12_000, "reason": "ACCOUNT_ON_HOLD"},
        {"rider_id": legacy.rider_id, "balance_paise": 30_000, "reason": "ACCOUNT_NOT_REGISTERED"},
        {"rider_id": refused.rider_id, "balance_paise": 15_000, "reason": "ACCOUNT_FAILED"},
    ]  # below the minimum is not "skipped": it simply waits (and is not even locked: the query filters it)


def test_an_empty_plan_has_no_lines_and_a_zero_total() -> None:
    plan = plan_payout([cand(50_000, account=False)], min_paise=10_000)
    assert plan.lines == [] and plan.total_paise == 0 and len(plan.skipped) == 1


# ---------------------------------------------------------------- a batch is decided once
def _draft() -> RiderPayoutBatch:
    return RiderPayoutBatch(id=uuid.uuid4(), outlet_id=uuid.uuid4(), status=B.DRAFT.value, created_by=uuid.uuid4())


@pytest.mark.parametrize("status", [B.APPROVED, B.CANCELLED])
def test_a_person_approves_or_cancels_a_draft_once(status: PayoutBatchStatus) -> None:
    b, who = _draft(), uuid.uuid4()
    b.close(status, who, "a reason" if status is B.CANCELLED else None)
    assert (b.status, b.decided_by) == (status.value, who)
    with pytest.raises(ValueError, match="decided once"):
        b.close(B.CANCELLED, who)


def test_expiry_names_nobody_and_a_person_always_names_themselves() -> None:
    b = _draft()
    with pytest.raises(ValueError, match="nobody"):
        b.close(B.EXPIRED, uuid.uuid4())
    with pytest.raises(ValueError, match="nobody"):
        b.close(B.APPROVED, None)
    with pytest.raises(ValueError, match="decided once"):
        b.close(B.DRAFT, uuid.uuid4())
    b.close(B.EXPIRED, None)
    assert b.status == "EXPIRED" and b.decided_by is None


# ---------------------------------------------------------------- the account input
def test_the_account_input_normalises_the_ifsc_and_keeps_the_number_only_for_its_last_four() -> None:
    a = AccountIn(holder_name="  A   Rider ", ifsc=" hdfc0001234 ", account_number="000123456789")
    assert (a.holder_name, a.ifsc, a.account_number[-4:]) == ("A Rider", "HDFC0001234", "6789")


@pytest.mark.parametrize(
    "field,value",
    [
        ("ifsc", "HDFC1001234"),  # the 5th character is always 0
        ("ifsc", "HDF0001234"),
        ("account_number", "12345678"),  # 8 digits: too short
        ("account_number", "1234567890123456789"),  # 19 digits
        ("account_number", "1234-5678-90"),
        ("holder_name", "A"),
    ],
)
def test_a_bad_account_input_is_refused(field: str, value: str) -> None:
    body = {"holder_name": "A Rider", "ifsc": "HDFC0001234", "account_number": "000123456789", field: value}
    with pytest.raises(ValidationError):
        AccountIn(**body)


def test_an_unknown_field_is_refused_so_a_client_cannot_slip_a_last4_or_a_verified_flag_in() -> None:
    with pytest.raises(ValidationError):
        AccountIn(holder_name="A Rider", ifsc="HDFC0001234", account_number="000123456789", last4="0000")  # type: ignore[call-arg]


# ---------------------------------------------------------------- static data vs migration 0047
def test_the_kinds_statuses_and_grants_agree_with_migrations_0047_and_0048() -> None:
    migration = MIGRATION.read_text()
    kinds = tuple(sorted(k.value for k in EarningKind))
    assert f"KINDS = {kinds}".replace("'", '"') in migration
    bank = BANK_MIGRATION.read_text()  # 0048 swaps the status CHECKs to the full sets
    assert f"BATCH_STATUSES = {tuple(sorted(s.value for s in PayoutBatchStatus))}".replace("'", '"') in bank
    assert f"LINE_STATUSES = {tuple(sorted(s.value for s in PayoutLineStatus))}".replace("'", '"') in bank
    grants = {
        "rider_pay:payout_account": ("ADMIN", "OUTLET_MANAGER", "ACCOUNTANT"),
        "rider_pay:payout_draft": ("ADMIN", "OUTLET_MANAGER", "ACCOUNTANT"),
        "rider_pay:payout_approve": ("ADMIN", "OUTLET_MANAGER", "ACCOUNTANT"),
        "rider_pay:payout_approve_large": ("ADMIN", "ACCOUNTANT"),  # head office only: never an outlet manager
    }
    for code, roles in grants.items():
        assert f'"{code}": {roles}'.replace("'", '"') in migration
        holders = {r.value for r, spec in DEFAULT_ROLES.items() if Perm(code) in spec.permissions} - {"SUPER_ADMIN"}
        assert holders == set(roles), code
        # a rider, a cashier and a delivery manager hold none of them (a delivery manager only reads pay)
        for role in (Role.RIDER, Role.CASHIER, Role.DELIVERY_MANAGER):
            assert Perm(code) not in DEFAULT_ROLES[role].permissions, (role, code)


def test_the_ledger_period_is_stamped_by_a_trigger_and_the_old_rows_are_in_the_first_period() -> None:
    migration = MIGRATION.read_text()
    assert "SELECT pay_period INTO NEW.pay_period FROM riders WHERE id = NEW.rider_id" in migration
    assert "BEFORE INSERT ON rider_earnings_ledger" in migration
    assert 'sa.Column("pay_period", sa.Integer(), server_default="1", nullable=False)' in migration
    assert 'op.alter_column("rider_earnings_ledger", "pay_period", server_default=None)' in migration
    assert "status <> 'APPROVED' OR decided_by <> created_by" in migration  # four eyes in the DB
    assert "changed_by <> rider_admin_user_id" in migration  # never your own account


def test_every_batch_status_allows_its_line_statuses_and_the_verifier_uses_the_same_map() -> None:
    assert set(BATCH_LINE_STATUS) == set(PayoutBatchStatus)
    assert set().union(*BATCH_LINE_STATUS.values()) == set(PayoutLineStatus)  # every line status is reachable
    sql = " ".join(CHECKS["payout_line"].split())
    for batch, lines in BATCH_LINE_STATUS.items():
        allowed = ", ".join(f"'{x.value}'" for x in sorted(lines))
        assert f"WHEN '{batch.value}' THEN ARRAY[{allowed}]::text[]" in sql
    assert "pl.status IN ('FAILED', 'REVERSED') THEN 1" in sql  # exactly the lines whose money went back


# ---------------------------------------------------------------- ordering and PII in the code
def _draft_source() -> ast.AsyncFunctionDef:
    tree = ast.parse(PAYOUTS.read_text())
    [fn] = [n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == "_draft"]
    return fn


def test_the_draft_writes_the_payout_rows_before_it_moves_the_riders_to_the_next_period() -> None:
    src = ast.unparse(_draft_source())
    assert src.index("insert(LEDGER)") < src.index("CLOSE_PERIOD")  # the trigger stamps the CLOSING period
    assert src.index("PAYABLE") < src.index("insert(RiderPayoutLine)")  # riders locked before anything is written


SECRET_WORDS = ("holder", "account_number", "ifsc", "last4", "name")


def test_no_payout_log_line_carries_an_account_detail_or_a_name() -> None:
    tree = ast.parse(PAYOUTS.read_text())
    offenders = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "log"
        ):
            for kw in node.keywords:
                if kw.arg and any(w in kw.arg for w in SECRET_WORDS):
                    offenders.append(f"{node.lineno}:{kw.arg}")
    assert offenders == []


def test_a_payout_event_carries_ids_and_amounts_only() -> None:
    batch = SimpleNamespace(
        id=uuid.uuid4(), outlet_id=uuid.uuid4(), status="APPROVED", total_paise=50_000, line_count=2, version=3
    )
    msg: Any = payout_batch_event(batch, "RiderPayoutApproved")  # type: ignore[arg-type]
    assert (msg.aggregate_type, msg.aggregate_version) == ("rider_payout_batch", 3)
    assert set(msg.payload) == {"batch_id", "outlet_id", "status", "total_paise", "line_count", "version"}
