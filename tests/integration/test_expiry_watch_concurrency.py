"""
Concurrency of the 8c-2 jobs (ADR 0037) on Postgres, each run on its own engine (like the scheduler's):
  - SKIP LOCKED: a batch row held FOR UPDATE (as a deduction writing it would) does not stall the job: it finishes at
    once, skips that row (still NONE) and the next run alerts it;
  - deductions running during the job: no deadlock, no lost update, the books agree;
  - 20 concurrent runs (a zombie leader and friends): exactly one alert per (batch, stage);
  - 10 concurrent digests the same local day: exactly one LowStockDigest.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections import Counter
from datetime import timedelta
from typing import Any

import asyncpg
import pytest

from tests.conftest import DbApp, DbAppFactory
from tests.integration.cart_support import db_rows, db_val
from tests.integration.expiry_support import alerts, batch, digest, events, local_today, stage_of, watch
from tests.integration.inventory_support import adjust, books, call, item, outlet_inv
from tests.integration.kitchen_support import kitchen

pytestmark = pytest.mark.db
DEADLOCKS = "SELECT deadlocks FROM pg_stat_database WHERE datname = current_database()"


@pytest.fixture
async def japp(make_db_app: DbAppFactory) -> DbApp:
    return await make_db_app(RATE_LIMIT_AUTH=1000, RATE_LIMIT_ADMIN=10_000)


async def test_a_locked_batch_is_skipped_not_waited_for(japp: DbApp) -> None:
    k = await kitchen(japp, chefs=())
    root, outlet = k.shop.root, k.shop.outlet
    milk = await item(japp, root, "MILK", unit="ml")
    today = await local_today(japp, outlet)
    held = await batch(japp, root, outlet, milk, 100, today)
    free = await batch(japp, root, outlet, milk, 100, today + timedelta(days=1))
    conn = await asyncpg.connect(japp.db.app_url.replace("postgresql+asyncpg", "postgresql"))
    try:
        tx = conn.transaction()
        await tx.start()
        await conn.execute("SELECT 1 FROM inventory_batches WHERE id = $1 FOR UPDATE", uuid.UUID(held))
        started = time.monotonic()
        run = await watch(japp)
        assert time.monotonic() - started < 5  # never waited behind the lock
        assert run.soon == 1
        assert (await stage_of(japp, held), await stage_of(japp, free)) == ("NONE", "SOON")
        await tx.rollback()
    finally:
        await conn.close()
    assert (await watch(japp)).soon == 1  # the next run picks it up
    assert sorted(await alerts(japp)) == sorted([(free, "SOON"), (held, "SOON")])


async def test_deductions_during_the_job_no_deadlock_and_the_books_agree(japp: DbApp) -> None:
    k = await kitchen(japp, chefs=())
    root, outlet = k.shop.root, k.shop.outlet
    milk = await item(japp, root, "MILK", unit="ml")
    today = await local_today(japp, outlet)
    for n in range(12):
        await batch(japp, root, outlet, milk, 1000, today + timedelta(days=n % 3))
    before = await db_val(japp.db, DEADLOCKS)
    url = f"{outlet_inv(outlet)}/stock/{milk}/adjustments"
    takes = [japp.client.post(url, headers=root, json={"delta": -150, "reason": "concurrent take"}) for _ in range(16)]
    results: list[Any] = await asyncio.gather(*takes, *(watch(japp) for _ in range(4)))
    bad = [r.text for r in results[:16] if r.status_code != 200]
    assert not bad, bad
    assert await books(japp, outlet, milk) == {"on_hand": 12000 - 16 * 150, "reserved": 0}
    await db_val(japp.db, "SELECT pg_stat_clear_snapshot()")
    assert await db_val(japp.db, DEADLOCKS) == before
    await watch(japp)  # whatever a run skipped is caught now: every due batch alerted exactly once
    seen = Counter(await alerts(japp))
    assert set(seen.values()) == {1}
    left = await db_rows(
        japp.db, "SELECT id FROM inventory_batches WHERE item_id = $1 AND qty_remaining > 0", uuid.UUID(milk)
    )
    # every batch with stock left (all within the 2-day window) was alerted; one emptied after its alert may be too
    assert {str(r["id"]) for r in left} <= {b for b, _ in seen}


async def test_twenty_concurrent_runs_alert_each_batch_and_stage_once(japp: DbApp) -> None:
    k = await kitchen(japp, chefs=())
    root, outlet, other = k.shop.root, k.shop.outlet, k.shop.other_outlet
    milk = await item(japp, root, "MILK", unit="ml")
    today = await local_today(japp, outlet)
    for n in range(30):
        where = outlet if n % 2 else other
        await batch(japp, root, where, milk, 10 + n, today + timedelta(days=(n % 4) - 1))  # yesterday .. +2
    runs = await asyncio.gather(*(watch(japp, INVENTORY_JOB_BATCH=7) for _ in range(20)))
    seen = Counter(await alerts(japp))
    assert set(seen.values()) == {1}, seen  # never twice
    assert len(seen) == 30
    assert sum(r.soon + r.expired for r in runs) == 30
    assert Counter(stage for _, stage in seen) == {"EXPIRED": 8, "SOON": 22}
    assert (await watch(japp)).events == 0


async def test_ten_concurrent_digests_send_one(japp: DbApp) -> None:
    k = await kitchen(japp, chefs=())
    root, outlet = k.shop.root, k.shop.outlet
    rice = await item(japp, root, "RICE", rule="FIFO")
    await call(japp, "PUT", f"{outlet_inv(outlet)}/stock/{rice}/reorder-level", root, reorder_level=5000)
    await adjust(japp, root, outlet, rice, 1000)
    runs = await asyncio.gather(*(digest(japp, INVENTORY_DIGEST_LOCAL_HOUR=0) for _ in range(10)))
    assert sum(r.sent for r in runs) == 1, runs
    assert len([e for e in await events(japp, "LowStockDigest") if e["outlet_id"] == outlet]) == 1
