"""
The menu stock-overlay cache (Phase 8c-3b, ADR 0039), deterministic cases:
  - flag OFF = the 8c-3a fresh path (no X-Overlay header, same body, same statement count); canary by outlet; the kill
    switch takes effect at once in-process;
  - ON: a hit costs 0 DB statements; the cached state equals a fresh compute after every kind of write;
  - crossings: a sale that crosses no threshold does NOT bump (skipped counter), one that crosses does, a receipt that
    un-sells a dish does, a recipe edit ALWAYS does (global); a rollback never bumps;
  - races (hooks, never sleeps): a bump landing between compute and store is never served; a recipe edit racing a
    stock write never leaves the cache stale once both committed (the recipe edit locks the ingredients' stock rows);
  - Redis down: the fresh path, never an error.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from app.common.static_data.inventory import HOLD_KEY_CHECKOUT
from app.core.metrics import OVERLAY_BUMPS_SKIPPED
from app.core.uow import UnitOfWork
from app.modules.catalog.overlay_cache import OverlayCache
from app.modules.checkout.stock import StockLine
from app.modules.inventory.stock import InventoryStockPort, lock_menu_inputs
from tests.conftest import DbApp, DbAppFactory
from tests.integration.cart_support import db_val
from tests.integration.checkout_support import ready_shop
from tests.integration.coupon_support import Shop
from tests.integration.inventory_support import adjust, item, recipe
from tests.integration.overlay_support import (
    cache,
    cache_on,
    cached,
    fresh,
    kill,
    menu,
    reason_of,
    same,
    versions,
    warm,
)

pytestmark = pytest.mark.db


@pytest.fixture
async def oapp(make_db_app: DbAppFactory) -> DbApp:
    return await make_db_app(
        RATE_LIMIT_AUTH=1000, RATE_LIMIT_ADMIN=100_000, RATE_LIMIT_DEFAULT=100_000, RATE_LIMIT_USER=100_000
    )


async def tracked_shop(app: DbApp, grams: int, need: int = 100) -> tuple[Shop, str]:
    """A shop whose small biryani needs `need` g chicken, with `grams` g on hand at the outlet. -> (shop, chicken)."""
    s = await ready_shop(app)
    chicken = await item(app, s.root, "CHICKEN")
    await recipe(app, s.root, s.biryani_small, (chicken, need))
    if grams:
        await adjust(app, s.root, s.outlet, chicken, grams)
    return s, chicken


async def hold(app: DbApp, s: Shop, qty: int, *, commit: bool = True) -> str:
    """A checkout hold of `qty` small biryanis through the real StockPort, in its own UoW."""
    key = HOLD_KEY_CHECKOUT.format(saga_id=uuid.uuid4())
    async with UnitOfWork(app.container.session_factory) as uow:
        hold_id = await InventoryStockPort().reserve(
            uow.session, key, uuid.UUID(s.outlet), [StockLine(uuid.UUID(s.biryani_small), qty)]
        )
        if commit:
            await uow.commit()
    return hold_id


def skipped(path: str) -> float:
    return float(OVERLAY_BUMPS_SKIPPED.labels(path=path)._value.get())


# ----------------------------------------------------------------------------------------------- the flag
async def test_flag_off_is_the_8c3a_path_and_on_serves_the_same_body(oapp: DbApp) -> None:
    s, chicken = await tracked_shop(oapp, 100)
    await adjust(oapp, s.root, s.outlet, chicken, -100)  # sold out
    await menu(oapp, s.outlet)  # warm the catalog cache
    off = await menu(oapp, s.outlet)
    assert "x-overlay" not in off.headers and off.headers["x-cache"] == "HIT"
    assert off.headers["x-db-query-count"] == "1"  # 8c-3a: the fresh overlay, one statement
    assert reason_of(off, s.biryani_small) == "OUT_OF_STOCK"
    await cache_on(oapp, s.root, s.outlet)
    miss, hit = await menu(oapp, s.outlet), await menu(oapp, s.outlet)
    assert (miss.headers["x-overlay"], hit.headers["x-overlay"]) == ("MISS", "HIT")
    assert hit.headers["x-db-query-count"] == "0"  # catalog hit + overlay hit: no DB at all
    assert off.json() == miss.json() == hit.json()


async def test_canary_by_outlet_and_the_kill_switch(oapp: DbApp) -> None:
    s, _ = await tracked_shop(oapp, 100)
    await cache_on(oapp, s.root, s.outlet)
    assert (await menu(oapp, s.outlet)).headers.get("x-overlay") in ("MISS", "HIT")
    assert "x-overlay" not in (await menu(oapp, s.other_outlet)).headers  # not in the canary: 8c-3a path
    await kill(oapp, s.root)
    # in-process the admin write applies at once; other processes: pub/sub now, FLAG_POLL_INTERVAL_S poll at worst
    assert "x-overlay" not in (await menu(oapp, s.outlet)).headers


# ----------------------------------------------------------------------------------------------- crossings
async def test_a_sale_that_crosses_no_threshold_does_not_bump(oapp: DbApp) -> None:
    s, _ = await tracked_shop(oapp, 1000)
    before, quiet = await versions(oapp, s.outlet), skipped("hold")
    await warm(oapp, s.outlet)
    await hold(oapp, s, 1)  # 1000 -> 900 free: still >= 100
    assert await versions(oapp, s.outlet) == before
    assert skipped("hold") == quiet + 1
    assert same(await cached(oapp, s.outlet), await fresh(oapp, s.outlet))


async def test_a_sale_that_crosses_bumps_and_the_menu_says_so_at_once(oapp: DbApp) -> None:
    s, _ = await tracked_shop(oapp, 150)
    await cache_on(oapp, s.root, s.outlet)
    assert reason_of(await menu(oapp, s.outlet), s.biryani_small) is None
    g, o = await versions(oapp, s.outlet)
    await hold(oapp, s, 1)  # 150 -> 50 free: below one portion
    assert await versions(oapp, s.outlet) == (g, o + 1)
    after = await menu(oapp, s.outlet)
    assert after.headers["x-overlay"] == "MISS" and reason_of(after, s.biryani_small) == "OUT_OF_STOCK"


async def test_a_receipt_that_unsells_a_dish_bumps(oapp: DbApp) -> None:
    s, chicken = await tracked_shop(oapp, 50)
    await cache_on(oapp, s.root, s.outlet)
    assert reason_of(await menu(oapp, s.outlet), s.biryani_small) == "OUT_OF_STOCK"
    g, o = await versions(oapp, s.outlet)
    await adjust(oapp, s.root, s.outlet, chicken, 50)  # 50 -> 100: one portion again
    assert await versions(oapp, s.outlet) == (g, o + 1)
    assert reason_of(await menu(oapp, s.outlet), s.biryani_small) is None


async def test_a_release_that_unsells_bumps_too(oapp: DbApp) -> None:
    s, _ = await tracked_shop(oapp, 100)
    hold_id = await hold(oapp, s, 1)  # 0 free
    await warm(oapp, s.outlet)
    _, o = await versions(oapp, s.outlet)
    async with UnitOfWork(oapp.container.session_factory) as uow:
        await InventoryStockPort().release(uow.session, hold_id)
        await uow.commit()
    assert (await versions(oapp, s.outlet))[1] == o + 1
    assert same(await warm(oapp, s.outlet), await fresh(oapp, s.outlet))


async def test_a_recipe_edit_always_bumps_every_outlet(oapp: DbApp) -> None:
    s, chicken = await tracked_shop(oapp, 10_000)
    g, o = await versions(oapp, s.outlet)
    await recipe(oapp, s.root, s.biryani_small, (chicken, 120))  # still makeable: no crossing analysis anyway
    assert await versions(oapp, s.outlet) == (g + 1, o)


async def test_a_rollback_never_bumps(oapp: DbApp) -> None:
    s, _ = await tracked_shop(oapp, 100)
    before = await versions(oapp, s.outlet)
    await hold(oapp, s, 1, commit=False)  # would cross 100 -> 0, but rolls back
    assert await versions(oapp, s.outlet) == before
    await hold(oapp, s, 1)  # the same move, committed
    assert (await versions(oapp, s.outlet))[1] == before[1] + 1


# ----------------------------------------------------------------------------------------------- races
async def test_a_bump_between_compute_and_store_is_never_served(oapp: DbApp, monkeypatch: pytest.MonkeyPatch) -> None:
    s, _ = await tracked_shop(oapp, 100)
    await cache_on(oapp, s.root, s.outlet)
    sold = asyncio.Event()

    async def sale_during_compute(self: OverlayCache) -> None:
        if not sold.is_set():
            sold.set()
            await hold(oapp, s, 1)  # commits + bumps while this reader holds a pre-sale state

    monkeypatch.setattr(
        OverlayCache,
        "state",
        _with_hook(OverlayCache.state, sale_during_compute),
    )
    first = await menu(oapp, s.outlet)
    assert sold.is_set() and reason_of(first, s.biryani_small) is None  # computed before the sale: right then
    assert await cached(oapp, s.outlet) is None  # never stored under the new versions
    second = await menu(oapp, s.outlet)
    assert second.headers["x-overlay"] == "MISS" and reason_of(second, s.biryani_small) == "OUT_OF_STOCK"


async def test_even_a_store_after_the_bump_lands_on_an_unreachable_key(oapp: DbApp) -> None:
    """The second layer: storing under the versions READ FIRST makes a late store harmless by construction."""
    s, _ = await tracked_shop(oapp, 100)
    c = cache(oapp)
    key, _ = await c.entry_key(uuid.UUID(s.outlet))
    stale = await fresh(oapp, s.outlet)  # before the sale: available
    await hold(oapp, s, 1)  # commit + bump
    await oapp.container.redis.set(key, stale.dumps(), ex=30)  # the slowest reader stores its old state anyway
    assert await cached(oapp, s.outlet) is None  # readers build the key from the NEW versions


async def test_a_recipe_edit_racing_a_stock_write_never_leaves_the_cache_stale(oapp: DbApp) -> None:
    # old recipe 100 g: 1000 -> 900 free crosses nothing; the NEW recipe (950 g) makes 900 a crossing
    s, chicken = await tracked_shop(oapp, 1000)
    port = InventoryStockPort()
    key = HOLD_KEY_CHECKOUT.format(saga_id=uuid.uuid4())
    async with UnitOfWork(oapp.container.session_factory) as writer:
        await port.reserve(writer.session, key, uuid.UUID(s.outlet), [StockLine(uuid.UUID(s.biryani_small), 1)])
        # the stock rows are locked, the crossings judged on the OLD recipe (no bump requested); not committed yet

        async def edit() -> None:
            async with UnitOfWork(oapp.container.session_factory) as uow:
                await lock_menu_inputs(
                    uow.session, variant_ids=[uuid.UUID(s.biryani_small)], item_ids=[uuid.UUID(chicken)], bump="recipe"
                )
                await uow.session.execute(
                    _sql("UPDATE recipe_lines SET qty = 950 WHERE variant_id = :v"), {"v": uuid.UUID(s.biryani_small)}
                )
                await uow.commit()

        editing = asyncio.create_task(edit())
        await _until_waiting_on_a_lock(oapp)  # the edit is blocked behind the writer's stock row locks
        await warm(oapp, s.outlet)  # a reader caches meanwhile (old recipe, pre-sale stock: available)
        await writer.commit()
    await editing
    # both committed: whatever got cached in between, readers must now see the fresh state (900 < 950: sold out)
    assert same(await warm(oapp, s.outlet), await fresh(oapp, s.outlet))
    assert reason_of(await menu(oapp, s.outlet), s.biryani_small) == "OUT_OF_STOCK"


# ----------------------------------------------------------------------------------------------- Redis down
async def test_redis_down_serves_the_fresh_path_never_an_error(oapp: DbApp, monkeypatch: pytest.MonkeyPatch) -> None:
    s, chicken = await tracked_shop(oapp, 100)
    await cache_on(oapp, s.root, s.outlet)
    await adjust(oapp, s.root, s.outlet, chicken, -100)

    async def down(*_: Any, **__: Any) -> Any:
        raise RedisConnectionError("redis is down")

    monkeypatch.setattr(OverlayCache, "entry_key", down)
    resp = await menu(oapp, s.outlet)
    assert resp.headers["x-overlay"] == "FRESH" and reason_of(resp, s.biryani_small) == "OUT_OF_STOCK"


# ----------------------------------------------------------------------------------------------- helpers
def _sql(statement: str) -> Any:
    from sqlalchemy import text  # noqa: PLC0415

    return text(statement)


def _with_hook(state: Any, hook: Any) -> Any:
    """OverlayCache.state with `after_compute` set to `hook` (bound to the instance)."""

    async def wrapped(self: OverlayCache, *args: Any, **kwargs: Any) -> Any:
        self.after_compute = lambda: hook(self)
        return await state(self, *args, **kwargs)

    return wrapped


async def _until_waiting_on_a_lock(app: DbApp) -> None:
    """Poll pg_stat_activity until a backend of this DB waits on a row lock (deterministic: no fixed sleep)."""
    for _ in range(500):
        waiting = await db_val(
            app.db,
            "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND wait_event_type = 'Lock'",
        )
        if waiting:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("the recipe edit never waited for the stock rows")
