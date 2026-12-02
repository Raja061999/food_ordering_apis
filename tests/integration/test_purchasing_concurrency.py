"""
Purchasing concurrency (Phase 8b-1) on Postgres, each request its own pooled connection:
  - deliveries racing on ONE order, each for more than half of it: exactly one fits, the rest 409 GRN_OVER_RECEIPT
    (outstanding is read under the order's row lock), never over-received;
  - eight one-pack deliveries racing for five outstanding packs: exactly five land;
  - the same Idempotency-Key sent six times at once: ONE receipt, the others replay it (re-checked under the lock);
  - a delivery racing 30 checkouts that hold the same ingredient: no deadlock (order row, then stock rows in item-id
    order), nothing lost, the books agree;
  - approve racing cancel on one submitted order: exactly one wins; the loser 409 (stale / illegal move), never 500.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from typing import Any

import httpx
import pytest

from tests.conftest import DbApp, DbAppFactory
from tests.integration.cart_support import db_val
from tests.integration.inventory_support import adjust, books, item, recipe
from tests.integration.kitchen_support import staff
from tests.integration.purchasing_support import Buying, buying, key, line, pos, receive, soon, supplier, valued
from tests.integration.test_checkout_saga import Env, buyers, outcome
from tests.integration.test_checkout_saga import env as env  # noqa: PLC0414 - re-exported fixture

pytestmark = pytest.mark.db


@pytest.fixture
async def papp(make_db_app: DbAppFactory) -> DbApp:
    return await make_db_app(RATE_LIMIT_AUTH=1000, RATE_LIMIT_ADMIN=10_000)


def _codes(responses: list[httpx.Response]) -> Counter[str]:
    return Counter(
        "201" if r.status_code == 201 else f"{r.status_code} {r.json()['errors'][0]['code']}" for r in responses
    )


async def test_deliveries_racing_on_one_order_never_over_receive(papp: DbApp) -> None:
    """Five packs ordered, six deliveries of three at once: one fits; the rest see 2 outstanding (under the lock)."""
    b = await buying(papp)
    po = await b.approved((b.rice, 5, 5000, 30000))
    racing = await asyncio.gather(*(b.receive(po, line(po, b.rice, 3)) for _ in range(6)))
    assert _codes(racing) == {"201": 1, "409 GRN_OVER_RECEIPT": 5}, [r.text for r in racing]
    po = await b.get(po["id"])
    assert (po["status"], po["lines"][0]["packs_outstanding"]) == ("PARTIALLY_RECEIVED", 2)
    assert await books(papp, b.outlet, b.rice) == {"on_hand": 15000, "reserved": 0}
    assert await valued(papp, b.outlet, b.rice) == {"cost": 90000, "qty": 15000, "batches": 1}


async def test_one_pack_deliveries_racing_for_five_packs(papp: DbApp) -> None:
    b = await buying(papp)
    po = await b.approved((b.chicken, 5, 1000, 25000))
    exp = soon().isoformat()
    results = await asyncio.gather(*(b.receive(po, line(po, b.chicken, 1, expires_on=exp)) for _ in range(8)))
    codes = _codes(results)
    assert codes["201"] == 5 and sum(codes.values()) == 8, [r.text for r in results]
    # a loser sees too little outstanding, or (after the fifth) an order already RECEIVED
    assert set(codes) - {"201"} <= {"409 GRN_OVER_RECEIPT", "409 INVALID_STATE_TRANSITION"}, codes
    received = await db_val(papp.db, "SELECT packs_received FROM purchase_order_lines")
    assert received == 5
    assert await valued(papp, b.outlet, b.chicken) == {"cost": 125000, "qty": 5000, "batches": 5}
    assert await books(papp, b.outlet, b.chicken) == {"on_hand": 5000, "reserved": 0}


async def test_the_same_key_six_times_at_once_receives_once(papp: DbApp) -> None:
    b = await buying(papp)
    po = await b.approved((b.rice, 4, 5000, 30000))
    idem = key()
    results = await asyncio.gather(*(b.receive(po, line(po, b.rice, 2), idem=idem) for _ in range(6)))
    assert [r.status_code for r in results] == [201] * 6, [r.text for r in results]
    bodies = [r.json()["data"] for r in results]
    assert len({d["id"] for d in bodies}) == 1
    assert Counter(d["replayed"] for d in bodies) == {True: 5, False: 1}
    assert await db_val(papp.db, "SELECT count(*) FROM goods_receipts") == 1
    assert await books(papp, b.outlet, b.rice) == {"on_hand": 10000, "reserved": 0}
    assert await db_val(papp.db, "SELECT count(*) FROM audit_logs WHERE action = 'purchasing.po.receive'") == 1


async def test_a_delivery_racing_checkouts_on_the_same_ingredient(env: Env) -> None:
    s, root = env.shop, env.shop.root
    chicken = await item(env.app, root, "CHICKEN")
    await recipe(env.app, root, s.biryani_small, (chicken, 100))
    b = Buying(
        env.app,
        s,
        buyer=await staff(env.app, "INVENTORY_MANAGER", s.outlet),
        approver=await staff(env.app, "OUTLET_MANAGER", s.outlet),
        supplier=await supplier(env.app, root),
        chicken=chicken,
        rice=chicken,
    )
    po = await b.approved((chicken, 1, 1000, 25000))  # 10 more portions on the way
    await adjust(env.app, root, s.outlet, chicken, 1000)  # 10 portions on the shelf; race 30 buyers vs the delivery
    people = await buyers(env, 30)
    fac = env.facade()
    stat = "SELECT deadlocks FROM pg_stat_database WHERE datname = current_database()"
    deadlocks_before = await db_val(env.app.db, stat)
    results: list[Any] = await asyncio.gather(
        receive(env.app, b.buyer.headers, s.outlet, po["id"], [line(po, chicken, 1, expires_on=soon(3).isoformat())]),
        *(outcome(fac, cid, f"key-grn-{i:06d}", h, retry_503=5) for i, (cid, h) in enumerate(people)),
    )
    delivery, checkouts = results[0], Counter(results[1:])
    assert delivery.status_code == 201, delivery.text
    assert set(checkouts) <= {"201", "OUT_OF_STOCK"}, checkouts
    placed = checkouts["201"]
    assert 10 <= placed <= 20, checkouts  # 10 fit before the goods arrived; up to 10 more after
    assert await db_val(env.app.db, "SELECT count(*) FROM orders") == placed
    assert await books(env.app, s.outlet, chicken) == {"on_hand": 2000, "reserved": 100 * placed}
    await db_val(env.app.db, "SELECT pg_stat_clear_snapshot()")
    assert await db_val(env.app.db, stat) == deadlocks_before


async def test_approve_racing_cancel_one_wins(papp: DbApp) -> None:
    b = await buying(papp)
    for _ in range(5):
        po = await b.draft((b.rice, 1, 5000, 30000))
        po = await b.act(po, "submit", b.buyer)
        url = f"/{po['id']}"
        approve, cancel = await asyncio.gather(
            b.app.client.post(f"{_base(b)}{url}/approve", headers=b.approver.headers, json={"version": po["version"]}),
            b.app.client.post(
                f"{_base(b)}{url}/cancel",
                headers=b.buyer.headers,
                json={"version": po["version"], "reason": "changed my mind"},
            ),
        )
        codes = sorted([approve.status_code, cancel.status_code])
        assert codes == [200, 409], (approve.text, cancel.text)
        loser = approve if approve.status_code == 409 else cancel
        assert loser.json()["errors"][0]["code"] in {"STALE_VERSION", "INVALID_STATE_TRANSITION"}
        status = (await b.get(po["id"]))["status"]
        assert status == ("APPROVED" if approve.status_code == 200 else "CANCELLED")


def _base(b: Buying) -> str:
    return pos(b.outlet)
