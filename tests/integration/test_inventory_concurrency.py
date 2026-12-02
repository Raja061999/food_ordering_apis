"""
Inventory concurrency (Phase 8a) on Postgres, each request / step its own pooled connection:
  - SPEC: 100 concurrent buyers on stock = 10 portions -> exactly 10 orders, 90 OUT_OF_STOCK, reserved = 10 portions,
    nothing overdrawn (the stock row lock: available read under it);
  - two kinds of orders sharing two ingredients, with their lines in OPPOSITE orders, at once: no deadlock (rows locked
    in item-id order), every hold counted;
  - the same hold key reserved twice at once (the port, without the saga's lock): one hold, counted once;
  - consumption racing a manual adjustment on the same item: nothing lost (the stock row lock; the books agree);
  - the reorder level (OPTIMISTIC, no lock) written by six managers at once while holds bump the row's version: each
    write is retried (3 tries, jitter); one that still loses answers 409 STALE_VERSION, never a 500; holds are never
    blocked or lost by it.
"""

from __future__ import annotations

import asyncio
import uuid
from collections import Counter

import httpx
import pytest

from app.core.uow import UnitOfWork
from app.modules.cart.service import Owner
from app.modules.checkout.stock import StockLine
from app.modules.inventory.stock import InventoryStockPort
from app.modules.orders.models import Order
from tests.conftest import DbApp, DbAppFactory
from tests.integration.cart_support import db_rows, db_val
from tests.integration.inventory_support import adjust, books, call, item, outlet_inv, recipe, stock
from tests.integration.kitchen_support import kitchen
from tests.integration.test_checkout_saga import Env, buyers, outcome
from tests.integration.test_checkout_saga import env as env  # noqa: PLC0414 - re-exported fixture

pytestmark = pytest.mark.db


async def test_100_buyers_on_stock_10_exactly_10_orders(env: Env) -> None:
    s, root = env.shop, env.shop.root
    chicken = await item(env.app, root, "CHICKEN")
    await recipe(env.app, root, s.biryani_small, (chicken, 100))
    await adjust(env.app, root, s.outlet, chicken, 1000)  # 10 portions
    people = await buyers(env, 100)
    fac = env.facade()
    results = await asyncio.gather(
        *(outcome(fac, cid, f"key-stock-{i:06d}", h, retry_503=5) for i, (cid, h) in enumerate(people))
    )
    tally = Counter(results)
    print(f"\n100 buyers, 10 portions -> {dict(tally)}")  # noqa: T201
    assert tally == {"201": 10, "OUT_OF_STOCK": 90}, tally
    assert await db_val(env.app.db, "SELECT count(*) FROM orders") == 10
    assert await db_val(env.app.db, "SELECT count(*) FROM stock_holds WHERE status = 'HELD'") == 10
    assert await books(env.app, s.outlet, chicken) == {"on_hand": 1000, "reserved": 1000}


async def test_opposite_line_orders_share_two_ingredients_without_deadlock(env: Env) -> None:
    s, root = env.shop, env.shop.root
    chicken, rice = await item(env.app, root, "CHICKEN"), await item(env.app, root, "RICE")
    # the small biryani lists chicken first, the large one rice first: lock order must not follow the recipe order
    await recipe(env.app, root, s.biryani_small, (chicken, 10), (rice, 20))
    await recipe(env.app, root, s.biryani_large, (rice, 30), (chicken, 15))
    for ingredient in (chicken, rice):
        await adjust(env.app, root, s.outlet, ingredient, 100_000)
    small, large = await buyers(env, 15), await buyers(env, 15)
    for cid, _ in large:  # swap their carts to the large biryani
        await _swap_to_large(env, cid)
    shown = {cid: h for cid, h in small}
    for cid, _ in large:
        view = await env.cart("view", _owner(cid))
        assert view.pricing is not None
        shown[cid] = view.pricing.pricing_hash
    stat = "SELECT deadlocks FROM pg_stat_database WHERE datname = current_database()"
    deadlocks_before = await db_val(env.app.db, stat)  # cumulative per database: other tests may have caused some
    fac = env.facade()
    everyone = [cid for cid, _ in small] + [cid for cid, _ in large]
    results = await asyncio.gather(
        *(outcome(fac, cid, f"key-mix-{i:06d}", shown[cid], retry_503=5) for i, cid in enumerate(everyone))
    )
    assert Counter(results) == {"201": 30}, Counter(results)
    assert await books(env.app, s.outlet, chicken) == {"on_hand": 100_000, "reserved": 15 * 10 + 15 * 15}
    assert await books(env.app, s.outlet, rice) == {"on_hand": 100_000, "reserved": 15 * 20 + 15 * 30}
    await db_val(env.app.db, "SELECT pg_stat_clear_snapshot()")
    assert await db_val(env.app.db, stat) == deadlocks_before  # none during THIS race


def _owner(cid: uuid.UUID) -> Owner:
    return Owner.customer(cid)


async def _swap_to_large(env: Env, cid: uuid.UUID) -> None:
    await env.cart("clear", _owner(cid))
    await env.cart(
        "add_item",
        _owner(cid),
        outlet_id=uuid.UUID(env.shop.outlet),
        variant_id=uuid.UUID(env.shop.biryani_large),
        qty=1,
        replace_cart=False,
    )


@pytest.fixture
async def iapp(make_db_app: DbAppFactory) -> DbApp:
    return await make_db_app(RATE_LIMIT_AUTH=1000, RATE_LIMIT_ADMIN=10_000)


async def test_consumption_racing_an_adjustment_loses_nothing(iapp: DbApp) -> None:
    k = await kitchen(iapp, chefs=())
    s, root, outlet = k.shop, k.shop.root, k.shop.outlet
    chicken = await item(iapp, root, "CHICKEN")
    await recipe(iapp, root, s.biryani_small, (chicken, 100))
    await adjust(iapp, root, outlet, chicken, 5000)
    orders = [await k.place((s.biryani_small, 1)) for _ in range(6)]
    for placed in orders:
        await k.accept(placed.order_id)
        await iapp.client.post(
            k.orders(f"/{placed.order_id}/status"), headers=k.manager.headers, json={"to": "PREPARING"}
        )
    factory = iapp.container.session_factory

    async def consume(order_id: str) -> None:
        async with UnitOfWork(factory) as uow:
            order = await uow.session.get(Order, uuid.UUID(order_id))
            assert order is not None
            await InventoryStockPort().consume(uow.session, order)
            await uow.commit()

    await asyncio.gather(
        *(consume(p.order_id) for p in orders),
        *(adjust(iapp, root, outlet, chicken, -250) for _ in range(4)),
    )
    assert await books(iapp, outlet, chicken) == {"on_hand": 5000 - 600 - 1000, "reserved": 0}
    statuses = [r["status"] for r in await db_rows(iapp.db, "SELECT status FROM stock_holds")]
    assert statuses == ["CONSUMED"] * 6


async def test_the_optimistic_reorder_level_retries_past_concurrent_holds(iapp: DbApp) -> None:
    k = await kitchen(iapp, chefs=())
    s, root, outlet = k.shop, k.shop.root, k.shop.outlet
    chicken = await item(iapp, root, "CHICKEN")
    await recipe(iapp, root, s.biryani_small, (chicken, 1))
    await adjust(iapp, root, outlet, chicken, 10_000)
    before = (await stock(iapp, root, outlet, chicken))["version"]
    url = f"{outlet_inv(outlet)}/stock/{chicken}/reorder-level"
    results = await asyncio.gather(
        *(k.place((s.biryani_small, 1)) for _ in range(6)),
        *(iapp.client.put(url, headers=root, json={"reorder_level": 100 + n}) for n in range(6)),
    )
    puts = [r for r in results[6:] if isinstance(r, httpx.Response)]
    codes = Counter(r.status_code for r in puts)
    assert set(codes) <= {200, 409} and codes[200] >= 1, [r.text for r in puts]  # never a 500
    assert {r.json()["errors"][0]["code"] for r in puts if r.status_code == 409} <= {"STALE_VERSION"}
    winners = {r.json()["data"]["reorder_level"] for r in puts if r.status_code == 200}
    after = await stock(iapp, root, outlet, chicken)
    assert after["reorder_level"] in winners and after["version"] > before
    assert await books(iapp, outlet, chicken) == {"on_hand": 10_000, "reserved": 6}
    assert await call(iapp, "GET", f"{outlet_inv(outlet)}/stock", root)


async def test_the_same_key_reserved_twice_at_once_holds_once(iapp: DbApp) -> None:
    """The saga's lock normally keeps one step per key; the port must not rely on it (re-check under the locks)."""
    k = await kitchen(iapp, chefs=())
    s, root, outlet = k.shop, k.shop.root, k.shop.outlet
    chicken = await item(iapp, root, "CHICKEN")
    await recipe(iapp, root, s.biryani_small, (chicken, 100))
    await adjust(iapp, root, outlet, chicken, 1000)
    factory = iapp.container.session_factory
    lines = [StockLine(uuid.UUID(s.biryani_small), 2)]

    async def reserve() -> str:
        async with UnitOfWork(factory) as uow:
            hold = await InventoryStockPort().reserve(uow.session, "checkout:same-key", uuid.UUID(outlet), lines)
            await uow.commit()
            return hold

    first, second = await asyncio.gather(reserve(), reserve())
    assert first == second
    assert await db_val(iapp.db, "SELECT count(*) FROM stock_holds") == 1
    assert await books(iapp, outlet, chicken) == {"on_hand": 1000, "reserved": 200}
