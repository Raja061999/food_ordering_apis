"""
Rider COD cash under concurrency (Phase 9c-1, ADR 0043). Every test ends with THE invariant (rider_cash_support):
stored balances = the ledger's sums, nothing negative, every deposit has exactly its drawer movement, no HELD
collection at a zero balance.
  - two deposits and a delivery for ONE rider at once: they serialise on the rider row; a deposit that saw an old
    balance gets 409 RIDER_CASH_BALANCE_CHANGED, never a wrong ledger;
  - twenty taps with the SAME Idempotency-Key at once: ONE deposit, one drawer movement, one key row, twenty
    identical answers;
  - concurrent assigns of COD deliveries to one rider near the cash limit: the exposure never passes the limit;
  - a SIGKILLed process mid-deposit (before / after COMMIT): ledger rows, balance, drawer movement, key and events are
    all-or-nothing, and a retry with the same key applies it exactly once.
"""

from __future__ import annotations

import asyncio
import json
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from tests.conftest import DbApp, DbAppFactory
from tests.integration.cart_support import db_rows, db_val
from tests.integration.rider_cash_support import CashFleet, cash_fleet, cash_invariant, new_key

pytestmark = pytest.mark.db


@pytest.fixture
async def c(make_db_app: DbAppFactory) -> CashFleet:
    app: DbApp = await make_db_app(
        RATE_LIMIT_AUTH=1000, RATE_LIMIT_ADMIN=100_000, RATE_LIMIT_DEFAULT=100_000, RATE_LIMIT_USER=100_000
    )
    return await cash_fleet(app)


def code_of(resp: Any) -> str:
    return "OK" if resp.status_code == 200 else str(resp.json()["errors"][0]["code"])


async def test_two_deposits_and_a_delivery_for_one_rider_at_once_keep_the_ledger_exact(c: CashFleet) -> None:
    r = await c.f.rider(100, max_active=2)
    _, first = await c.delivered(r)
    held = first["cod_due_paise"]
    # a second COD delivery picked up, ready to be delivered in the race
    p = await c.f.order()
    await c.f.dispatch()
    d = await c.f.accept_next(r)
    await c.f.status(p.order_id, "READY")
    assert (await c.f.act(r, f"/deliveries/{d['id']}/pickup")).status_code == 200
    code = await c.f.customer_code(p)
    await c.open_shift(c.cashier)
    await c.open_shift(c.cashier2)
    results = await asyncio.gather(
        c.deposit(c.cashier, r, held // 2, held, "PARTIAL"),
        c.deposit(c.cashier2, r, held // 3, held, "PARTIAL"),
        c.f.act(r, f"/deliveries/{d['id']}/deliver", code=code),
    )
    deposits = sorted(code_of(x) for x in results[:2])
    assert results[2].status_code == 200, results[2].text  # the delivery never fails because of a deposit
    # at most one deposit saw the balance it expected; any other saw it change (another deposit or the delivery)
    assert deposits.count("OK") <= 1 and set(deposits) <= {"OK", "RIDER_CASH_BALANCE_CHANGED"}
    await cash_invariant(c.app)
    assert await db_val(c.app.db, "SELECT count(*) FROM rider_cash_ledger WHERE kind = 'COLLECTION'") == 2


async def test_twenty_taps_with_one_key_make_one_deposit_and_twenty_identical_answers(c: CashFleet) -> None:
    r = await c.f.rider(100)
    _, d = await c.delivered(r)
    held = d["cod_due_paise"]
    await c.open_shift(c.cashier)
    key = new_key()
    answers = await asyncio.gather(*(c.deposit(c.cashier, r, held, held, key=key) for _ in range(20)))
    assert [a.status_code for a in answers] == [200] * 20, [a.text for a in answers if a.status_code != 200]
    assert len({json.dumps(a.json()["data"], sort_keys=True) for a in answers}) == 1
    assert await db_val(c.app.db, "SELECT count(*) FROM rider_cash_ledger WHERE kind = 'DEPOSIT'") == 1
    assert await db_val(c.app.db, "SELECT count(*) FROM pos_cash_movements WHERE kind = 'RIDER_CASH_DEPOSIT'") == 1
    assert await db_val(c.app.db, "SELECT count(*) FROM idempotency_keys WHERE scope = 'rider_cash'") == 1
    assert await db_val(c.app.db, "SELECT count(*) FROM audit_logs WHERE action = 'rider_cash.deposit'") == 1
    # the same key with another body: 409 IDEMPOTENCY_KEY_REUSED, not a second deposit
    other = await c.deposit(c.cashier, r, held + 1, held, key=key)
    assert other.status_code == 409 and code_of(other) == "IDEMPOTENCY_KEY_REUSED"
    await cash_invariant(c.app)


async def test_concurrent_assigns_near_the_cash_limit_never_pass_it(c: CashFleet) -> None:
    c.app.container.settings.DELIVERY_ASSIGN_STRATEGY = "MANUAL"
    r = await c.f.rider(100, max_active=3)
    orders = [await c.f.order() for _ in range(3)]
    deliveries = [await c.f.delivery_of(p.order_id) for p in orders]
    cod = deliveries[0]["cod_due_paise"]
    limit = 2 * cod  # one COD in flight is fine (cod < limit), a second reaches the limit (2 cod >= limit)
    c.app.container.settings.RIDER_COD_CASH_LIMIT_PAISE = limit
    results = await asyncio.gather(
        *(
            c.app.client.post(
                c.url(f"/deliveries/{d['id']}/assign"), headers=c.f.dispatcher.headers, json={"rider_id": r.id}
            )
            for d in deliveries
        )
    )
    assert sorted(code_of(x) for x in results) == ["OK", "RIDER_CASH_LIMIT", "RIDER_CASH_LIMIT"]
    exposure = await db_val(
        c.app.db,
        "SELECT r.cash_in_hand_paise + coalesce((SELECT sum(cod_due_paise) FROM deliveries d WHERE d.rider_id = r.id"
        " AND d.status IN ('ACCEPTED', 'PICKED_UP')), 0) FROM riders r WHERE r.id = $1::uuid",
        r.id,
    )
    assert exposure < limit
    await cash_invariant(c.app)


async def state(app: DbApp, rider_id: str) -> dict[str, Any]:
    rider = (await db_rows(app.db, "SELECT cash_in_hand_paise, version FROM riders WHERE id = $1::uuid", rider_id))[0]
    return {
        "rider": tuple(rider.values()),
        "ledger": await db_val(app.db, "SELECT count(*) FROM rider_cash_ledger WHERE kind <> 'COLLECTION'"),
        "settled": await db_val(app.db, "SELECT count(*) FROM rider_cash_ledger WHERE settlement_state = 'DEPOSITED'"),
        "drawer": await db_val(app.db, "SELECT count(*) FROM pos_cash_movements"),
        "keys": await db_val(app.db, "SELECT count(*) FROM idempotency_keys WHERE scope = 'rider_cash'"),
        "events": await db_val(app.db, "SELECT count(*) FROM outbox_events WHERE aggregate_type = 'rider'"),
    }


@pytest.mark.parametrize("mode", ["before", "after"])
async def test_sigkill_mid_deposit_is_all_or_nothing(c: CashFleet, tmp_path: Path, mode: str) -> None:
    r = await c.f.rider(100)
    _, d = await c.delivered(r)
    held = d["cod_due_paise"]
    await c.open_shift(c.cashier)
    old = await state(c.app, r.id)
    idem = new_key()
    request = tmp_path / "request.json"
    request.write_text(
        json.dumps(
            {
                "cashier_id": str(c.cashier.admin_id),
                "outlet_id": c.f.outlet,
                "rider_id": r.id,
                "key": idem,
                "counted": held - 100,
                "expected": held,
                "mode": "SETTLE",
                "reason": "COUNTING_ERROR",
            }
        )
    )
    marker = tmp_path / "marker"
    worker = subprocess.Popen(  # noqa: S603, ASYNC220 - a REAL process we can SIGKILL; fixed argv
        [
            sys.executable,
            "-m",
            "tests.integration.deposit_crash_worker",
            c.app.db.app_url,
            str(request),
            str(marker),
            mode,
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 30
        while not marker.exists():
            assert worker.poll() is None, "the worker exited before reaching the kill point"
            assert time.monotonic() < deadline, "the worker never reached the kill point"
            await asyncio.sleep(0.05)
        assert marker.read_text() == mode
        worker.send_signal(signal.SIGKILL)  # kill -9: no rollback, no cleanup, the connection just drops
        assert worker.wait(timeout=10) == -signal.SIGKILL
    finally:
        if worker.poll() is None:
            worker.kill()
    await asyncio.sleep(0.2)  # Postgres notices the dropped connection and rolls its transaction back
    after = await state(c.app, r.id)
    if mode == "before":
        assert after == old  # NOTHING of the deposit: ledger rows, settled collections, drawer, balance, key, events
        retry = await c.deposit(c.cashier, r, held - 100, held, key=idem, reason="COUNTING_ERROR")
        assert retry.status_code == 200, retry.text
        after = await state(c.app, r.id)
    # ALL of it, once: DEPOSIT + VARIANCE, the collection settled, one drawer movement, one key, two events
    assert after["rider"][0] == 0 and after["ledger"] == 2 and after["settled"] == 1
    assert after["drawer"] == 1 and after["keys"] == 1 and after["events"] == 2
    await cash_invariant(c.app)
