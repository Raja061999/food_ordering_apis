"""
The expiry watch (Phase 8c-2, ADR 0037) on Postgres:
  - stages: NONE -> SOON (within the warning window) -> EXPIRED (past the use-by date, outlet-local), one alert each;
    a run that missed SOON jumps straight to EXPIRED; a rerun emits nothing; a batch consumed to 0 is never alerted;
  - a change of expires_on resets the stage (trigger) and re-alerts; the stage never moves back otherwise;
  - a batch created by a transfer starts at NONE at the destination;
  - outlet-local dates: two outlets whose local dates differ right now get different stages at the same instant;
  - the item's own warning window overrides the global one;
  - events: per outlet, no PII, an unknown cost is value null (never 0), at most MAX_EXPIRY_ENTRIES entries plus
    total_count / truncated.
"""

from __future__ import annotations

import uuid
from datetime import timedelta

import asyncpg
import pytest

from app.modules.inventory import expiry_watch
from tests.conftest import DbApp, DbAppFactory
from tests.integration.cart_support import db_val
from tests.integration.expiry_support import alerts, batch, events, local_today, set_timezone, stage_of, watch
from tests.integration.inventory_support import INV, adjust, call, item
from tests.integration.kitchen_support import kitchen
from tests.integration.purchasing_support import soon
from tests.integration.stock_moves_support import moves

pytestmark = pytest.mark.db


@pytest.fixture
async def iapp(make_db_app: DbAppFactory) -> DbApp:
    return await make_db_app(RATE_LIMIT_AUTH=1000, RATE_LIMIT_ADMIN=10_000)


async def test_soon_then_expired_once_each_and_a_rerun_emits_nothing(iapp: DbApp) -> None:
    k = await kitchen(iapp, chefs=())
    root, outlet = k.shop.root, k.shop.outlet
    milk = await item(iapp, root, "MILK", unit="ml")
    await set_timezone(iapp, outlet, "Pacific/Pago_Pago")  # UTC-11: moving the outlet to UTC+14 is "tomorrow"
    today = await local_today(iapp, outlet)
    due = await batch(iapp, root, outlet, milk, 1000, today)  # last usable day: SOON
    later = await batch(iapp, root, outlet, milk, 1000, today + timedelta(days=30))  # outside the window

    first = await watch(iapp)
    assert (first.soon, first.expired, first.events) == (1, 0, 1)
    assert await alerts(iapp) == [(due, "SOON")]
    assert (await stage_of(iapp, due), await stage_of(iapp, later)) == ("SOON", "NONE")
    assert (await watch(iapp)).events == 0  # a rerun the same day: nothing new
    assert len(await alerts(iapp)) == 1

    await set_timezone(iapp, outlet, "Pacific/Kiritimati")  # the outlet's local date moves on a day
    second = await watch(iapp)
    assert (second.soon, second.expired, second.backlog) == (0, 1, 0)
    assert await alerts(iapp) == [(due, "SOON"), (due, "EXPIRED")]
    assert (await watch(iapp)).events == 0
    ev = (await events(iapp, "BatchesExpiring"))[-1]
    assert ev["_key"] == outlet and ev["outlet_id"] == outlet and ev["stage"] == "EXPIRED"
    assert ev["local_date"] == (await local_today(iapp, outlet)).isoformat()
    entry = ev["entries"][0]
    assert set(entry) == {"batch_id", "item_id", "code", "name", "unit", "expires_on", "qty_remaining", "value_paise"}
    assert entry["value_paise"] is None  # an adjustment's batch has no cost: null, not 0


async def test_a_missed_soon_jumps_to_expired_and_an_empty_batch_is_never_alerted(iapp: DbApp) -> None:
    k = await kitchen(iapp, chefs=())
    root, outlet = k.shop.root, k.shop.outlet
    milk = await item(iapp, root, "MILK", unit="ml")
    today = await local_today(iapp, outlet)
    gone = await batch(iapp, root, outlet, milk, 300, today - timedelta(days=3))  # expired before any run
    used = await batch(iapp, root, outlet, milk, 200, today - timedelta(days=4))
    await adjust(iapp, root, outlet, milk, -200)  # FEFO adjust down: the oldest expiry (`used`) emptied
    assert await db_val(iapp.db, "SELECT qty_remaining FROM inventory_batches WHERE id = $1", uuid.UUID(used)) == 0
    run = await watch(iapp)
    assert (run.soon, run.expired) == (0, 1)
    assert await alerts(iapp) == [(gone, "EXPIRED")]  # straight to EXPIRED: no SOON first
    assert await stage_of(iapp, used) == "NONE"


async def test_editing_expires_on_resets_the_stage_and_the_stage_never_moves_back(iapp: DbApp) -> None:
    k = await kitchen(iapp, chefs=())
    root, outlet = k.shop.root, k.shop.outlet
    milk = await item(iapp, root, "MILK", unit="ml")
    today = await local_today(iapp, outlet)
    b = await batch(iapp, root, outlet, milk, 500, today + timedelta(days=1))
    await watch(iapp)
    assert await stage_of(iapp, b) == "SOON"
    with pytest.raises(asyncpg.CheckViolationError, match="only moves forward"):
        await db_val(iapp.db, "UPDATE inventory_batches SET expiry_alert_stage = 'NONE' WHERE id = $1", uuid.UUID(b))
    # an ops correction of the use-by date (no API path edits it): the stage resets and the batch is alerted afresh
    await db_val(iapp.db, "UPDATE inventory_batches SET expires_on = $2 WHERE id = $1", uuid.UUID(b), today)
    assert await stage_of(iapp, b) == "NONE"
    await watch(iapp)
    assert await alerts(iapp) == [(b, "SOON"), (b, "SOON")]


async def test_a_transferred_batch_starts_at_none_at_the_destination(iapp: DbApp) -> None:
    m = await moves(iapp)
    soonish = soon(1)
    src = await m.grn(m.b.chicken, 2000, 50000, soonish)
    await watch(iapp)
    assert await stage_of(iapp, src) == "SOON"
    t = await m.sent((m.b.chicken, 500))
    await m.receive(t)
    dest = str(
        await db_val(
            iapp.db,
            "SELECT id FROM inventory_batches WHERE outlet_id = $1 AND source = 'TRANSFER_IN'",
            uuid.UUID(m.other),
        )
    )
    assert await stage_of(iapp, dest) == "NONE"
    await watch(iapp)
    assert await alerts(iapp) == [(src, "SOON"), (dest, "SOON")]
    ev = (await events(iapp, "BatchesExpiring"))[-1]
    assert ev["outlet_id"] == m.other
    assert ev["entries"][0]["value_paise"] == 12500  # 500 of 2000 g that cost Rs 500: a real cost is carried


async def test_two_outlets_whose_local_dates_differ_get_different_stages_at_the_same_instant(iapp: DbApp) -> None:
    k = await kitchen(iapp, chefs=())
    root, ahead, behind = k.shop.root, k.shop.outlet, k.shop.other_outlet
    await set_timezone(iapp, ahead, "Pacific/Kiritimati")  # UTC+14
    await set_timezone(iapp, behind, "Pacific/Pago_Pago")  # UTC-11
    milk = await item(iapp, root, "MILK", unit="ml")
    day = await local_today(iapp, behind)  # Pago Pago's today = yesterday (or earlier) in Kiritimati
    a = await batch(iapp, root, ahead, milk, 100, day)
    b = await batch(iapp, root, behind, milk, 100, day)
    await watch(iapp)
    assert (await stage_of(iapp, a), await stage_of(iapp, b)) == ("EXPIRED", "SOON")


async def test_the_items_own_warning_window_wins_and_events_are_capped(
    iapp: DbApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    k = await kitchen(iapp, chefs=())
    root, outlet = k.shop.root, k.shop.outlet
    rice, curry = await item(iapp, root, "RICE", rule="FIFO"), await item(iapp, root, "CURRY")
    await call(iapp, "PATCH", f"{INV}/items/{rice}", root, expiry_warn_days=10)
    await call(iapp, "PATCH", f"{INV}/items/{curry}", root, expiry_warn_days=0)  # only on its last day
    today = await local_today(iapp, outlet)
    r = await batch(iapp, root, outlet, rice, 5000, today + timedelta(days=7))  # within rice's 10 days
    c = await batch(iapp, root, outlet, curry, 500, today + timedelta(days=1))  # outside curry's 0 days
    c_last = await batch(iapp, root, outlet, curry, 500, today)
    await watch(iapp)
    assert {s for s in await alerts(iapp)} == {(r, "SOON"), (c_last, "SOON")}
    assert await stage_of(iapp, c) == "NONE"

    monkeypatch.setattr(expiry_watch, "MAX_EXPIRY_ENTRIES", 2)
    for n in range(3):
        await batch(iapp, root, outlet, rice, 100 + n, today - timedelta(days=1))
    run = await watch(iapp)
    assert run.expired == 3
    ev = (await events(iapp, "BatchesExpiring"))[-1]
    assert (len(ev["entries"]), ev["total_count"], ev["truncated"]) == (2, 3, True)
