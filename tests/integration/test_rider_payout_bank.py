"""
Rider payouts at the bank (Phase 9c-2b-2, ADR 0046), end to end on a real DB with the SIMULATED bank (its own pool,
its own tables), the sender driven the way the `rider-payouts` consumer and the delivery.payouts_send job drive it:
  - an account PUT registers the account with the bank first: only the bank's reference and the last 4 digits are
    kept, by us AND by the simulated bank; the bank down -> 503, the bank refusing -> 422 with its code; nothing saved
    either way; an account entered before the bank step is skipped by a draft (ACCOUNT_NOT_REGISTERED);
  - an approved batch is sent: every line PAID with the bank's reference, the batch COMPLETED once with its counts,
    RiderPayoutCompleted (ids and amounts only), the rider sees PAID; the transfer key at the bank is the line's id;
    sending again (a redelivered event) sends nothing;
  - the bank refuses a line (a closed account): FAILED, its money back on the rider's balance (one PAYOUT_REVERSAL,
    no actor), the account flagged, the next draft skips the rider (ACCOUNT_FAILED) until the account is entered
    again; the other lines are paid;
  - the answer is lost after the money moved (and a crash between the bank's answer and our commit): the line stays
    SENDING, the job ASKS the bank with the same key and settles it PAID: one transfer, never two;
  - a PENDING transfer settles later through the job; an outage leaves lines SENDING (asked again) or, once the
    breaker is open, APPROVED (never sent), and the job pays them all when the bank is back;
  - a line drafted before the bank step (no reference) is failed by the job and its money given back;
  - the stuck gauge counts lines of batches approved long ago with no answer;
  - the verifier is clean after all of it, then finds injected drift (a PAID line that is not in the counts).
Statement counts are upper bounds until the first real run pins them (ADR 0046: TBD).
"""

from __future__ import annotations

from typing import Any

import pytest

from app.core.metrics import RIDER_PAYOUT_LINES_STUCK
from app.core.resilience import CircuitBreaker
from app.modules.delivery.bank import GuardedBank, MockBank
from app.modules.delivery.pay_jobs import verify_rider_earnings
from tests.conftest import DbApp, DbAppFactory
from tests.integration.cart_support import db_rows, db_val
from tests.integration.delivery_support import RIDER
from tests.integration.rider_pay_support import (
    PayFleet,
    age_accounts,
    age_sent,
    bank_control,
    delivery_events,
    lines_of,
    pay_fleet,
    pay_invariant,
    periods,
    send,
    send_job,
)

pytestmark = pytest.mark.db
LIMITS = {
    "RATE_LIMIT_AUTH": 1000,
    "RATE_LIMIT_ADMIN": 100_000,
    "RATE_LIMIT_DEFAULT": 100_000,
    "RATE_LIMIT_USER": 100_000,
}


@pytest.fixture
async def p(make_db_app: DbAppFactory) -> PayFleet:
    app: DbApp = await make_db_app(**LIMITS)
    return await pay_fleet(app)


def err(resp: Any) -> str:
    return str(resp.json()["errors"][0]["code"])


async def clean(p: PayFleet) -> None:
    async with p.app.container.session_factory() as session, session.begin():
        assert await verify_rider_earnings(session, p.app.container.settings) == []
    await pay_invariant(p.app)


def fresh_bank(app: DbApp, failures: int = 3) -> GuardedBank:
    """A new guarded simulated bank with its own breaker (a second worker process)."""
    inner = MockBank(app.container.session_factory)
    return GuardedBank(inner, CircuitBreaker("test-bank", failure_threshold=failures, reset_after_s=600), 1.0)


# ================================================================ accounts at the bank
async def test_an_account_is_registered_with_the_bank_and_nobody_keeps_the_number(p: PayFleet) -> None:
    r = await p.c.f.rider(100)
    resp = await p.set_account(r, number="000123456789")
    assert resp.status_code == 200, resp.text
    out = resp.json()["data"]
    assert (out["registered"], out["failed_at"], out["last4"]) == (True, None, "6789")
    assert "beneficiary_ref" not in out and "000123456789" not in resp.text
    ref = await db_val(p.app.db, "SELECT beneficiary_ref FROM rider_payout_accounts WHERE rider_id = $1::uuid", r.id)
    assert ref is not None and ref.startswith("mock_ben_")
    # not even the simulated bank keeps the number; the holder's name is not there either
    [bank_row] = await db_rows(p.app.db, "SELECT row_to_json(b)::text AS j FROM mock_bank_beneficiaries b")
    assert "123456789" not in bank_row["j"] and "Test Rider" not in bank_row["j"] and '"last4":"6789"' in bank_row["j"]
    audit = await db_val(p.app.db, "SELECT after::text FROM audit_logs WHERE action = 'rider_pay.payout_account.set'")
    assert '"registered": true' in audit and "mock_ben_" not in audit and "123456789" not in audit


async def test_the_bank_down_or_refusing_saves_nothing_and_never_echoes_the_input(p: PayFleet) -> None:
    r = await p.c.f.rider(100)
    await bank_control(p.app, down=True)
    down = await p.set_account(r)
    assert down.status_code == 503 and err(down) == "RIDER_PAYOUT_BANK_UNAVAILABLE", down.text
    await bank_control(p.app, reject_accounts=True)
    refused = await p.set_account(r, number="000123456789")
    assert refused.status_code == 422 and err(refused) == "RIDER_PAYOUT_ACCOUNT_REJECTED", refused.text
    assert refused.json()["data"] == {"bank_code": "INVALID_ACCOUNT"} and "123456789" not in refused.text
    assert await db_val(p.app.db, "SELECT count(*) FROM rider_payout_accounts") == 0
    assert await db_val(p.app.db, "SELECT count(*) FROM audit_logs WHERE action LIKE 'rider_pay.%'") == 0
    await bank_control(p.app)
    assert (await p.set_account(r)).status_code == 200


async def test_an_account_entered_before_the_bank_step_is_skipped_until_it_is_entered_again(p: PayFleet) -> None:
    r = await p.c.f.rider(100)
    await p.credit(r, 20_000)
    await p.payable(r)
    await db_rows(p.app.db, "UPDATE rider_payout_accounts SET beneficiary_ref = NULL WHERE rider_id = $1", r.id)
    resp = await p.draft()
    assert resp.status_code == 409 and err(resp) == "RIDER_PAYOUT_NOTHING_TO_PAY"
    assert resp.json()["data"]["skipped"] == [
        {"rider_id": r.id, "balance_paise": 20_000, "reason": "ACCOUNT_NOT_REGISTERED"}
    ]
    mine = (await p.app.client.get(f"{RIDER}/payouts", headers=r.headers)).json()["data"]
    assert (mine["account"]["registered"], mine["account"]["failed"]) == (False, False)
    await p.payable(r)  # entered again: registered, and payable once the hold is over
    assert (await p.draft()).status_code == 201


# ================================================================ sending
async def test_an_approved_batch_is_paid_line_by_line_and_completes_once(p: PayFleet) -> None:
    batch, (a, b) = await p.approved(20_000, 35_000)
    run = await send(p.app, batch["id"])
    assert (run.sent, run.paid, run.failed, run.unknown, run.released) == (2, 2, 0, 0, 0)
    lines = await lines_of(p.app, batch["id"])
    assert {x["status"] for x in lines} == {"PAID"} and all(x["bank_ref"].startswith("mock_tr_") for x in lines)
    assert [x["attempts"] for x in lines] == [1, 1]
    # the transfer key at the bank is the line's id
    keys = {x["idempotency_key"] for x in await db_rows(p.app.db, "SELECT idempotency_key FROM mock_bank_transfers")}
    assert keys == {x["id"] for x in lines}
    detail = await p.batch_detail(batch["id"])
    assert (detail["status"], detail["paid_count"], detail["paid_paise"], detail["failed_count"]) == (
        "COMPLETED",
        2,
        55_000,
        0,
    )
    assert detail["completed_at"] is not None and {x["status"] for x in detail["lines"]} == {"PAID"}
    [done] = await delivery_events(p.app, "RiderPayoutCompleted")
    assert set(done.payload) == {
        "batch_id", "outlet_id", "status", "total_paise", "line_count", "version", "paid_count", "paid_paise",
        "failed_count", "failed_paise",
    }  # fmt: skip
    mine = (await p.app.client.get(f"{RIDER}/payouts", headers=a.headers)).json()["data"]
    [line] = mine["payouts"]
    assert (line["status"], line["batch_status"]) == ("PAID", "COMPLETED") and line["settled_at"] is not None
    # a redelivered RiderPayoutApproved (or the job) sends nothing more
    again = await send(p.app, batch["id"])
    job = await send_job(p.app)
    assert (again.sent, job.sent) == (0, 0)
    assert await db_val(p.app.db, "SELECT count(*) FROM mock_bank_transfers") == 2
    assert len(await delivery_events(p.app, "RiderPayoutCompleted")) == 1
    assert (await periods(p.app, b.id))["balance"] == 0
    await clean(p)


async def test_a_refused_line_gives_the_money_back_and_flags_the_account_until_it_is_entered_again(
    p: PayFleet,
) -> None:
    batch, (closed, fine) = await p.approved(20_000, 30_000)
    shut = await p.app.client.post(f"/debug/mock-bank/riders/{closed.id}/close-account")
    assert shut.status_code == 200, shut.text
    run = await send(p.app, batch["id"])
    assert (run.paid, run.failed) == (1, 1)
    by_rider = {x["rider_id"]: x for x in await lines_of(p.app, batch["id"])}
    assert (by_rider[closed.id]["status"], by_rider[closed.id]["failure_code"]) == ("FAILED", "ACCOUNT_CLOSED")
    assert by_rider[fine.id]["status"] == "PAID"
    # the money is back on the rider's balance, once, by nobody (the bank refused it), in the CURRENT period
    assert (await periods(p.app, closed.id))["balance"] == 20_000
    [rev] = await db_rows(
        p.app.db,
        "SELECT amount_paise, actor_id, pay_period FROM rider_earnings_ledger"
        " WHERE rider_id = $1::uuid AND kind = 'PAYOUT_REVERSAL'",
        closed.id,
    )
    assert (rev["amount_paise"], rev["actor_id"], rev["pay_period"]) == (20_000, None, 2)
    detail = await p.batch_detail(batch["id"])
    assert (detail["status"], detail["paid_count"], detail["failed_count"], detail["failed_paise"]) == (
        "COMPLETED",
        1,
        1,
        20_000,
    )
    # the account is flagged: the next draft skips the rider; entering the account again clears it (and holds it)
    got = await p.app.client.get(p.url(f"/riders/{closed.id}/payout-account"), headers=p.c.manager.headers)
    assert got.json()["data"]["failure_code"] == "ACCOUNT_CLOSED"
    nothing = await p.draft()
    assert nothing.status_code == 409 and nothing.json()["data"]["skipped"] == [
        {"rider_id": closed.id, "balance_paise": 20_000, "reason": "ACCOUNT_FAILED"}
    ]
    reset = (await p.set_account(closed, number="111122223333")).json()["data"]
    assert (reset["failed_at"], reset["failure_code"], reset["registered"]) == (None, None, True)
    await age_accounts(p.app, closed.id)
    second = await p.draft()
    assert second.status_code == 201 and second.json()["data"]["total_paise"] == 20_000
    await clean(p)


async def test_a_lost_answer_is_asked_about_and_settled_with_one_transfer_never_two(p: PayFleet) -> None:
    batch, _ = await p.approved(25_000)
    await bank_control(p.app, lose_answers=True)  # the bank moves the money, the answer never arrives
    run = await send(p.app, batch["id"])
    assert (run.sent, run.unknown, run.released) == (1, 1, 0)
    [line] = await lines_of(p.app, batch["id"])
    assert line["status"] == "SENDING"  # NEVER released: the bank has it
    assert await db_val(p.app.db, "SELECT status FROM mock_bank_transfers") == "PROCESSED"
    await bank_control(p.app)
    early = await send_job(p.app)  # not stuck long enough yet: left alone
    assert early.sent == 0 and (await lines_of(p.app, batch["id"]))[0]["status"] == "SENDING"
    await age_sent(p.app)
    job = await send_job(p.app)
    assert (job.sent, job.paid) == (0, 1)  # asked, found, settled: no second transfer
    [line] = await lines_of(p.app, batch["id"])
    assert (line["status"], line["attempts"]) == ("PAID", 2)
    assert await db_val(p.app.db, "SELECT count(*) FROM mock_bank_transfers") == 1
    await clean(p)


async def test_a_crash_between_the_banks_answer_and_our_commit_pays_once(p: PayFleet) -> None:
    batch, _ = await p.approved(25_000)

    async def crash(point: str) -> None:
        raise RuntimeError(f"killed at {point}")

    with pytest.raises(RuntimeError, match="after_bank"):
        await send(p.app, batch["id"], faults=crash)
    assert (await lines_of(p.app, batch["id"]))[0]["status"] == "SENDING"
    await age_sent(p.app)
    job = await send_job(p.app)
    assert (job.sent, job.paid) == (0, 1)
    assert await db_val(p.app.db, "SELECT count(*) FROM mock_bank_transfers") == 1
    await clean(p)


async def test_a_pending_transfer_settles_later_through_the_job(p: PayFleet) -> None:
    batch, _ = await p.approved(25_000)
    await bank_control(p.app, hold_pending=True)
    run = await send(p.app, batch["id"])
    assert run.pending == 1
    [line] = await lines_of(p.app, batch["id"])
    assert line["status"] == "SENDING" and line["bank_ref"] is not None  # accepted: the bank's reference is kept
    settled = await p.app.client.post("/debug/mock-bank/transfers/settle", json={"outcome": "PROCESSED"})
    assert settled.json()["data"]["settled"] == 1
    await age_sent(p.app)
    assert (await send_job(p.app)).paid == 1
    assert (await p.batch_detail(batch["id"]))["status"] == "COMPLETED"
    await clean(p)


async def test_an_outage_leaves_lines_sending_or_unsent_and_the_job_pays_them_all_once_it_is_over(
    p: PayFleet,
) -> None:
    batch, _ = await p.approved(20_000, 21_000, 22_000)
    await bank_control(p.app, down=True)
    bank = fresh_bank(p.app, failures=1)  # the breaker opens at the first failure
    run = await send(p.app, batch["id"], bank=bank)
    assert (run.sent, run.unknown, run.released, run.stopped) == (1, 1, 2, "breaker_open")
    statuses = sorted(x["status"] for x in await lines_of(p.app, batch["id"]))
    assert statuses == ["APPROVED", "APPROVED", "SENDING"]  # the call made: SENDING; the calls never made: APPROVED
    await bank_control(p.app)
    await age_sent(p.app)
    job = await send_job(p.app)  # a new run: its own bank, breaker closed
    assert job.paid == 3 and job.sent == 3  # the SENDING one: asked (the bank never got it), then sent, same key
    assert await db_val(p.app.db, "SELECT count(*) FROM mock_bank_transfers") == 3
    await clean(p)


async def test_a_line_drafted_before_the_bank_step_is_failed_and_given_back(p: PayFleet) -> None:
    batch, (r,) = await p.approved(25_000)
    await db_rows(p.app.db, "UPDATE rider_payout_lines SET beneficiary_ref = NULL WHERE batch_id = $1", batch["id"])
    assert (await send(p.app, batch["id"])).sent == 0  # nothing to send it with
    job = await send_job(p.app)
    assert (job.failed, job.sent) == (1, 0)
    [line] = await lines_of(p.app, batch["id"])
    assert (line["status"], line["failure_code"]) == ("FAILED", "NOT_REGISTERED")
    assert (await periods(p.app, r.id))["balance"] == 25_000
    assert (await p.batch_detail(batch["id"]))["status"] == "COMPLETED"
    await clean(p)


async def test_the_stuck_gauge_counts_lines_approved_long_ago_with_no_answer(p: PayFleet) -> None:
    batch, _ = await p.approved(20_000, 21_000)
    await bank_control(p.app, down=True)
    await send_job(p.app)
    assert RIDER_PAYOUT_LINES_STUCK._value.get() == 0  # approved just now: not stuck yet
    await db_rows(
        p.app.db, "UPDATE rider_payout_batches SET decided_at = decided_at - interval '2 hours' WHERE id = $1",
        batch["id"],
    )  # fmt: skip
    await send_job(p.app)
    assert RIDER_PAYOUT_LINES_STUCK._value.get() == 2
    await bank_control(p.app)
    await age_sent(p.app)
    await send_job(p.app)
    assert RIDER_PAYOUT_LINES_STUCK._value.get() == 0
    await clean(p)


async def test_the_verifier_finds_bank_drift(p: PayFleet) -> None:
    batch, _ = await p.approved(20_000)
    await send(p.app, batch["id"])
    await clean(p)
    # a paid count edited, and an APPROVED batch with nothing left to send (a completion that never happened)
    await db_rows(
        p.app.db,
        "UPDATE rider_payout_batches SET status = 'APPROVED', completed_at = NULL, paid_count = 0, paid_paise = 0"
        " WHERE id = $1",
        batch["id"],
    )
    async with p.app.container.session_factory() as session, session.begin():
        problems = await verify_rider_earnings(session, p.app.container.settings)
    assert {x.check for x in problems} == {"payout_batch"}
