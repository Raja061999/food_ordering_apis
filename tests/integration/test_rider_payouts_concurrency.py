"""
Rider payouts under concurrency (Phase 9c-2b-1, ADR 0045). Every test ends with THE pay invariant
(rider_pay_support): balances = the ledger, the current period's totals = its stamped rows, the period number = 1 +
PAYOUT rows, every payout line taken once (given back once when REVERSED), batch totals = lines, the cash invariant.
  - two drafts of one outlet at once: one 201, one 409 RIDER_PAYOUT_DRAFT_EXISTS (the second waits on the partial
    unique index), never a rider in two drafts;
  - a draft racing the earnings consumer and a DEDUCT of the same rider: they take turns on the rider row; the
    earning lands in the closed period (then it is paid out) or in the new one (then it waits), never lost or paid
    twice, and the deduction cap is never exceeded in either period;
  - two approvers at once: one approval; an approve racing a cancel: exactly one wins;
  - the expiry job racing an approval of the same draft: approved or expired, never both, money never given back
    from an approved batch;
  - a draft racing an approved EARNINGS adjustment: the adjustment is either in the draft or left on the balance.
Run each 20 times in a row (docs/CONCURRENCY.md).
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from app.modules.delivery.pay_jobs import verify_rider_earnings
from app.modules.delivery.payouts import expire_payouts
from tests.conftest import DbApp, DbAppFactory
from tests.integration.cart_support import db_rows, db_val
from tests.integration.rider_pay_support import (
    PayFleet,
    consume_delivery_events,
    pay_fleet,
    pay_invariant,
    periods,
)

pytestmark = pytest.mark.db


@pytest.fixture
async def p(make_db_app: DbAppFactory) -> PayFleet:
    app: DbApp = await make_db_app(
        RATE_LIMIT_AUTH=1000, RATE_LIMIT_ADMIN=100_000, RATE_LIMIT_DEFAULT=100_000, RATE_LIMIT_USER=100_000
    )
    return await pay_fleet(app)


def code_of(resp: Any) -> str:
    return "OK" if resp.status_code in (200, 201) else str(resp.json()["errors"][0]["code"])


async def settled(p: PayFleet) -> None:
    async with p.app.container.session_factory() as session, session.begin():
        assert await verify_rider_earnings(session, p.app.container.settings) == []
    await pay_invariant(p.app)


async def payable_riders(p: PayFleet, n: int, amount: int = 20_000) -> list[Any]:
    riders = [await p.c.f.rider(100) for _ in range(n)]
    for r in riders:
        await p.credit(r, amount)
        await p.payable(r)
    return riders


async def test_two_drafts_of_one_outlet_at_once_make_one_batch(p: PayFleet) -> None:
    await payable_riders(p, 3)
    results = await asyncio.wait_for(asyncio.gather(p.draft(p.c.manager), p.draft(p.accountant)), timeout=30)
    assert sorted(code_of(x) for x in results) == ["OK", "RIDER_PAYOUT_DRAFT_EXISTS"]
    assert await db_val(p.app.db, "SELECT count(*) FROM rider_payout_batches") == 1
    assert await db_val(p.app.db, "SELECT count(*) FROM rider_payout_lines") == 3
    await settled(p)


async def test_a_draft_racing_the_earnings_consumer_and_a_deduct_keeps_both_periods_exact(p: PayFleet) -> None:
    assert (await p.card(base_paise=10_000)).status_code == 201
    r = await p.c.f.rider(100, max_active=2)
    await p.c.delivered(r)
    await consume_delivery_events(p.app)  # period 1: earned 10,000
    await p.c.open_shift(p.c.cashier)
    variance = (await p.short_settle(r, 3_000))["variance_id"]
    await p.payable(r)
    await p.c.delivered(r)  # its event is pending: the consumer runs inside the race
    results = await asyncio.wait_for(
        asyncio.gather(
            p.draft(),
            consume_delivery_events(p.app),
            p.resolve(p.c.manager, variance, "DEDUCT", 3_000, 3_000),
        ),
        timeout=30,
    )
    assert code_of(results[0]) == "OK", results[0].text
    deduct = results[2]
    assert code_of(deduct) in ("OK", "RIDER_DEDUCTION_CAP"), deduct.text  # after the draft: nothing to take
    rows = await db_rows(
        p.app.db, "SELECT kind, amount_paise, pay_period FROM rider_earnings_ledger WHERE rider_id = $1::uuid", r.id
    )
    by_period: dict[int, int] = {}
    for x in rows:
        if x["kind"] == "EARNING":
            by_period[x["pay_period"]] = by_period.get(x["pay_period"], 0) + x["amount_paise"]
        if x["kind"] == "DEDUCTION":  # never above the cap of the period it was taken in
            assert -x["amount_paise"] <= by_period.get(x["pay_period"], 0) // 2
    assert sum(by_period.values()) == 20_000  # both deliveries paid once, in one period or the other
    state = await periods(p.app, r.id)
    assert state["pay_period"] == 2
    paid_out = await db_val(p.app.db, "SELECT amount_paise FROM rider_payout_lines WHERE rider_id = $1::uuid", r.id)
    deducted = sum(-x["amount_paise"] for x in rows if x["kind"] == "DEDUCTION")
    assert paid_out + state["balance"] + deducted == 20_000  # everything earned = paid out + still held + deducted
    await settled(p)


async def test_two_approvers_at_once_approve_once_and_an_approve_racing_a_cancel_has_one_winner(p: PayFleet) -> None:
    riders = await payable_riders(p, 2)
    batch = (await p.draft()).json()["data"]
    both = await asyncio.gather(p.payout(p.manager2, batch), p.payout(p.accountant, batch))
    assert sorted(code_of(x) for x in both) in (["OK", "RIDER_PAYOUT_NOT_DRAFT"], ["OK", "STALE_VERSION"])
    await settled(p)
    # the next run: an approve and a cancel of one draft at once
    for r in riders:
        await p.credit(r, 15_000)
    second = (await p.draft()).json()["data"]
    raced = await asyncio.gather(p.payout(p.manager2, second), p.payout(p.c.manager, second, "cancel"))
    assert sorted(code_of(x) for x in raced) in (["OK", "RIDER_PAYOUT_NOT_DRAFT"], ["OK", "STALE_VERSION"])
    status = await db_val(p.app.db, "SELECT status FROM rider_payout_batches WHERE id = $1::uuid", second["id"])
    reversals = await db_val(p.app.db, "SELECT count(*) FROM rider_earnings_ledger WHERE kind = 'PAYOUT_REVERSAL'")
    assert (status, reversals) in (("APPROVED", 0), ("CANCELLED", second["line_count"]))
    await settled(p)


async def test_the_expiry_job_racing_an_approval_never_gives_back_an_approved_batch(p: PayFleet) -> None:
    await payable_riders(p, 2)
    batch = (await p.draft()).json()["data"]
    # due in a moment: the approval may land just before (approved) or the job just after (expired)
    await db_rows(
        p.app.db, "UPDATE rider_payout_batches SET expires_at = now() + interval '50 ms' WHERE id = $1", batch["id"]
    )
    await asyncio.sleep(0.04)
    approve, job = await asyncio.gather(p.payout(p.manager2, batch), expire_payouts(p.app.container.session_factory))
    status = await db_val(p.app.db, "SELECT status FROM rider_payout_batches WHERE id = $1::uuid", batch["id"])
    reversals = await db_val(p.app.db, "SELECT count(*) FROM rider_earnings_ledger WHERE kind = 'PAYOUT_REVERSAL'")
    if status == "APPROVED":
        assert code_of(approve) == "OK" and reversals == 0
    else:
        assert status in ("DRAFT", "EXPIRED")  # the job may also have run before it was due, then nothing moved
        assert code_of(approve) in ("RIDER_PAYOUT_EXPIRED", "RIDER_PAYOUT_NOT_DRAFT", "STALE_VERSION")
        if status == "DRAFT":
            assert await expire_payouts(p.app.container.session_factory) == (1, 40_000)
        assert job[0] in (0, 1)
    await settled(p)


async def test_a_draft_racing_an_earnings_adjustment_keeps_the_adjustment_exactly_once(p: PayFleet) -> None:
    [r] = await payable_riders(p, 1)
    req = await p.request_adjustment(p.c.manager, r, "EARNINGS", 5_000)
    adjustment = req.json()["data"]
    draft, approve = await asyncio.wait_for(
        asyncio.gather(p.draft(p.accountant), p.decide(p.manager2, adjustment)), timeout=30
    )
    assert code_of(draft) == "OK" and code_of(approve) == "OK", (draft.text, approve.text)
    line = await db_val(p.app.db, "SELECT amount_paise FROM rider_payout_lines WHERE rider_id = $1::uuid", r.id)
    balance = (await periods(p.app, r.id))["balance"]
    assert (line, balance) in ((25_000, 0), (20_000, 5_000))  # in the draft, or left on the balance: never both
    await settled(p)
