"""Cart concurrency on a real Postgres, at the SERVICE level (every call its own transaction and connection, truly
concurrent; the in-process HTTP client staggers one token's requests):
- 50 concurrent adds of the same variant sum exactly, and never pass the cap;
- two concurrent merges of the same guest cart (same customer) merge ONCE; two different customers -> one wins;
- concurrent PATCHes with the same version: one winner, every other call 409 STALE_VERSION.
Run 20x in a row (PROGRESS)."""

from __future__ import annotations

import asyncio
import uuid
from collections import Counter
from collections.abc import AsyncIterator
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import fakeredis
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import Settings
from app.core.exceptions import NotFoundError, StaleVersionError
from app.core.uow import UnitOfWork
from app.modules.cart.service import CartService, Owner
from app.modules.flags.service import FlagService
from tests.conftest import DbApp, make_settings
from tests.integration.cart_support import GUEST, db_rows, db_val, guest, item, new_guest_cart
from tests.integration.coupon_support import Shop, insert_coupon, insert_customers, shop

pytestmark = pytest.mark.db


@dataclass
class Env:
    app: DbApp
    shop: Shop
    run: Any  # async (settings overrides) -> callable executing a CartService method in its own UoW


@pytest.fixture
async def env(db_app: DbApp) -> AsyncIterator[Env]:
    s = await shop(db_app)
    engine = create_async_engine(db_app.db.app_url, pool_size=60, max_overflow=0)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    def runner(**overrides: Any) -> Any:
        settings: Settings = make_settings(DATABASE_URL=db_app.db.app_url, **overrides)
        redis = fakeredis.aioredis.FakeRedis(server=db_app.redis_server)
        # an un-started FlagService serves the coded defaults (enough for the rounding choice)
        container = SimpleNamespace(settings=settings, redis=redis, flags=FlagService(settings, factory, redis))

        async def run(method: str, *args: Any, **kwargs: Any) -> Any:
            async with UnitOfWork(factory) as uow:
                return await getattr(CartService(uow, container), method)(*args, **kwargs)  # type: ignore[arg-type]

        return run

    try:
        yield Env(db_app, s, runner)
    finally:
        await engine.dispose()


async def test_fifty_concurrent_adds_sum_exactly(env: Env) -> None:
    (cid,) = await insert_customers(env.app.db, 1)
    run = env.run(CART_MAX_QTY_PER_LINE=999)
    owner = Owner.customer(cid)
    kw = {
        "outlet_id": uuid.UUID(env.shop.outlet),
        "variant_id": uuid.UUID(env.shop.cola),
        "qty": 1,
        "replace_cart": False,
    }
    await asyncio.gather(*(run("add_item", owner, **kw) for _ in range(50)))
    qty = await db_val(
        env.app.db, "SELECT qty FROM cart_items JOIN carts ON carts.id = cart_id WHERE customer_id = $1", cid
    )
    carts = await db_val(env.app.db, "SELECT count(*) FROM carts WHERE customer_id = $1", cid)
    print(f"\n  50 concurrent adds of 1 -> qty {qty}, carts {carts}")  # noqa: T201 - shown in the verification run
    assert (qty, carts) == (50, 1)  # every add counted, ONE cart created by 50 racing "first adds"


async def test_fifty_concurrent_adds_never_pass_the_cap(env: Env) -> None:
    (cid,) = await insert_customers(env.app.db, 1)
    run = env.run(CART_MAX_QTY_PER_LINE=20)
    owner = Owner.customer(cid)
    kw = {
        "outlet_id": uuid.UUID(env.shop.outlet),
        "variant_id": uuid.UUID(env.shop.cola),
        "qty": 3,
        "replace_cart": False,
    }
    await asyncio.gather(*(run("add_item", owner, **kw) for _ in range(50)))
    qty = await db_val(
        env.app.db, "SELECT qty FROM cart_items JOIN carts ON carts.id = cart_id WHERE customer_id = $1", cid
    )
    assert qty == 20


async def test_two_concurrent_merges_of_the_same_guest_cart_merge_once(env: Env) -> None:
    token = await new_guest_cart(env.app)
    await env.app.client.post(f"{GUEST}/items", headers=guest(token), json=item(env.shop.outlet, env.shop.cola, 4))
    (cid,) = await insert_customers(env.app.db, 1)
    run = env.run()
    results = await asyncio.gather(run("merge", cid, token), run("merge", cid, token))
    reports = [r[0] for r in results]
    assert reports[0] == reports[1]  # the second one REPLAYED the first one's report
    qty = await db_val(
        env.app.db, "SELECT qty FROM cart_items JOIN carts ON carts.id = cart_id WHERE customer_id = $1", cid
    )
    assert qty == 4  # not 8
    merged = await db_val(env.app.db, "SELECT count(*) FROM carts WHERE status = 'MERGED'")
    assert merged == 1


async def test_two_customers_racing_for_one_guest_cart_one_wins(env: Env) -> None:
    token = await new_guest_cart(env.app)
    await env.app.client.post(f"{GUEST}/items", headers=guest(token), json=item(env.shop.outlet, env.shop.cola, 2))
    a, b = await insert_customers(env.app.db, 2)
    run = env.run()
    outcomes = await asyncio.gather(run("merge", a, token), run("merge", b, token), return_exceptions=True)
    kinds = sorted("ok" if isinstance(o, tuple) else type(o).__name__ for o in outcomes)
    assert kinds == ["NotFoundError", "ok"]
    assert isinstance(next(o for o in outcomes if not isinstance(o, tuple)), NotFoundError)


async def test_concurrent_patches_with_the_same_version_one_winner(env: Env) -> None:
    (cid,) = await insert_customers(env.app.db, 1)
    run = env.run()
    owner = Owner.customer(cid)
    view = await run(
        "add_item",
        owner,
        outlet_id=uuid.UUID(env.shop.outlet),
        variant_id=uuid.UUID(env.shop.cola),
        qty=1,
        replace_cart=False,
    )
    assert view.lines  # the add went through
    version = int(await db_val(env.app.db, "SELECT version FROM carts WHERE customer_id = $1", cid))
    calls = [run("set_qty", owner, variant_id=uuid.UUID(env.shop.cola), qty=i + 2, version=version) for i in range(10)]
    outcomes = await asyncio.gather(*calls, return_exceptions=True)
    kinds = Counter("ok" if not isinstance(o, BaseException) else type(o).__name__ for o in outcomes)
    assert kinds == Counter({"ok": 1, "StaleVersionError": 9})
    assert all(isinstance(o, StaleVersionError) for o in outcomes if isinstance(o, BaseException))
    final = await db_val(env.app.db, "SELECT version FROM carts WHERE customer_id = $1", cid)
    assert final == version + 1


async def test_concurrent_add_item_and_apply_never_interleave(env: Env) -> None:
    """Apply evaluates + attaches under the cart row lock: an add that races it lands entirely before or after."""
    await insert_coupon(env.app.db, "MIN120", min_order_paise=12_000)  # 1 cola (5000) is below, 3 colas reach it
    run = env.run()
    outlet, cola = uuid.UUID(env.shop.outlet), uuid.UUID(env.shop.cola)
    outcomes: Counter[str] = Counter()
    for n, customer_id in enumerate(await insert_customers(env.app.db, 10)):
        owner = Owner.customer(customer_id)
        await run("add_item", owner, outlet_id=outlet, variant_id=cola, qty=1, replace_cart=False)
        before = int(await db_val(env.app.db, "SELECT version FROM carts WHERE customer_id = $1", customer_id))

        async def apply(delay: float, customer_id: uuid.UUID = customer_id) -> Any:
            await asyncio.sleep(delay)  # odd rounds: the add holds the cart lock first and apply WAITS on it
            return await run("apply_coupon", customer_id, code="MIN120", ip="10.0.0.1")

        add = run("add_item", owner, outlet_id=outlet, variant_id=cola, qty=2, replace_cart=False)
        applied, _ = await asyncio.gather(apply(0.05 if n % 2 else 0.0), add)
        (row,) = await db_rows(
            env.app.db,
            "SELECT version, applied_coupon_id IS NOT NULL AS coupon FROM carts WHERE customer_id = $1",
            customer_id,
        )
        # no lost update: exactly one version bump for the add, plus one if (and only if) the coupon was attached
        assert row["version"] == before + 1 + int(applied["applied"])
        assert row["coupon"] is applied["applied"]
        if not applied["applied"]:
            assert applied["rejection"]["reason"] == "MIN_ORDER"  # it evaluated the cart BEFORE the add, consistently
        outcomes["applied" if applied["applied"] else "min_order"] += 1
    assert set(outcomes) == {"applied", "min_order"}  # both orders were exercised
    print(f"\n  apply vs concurrent add (10 races): {dict(outcomes)}")  # noqa: T201 - shown in the verification run
