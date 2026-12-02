"""
The valuation report (Phase 8c-2, ADR 0037) on Postgres, through the API:
  - BATCH_COST: each batch valued once (half up), items = the sum of their batches, totals = the sum of the items
    over the FULL set (not the page); expired quantity and value reported separately; uncosted quantity apart;
  - unbatched_qty (on_hand - batches) detects injected drift, as do verify_inventory and the inventory.verify gauge;
  - inventory:valuation_read: inventory:read alone gets 403 on the report and null batch costs on the stock read;
    the head-office summary lists only the outlets the caller holds it for (another outlet is absent, not an error);
  - the SQL batch value equals inventory.valuation.batch_value on random inputs (one rounding rule everywhere);
  - keyset paging (`after`) and Cache-Control: no-store.
"""

from __future__ import annotations

import random
import uuid
from datetime import timedelta
from typing import Any

import pytest

from app.core.metrics import INVENTORY_UNBATCHED_DRIFT
from app.modules.inventory.valuation import batch_value
from app.modules.inventory.valuation_report import BATCH_VALUE_SQL
from app.modules.inventory.verification import verify_inventory
from app.scheduler.jobs import JobContext
from app.scheduler.registry import job_named
from tests.conftest import DbApp, DbAppFactory
from tests.integration.cart_support import db_rows, db_val
from tests.integration.expiry_support import job_factory, local_today
from tests.integration.inventory_support import INV, adjust, call, outlet_inv
from tests.integration.kitchen_support import staff
from tests.integration.purchasing_support import soon
from tests.integration.stock_moves_support import Moves, moves

pytestmark = pytest.mark.db


@pytest.fixture
async def vapp(make_db_app: DbAppFactory) -> DbApp:
    return await make_db_app(RATE_LIMIT_AUTH=1000, RATE_LIMIT_ADMIN=10_000)


def by_code(report: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {i["code"]: i for i in report["items"]}


async def stocked(app: DbApp) -> tuple[Moves, dict[str, str]]:
    """Chicken: two costed GRN batches (one taken from, one made expired) + an expired uncosted one; rice: opening."""
    m = await moves(app)
    root, a, chicken, rice = m.b.root, m.a, m.b.chicken, m.b.rice
    await m.grn(chicken, 2000, 50000, soon(5))  # Rs 500 for 2 kg
    stale = await m.grn(chicken, 1000, 33333, soon(1))  # Rs 333.33 for 1 kg ...
    yesterday = await local_today(app, a) - timedelta(days=1)
    await db_val(app.db, "UPDATE inventory_batches SET expires_on = $2 WHERE id = $1", uuid.UUID(stale), yesterday)
    await adjust(app, root, a, chicken, 250, expires_on=yesterday)  # expired, cost unknown
    await adjust(app, root, a, chicken, -333)  # FEFO: from the expired ones first (by rule: what is binned)
    await adjust(app, root, a, rice, 7000)  # opening stock: no cost
    return m, {"chicken": chicken, "rice": rice, "stale": stale}


async def report(app: DbApp, outlet: str, headers: dict[str, str], **query: Any) -> dict[str, Any]:
    resp = await app.client.get(f"{outlet_inv(outlet)}/valuation", headers=headers, params=query)
    assert resp.status_code == 200, resp.text
    assert resp.headers["Cache-Control"] == "no-store"
    data: dict[str, Any] = resp.json()["data"]
    return data


async def test_items_are_the_sum_of_their_batches_and_totals_the_sum_of_items(vapp: DbApp) -> None:
    m, ids = await stocked(vapp)
    r = await report(vapp, m.a, m.b.root)
    chicken, rice = by_code(r)[await _code(vapp, ids["chicken"])], by_code(r)[await _code(vapp, ids["rice"])]
    batches = await db_rows(
        vapp.db,
        "SELECT qty_remaining, qty_received, cost_paise, inventory_batch_expired(expires_on, outlet_id) AS expired"
        " FROM inventory_batches WHERE outlet_id = $1 AND item_id = $2 AND qty_remaining > 0",
        uuid.UUID(m.a),
        uuid.UUID(ids["chicken"]),
    )

    def total(expired: bool) -> int:
        return sum(
            batch_value(b["qty_remaining"], b["qty_received"], b["cost_paise"]) or 0
            for b in batches
            if b["expired"] is expired
        )

    assert chicken["usable_value_paise"] == total(False) == 50000  # the 2 kg batch, untouched
    assert chicken["expired_value_paise"] == total(True) > 0  # the expired costed kilo, after the FEFO take
    assert (chicken["usable_costed_qty"], chicken["uncosted_qty"]) == (2000, 0)
    assert chicken["expired_qty"] == 3250 - 333 - 2000
    assert chicken["on_hand_qty"] == 2000 + chicken["expired_qty"]
    assert (rice["uncosted_qty"], rice["usable_value_paise"], rice["costing_method"]) == (7000, 0, "BATCH_COST")
    assert all(i["unbatched_qty"] == 0 for i in r["items"])
    t = r["totals"]
    assert t["usable_value_paise"] == sum(i["usable_value_paise"] for i in r["items"])
    assert t["expired_value_paise"] == sum(i["expired_value_paise"] for i in r["items"])
    assert (t["items"], t["items_with_uncosted"], t["items_with_expired"], t["items_unbatched"]) == (2, 2, 1, 0)

    # keyset: one item per page, the totals still cover everything
    first = await report(vapp, m.a, m.b.root, limit=1)
    second = await report(vapp, m.a, m.b.root, limit=1, after=first["next_after"])
    assert len(first["items"]) == len(second["items"]) == 1 and second["next_after"] is None
    assert first["totals"] == second["totals"] == t
    assert {first["items"][0]["code"], second["items"][0]["code"]} == set(by_code(r))


async def test_injected_drift_shows_in_the_report_the_verify_script_and_the_gauge(vapp: DbApp) -> None:
    m, ids = await stocked(vapp)
    async with job_factory(vapp) as (factory, _), factory() as session:
        assert await verify_inventory(session) == []
    await db_val(
        vapp.db,
        "UPDATE inventory_stock SET on_hand = on_hand + 7 WHERE outlet_id = $1 AND item_id = $2",
        uuid.UUID(m.a),
        uuid.UUID(ids["rice"]),
    )
    r = await report(vapp, m.a, m.b.root)
    assert [i["unbatched_qty"] for i in r["items"] if i["item_id"] == ids["rice"]] == [7]
    assert r["totals"]["items_unbatched"] == 1
    async with job_factory(vapp) as (factory, settings):
        async with factory() as session:
            problems = await verify_inventory(session)
        assert [(p.check, p.ref) for p in problems] == [("unbatched", f"{m.a}/{ids['rice']}")]
        await job_named(settings, "inventory.verify").run(JobContext(settings=settings, session_factory=factory))
    assert INVENTORY_UNBATCHED_DRIFT._value.get() == 1


async def test_the_permission_gates_the_report_the_batch_costs_and_scopes_head_office(vapp: DbApp) -> None:
    m, ids = await stocked(vapp)
    await adjust(vapp, m.b.root, m.other, ids["rice"], 500)
    kitchen = m.a_kitchen  # KITCHEN_MANAGER: inventory:read, not inventory:valuation_read
    denied = await vapp.client.get(f"{outlet_inv(m.a)}/valuation", headers=kitchen.headers)
    assert denied.status_code == 403
    seen = await call(vapp, "GET", f"{outlet_inv(m.a)}/stock/{ids['chicken']}", kitchen.headers)
    assert {(b["cost_paise"], b["value_paise"]) for b in seen["batches"]} == {(None, None)}
    shown = await call(vapp, "GET", f"{outlet_inv(m.a)}/stock/{ids['chicken']}", m.b.buyer.headers)
    assert any(b["cost_paise"] for b in shown["batches"])  # INVENTORY_MANAGER holds the valuation permission

    manager_a = await staff(vapp, "OUTLET_MANAGER", m.a)
    accountant = await staff(vapp, "ACCOUNTANT", None)
    assert (await vapp.client.get(f"{outlet_inv(m.other)}/valuation", headers=manager_a.headers)).status_code == 403
    mine = await call(vapp, "GET", f"{INV}/valuation", manager_a.headers)
    assert [o["outlet_id"] for o in mine] == [m.a]  # outlet B is simply absent
    everyone = await call(vapp, "GET", f"{INV}/valuation", accountant.headers)
    assert {o["outlet_id"] for o in everyone} >= {m.a, m.other}
    a_total = (await report(vapp, m.a, accountant.headers))["totals"]
    a_row = next(o for o in everyone if o["outlet_id"] == m.a)
    assert (a_row["usable_value_paise"], a_row["expired_value_paise"]) == (
        a_total["usable_value_paise"],
        a_total["expired_value_paise"],
    )
    paged = await vapp.client.get(f"{INV}/valuation", headers=accountant.headers, params={"limit": 1})
    assert paged.headers["Cache-Control"] == "no-store" and paged.json()["meta"]["next_after"]


async def test_the_sql_batch_value_is_batch_value(vapp: DbApp) -> None:
    rng = random.Random(82)  # noqa: S311 - reproducible test data, not security
    triples = []
    for _ in range(3000):
        received = rng.randint(1, 10_000_000)
        triples.append((rng.randint(0, received), received, rng.randint(0, 10_000_000_000)))
    triples += [(1, 3, 1), (2, 3, 1), (1, 2, 1), (0, 5, 99), (7, 7, 12345)]
    sql = BATCH_VALUE_SQL.replace("b.", "")
    rows = await db_rows(
        vapp.db,
        f"SELECT {sql} AS v FROM unnest($1::int[], $2::int[], $3::bigint[])"  # noqa: S608 - fixed SQL
        " AS b(qty_remaining, qty_received, cost_paise) ",
        [t[0] for t in triples],
        [t[1] for t in triples],
        [t[2] for t in triples],
    )
    assert [r["v"] for r in rows] == [batch_value(*t) for t in triples]


async def _code(app: DbApp, item_id: str) -> str:
    code: str = await db_val(app.db, "SELECT code FROM inventory_items WHERE id = $1", uuid.UUID(item_id))
    return code
