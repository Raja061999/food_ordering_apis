"""
Par level and the morning low-stock digest (Phase 8c-2, ADR 0037) on Postgres, through the API:
  - the par level: set / kept / cleared with the reorder level; below it -> 422 PAR_BELOW_REORDER (and raising the
    reorder level above an existing par too); the CHECK backs it in the database; a stale version -> 409;
  - suggestions: target = par (PAR) or 2 x reorder (HEURISTIC); usable stock only (expired is not available); an
    item whose target is covered by what is on order is not suggested (two suggestions in a row never double-order);
  - the digest: one per outlet-local day at/after INVENTORY_DIGEST_LOCAL_HOUR, the SAME rows as the suggestions
    route (parity), with expired_qty; nothing low -> a run row and no event; a rerun the same day -> nothing; its
    dedupe rows are pruned by the retention framework.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg
import pytest

from app.common.ids import uuid7_floor
from app.retention.policies import policies
from app.retention.pruner import prune
from app.scheduler.jobs import JobContext
from tests.conftest import DbApp, DbAppFactory
from tests.integration.cart_support import db_rows, db_val
from tests.integration.expiry_support import digest, events, job_factory, local_today
from tests.integration.inventory_support import adjust, call, outlet_inv
from tests.integration.purchasing_support import Buying, buying, supplies

pytestmark = pytest.mark.db


@pytest.fixture
async def papp(make_db_app: DbAppFactory) -> DbApp:
    return await make_db_app(RATE_LIMIT_AUTH=1000, RATE_LIMIT_ADMIN=10_000)


async def levels(b: Buying, item_id: str, expect: int = 200, **body: Any) -> Any:
    url = f"{outlet_inv(b.outlet)}/stock/{item_id}/reorder-level"
    return await call(b.app, "PUT", url, b.root, expect, **body)


async def suggested(b: Buying) -> dict[str, dict[str, Any]]:
    rows = await call(b.app, "GET", f"{outlet_inv(b.outlet)}/reorder-suggestions", b.buyer.headers)
    return {s["item_id"]: s for s in rows}


# ================================================================ par level
async def test_par_level_rules_422_the_check_and_a_stale_version(papp: DbApp) -> None:
    b = await buying(papp)
    s = await levels(b, b.rice, reorder_level=5000, par_level=12000)
    assert (s["reorder_level"], s["par_level"]) == (5000, 12000)
    s = await levels(b, b.rice, reorder_level=6000)  # par omitted: kept
    assert s["par_level"] == 12000
    assert (await levels(b, b.rice, 422, reorder_level=7000, par_level=6999))["code"] == "PAR_BELOW_REORDER"
    assert (await levels(b, b.rice, 422, reorder_level=13000))["code"] == "PAR_BELOW_REORDER"  # above the kept par
    stale = await levels(b, b.rice, 409, reorder_level=6000, expected_version=s["version"] - 1)
    assert stale["code"] == "STALE_VERSION"
    s = await levels(b, b.rice, reorder_level=13000, par_level=None)  # cleared, then the level may rise
    assert (s["reorder_level"], s["par_level"]) == (13000, None)
    with pytest.raises(asyncpg.CheckViolationError, match="ck_inventory_stock_par_level"):
        await db_val(
            papp.db, "UPDATE inventory_stock SET par_level = 1 WHERE item_id = $1", uuid.UUID(b.rice)
        )  # the database refuses what the API refuses


async def test_suggestions_par_or_heuristic_usable_only_and_covered_items_are_not_suggested(papp: DbApp) -> None:
    b = await buying(papp)
    await supplies(papp, b.root, b.supplier, b.rice, 5000, price=30000, preferred=True)
    await levels(b, b.rice, reorder_level=5000, par_level=20000)
    await levels(b, b.chicken, reorder_level=2000)  # no par: 2 x 2000
    yesterday = await local_today(papp, b.outlet) - timedelta(days=1)
    await adjust(papp, b.root, b.outlet, b.chicken, 3000, expires_on=yesterday)  # on hand, but expired
    s = await suggested(b)
    rice, chicken = s[b.rice], s[b.chicken]
    assert (rice["target"], rice["target_source"], rice["need"], rice["packs"]) == (20000, "PAR", 20000, 4)
    assert (chicken["target"], chicken["target_source"], chicken["expired_qty"]) == (4000, "HEURISTIC", 3000)
    assert (chicken["available"], chicken["need"]) == (0, 4000)  # expired stock is not available
    await b.approved((b.rice, 4, 5000, 30000))  # the suggestion ordered
    assert b.rice not in await suggested(b)  # covered by what is on order: not suggested twice


# ================================================================ the digest
async def test_one_digest_per_local_day_same_rows_as_the_route(papp: DbApp) -> None:
    b = await buying(papp)
    await levels(b, b.rice, reorder_level=5000, par_level=8000)
    await levels(b, b.chicken, reorder_level=2000)
    yesterday = await local_today(papp, b.outlet) - timedelta(days=1)
    await adjust(papp, b.root, b.outlet, b.chicken, 1500, expires_on=yesterday)
    not_yet = await digest(papp, INVENTORY_DIGEST_LOCAL_HOUR=23) if await _local_hour(papp, b.outlet) < 23 else None
    if not_yet is not None:
        assert (not_yet.sent, not_yet.empty) == (0, 0)  # before the outlet's digest hour: nothing, no run row
    run = await digest(papp, INVENTORY_DIGEST_LOCAL_HOUR=0)
    assert run.sent == 1, run
    assert (await digest(papp, INVENTORY_DIGEST_LOCAL_HOUR=0)).sent == 0  # the same local day: nothing again
    sent = await events(papp, "LowStockDigest")
    mine = [e for e in sent if e["outlet_id"] == b.outlet]
    assert len(mine) == 1 and mine[0]["_key"] == b.outlet
    ev = mine[0]
    assert (ev["total_count"], ev["truncated"], ev["local_date"]) == (2, False, (yesterday + timedelta(1)).isoformat())
    route = await suggested(b)
    for e in ev["entries"]:  # parity: the digest IS the suggestion function
        r = route[e["item_id"]]
        assert (e["need"], e["target"], e["target_source"], e["available"], e["expired_qty"], e["on_order"]) == (
            r["need"],
            r["target"],
            r["target_source"],
            r["available"],
            r["expired_qty"],
            r["on_order"],
        )
    assert {e["item_id"]: e["expired_qty"] for e in ev["entries"]} == {b.rice: 0, b.chicken: 1500}


async def test_nothing_low_no_event_and_the_dedupe_rows_are_pruned(papp: DbApp) -> None:
    b = await buying(papp)
    run = await digest(papp, INVENTORY_DIGEST_LOCAL_HOUR=0)
    assert run.sent == 0 and run.empty >= 1
    assert await events(papp, "LowStockDigest") == []
    rows = await db_rows(
        papp.db, "SELECT outlet_id, items FROM inventory_digest_runs WHERE outlet_id = $1", uuid.UUID(b.outlet)
    )
    assert [r["items"] for r in rows] == [0]
    # a run row from 40 days ago (its UUIDv7 id from then too: retention walks the PK's time order)
    old = datetime.now(UTC) - timedelta(days=40)
    await db_val(
        papp.db,
        "INSERT INTO inventory_digest_runs (id, outlet_id, local_date, kind, items, created_at)"
        " VALUES ($1, $2, $3, 'LOW_STOCK', 4, $4)",
        uuid7_floor(int(old.timestamp() * 1000)),
        uuid.UUID(b.outlet),
        old.date(),
        old,
    )
    policy = next(p for p in policies() if p.table == "inventory_digest_runs")
    async with job_factory(papp) as (factory, settings):
        await prune(policy, JobContext(settings=settings, session_factory=factory))
    left = await db_rows(papp.db, "SELECT items FROM inventory_digest_runs WHERE outlet_id = $1", uuid.UUID(b.outlet))
    assert [r["items"] for r in left] == [0]  # the old one pruned, today's kept


async def _local_hour(app: DbApp, outlet: str) -> int:
    hour: float = await db_val(
        app.db,
        "SELECT extract(hour FROM now() AT TIME ZONE o.timezone) FROM outlets o WHERE o.id = $1",
        uuid.UUID(outlet),
    )
    return int(hour)
