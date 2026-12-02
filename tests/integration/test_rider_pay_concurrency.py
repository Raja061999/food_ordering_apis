"""
Rider pay under concurrency (Phase 9c-2a, ADR 0044). Every test ends with THE pay invariant (rider_pay_support):
stored earnings balances / pay periods = the ledger's sums, nothing negative, one EARNING per delivery, plus the
9c-1 cash invariant.
  - one DeliveryDelivered consumed by two consumers at once (a rebalance redelivery), and two DIFFERENT events of
    one delivery at once: ONE earning;
  - two reviewers DEDUCT the same variance at once with the same open amount: one wins, the other 409s; never past
    the shortfall, never past the cap;
  - a DEDUCT racing the earnings consumer and a deposit of the same rider: they serialise on the rider row;
  - a deposit and a resolve of the same rider at once, both ways round: never a deadlock (both lock the rider first;
    resolve then the variance row, deposit then the POS shift);
  - a rate-card publish racing the consumer for a delivery that had no card: priced exactly once, from one view of
    the cards (the outlet's rate-card advisory lock), nothing left waiting;
  - two approvers approve one adjustment at once: one ledger row.
Run each 20 times in a row (docs/CONCURRENCY.md).
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest

from app.messaging.outbox_publisher import to_envelope
from app.modules.delivery.earnings_consumer import RiderEarningsConsumer
from app.modules.delivery.pay_jobs import verify_rider_earnings
from tests.conftest import DbApp, DbAppFactory
from tests.integration.cart_support import db_val
from tests.integration.payment_support import NoPublisher
from tests.integration.rider_pay_support import (
    PayFleet,
    consume_delivery_events,
    delivery_events,
    pay_fleet,
    pay_invariant,
    record_of,
)

pytestmark = pytest.mark.db


@pytest.fixture
async def p(make_db_app: DbAppFactory) -> PayFleet:
    app: DbApp = await make_db_app(
        RATE_LIMIT_AUTH=1000, RATE_LIMIT_ADMIN=100_000, RATE_LIMIT_DEFAULT=100_000, RATE_LIMIT_USER=100_000
    )
    return await pay_fleet(app)


def code_of(resp: Any) -> str:
    return "OK" if resp.status_code == 200 else str(resp.json()["errors"][0]["code"])


def consumer(app: DbApp) -> RiderEarningsConsumer:
    return RiderEarningsConsumer(app.container.settings, NoPublisher(), session_factory=app.container.session_factory)


async def test_one_delivery_is_paid_once_whatever_arrives_at_once(p: PayFleet) -> None:
    assert (await p.card()).status_code == 201
    r = await p.c.f.rider(100)
    _, d = await p.c.delivered(r)  # not consumed yet
    [event] = await delivery_events(p.app, "DeliveryDelivered")
    env = to_envelope(event, "test")
    other = env.model_copy(update={"event_id": uuid.uuid4()})  # a second event for the same delivery
    await asyncio.gather(
        consumer(p.app).consume(env, record_of(event)),
        consumer(p.app).consume(env, record_of(event)),  # the same event twice (redelivery after a rebalance)
        consumer(p.app).consume(other, record_of(event)),
    )
    n = await db_val(
        p.app.db,
        "SELECT count(*) FROM rider_earnings_ledger WHERE delivery_id = $1::uuid AND kind = 'EARNING'",
        d["id"],
    )
    assert n == 1
    await pay_invariant(p.app)


async def test_two_reviewers_deducting_one_variance_at_once_deduct_it_once(p: PayFleet) -> None:
    assert (await p.card(base_paise=20_000)).status_code == 201
    r = await p.c.f.rider(100)
    await p.c.delivered(r)
    await consume_delivery_events(p.app)  # 20,000 earned: cap 10,000
    await p.c.open_shift(p.c.cashier)
    variance = (await p.short_settle(r, 6_000))["variance_id"]
    results = await asyncio.gather(
        p.resolve(p.c.manager, variance, "DEDUCT", 6_000, 6_000),
        p.resolve(p.manager2, variance, "DEDUCT", 6_000, 6_000),
        p.resolve(p.accountant, variance, "WAIVE", 6_000, 6_000),
    )
    codes = sorted(code_of(x) for x in results)
    assert codes.count("OK") == 1, [x.text for x in results]
    assert set(codes) <= {"OK", "RIDER_VARIANCE_CHANGED", "RIDER_VARIANCE_NOT_OPEN"}
    resolved = await db_val(
        p.app.db,
        "SELECT -sum(shortfall_paise) FROM rider_cash_ledger WHERE related_id = $1::uuid AND kind = 'RESOLUTION'",
        variance,
    )
    assert resolved == 6_000
    await pay_invariant(p.app)


async def test_a_deduct_racing_the_earnings_consumer_and_a_deposit_keeps_every_balance_exact(p: PayFleet) -> None:
    assert (await p.card(base_paise=10_000)).status_code == 201
    r = await p.c.f.rider(100, max_active=2)
    await p.c.delivered(r)
    await consume_delivery_events(p.app)
    await p.c.open_shift(p.c.cashier)
    await p.c.open_shift(p.c.cashier2)
    variance = (await p.short_settle(r, 3_000))["variance_id"]
    _, second = await p.c.delivered(r)  # its event is pending: the consumer runs inside the race
    held = second["cod_due_paise"]
    results = await asyncio.gather(
        p.resolve(p.c.manager, variance, "DEDUCT", 3_000, 3_000),
        consume_delivery_events(p.app),
        p.c.deposit(p.c.cashier2, r, held, held, "SETTLE"),
    )
    assert results[0].status_code == 200, results[0].text  # the cap (5,000 of 10,000) covers 3,000 either way
    assert results[2].status_code == 200, results[2].text
    bal = await p.c.balance(r)
    assert (bal["cash_in_hand_paise"], bal["shortfall_open_paise"]) == (0, 0)
    assert (await p.earnings(r))["earnings_balance_paise"] == 20_000 - 3_000
    await pay_invariant(p.app)


async def test_a_deposit_and_a_resolve_for_one_rider_at_once_never_deadlock(p: PayFleet) -> None:
    assert (await p.card(base_paise=10_000)).status_code == 201
    r = await p.c.f.rider(100, max_active=2)
    await p.c.delivered(r)
    await consume_delivery_events(p.app)
    await p.c.open_shift(p.c.cashier)
    await p.c.open_shift(p.c.cashier2)
    variance = (await p.short_settle(r, 2_000))["variance_id"]
    _, second = await p.c.delivered(r)
    held = second["cod_due_paise"]
    deposit = p.c.deposit(p.c.cashier2, r, held, held, "SETTLE")
    resolve = p.resolve(p.c.manager, variance, "DEDUCT", 2_000, 2_000)
    first, other = await asyncio.wait_for(asyncio.gather(deposit, resolve), timeout=30)  # a deadlock would hang
    assert first.status_code == 200, first.text
    assert other.status_code == 200, other.text
    await consume_delivery_events(p.app)  # the second delivery's earning
    bal = await p.c.balance(r)
    assert (bal["cash_in_hand_paise"], bal["shortfall_open_paise"]) == (0, 0)
    assert (await p.earnings(r))["earnings_balance_paise"] == 20_000 - 2_000
    await pay_invariant(p.app)


async def test_a_card_publish_racing_the_consumer_prices_a_waiting_delivery_exactly_once(p: PayFleet) -> None:
    r = await p.c.f.rider(100)
    _, d = await p.c.delivered(r)  # no card yet; its event is pending
    results = await asyncio.gather(
        consume_delivery_events(p.app),
        p.card(base_paise=4_000, effective_from="2020-01-01T00:00:00Z"),
    )
    assert results[1].status_code == 201, results[1].text
    n = await db_val(
        p.app.db,
        "SELECT count(*) FROM rider_earnings_ledger WHERE delivery_id = $1::uuid AND kind = 'EARNING'",
        d["id"],
    )
    assert n == 1
    assert await db_val(p.app.db, "SELECT count(*) FROM rider_earnings_pending") == 0
    assert (await p.earnings(r))["earnings_balance_paise"] == 4_000
    async with p.app.container.session_factory() as session, session.begin():
        assert await verify_rider_earnings(session, p.app.container.settings) == []
    await pay_invariant(p.app)


async def test_two_approvers_approving_one_adjustment_at_once_write_one_row(p: PayFleet) -> None:
    r = await p.c.f.rider(100)
    req = await p.request_adjustment(p.c.manager, r, "EARNINGS", 1_000)
    adj = req.json()["data"]
    results = await asyncio.gather(p.decide(p.manager2, adj), p.decide(p.accountant, adj))
    assert sorted(code_of(x) for x in results) in (["ADJUSTMENT_NOT_PENDING", "OK"], ["OK", "STALE_VERSION"])
    rows = await db_val(
        p.app.db, "SELECT count(*) FROM rider_earnings_ledger WHERE adjustment_id = $1::uuid", adj["id"]
    )
    assert rows == 1
    await pay_invariant(p.app)
