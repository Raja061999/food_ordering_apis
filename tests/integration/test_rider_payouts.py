"""
Rider payouts (Phase 9c-2b-1, ADR 0045), end to end over HTTP on a real DB:
  - payout accounts: only the IFSC, the holder and the last 4 digits are stored (the number is nowhere in the row or
    the audit log); never your own (403); another outlet's rider is "not found"; every set restarts the hold;
  - a draft pays every payable rider's WHOLE balance, skips (and says why) riders with no account or an account on
    hold, ignores balances below the minimum; the PAYOUT rows carry the period they close, the riders start the next
    period with earned / deducted at 0; one draft per outlet; nobody payable -> 409 with `skipped`;
  - the pay period: the deduction cap restarts from the new period's earnings; a cancel gives the money back in the
    CURRENT period and does not restore the closed one;
  - approve: never the drafter, never a rider of the batch, stale version, decided once (a new key -> 409; the same
    key replays), a large batch needs head office, past expires_at -> 409;
  - cancel and expiry give every line's money back once; the job is idempotent;
  - a rider reads their own payouts and account (IFSC + last 4) at GET /rider/payouts;
  - the draft's statement count does not grow with the number of riders; events carry ids and amounts only;
  - the verifier is clean after all of it, then finds injected drift.
Statement counts are upper bounds until the first real run pins them (ADR 0045: TBD).
"""

from __future__ import annotations

from typing import Any

import pytest

from app.modules.delivery.pay_jobs import verify_rider_earnings
from app.modules.delivery.payouts import expire_payouts
from tests.conftest import DbApp, DbAppFactory
from tests.integration.cart_support import db_rows, db_val
from tests.integration.delivery_support import RIDER
from tests.integration.rider_pay_support import (
    PayFleet,
    age_accounts,
    consume_delivery_events,
    delivery_events,
    new_key,
    pay_fleet,
    pay_invariant,
    periods,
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


def count(resp: Any) -> int:
    return int(resp.headers["X-DB-Query-Count"])


async def clean(p: PayFleet) -> None:
    async with p.app.container.session_factory() as session, session.begin():
        assert await verify_rider_earnings(session, p.app.container.settings) == []
    await pay_invariant(p.app)


async def ledger(p: PayFleet, rider_id: str) -> list[tuple[str, int, int]]:
    rows = await db_rows(
        p.app.db,
        "SELECT kind, amount_paise, pay_period FROM rider_earnings_ledger WHERE rider_id = $1::uuid"
        " ORDER BY created_at, id",
        rider_id,
    )
    return [(r["kind"], r["amount_paise"], r["pay_period"]) for r in rows]


# ================================================================ payout accounts
async def test_an_account_keeps_only_the_last_four_digits_is_never_your_own_and_restarts_the_hold(p: PayFleet) -> None:
    r = await p.c.f.rider(100)
    resp = await p.set_account(r, number="000123456789", ifsc="hdfc0001234")
    assert resp.status_code == 200, resp.text
    out = resp.json()["data"]
    assert (out["ifsc"], out["last4"], out["holder_name"], out["version"]) == ("HDFC0001234", "6789", "Test Rider", 1)
    assert "account_number" not in out and "000123456789" not in resp.text
    # the number is nowhere: not in the row, not in the audit log
    row = await db_val(p.app.db, "SELECT row_to_json(a)::text FROM rider_payout_accounts a WHERE rider_id = $1", r.id)
    assert "123456789" not in row
    audits = await db_rows(
        p.app.db,
        "SELECT before::text AS b, after::text AS a FROM audit_logs WHERE action = 'rider_pay.payout_account.set'",
    )
    assert len(audits) == 1 and "123456789" not in str(audits) and "Test Rider" not in str(audits)
    # a change is a new version and restarts the hold
    first_change = out["changed_at"]
    again = (await p.set_account(r, number="999988887777")).json()["data"]
    assert (again["last4"], again["version"]) == ("7777", 2) and again["changed_at"] >= first_change
    # never your own (the rider holds no permission; a manager who is the rider is refused by the DB CHECK too)
    assert (await p.set_account(r, who=r.staff)).status_code == 403
    # another outlet's rider is "not found"; a rider with no account is "not found" on read
    other = await p.c.f.rider(100)
    got = await p.app.client.get(p.url(f"/riders/{other.id}/payout-account"), headers=p.c.manager.headers)
    assert got.status_code == 404
    bad = await p.set_account(r, number="12345678")
    assert bad.status_code == 422 and "12345678" not in bad.text  # the input is never echoed back


# ================================================================ draft
async def test_a_draft_takes_whole_balances_closes_the_period_and_says_whom_it_skipped(p: PayFleet) -> None:
    paid, no_account, on_hold, small = [await p.c.f.rider(100) for _ in range(4)]
    for r, amount in ((paid, 25_000), (no_account, 30_000), (on_hold, 15_000), (small, 9_999)):
        await p.credit(r, amount)
    await p.payable(paid)
    await p.payable(small)
    assert (await p.set_account(on_hold)).status_code == 200  # set just now: on hold
    resp = await p.draft()
    assert resp.status_code == 201, resp.text
    assert count(resp) <= 20, count(resp)  # TBD: pinned exactly after the first real run
    batch = resp.json()["data"]
    assert (batch["status"], batch["total_paise"], batch["line_count"]) == ("DRAFT", 25_000, 1)
    [line] = batch["lines"]
    assert (line["rider_id"], line["amount_paise"], line["status"], line["last4"]) == (paid.id, 25_000, "HELD", "6789")
    assert {(s["rider_id"], s["reason"]) for s in batch["skipped"]} == {
        (no_account.id, "NO_ACCOUNT"),
        (on_hold.id, "ACCOUNT_ON_HOLD"),
    }  # below the minimum (9,999 < 10,000) is not listed at all: it simply waits
    assert await periods(p.app, paid.id) == {"balance": 0, "earned": 0, "deducted": 0, "pay_period": 2}
    assert (await periods(p.app, no_account.id))["balance"] == 30_000  # skipped riders keep their money
    assert await ledger(p, paid.id) == [("ADJUSTMENT", 25_000, 1), ("PAYOUT", -25_000, 1)]  # it closes period 1
    # one draft per outlet; the same key replays the first answer
    second = await p.draft()
    assert second.status_code == 409 and err(second) == "RIDER_PAYOUT_DRAFT_EXISTS"
    [drafted] = await delivery_events(p.app, "RiderPayoutDrafted")
    assert drafted.aggregate_type == "rider_payout_batch"
    assert set(drafted.payload) == {
        "batch_id",
        "outlet_id",
        "status",
        "total_paise",
        "line_count",
        "version",
        "skipped",
    }
    await clean(p)


async def test_a_draft_with_nobody_payable_is_refused_with_the_reasons_and_writes_nothing(p: PayFleet) -> None:
    r = await p.c.f.rider(100)
    await p.credit(r, 20_000)
    resp = await p.draft()
    assert resp.status_code == 409 and err(resp) == "RIDER_PAYOUT_NOTHING_TO_PAY"
    assert resp.json()["data"]["skipped"] == [{"rider_id": r.id, "balance_paise": 20_000, "reason": "NO_ACCOUNT"}]
    assert await db_val(p.app.db, "SELECT count(*) FROM rider_payout_batches") == 0
    assert await db_val(p.app.db, "SELECT count(*) FROM audit_logs WHERE action LIKE 'rider_pay.payout.%'") == 0


async def test_the_draft_statement_count_does_not_grow_with_the_number_of_riders(p: PayFleet) -> None:
    one = await p.c.f.rider(100)
    await p.credit(one, 20_000)
    await p.payable(one)
    first = await p.draft()
    assert first.status_code == 201, first.text
    assert (await p.payout(p.manager2, first.json()["data"])).status_code == 200
    many = [await p.c.f.rider(100) for _ in range(4)]
    for r in many:
        await p.credit(r, 20_000)
        await p.payable(r)
    second = await p.draft()
    assert second.status_code == 201 and second.json()["data"]["line_count"] == 4
    assert count(second) == count(first), (count(first), count(second))  # set-based: 1 rider or 4, same statements


# ================================================================ the pay period
async def test_the_deduction_cap_restarts_with_the_new_period_and_a_cancel_does_not_restore_the_old_one(
    p: PayFleet,
) -> None:
    assert (await p.card(base_paise=10_000)).status_code == 201
    r = await p.c.f.rider(100)
    await p.c.delivered(r)
    await consume_delivery_events(p.app)  # earns 10,000 in period 1: the cap is 5,000
    await p.c.open_shift(p.c.cashier)
    variance = str((await p.short_settle(r, 2_000))["variance_id"])
    assert (await p.resolve(p.c.manager, variance, "DEDUCT", 1_000, 2_000)).status_code == 200
    assert (await p.earnings(r))["period"] == {
        "number": 1,
        "earned_paise": 10_000,
        "deducted_paise": 1_000,
        "deductible_paise": 4_000,
    }
    await p.credit(r, 5_000)  # an adjustment is not "earned" for the cap
    await p.payable(r)
    batch = (await p.draft()).json()["data"]
    assert batch["total_paise"] == 14_000
    mine = await p.earnings(r)
    assert mine["period"] == {"number": 2, "earned_paise": 0, "deducted_paise": 0, "deductible_paise": 0}
    # nothing left to deduct from (the open 1,000 waits for the new period's earnings)
    capped = await p.resolve(p.c.manager, variance, "DEDUCT", 1_000, 1_000)
    assert capped.status_code == 409 and err(capped) == "RIDER_DEDUCTION_CAP"
    await p.c.delivered(r)
    await consume_delivery_events(p.app)  # 10,000 earned in period 2
    assert (await p.earnings(r))["period"]["deductible_paise"] == 5_000
    # cancel: the 14,000 comes back in period 2; period 2's cap is not raised by it, period 1's is not restored
    cancelled = await p.payout(p.c.manager, batch, "cancel")
    assert cancelled.status_code == 200, cancelled.text
    assert await periods(p.app, r.id) == {"balance": 24_000, "earned": 10_000, "deducted": 0, "pay_period": 2}
    assert await ledger(p, r.id) == [
        ("EARNING", 10_000, 1),
        ("DEDUCTION", -1_000, 1),
        ("ADJUSTMENT", 5_000, 1),
        ("PAYOUT", -14_000, 1),
        ("EARNING", 10_000, 2),
        ("PAYOUT_REVERSAL", 14_000, 2),
    ]
    await clean(p)


# ================================================================ approve
async def test_approval_needs_another_person_who_is_not_paid_by_it_and_happens_once(p: PayFleet) -> None:
    rs = [await p.c.f.rider(100) for _ in range(2)]
    for r in rs:
        await p.credit(r, 20_000)
        await p.payable(r)
    batch = (await p.draft()).json()["data"]
    own = await p.payout(p.c.manager, batch)
    assert own.status_code == 403 and err(own) == "RIDER_PAYOUT_SELF_APPROVAL"
    stale = await p.payout(p.manager2, {**batch, "version": batch["version"] + 1})
    assert stale.status_code == 409 and err(stale) == "STALE_VERSION"
    # a batch that pays the approver: refused (the line is pointed at manager2's account, as if they were a rider)
    await db_rows(
        p.app.db,
        "UPDATE rider_payout_lines SET rider_admin_user_id = $1 WHERE rider_id = $2::uuid",
        p.manager2.admin_id,
        rs[0].id,
    )
    paid_to_me = await p.payout(p.manager2, batch)
    assert paid_to_me.status_code == 403 and err(paid_to_me) == "RIDER_REVIEW_SELF"
    await db_rows(
        p.app.db,
        "UPDATE rider_payout_lines l SET rider_admin_user_id = r.admin_user_id FROM riders r WHERE r.id = l.rider_id",
    )
    key = new_key()
    ok = await p.payout(p.manager2, batch, key=key)
    assert ok.status_code == 200, ok.text
    assert count(ok) <= 14, count(ok)  # TBD
    approved = ok.json()["data"]
    assert (approved["status"], approved["decided_by"]) == ("APPROVED", str(p.manager2.admin_id))
    replay = await p.payout(p.manager2, batch, key=key)
    assert replay.status_code == 200 and replay.json()["data"] == approved
    twice = await p.payout(p.accountant, approved)
    assert twice.status_code == 409 and err(twice) == "RIDER_PAYOUT_NOT_DRAFT"
    lines = await db_rows(p.app.db, "SELECT status FROM rider_payout_lines WHERE batch_id = $1::uuid", batch["id"])
    assert {x["status"] for x in lines} == {"APPROVED"}
    assert await db_val(p.app.db, "SELECT count(*) FROM audit_logs WHERE action = 'rider_pay.payout.approve'") == 1
    cancel_approved = await p.payout(p.c.manager, approved, "cancel")
    assert cancel_approved.status_code == 409 and err(cancel_approved) == "RIDER_PAYOUT_NOT_DRAFT"
    await clean(p)


async def test_a_large_batch_needs_head_office(make_db_app: DbAppFactory) -> None:
    p = await pay_fleet(await make_db_app(**LIMITS, RIDER_PAYOUT_LARGE_BATCH_PAISE=30_000))
    for _ in range(2):
        r = await p.c.f.rider(100)
        await p.credit(r, 20_000)
        await p.payable(r)
    batch = (await p.draft()).json()["data"]
    assert batch["total_paise"] == 40_000
    by_outlet = await p.payout(p.manager2, batch)
    assert by_outlet.status_code == 403 and err(by_outlet) == "RIDER_PAYOUT_LARGE"
    by_head_office = await p.payout(p.accountant, batch)
    assert by_head_office.status_code == 200, by_head_office.text
    await clean(p)


# ================================================================ cancel and expiry
async def test_a_cancel_gives_every_line_back_once(p: PayFleet) -> None:
    rs = [await p.c.f.rider(100) for _ in range(2)]
    for r in rs:
        await p.credit(r, 12_000)
        await p.payable(r)
    batch = (await p.draft()).json()["data"]
    no_note = await p.app.client.post(
        p.url(f"/rider-payouts/{batch['id']}/cancel"),
        headers={**p.c.manager.headers, "Idempotency-Key": new_key()},
        json={"version": batch["version"]},
    )
    assert no_note.status_code == 422
    done = await p.payout(p.c.manager, batch, "cancel")
    assert done.status_code == 200, done.text
    out = done.json()["data"]
    assert (out["status"], out["note"]) == ("CANCELLED", "wrong run")
    for r in rs:
        assert (await periods(p.app, r.id))["balance"] == 12_000
    again = await p.payout(p.c.manager, out, "cancel")
    assert again.status_code == 409 and err(again) == "RIDER_PAYOUT_NOT_DRAFT"
    assert await db_val(p.app.db, "SELECT count(*) FROM rider_earnings_ledger WHERE kind = 'PAYOUT_REVERSAL'") == 2
    # the outlet may draft again (the draft slot is free)
    redraft = await p.draft()
    assert redraft.status_code == 201 and redraft.json()["data"]["total_paise"] == 24_000
    await clean(p)


async def test_an_unapproved_draft_expires_and_gives_the_money_back(p: PayFleet) -> None:
    r = await p.c.f.rider(100)
    await p.credit(r, 15_000)
    await p.payable(r)
    batch = (await p.draft()).json()["data"]
    await db_rows(
        p.app.db, "UPDATE rider_payout_batches SET expires_at = now() - interval '1 second' WHERE id = $1", batch["id"]
    )
    late = await p.payout(p.manager2, batch)  # past expires_at, before the job ran
    assert late.status_code == 409 and err(late) == "RIDER_PAYOUT_EXPIRED"
    assert await expire_payouts(p.app.container.session_factory) == (1, 15_000)
    assert await expire_payouts(p.app.container.session_factory) == (0, 0)  # idempotent
    status = await db_val(p.app.db, "SELECT status FROM rider_payout_batches WHERE id = $1::uuid", batch["id"])
    assert status == "EXPIRED"
    actor = await db_val(
        p.app.db, "SELECT count(*) FROM rider_earnings_ledger WHERE kind = 'PAYOUT_REVERSAL' AND actor_id IS NULL"
    )
    assert actor == 1  # the job gives it back: nobody's decision
    assert (await periods(p.app, r.id))["balance"] == 15_000
    still = await p.payout(p.manager2, {**batch, "version": batch["version"] + 1})
    assert still.status_code == 409 and err(still) == "RIDER_PAYOUT_EXPIRED"
    await clean(p)


# ================================================================ reads
async def test_a_rider_reads_their_own_payouts_and_the_account_they_go_to(p: PayFleet) -> None:
    r, other = await p.c.f.rider(100), await p.c.f.rider(100)
    for x in (r, other):
        await p.credit(x, 11_000)
        await p.payable(x)
    batch = (await p.draft()).json()["data"]
    mine = await p.app.client.get(f"{RIDER}/payouts", headers=r.headers)
    assert mine.status_code == 200, mine.text
    data = mine.json()["data"]
    assert data["earnings_balance_paise"] == 0
    assert (data["account"]["ifsc"], data["account"]["last4"]) == ("HDFC0001234", "6789")
    assert "holder_name" not in data["account"]
    [line] = data["payouts"]
    assert (line["batch_id"], line["batch_status"], line["amount_paise"]) == (batch["id"], "DRAFT", 11_000)
    # managers: the batch with every line and the rider's name; the list (DRAFT = the queue)
    detail = (await p.app.client.get(p.url(f"/rider-payouts/{batch['id']}"), headers=p.c.manager.headers)).json()
    assert {x["rider_id"] for x in detail["data"]["lines"]} == {r.id, other.id}
    queue = await p.app.client.get(p.url("/rider-payouts?status=DRAFT"), headers=p.c.manager.headers)
    assert [b["id"] for b in queue.json()["data"]] == [batch["id"]]
    assert (await p.app.client.get(p.url("/rider-payouts"), headers=r.headers)).status_code == 403


# ================================================================ verifier
async def test_the_verifier_finds_payout_drift(p: PayFleet) -> None:
    r = await p.c.f.rider(100)
    await p.credit(r, 20_000)
    await p.payable(r)
    batch = (await p.draft()).json()["data"]
    await clean(p)
    # drift 1: a batch total edited; drift 2: a line marked REVERSED with no reversal; drift 3: a period edited
    await db_rows(p.app.db, "UPDATE rider_payout_batches SET total_paise = total_paise + 1 WHERE id = $1", batch["id"])
    await db_rows(p.app.db, "UPDATE rider_payout_lines SET status = 'REVERSED' WHERE batch_id = $1", batch["id"])
    await db_rows(p.app.db, "UPDATE riders SET pay_period = pay_period + 1 WHERE id = $1", r.id)
    async with p.app.container.session_factory() as session, session.begin():
        problems = await verify_rider_earnings(session, p.app.container.settings)
    assert {x.check for x in problems} >= {"payout_batch", "payout_line", "balance"}


async def test_an_old_account_entered_long_ago_is_payable_and_the_hold_is_measured_on_the_db_clock(p: PayFleet) -> None:
    r = await p.c.f.rider(100)
    await p.credit(r, 10_000)  # exactly the minimum
    assert (await p.set_account(r)).status_code == 200
    await age_accounts(p.app, r.id, hours=23)  # 23 h < the 24 h hold
    assert err(await p.draft()) == "RIDER_PAYOUT_NOTHING_TO_PAY"
    await age_accounts(p.app, r.id, hours=1)  # 24 h: payable
    assert (await p.draft()).status_code == 201
