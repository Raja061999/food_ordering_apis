"""
Order modify / cancel races (5c, G7), service level on Postgres (each case is run 20x by the phase checks):
  modify vs modify (same version), modify vs cancel, modify vs a simulated outlet confirm through OrderStateMachine
  (compare-and-set), modify vs a coupon deactivation (hot coupon row: no deadlock, no counter drift), and 20
  concurrent calls with ONE Idempotency-Key. Invariants are checked with the order verifier after every race.
Mutation check (PROGRESS): without the order row lock AND the compare-and-set, the confirm race loses an update.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import create_async_engine

from app.common.static_data.order_status import OrderStatus
from app.core.db import build_session_factory
from app.core.exceptions import AppError
from app.core.uow import UnitOfWork
from app.modules.coupons.models import Coupon
from app.modules.coupons.repository import CouponRepository
from app.modules.orders.changes import OrderChangeService
from app.modules.orders.maintenance import verify_orders
from app.modules.orders.schemas import CancelIn, ModifyIn, ModifyPreviewIn
from app.modules.orders.states import OrderStateMachine
from tests.conftest import DbApp, DbAppFactory, make_settings
from tests.integration.cart_support import CART, db_rows, db_val
from tests.integration.checkout_support import buyer, checkout, ready_shop
from tests.integration.order_change_support import Placed, as_uuid, detail, key, place

pytestmark = pytest.mark.db
PHONES = [f"+9198765{n:05d}" for n in range(43000, 43100)]


@dataclass
class Env:
    app: DbApp
    service: OrderChangeService
    factory: Any


@pytest.fixture
async def env(make_db_app: DbAppFactory) -> AsyncIterator[Env]:
    db_app = await make_db_app(RATE_LIMIT_AUTH=1000)  # several buyers register per test
    engine = create_async_engine(db_app.db.app_url, pool_size=60, max_overflow=0)
    factory = build_session_factory(engine)
    container = SimpleNamespace(settings=make_settings(DATABASE_URL=db_app.db.app_url), session_factory=factory)
    try:
        yield Env(db_app, OrderChangeService(container), factory)  # type: ignore[arg-type]
    finally:
        await engine.dispose()


def lines(*pairs: tuple[str, int]) -> list[dict[str, Any]]:
    return [{"variant_id": v, "qty": q} for v, q in pairs]


async def shown_hash(env: Env, p: Placed, body: dict[str, Any], version: int = 1) -> str:
    view = await env.service.preview(
        p.buyer.customer_id,
        as_uuid(p.order_id),
        ModifyPreviewIn(
            lines=body["lines"], address_id=p.address_id, expected_order_version=version, **body.get("x", {})
        ),
    )
    return str(view["pricing_hash"])


async def do_modify(env: Env, p: Placed, body: dict[str, Any], *, idem: str | None = None, version: int = 1) -> Any:
    req = ModifyIn(
        lines=body["lines"],
        address_id=p.address_id,
        expected_order_version=version,
        expected_pricing_hash=body["hash"],
        **body.get("x", {}),
    )
    return await outcome(env.service.modify(p.buyer.customer_id, as_uuid(p.order_id), idem or key("m"), req))


async def do_cancel(env: Env, p: Placed, *, idem: str | None = None) -> Any:
    req = CancelIn(reason="CUSTOMER_CHANGED_MIND")
    return await outcome(env.service.cancel(p.buyer.customer_id, as_uuid(p.order_id), idem or key("c"), req))


async def outcome(call: Awaitable[tuple[int, dict[str, Any]]]) -> Any:
    try:
        status, body = await call
    except AppError as exc:
        return (exc.http_status, str(exc.code))
    return (status, body)


async def confirm(env: Env, p: Placed, *, hold_s: float = 0.0) -> Any:
    """The outlet accepts the order (Phase 7 will do exactly this): lock -> transition -> commit."""
    try:
        async with UnitOfWork(env.factory) as uow:
            machine = OrderStateMachine(uow.session, env.service.settings)
            locked = await machine.lock(as_uuid(p.order_id))
            assert locked is not None
            seen = locked.order.version
            await machine.transition(
                locked.order, OrderStatus.CONFIRMED, actor_type="ADMIN", actor_id=None, reason="accepted"
            )
            await asyncio.sleep(hold_s)
            await uow.commit()
            return ("confirmed", seen)
    except AppError as exc:
        return (exc.http_status, str(exc.code))


async def problems(env: Env, p: Placed) -> list[tuple[str, str]]:
    async with env.factory() as session:
        return [(str(x.order_id), x.check) for x in await verify_orders(session, [as_uuid(p.order_id)])]


async def placed_order(env: Env, phone: str = PHONES[0], **kw: Any) -> Placed:
    shop = kw.pop("shop", None) or await ready_shop(env.app)
    return await place(env.app, phone, (shop.biryani_small, 1), shop=shop, **kw)


async def test_modify_vs_modify_same_version_one_wins_the_other_is_stale(env: Env) -> None:
    p = await placed_order(env)
    s = p.shop
    a: dict[str, Any] = {"lines": lines((s.biryani_small, 2))}
    b: dict[str, Any] = {"lines": lines((s.biryani_small, 1), (s.cola, 1))}
    a["hash"], b["hash"] = await shown_hash(env, p, a), await shown_hash(env, p, b)
    results = await asyncio.gather(do_modify(env, p, a), do_modify(env, p, b))
    statuses = sorted(r[0] for r in results)
    assert statuses == [200, 409], results
    assert next(r for r in results if r[0] == 409)[1] == "STALE_VERSION"
    assert await db_val(env.app.db, "SELECT count(*) FROM order_revisions") == 1
    assert await db_val(env.app.db, "SELECT version FROM orders") == 2
    assert await problems(env, p) == []


async def test_modify_vs_cancel_never_modifies_a_cancelled_order(env: Env) -> None:
    p = await placed_order(env, coupon="TENOFF")
    s = p.shop
    m: dict[str, Any] = {"lines": lines((s.biryani_small, 2))}
    m["hash"] = await shown_hash(env, p, m)
    mod, can = await asyncio.gather(do_modify(env, p, m), do_cancel(env, p))
    assert can[0] == 200, can  # cancel always wins or follows: it is allowed whenever PENDING
    row = (await db_rows(env.app.db, "SELECT status, version, modification_count FROM orders"))[0]
    if mod[0] == 200:  # modify first, then the cancel saw the modified order
        assert (row["status"], row["version"], row["modification_count"]) == ("CANCELLED", 3, 1)
    else:  # cancel first: the modify was refused on the status, nothing written
        assert mod == (409, "ORDER_NOT_MODIFIABLE"), mod
        assert (row["status"], row["version"], row["modification_count"]) == ("CANCELLED", 2, 0)
    assert await db_val(env.app.db, "SELECT state FROM coupon_redemptions") == "RELEASED"
    assert await problems(env, p) == []


@pytest.mark.parametrize("first", ["modify", "confirm"])
async def test_modify_vs_outlet_confirm_is_compare_and_set(env: Env, first: str) -> None:
    p = await placed_order(env)
    s = p.shop
    m: dict[str, Any] = {"lines": lines((s.biryani_small, 2))}
    m["hash"] = await shown_hash(env, p, m)
    slow_modify = OrderChangeService(env.service.container, faults=_sleep_before_commit(0.3))

    async def modify_first() -> Any:
        req = ModifyIn(
            lines=m["lines"], address_id=p.address_id, expected_order_version=1, expected_pricing_hash=m["hash"]
        )
        return await outcome(slow_modify.modify(p.buyer.customer_id, as_uuid(p.order_id), key("m"), req))

    async def confirm_later() -> Any:
        await asyncio.sleep(0.1)  # starts while the modify is inside its transaction
        return await confirm(env, p)

    if first == "modify":
        mod, conf = await asyncio.gather(modify_first(), confirm_later())
        # the confirm waited for the modify's row lock, then saw (and confirmed) the MODIFIED order
        assert mod[0] == 200 and conf == ("confirmed", 2), (mod, conf)
        final = (await db_rows(env.app.db, "SELECT status, version, modification_count FROM orders"))[0]
        assert (final["status"], final["version"], final["modification_count"]) == ("CONFIRMED", 3, 1)
    else:
        conf = await confirm(env, p, hold_s=0.0)
        mod = await do_modify(env, p, m)
        assert conf == ("confirmed", 1) and mod == (409, "ORDER_NOT_MODIFIABLE"), (conf, mod)
        assert await db_val(env.app.db, "SELECT modification_count FROM orders") == 0
    log = [
        r["to_status"]
        for r in await db_rows(env.app.db, "SELECT to_status FROM order_status_log ORDER BY created_at, id")
    ]
    assert log == ["PENDING", "CONFIRMED"]
    assert await problems(env, p) == []


def _sleep_before_commit(seconds: float) -> Callable[[str], Awaitable[None]]:
    async def fault(point: str) -> None:
        if point == "before_commit":
            await asyncio.sleep(seconds)

    return fault


async def test_modify_vs_coupon_deactivation_no_deadlock_no_drift(env: Env) -> None:
    shop = await ready_shop(env.app)
    # five orders on the SAME hot coupon (the first placement creates it, the others apply it)
    orders = [await place(env.app, PHONES[0], (shop.biryani_small, 1), shop=shop, coupon="HOT")]
    orders += [await place_with_existing_coupon(env, shop, PHONES[i], "HOT") for i in range(1, 5)]
    bodies = []
    for p in orders:
        b: dict[str, Any] = {"lines": lines((shop.biryani_small, 1), (shop.cola, 1))}
        b["hash"] = await shown_hash(env, p, b)
        bodies.append(b)

    async def deactivate() -> None:
        async with UnitOfWork(env.factory) as uow:  # an admin edit holds the hot coupon row for a moment
            await uow.session.execute(select(Coupon).where(Coupon.code == "HOT").with_for_update())
            await asyncio.sleep(0.2)
            await uow.session.execute(
                text("UPDATE coupons SET status = 'INACTIVE', version = version + 1 WHERE code = 'HOT'")
            )
            await uow.commit()

    results = await asyncio.gather(deactivate(), *(do_modify(env, p, b) for p, b in zip(orders, bodies, strict=True)))
    assert [r[0] for r in results[1:]] == [200] * 5, results  # post-redemption: deactivation does not matter
    assert await db_val(env.app.db, "SELECT status FROM coupons WHERE code = 'HOT'") == "INACTIVE"
    counters = (await db_rows(env.app.db, "SELECT reserved_count, redeemed_count FROM coupons WHERE code = 'HOT'"))[0]
    assert (counters["reserved_count"], counters["redeemed_count"]) == (0, 5)
    async with env.factory() as session:
        assert list(await CouponRepository(session).counter_drift()) == []
    for p in orders:
        assert await problems(env, p) == []


async def place_with_existing_coupon(env: Env, shop: Any, phone: str, code: str) -> Placed:
    b = await buyer(env.app, shop, phone, (shop.biryani_small, 1))
    applied = await env.app.client.put(f"{CART}/coupon", headers=b.headers, json={"code": code})
    assert applied.json()["data"]["applied"], applied.text
    resp = await checkout(env.app, b, key("checkout"))
    assert resp.status_code == 201, resp.text
    order_id = resp.json()["data"]["order"]["id"]
    return Placed(shop, b, order_id, await detail(env.app, b, order_id))


async def test_twenty_concurrent_calls_with_one_key_apply_once(env: Env) -> None:
    p = await placed_order(env, coupon="TENOFF")
    s = p.shop
    m: dict[str, Any] = {"lines": lines((s.biryani_small, 1), (s.cola, 2))}
    m["hash"] = await shown_hash(env, p, m)
    k = key("same")
    results = await asyncio.gather(*(do_modify(env, p, m, idem=k) for _ in range(20)))
    assert all(r[0] == 200 for r in results), results
    first = results[0][1]
    assert all(r[1] == first for r in results)  # byte-identical answers (the stored one, replayed)
    assert first["data"]["revision_no"] == 1
    assert await db_val(env.app.db, "SELECT count(*) FROM order_revisions") == 1
    assert await db_val(env.app.db, "SELECT version FROM orders") == 2
    assert await db_val(env.app.db, "SELECT count(*) FROM outbox_events WHERE event_type = 'OrderModified'") == 1
    assert await db_val(env.app.db, "SELECT count(*) FROM idempotency_keys WHERE scope = 'order'") == 1
    assert await problems(env, p) == []


async def test_twenty_concurrent_cancels_with_one_key(env: Env) -> None:
    p = await placed_order(env, coupon="TENOFF")
    k = key("same-cancel")
    results = await asyncio.gather(*(do_cancel(env, p, idem=k) for _ in range(20)))
    assert all(r[0] == 200 for r in results) and all(r[1] == results[0][1] for r in results), results
    assert await db_val(env.app.db, "SELECT count(*) FROM order_status_log WHERE to_status = 'CANCELLED'") == 1
    counters = (await db_rows(env.app.db, "SELECT reserved_count, redeemed_count FROM coupons"))[0]
    assert (counters["reserved_count"], counters["redeemed_count"]) == (0, 0)  # released ONCE
    assert await problems(env, p) == []
