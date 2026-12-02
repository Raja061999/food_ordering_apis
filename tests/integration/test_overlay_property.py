"""
The menu overlay cache under every writer (Phase 8c-3b, ADR 0039):
  - a Hypothesis property over random SEQUENCES of the real writers (sale = checkout hold, cancel = release, admin
    adjustment, GRN receipt, wastage, transfer dispatch + receive or cancel, stock count posted, recipe edit, outlet
    manual switch, a batch passing its use-by date + the expiry job): before each step a reader has cached the
    overlay; after it, what a reader is served equals a fresh compute (ZERO false negatives). Bumps that changed
    nothing (false positives: allowed, they only cost a recompute) are counted and printed;
  - the drift checker reports an injected stale entry, and nothing on a healthy cache;
  - 50 concurrent menu readers during continuous sales: no error, and once a sale has returned, no reader is served
    a stale sold-out state (the bump happens before the response).

Hypothesis's stateful machine is synchronous: the "state machine" here is a property over generated operation lists,
run in order on one live app (the state carries over between examples, which only widens the explored states).
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import date, timedelta
from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from app.modules.catalog.overlay_verify import verify_overlays
from app.modules.inventory.expiry_watch import run_expiry_watch
from tests.conftest import DbApp, DbAppFactory, make_settings
from tests.integration.cart_support import CART, db_val
from tests.integration.cart_support import item as cart_item
from tests.integration.checkout_support import Buyer, buyer, checkout
from tests.integration.inventory_support import outlet_inv, recipe
from tests.integration.order_change_support import key
from tests.integration.overlay_support import cache, cache_on, cached, fresh, menu, reason_of, same, warm
from tests.integration.stock_counts_support import Counting, counting

pytestmark = pytest.mark.db
STATS: dict[str, int] = {"steps": 0, "bumped": 0, "false_positive": 0}


@pytest.fixture
async def papp(make_db_app: DbAppFactory) -> DbApp:
    return await make_db_app(
        RATE_LIMIT_AUTH=10_000, RATE_LIMIT_ADMIN=1_000_000, RATE_LIMIT_DEFAULT=1_000_000, RATE_LIMIT_USER=1_000_000
    )


_ONCE: dict[int, Any] = {}


async def _world(app: DbApp) -> dict[str, Any]:
    """Built once per app: outlet A with chicken + rice recipes, stock, three buyers, the flag on for A."""
    if id(app) in _ONCE:
        return _ONCE[id(app)]  # type: ignore[no-any-return]
    k: Counting = await counting(app)
    s, b = k.m.b.shop, k.m.b
    await recipe(app, s.root, s.biryani_small, (b.chicken, 100))
    await recipe(app, s.root, s.biryani_large, (b.chicken, 200), (b.rice, 50))
    await k.m.grn(b.chicken, 500, 50_000, date.today() + timedelta(days=30))
    await k.m.grn(b.rice, 300, 9_000, date.today() + timedelta(days=30))
    buyers = [await buyer(app, s, f"+91983000000{n}") for n in range(3)]
    await cache_on(app, s.root, s.outlet)
    world = {
        "k": k,
        "s": s,
        "items": [b.chicken, b.rice],
        "variants": [s.biryani_small, s.biryani_large],
        "buyers": buyers,
        "orders": [],
    }
    _ONCE[id(app)] = world
    return world


async def _adjust(app: DbApp, w: dict[str, Any], item: str, delta: int) -> None:
    """An admin adjustment; a refusal (below the holds) is a valid step too (it rolls back: nothing to bump)."""
    await app.client.post(
        f"{outlet_inv(w['s'].outlet)}/stock/{item}/adjustments",
        headers=w["s"].root,
        json={"delta": delta, "reason": "property step"},
    )


async def _sale(app: DbApp, w: dict[str, Any], v: int, qty: int, who: int) -> None:
    b: Buyer = w["buyers"][who % len(w["buyers"])]
    await app.client.delete(CART, headers=b.headers)
    added = await app.client.post(
        f"{CART}/items", headers=b.headers, json=cart_item(w["s"].outlet, w["variants"][v], qty)
    )
    if added.status_code == 200:
        placed = await checkout(app, b, key("prop"))
        if placed.status_code == 201:
            w["orders"].append((b, placed.json()["data"]["order"]["id"]))


async def _cancel(app: DbApp, w: dict[str, Any]) -> None:
    if w["orders"]:
        b, order_id = w["orders"].pop(0)
        await app.client.post(
            f"/api/v1/customer/orders/{order_id}/cancel",
            headers={**b.headers, "Idempotency-Key": key("cancel")},
            json={"reason": "CUSTOMER_CHANGED_MIND"},
        )


async def _count(app: DbApp, w: dict[str, Any], i: int, delta: int) -> None:
    k: Counting = w["k"]
    item = w["items"][i]
    opened = await app.client.post(k.url(), headers=k.buyer.headers, json={"item_ids": [item]})
    if opened.status_code != 201:
        return
    c = opened.json()["data"]
    system = next(ln for ln in c["lines"] if ln["item_id"] == item).get("system_qty")
    if system is None:  # blind count: read it from the books
        system = int(
            await db_val(
                app.db,
                "SELECT on_hand FROM inventory_stock WHERE outlet_id = $1 AND item_id = $2",
                uuid.UUID(w["s"].outlet),
                uuid.UUID(item),
            )
            or 0
        )
    c = await k.record(c, (item, max(0, system + delta)))
    c = await k.step(c, "submit")
    posted = await app.client.post(k.url(f"/{c['id']}/post"), headers=k.second.headers, json={"version": c["version"]})
    if posted.status_code != 200:
        await app.client.post(
            k.url(f"/{c['id']}/cancel"),
            headers=k.buyer.headers,
            json={"version": (posted.json().get("data") or {}).get("version", c["version"])},
        )


async def _transfer(app: DbApp, w: dict[str, Any], i: int, qty: int, back: bool) -> None:
    m = w["k"].m
    sent = await m.send((w["items"][i], qty))
    if sent.status_code != 201:
        return
    t = sent.json()["data"]
    if back:
        await m.cancel(t)
    else:
        await m.receive(t)


async def _expire(app: DbApp, w: dict[str, Any], i: int) -> None:
    """A usable batch passes its use-by date (time moves; no write did it), then the expiry job runs."""
    await db_val(
        app.db,
        "UPDATE inventory_batches SET expires_on = current_date - 400 WHERE id = (SELECT id FROM inventory_batches"
        " WHERE outlet_id = $1 AND item_id = $2 AND qty_remaining > 0 AND (expires_on IS NULL OR expires_on >"
        " current_date) ORDER BY received_at LIMIT 1)",
        uuid.UUID(w["s"].outlet),
        uuid.UUID(w["items"][i]),
    )
    await run_expiry_watch(app.container.session_factory, make_settings(DATABASE_URL=app.db.app_url))


OPS = st.one_of(
    st.tuples(st.just("sale"), st.integers(0, 1), st.integers(1, 2), st.integers(0, 2)),
    st.tuples(st.just("cancel")),
    st.tuples(st.just("adjust"), st.integers(0, 1), st.integers(-300, 300).filter(bool)),
    st.tuples(st.just("grn"), st.integers(0, 1), st.integers(50, 400)),
    st.tuples(st.just("waste"), st.integers(0, 1), st.integers(10, 200)),
    st.tuples(st.just("transfer"), st.integers(0, 1), st.integers(10, 200), st.booleans()),
    st.tuples(st.just("count"), st.integers(0, 1), st.integers(-200, 200)),
    st.tuples(st.just("recipe"), st.integers(0, 1), st.sampled_from([50, 100, 150, 200, 300])),
    st.tuples(st.just("switch"), st.integers(0, 1), st.booleans()),
    st.tuples(st.just("expire"), st.integers(0, 1)),
)


async def _apply(app: DbApp, w: dict[str, Any], op: tuple[Any, ...]) -> None:
    s, items, variants = w["s"], w["items"], w["variants"]
    name = op[0]
    if name == "sale":
        await _sale(app, w, op[1], op[2], op[3])
    elif name == "cancel":
        await _cancel(app, w)
    elif name == "adjust":
        await _adjust(app, w, items[op[1]], op[2])
    elif name == "grn":
        await w["k"].m.grn(items[op[1]], op[2], op[2] * 10, date.today() + timedelta(days=20))
    elif name == "waste":
        await app.client.post(
            f"{outlet_inv(s.outlet)}/stock/{items[op[1]]}/wastage",
            headers=w["k"].m.a_kitchen.headers,
            json={"qty": op[2], "reason": "SPOILED"},
        )
    elif name == "transfer":
        await _transfer(app, w, op[1], op[2], op[3])
    elif name == "count":
        await _count(app, w, op[1], op[2])
    elif name == "recipe":
        lines = [(items[0], op[2])] if op[1] == 0 else [(items[0], op[2]), (items[1], 50)]
        await recipe(app, s.root, variants[op[1]], *lines)
    elif name == "switch":
        await app.client.put(
            f"/api/v1/admin/outlets/{s.outlet}/overrides/{variants[op[1]]}",
            headers=s.root,
            json={"is_available": op[2]},
        )
    elif name == "expire":
        await _expire(app, w, op[1])


@settings(max_examples=25, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(ops=st.lists(OPS, min_size=3, max_size=8))
async def test_property_cached_overlay_equals_fresh_after_every_writer(papp: DbApp, ops: list[tuple[Any, ...]]) -> None:
    w = await _world(papp)
    outlet = w["s"].outlet
    for op in ops:
        before = await warm(papp, outlet)  # a reader cached the overlay just before the write
        await _apply(papp, w, op)
        served = await cached(papp, outlet)  # still reachable = not bumped
        now = await fresh(papp, outlet)
        STATS["steps"] += 1
        if served is None:  # bumped: the next reader recomputes
            STATS["bumped"] += 1
            STATS["false_positive"] += int(same(before, now))
            served = await warm(papp, outlet)
        assert same(served, now), (op, served, now)  # ZERO false negatives
    print(f"\n[overlay property] {STATS}")  # noqa: T201 - the false-positive count is part of the report


# ----------------------------------------------------------------------------------------------- drift checker
async def test_the_drift_checker_reports_an_injected_stale_entry(papp: DbApp) -> None:
    w = await _world(papp)
    outlet = w["s"].outlet
    factory, redis, cfg = papp.container.session_factory, papp.container.redis, papp.container.settings
    await warm(papp, outlet)
    healthy = await verify_overlays(factory, redis, cfg)
    assert healthy.cached >= 1 and healthy.drift == []
    key_now, raw = await cache(papp).entry_key(uuid.UUID(outlet))
    assert raw is not None
    stale = (await fresh(papp, outlet)).__class__.loads(raw)
    injected = stale.__class__(
        stale.timezone,
        stale.manual_open,
        stale.active,
        stale.timings,
        stale.holidays,
        [*stale.sold_variants, str(uuid.uuid4())],
        stale.sold_products,
    )  # a dish wrongly off
    await redis.set(key_now, injected.dumps(), ex=30)
    found = await verify_overlays(factory, redis, cfg)
    assert found.drift == [outlet]


# ----------------------------------------------------------------------------------------------- readers + sales
@pytest.mark.timeout(300)  # 50 readers + sales in ONE process (in-process ASGI): slow under full logging, not hung
async def test_fifty_readers_during_continuous_sales_never_see_a_stale_sold_out(papp: DbApp) -> None:
    w = await _world(papp)
    outlet = w["s"].outlet
    await _adjust(papp, w, w["items"][0], 1000)
    stop = asyncio.Event()
    errors: list[int] = []
    served = [0]

    async def reader() -> None:
        while not stop.is_set():
            resp = await papp.client.get(f"/api/v1/customer/outlets/{outlet}/products", params={"limit": 50})
            if resp.status_code != 200:
                errors.append(resp.status_code)
            served[0] += 1
            await asyncio.sleep(0.01)  # a reader's think time: 50 readers, not a busy loop starving the sales

    readers = [asyncio.create_task(reader()) for _ in range(50)]
    try:
        for n in range(8):
            await _sale(papp, w, n % 2, 1, n)
            # the sale has returned: committed AND bumped. A read now must agree with the books.
            now = await fresh(papp, outlet)
            resp = await menu(papp, outlet)
            for vid in w["variants"]:
                expected = "OUT_OF_STOCK" if vid in now.sold_variants else None
                got = reason_of(resp, vid)
                assert got in (expected, "MANUAL"), (vid, got, expected)
    finally:
        stop.set()
        await asyncio.gather(*readers)
    assert errors == [] and served[0] > 50
