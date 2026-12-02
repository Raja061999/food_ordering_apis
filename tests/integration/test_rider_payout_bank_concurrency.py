"""
Rider payouts at the bank under concurrency (Phase 9c-2b-2, ADR 0046). Every test ends with THE pay invariant
(rider_pay_support: balances = the ledger, line statuses allowed by their batch, exactly the FAILED / REVERSED lines
given back once, batch counts = lines, every PAID line = ONE processed transfer at the bank) and the verifier:
  - the consumer, a redelivered event and the job sending one batch at once: every line paid exactly once (one
    transfer per line at the bank), the batch completed once (one RiderPayoutCompleted);
  - two senders answering the last two lines of a batch at the same moment: the batch row serialises them, the
    second one completes it, exactly once;
  - a refused line given back while the earnings consumer credits the same rider and a DEDUCT takes from them: they
    take turns on the rider row; the balance is exact;
  - a refused line racing a manager entering the rider's account again: the NEW account is never flagged (the flag
    names the reference the line was sent to);
  - two job runs at once on a stuck line whose answer was lost: one claims it (SKIP LOCKED) and asks; never two
    transfers.
Run each 20 times in a row (docs/CONCURRENCY.md).
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from app.modules.delivery.bank import TransferHandle, TransferState
from app.modules.delivery.pay_jobs import verify_rider_earnings
from app.modules.delivery.payout_sender import settle_line
from tests.conftest import DbApp, DbAppFactory
from tests.integration.cart_support import db_rows, db_val
from tests.integration.rider_pay_support import (
    PayFleet,
    age_sent,
    bank_control,
    consume_delivery_events,
    delivery_events,
    lines_of,
    pay_fleet,
    pay_invariant,
    periods,
    send,
    send_job,
)

pytestmark = pytest.mark.db


@pytest.fixture
async def p(make_db_app: DbAppFactory) -> PayFleet:
    app: DbApp = await make_db_app(
        RATE_LIMIT_AUTH=1000, RATE_LIMIT_ADMIN=100_000, RATE_LIMIT_DEFAULT=100_000, RATE_LIMIT_USER=100_000
    )
    return await pay_fleet(app)


async def settled(p: PayFleet) -> None:
    async with p.app.container.session_factory() as session, session.begin():
        assert await verify_rider_earnings(session, p.app.container.settings) == []
    await pay_invariant(p.app)


async def transfers_per_line(p: PayFleet) -> list[int]:
    rows = await db_rows(
        p.app.db,
        "SELECT (SELECT count(*) FROM mock_bank_transfers t WHERE t.idempotency_key = l.id::text) AS n"
        " FROM rider_payout_lines l",
    )
    return [r["n"] for r in rows]


async def test_the_consumer_a_redelivery_and_the_job_send_one_batch_and_each_line_is_paid_once(p: PayFleet) -> None:
    batch, _ = await p.approved(20_000, 21_000, 22_000, 23_000, 24_000)
    await asyncio.wait_for(
        asyncio.gather(send(p.app, batch["id"]), send(p.app, batch["id"]), send_job(p.app)), timeout=30
    )
    assert {x["status"] for x in await lines_of(p.app, batch["id"])} == {"PAID"}
    assert await transfers_per_line(p) == [1] * 5  # never two transfers for a line
    assert len(await delivery_events(p.app, "RiderPayoutCompleted")) == 1
    await settled(p)


async def test_two_answers_for_the_last_two_lines_complete_the_batch_exactly_once(p: PayFleet) -> None:
    batch, _ = await p.approved(20_000, 30_000)
    await bank_control(p.app, hold_pending=True)
    await send(p.app, batch["id"])  # both SENDING (PENDING at the bank)
    lines = await lines_of(p.app, batch["id"])
    assert {x["status"] for x in lines} == {"SENDING"}
    answers = [TransferHandle(x["bank_ref"], TransferState.PROCESSED, x["amount_paise"]) for x in lines]
    await db_rows(p.app.db, "UPDATE mock_bank_transfers SET status = 'PROCESSED'")  # the bank settles both
    factory = p.app.container.session_factory
    outcomes = await asyncio.wait_for(
        asyncio.gather(*(settle_line(factory, _uuid(x["id"]), a) for x, a in zip(lines, answers, strict=True))),
        timeout=30,
    )
    assert sorted(outcomes) == ["paid", "paid"]
    assert await db_val(p.app.db, "SELECT status FROM rider_payout_batches WHERE id = $1::uuid", batch["id"]) == (
        "COMPLETED"
    )
    assert len(await delivery_events(p.app, "RiderPayoutCompleted")) == 1
    await settled(p)


def _uuid(value: str) -> Any:
    import uuid  # noqa: PLC0415

    return uuid.UUID(value)


async def test_a_refused_line_given_back_while_the_rider_earns_and_is_deducted_keeps_the_balance_exact(
    p: PayFleet,
) -> None:
    assert (await p.card(base_paise=10_000)).status_code == 201
    r = await p.c.f.rider(100, max_active=2)
    await p.c.delivered(r)
    await consume_delivery_events(p.app)  # period 1: earned 10,000
    await p.c.open_shift(p.c.cashier)
    variance = (await p.short_settle(r, 3_000))["variance_id"]
    await p.payable(r)
    draft = (await p.draft()).json()["data"]  # takes the 10,000; period 2 starts
    batch = (await p.payout(p.manager2, draft)).json()["data"]
    await p.c.delivered(r)  # its event is pending: the consumer runs inside the race
    await bank_control(p.app, fail_transfers=True)
    results = await asyncio.wait_for(
        asyncio.gather(
            send(p.app, batch["id"]),
            consume_delivery_events(p.app),
            p.resolve(p.c.manager, variance, "DEDUCT", 3_000, 3_000),
        ),
        timeout=30,
    )
    assert results[0].failed == 1
    deduct = results[2]
    ok_or_cap = deduct.status_code == 200 or deduct.json()["errors"][0]["code"] == "RIDER_DEDUCTION_CAP"
    assert ok_or_cap, deduct.text  # the cap: half of what period 2 earned by then (the reversal is not "earned")
    deducted = await db_val(
        p.app.db,
        "SELECT coalesce(-sum(amount_paise), 0) FROM rider_earnings_ledger WHERE rider_id = $1::uuid"
        " AND kind = 'DEDUCTION'",
        r.id,
    )
    # the refused payout came back in full, the second delivery was paid once, the deduction taken once
    assert (await periods(p.app, r.id))["balance"] == 10_000 + 10_000 - deducted
    await settled(p)


async def test_a_refused_line_never_flags_the_account_a_manager_enters_meanwhile(p: PayFleet) -> None:
    batch, (r,) = await p.approved(25_000)
    await bank_control(p.app, fail_transfers=True)
    old_ref = await db_val(p.app.db, "SELECT beneficiary_ref FROM rider_payout_accounts WHERE rider_id = $1", r.id)
    run, reset = await asyncio.wait_for(
        asyncio.gather(send(p.app, batch["id"]), p.set_account(r, number="111122223333")), timeout=30
    )
    assert run.failed == 1 and reset.status_code == 200, reset.text
    [row] = await db_rows(
        p.app.db, "SELECT beneficiary_ref, failed_at FROM rider_payout_accounts WHERE rider_id = $1", r.id
    )
    assert row["beneficiary_ref"] != old_ref and row["failed_at"] is None  # the new account is clean
    await settled(p)


async def test_the_job_asking_about_a_line_a_late_sender_is_still_sending_never_pays_twice(p: PayFleet) -> None:
    batch, _ = await p.approved(25_000)
    await bank_control(p.app, latency_ms=300, lose_answers=True)
    await send(p.app, batch["id"])  # made, answer lost: SENDING
    await age_sent(p.app)
    await bank_control(p.app, latency_ms=200)
    await asyncio.wait_for(asyncio.gather(send_job(p.app), send_job(p.app)), timeout=30)  # two job runs at once
    assert await transfers_per_line(p) == [1]
    assert {x["status"] for x in await lines_of(p.app, batch["id"])} == {"PAID"}
    await settled(p)
