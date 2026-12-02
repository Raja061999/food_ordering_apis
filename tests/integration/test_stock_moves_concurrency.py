"""
Wastage / transfer concurrency (Phase 8b-2) on Postgres, each request its own pooled connection:
  - wastage racing 15 checkouts on the same ingredient: nothing held is ever thrown away, nothing goes negative (the
    stock row lock: free stock read under it), no deadlock, the books agree;
  - dispatches racing checkouts at the source: the same guarantees for stock leaving the outlet;
  - receive racing cancel on one transfer, five times: exactly one wins (the transfer row lock first), the loser 409;
  - the same dispatch Idempotency-Key six times at once: ONE transfer, five replays, one audit row;
  - two transfers received at once into the same (new) destination stock row: none lost, value conserved.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from tests.conftest import DbApp, DbAppFactory
from tests.integration.cart_support import db_val
from tests.integration.inventory_support import adjust, books, item, outlet_inv, recipe
from tests.integration.kitchen_support import staff
from tests.integration.purchasing_support import soon
from tests.integration.stock_moves_support import conserved, moves, tkey
from tests.integration.test_checkout_saga import Env, buyers, outcome
from tests.integration.test_checkout_saga import env as env  # noqa: PLC0414 - re-exported fixture

pytestmark = pytest.mark.db
DEADLOCKS = "SELECT deadlocks FROM pg_stat_database WHERE datname = current_database()"


@pytest.fixture
async def mapp(make_db_app: DbAppFactory) -> DbApp:
    return await make_db_app(RATE_LIMIT_AUTH=1000, RATE_LIMIT_ADMIN=10_000)


def _code(r: httpx.Response) -> str:
    return str(r.status_code) if r.status_code < 300 else f"{r.status_code} {r.json()['errors'][0]['code']}"


async def _race_against_checkouts(
    env: Env,
    path: str,
    role: str,
    body: Callable[[str], dict[str, Any]],
    headers_extra: Callable[[int], dict[str, str]],
) -> None:
    s, root = env.shop, env.shop.root
    chicken = await item(env.app, root, "CHICKEN")
    await recipe(env.app, root, s.biryani_small, (chicken, 100))
    await adjust(env.app, root, s.outlet, chicken, 1000)  # 10 portions
    who = await staff(env.app, role, s.outlet)
    people = await buyers(env, 15)
    fac = env.facade()
    before = await db_val(env.app.db, DEADLOCKS)
    url = f"{outlet_inv(s.outlet)}{path.format(item=chicken)}"
    results: list[Any] = await asyncio.gather(
        *(env.app.client.post(url, headers={**who.headers, **headers_extra(n)}, json=body(chicken)) for n in range(6)),
        *(outcome(fac, cid, f"key-move-{i:06d}", h, retry_503=5) for i, (cid, h) in enumerate(people)),
    )
    moved = Counter(_code(r) for r in results[:6])
    placed = Counter(results[6:])
    assert set(moved) <= {"201", "409 STOCK_BELOW_RESERVED"}, moved
    assert set(placed) <= {"201", "OUT_OF_STOCK"}, placed
    gone, orders = moved["201"], placed["201"]
    assert gone + orders <= 10 and orders >= 4, (moved, placed)  # 6 x 100 moved at most: 4+ portions stay sellable
    assert await books(env.app, s.outlet, chicken) == {"on_hand": 1000 - 100 * gone, "reserved": 100 * orders}
    await db_val(env.app.db, "SELECT pg_stat_clear_snapshot()")
    assert await db_val(env.app.db, DEADLOCKS) == before


async def test_wastage_racing_checkouts_never_takes_what_is_held(env: Env) -> None:
    await _race_against_checkouts(
        env, "/stock/{item}/wastage", "KITCHEN_MANAGER", lambda _: {"qty": 100, "reason": "SPOILED"}, lambda _: {}
    )


async def test_dispatches_racing_checkouts_never_take_what_is_held(env: Env) -> None:
    other = env.shop.other_outlet
    await _race_against_checkouts(
        env,
        "/transfers",
        "INVENTORY_MANAGER",
        lambda chicken: {"to_outlet_id": other, "lines": [{"item_id": chicken, "qty": 100}]},
        lambda n: {"Idempotency-Key": f"race-dispatch-{n:04d}"},
    )


async def test_receive_racing_cancel_exactly_one_wins(mapp: DbApp) -> None:
    m = await moves(mapp)
    await m.grn(m.b.chicken, 10000, 250000, soon(5))
    for _ in range(5):
        t = await m.sent((m.b.chicken, 1000))
        got, gone = await asyncio.gather(
            mapp.client.post(
                f"{outlet_inv(m.other)}/transfers/{t['id']}/receive",
                headers=m.b_manager.headers,
                json={"version": t["version"]},
            ),
            mapp.client.post(
                f"{outlet_inv(m.a)}/transfers/{t['id']}/cancel",
                headers=m.b.buyer.headers,
                json={"version": t["version"], "reason": "changed my mind"},
            ),
        )
        assert sorted([got.status_code, gone.status_code]) == [200, 409], (got.text, gone.text)
        loser = got if got.status_code == 409 else gone
        assert loser.json()["errors"][0]["code"] in {"STALE_VERSION", "INVALID_STATE_TRANSITION"}
        await conserved(mapp, t["id"])
    received = await db_val(mapp.db, "SELECT count(*) FROM stock_transfers WHERE status = 'RECEIVED'")
    a = await books(mapp, m.a, m.b.chicken)
    assert a["on_hand"] == 10000 - 1000 * received  # the cancelled ones came back, the received ones did not
    if received:
        assert (await books(mapp, m.other, m.b.chicken))["on_hand"] == 1000 * received


async def test_the_same_dispatch_key_six_times_at_once_sends_once(mapp: DbApp) -> None:
    m = await moves(mapp)
    await m.grn(m.b.chicken, 10000, 250000, soon(5))
    idem = tkey()
    # 6 kg of 10: only ONE fits, so a duplicate that checked the stock before its key would answer 409 (story 57)
    results = await asyncio.gather(*(m.send((m.b.chicken, 6000), idem=idem) for _ in range(6)))
    assert [r.status_code for r in results] == [201] * 6, [r.text for r in results]
    bodies = [r.json()["data"] for r in results]
    assert len({d["id"] for d in bodies}) == 1
    assert Counter(d["replayed"] for d in bodies) == {True: 5, False: 1}
    assert await books(mapp, m.a, m.b.chicken) == {"on_hand": 4000, "reserved": 0}
    assert await db_val(mapp.db, "SELECT count(*) FROM audit_logs WHERE action = 'inventory.transfer.dispatch'") == 1


async def test_two_transfers_received_at_once_into_one_new_stock_row(mapp: DbApp) -> None:
    m = await moves(mapp)
    await m.grn(m.b.chicken, 10000, 250000, soon(5))
    t1, t2 = await m.sent((m.b.chicken, 3000)), await m.sent((m.b.chicken, 2000))
    r1, r2 = await asyncio.gather(m.receive(t1), m.receive(t2, (m.b.chicken, 1500)))
    assert (r1["status"], r2["status"]) == ("RECEIVED", "RECEIVED")
    assert await books(mapp, m.other, m.b.chicken) == {"on_hand": 4500, "reserved": 0}
    assert await books(mapp, m.a, m.b.chicken) == {"on_hand": 5000, "reserved": 0}
    totals = [await conserved(mapp, t["id"]) for t in (t1, t2)]
    assert totals == [
        {"sent": 75000, "arrived": 75000, "lost": 0, "lost_qty": 0},
        {"sent": 50000, "arrived": 37500, "lost": 12500, "lost_qty": 500},
    ]
