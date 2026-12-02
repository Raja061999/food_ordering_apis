"""
Parity of the sold-out rule (Phase 8c-3a, ADR 0038): the menu overlay, add-to-cart, the cart line and checkout's
hold answer the SAME for the same stock, because they call the same SQL functions; checkout's hold is the reference.
  - a scenario matrix through the API (boundary, one short, the scarcest ingredient, only expired left, a held order
    taking the rest), for 1 and 3 units;
  - a race: one portion left, two customers check out at the same instant: exactly one hold, the other the same 409
    OUT_OF_STOCK, and the menu agrees afterwards (20x in the concurrency loop);
  - a Hypothesis property over random recipes / stock / expired / held quantities, at the SQL level: variant_portions
    (menu, add-to-cart), cart_shortage (the cart) and stock_shortage (the hold) agree with an exact integer model.
"""

from __future__ import annotations

import asyncio
import uuid
from collections import Counter
from datetime import date, timedelta
from typing import Any

import asyncpg
import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from tests.conftest import DbApp, DbAppFactory
from tests.integration.cart_support import CART, db_rows
from tests.integration.cart_support import item as cart_item
from tests.integration.checkout_support import Buyer, buyer, checkout, ready_shop
from tests.integration.coupon_support import CUSTOMER, Shop
from tests.integration.expiry_support import local_today
from tests.integration.inventory_support import adjust, item, recipe
from tests.integration.order_change_support import key
from tests.integration.purchasing_support import soon

pytestmark = pytest.mark.db


@pytest.fixture
async def papp(make_db_app: DbAppFactory) -> DbApp:
    return await make_db_app(
        RATE_LIMIT_AUTH=1000, RATE_LIMIT_ADMIN=100_000, RATE_LIMIT_DEFAULT=100_000, RATE_LIMIT_USER=100_000
    )


async def menu_ok(app: DbApp, s: Shop, variant: str) -> bool:
    resp = await app.client.get(f"{CUSTOMER}/outlets/{s.outlet}/products", params={"limit": 50})
    v = next(v for p in resp.json()["data"]["items"] for v in p["variants"] if v["id"] == variant)
    assert v["availability"]["reason"] in (None, "OUT_OF_STOCK")
    return bool(v["availability"]["available"])


async def on_hand(app: DbApp, s: Shop, item_id: str) -> int:
    rows = await db_rows(
        app.db,
        "SELECT on_hand FROM inventory_stock WHERE outlet_id = $1 AND item_id = $2",
        uuid.UUID(s.outlet),
        uuid.UUID(item_id),
    )
    return int(rows[0]["on_hand"]) if rows else 0


async def set_stock(app: DbApp, s: Shop, item_id: str, usable: int, expired: int, yesterday: date) -> None:
    """Empty the item, then `usable` (use-by in 5 days) + `expired` (use-by yesterday)."""
    have = await on_hand(app, s, item_id)
    if have:
        await adjust(app, s.root, s.outlet, item_id, -have)
    if usable:
        await adjust(app, s.root, s.outlet, item_id, usable, expires_on=soon(5))
    if expired:
        await adjust(app, s.root, s.outlet, item_id, expired, expires_on=yesterday)


# (scenario, chicken usable, chicken expired, salt usable, portions held by another order)
SCENARIOS = [
    ("exactly three", 300, 0, 30, 0),
    ("one gram short of three", 299, 0, 30, 0),
    ("salt is the scarcest", 1000, 0, 25, 0),
    ("only expired chicken", 0, 500, 30, 0),
    ("expired does not top up", 200, 500, 30, 0),
    ("a held order takes the rest", 500, 0, 50, 3),
]


async def test_menu_add_cart_and_hold_agree_on_every_scenario(papp: DbApp) -> None:
    s = await ready_shop(papp)
    root = s.root
    chicken, salt = await item(papp, root, "CHICKEN"), await item(papp, root, "SALT")
    await recipe(papp, root, s.biryani_small, (chicken, 100), (salt, 10))  # one portion: 100 g chicken + 10 g salt
    yesterday = await local_today(papp, s.outlet) - timedelta(days=1)
    table = []
    for n, (name, usable, expired, salt_g, held) in enumerate(SCENARIOS):
        for qty in (1, 3):
            await set_stock(papp, s, chicken, 100_000, 0, yesterday)  # plenty while the carts are filled
            await set_stock(papp, s, salt, 100_000, 0, yesterday)
            cart_buyer = await buyer(papp, s, f"+9198200{n:02d}{qty}01", (s.biryani_small, qty))
            fresh = await buyer(papp, s, f"+9198200{n:02d}{qty}02")
            holder = await buyer(papp, s, f"+9198200{n:02d}{qty}03", (s.biryani_small, held)) if held else None
            await set_stock(papp, s, chicken, usable, expired, yesterday)
            await set_stock(papp, s, salt, salt_g, 0, yesterday)
            if holder is not None:
                assert (await checkout(papp, holder, key(f"hold-{n}-{qty}"))).status_code == 201
            free_portions = min(max(usable - 100 * held, 0) // 100, max(salt_g - 10 * held, 0) // 10)
            menu = await menu_ok(papp, s, s.biryani_small)
            added = await papp.client.post(
                f"{CART}/items", headers=fresh.headers, json=cart_item(s.outlet, s.biryani_small, qty)
            )
            cart = await papp.client.get(CART, headers=cart_buyer.headers)
            line = next(ln for ln in cart.json()["data"]["lines"] if ln["variant_id"] == s.biryani_small)
            placed = await checkout(papp, cart_buyer, key(f"ref-{n}-{qty}"))
            hold_ok = placed.status_code == 201  # THE reference
            if not hold_ok:
                assert placed.json()["errors"][0]["code"] == "OUT_OF_STOCK", placed.text
            table.append((name, qty, free_portions, menu, added.status_code, line["available"], hold_ok))
            assert hold_ok == (free_portions >= qty), table[-1]
            assert (added.status_code == 200) == hold_ok, (table[-1], added.text)
            assert line["available"] == hold_ok, table[-1]
            assert menu == (free_portions >= 1), table[-1]  # the menu answers for ONE unit
            if hold_ok:  # give the stock back for the next scenario
                await _cancel(papp, cart_buyer, placed)
            if holder is not None:
                await _cancel_all(papp, holder)
    print("\nparity:", *table, sep="\n  ")  # noqa: T201


async def _cancel(app: DbApp, b: Buyer, placed: Any) -> None:
    order = placed.json()["data"]["order"]["id"]
    resp = await app.client.post(
        f"{CUSTOMER}/orders/{order}/cancel",
        headers={**b.headers, "Idempotency-Key": key("undo")},
        json={"reason": "CUSTOMER_CHANGED_MIND"},
    )
    assert resp.status_code == 200, resp.text


async def _cancel_all(app: DbApp, b: Buyer) -> None:
    orders = (await app.client.get(f"{CUSTOMER}/orders", headers=b.headers)).json()["data"]
    for o in orders if isinstance(orders, list) else orders["items"]:
        if o["status"] == "PENDING":
            await app.client.post(
                f"{CUSTOMER}/orders/{o['id']}/cancel",
                headers={**b.headers, "Idempotency-Key": key("undo-all")},
                json={"reason": "CUSTOMER_CHANGED_MIND"},
            )


async def test_one_portion_two_checkouts_at_once_one_hold(papp: DbApp) -> None:
    s = await ready_shop(papp)
    chicken = await item(papp, s.root, "CHICKEN")
    await recipe(papp, s.root, s.biryani_small, (chicken, 100))
    await adjust(papp, s.root, s.outlet, chicken, 200)
    first = await buyer(papp, s, "+919830000001", (s.biryani_small, 1))
    second = await buyer(papp, s, "+919830000002", (s.biryani_small, 1))
    await adjust(papp, s.root, s.outlet, chicken, -100)  # exactly ONE portion left
    results = await asyncio.gather(checkout(papp, first, key("race-1")), checkout(papp, second, key("race-2")))
    codes = Counter(
        "201" if r.status_code == 201 else f"{r.status_code} {r.json()['errors'][0]['code']}" for r in results
    )
    assert codes == {"201": 1, "409 OUT_OF_STOCK": 1}, [r.text for r in results]
    assert await menu_ok(papp, s, s.biryani_small) is False


# ================================================================ the property, at the SQL level
VARIANTS = 3
ITEMS = 3


@settings(max_examples=60, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
# two lines sharing an ingredient: each fits alone (100 <= 150), together they do not (200 > 150): a cart that judged
# lines one by one would say yes and checkout's hold no. Always tried, whatever the random search finds.
@example(recipes=[{0: 100}, {0: 100}, {}], stock=[(150, 0, 0), (0, 0, 0), (0, 0, 0)], qtys=[1, 1, 1])
@given(
    recipes=st.lists(
        st.dictionaries(st.integers(0, ITEMS - 1), st.integers(1, 400), max_size=ITEMS),
        min_size=VARIANTS,
        max_size=VARIANTS,
    ),
    stock=st.lists(
        st.tuples(st.integers(0, 3000), st.integers(0, 1000), st.integers(0, 1000)), min_size=ITEMS, max_size=ITEMS
    ),
    qtys=st.lists(st.integers(1, 6), min_size=VARIANTS, max_size=VARIANTS),
)
async def test_property_the_three_functions_agree_with_an_exact_model(
    papp: DbApp, recipes: list[dict[int, int]], stock: list[tuple[int, int, int]], qtys: list[int]
) -> None:
    """stock: (usable, expired, held) per item; recipes: per variant {item: base units per unit} (empty = untracked)."""
    s = await _shop_once(papp)
    variants = [s.biryani_small, s.biryani_large, s.cola]
    items = await _items_once(papp, s)
    yesterday = date.today() - timedelta(days=400)  # long expired in any time zone
    conn = await asyncpg.connect(papp.db.admin_url.replace("postgresql+asyncpg", "postgresql"))
    try:
        tx = conn.transaction()
        await tx.start()
        o = uuid.UUID(s.outlet)
        await conn.execute("DELETE FROM recipe_lines WHERE variant_id = ANY($1)", [uuid.UUID(v) for v in variants])
        for v, rec in zip(variants, recipes, strict=True):
            for i, per in rec.items():
                await conn.execute(
                    "INSERT INTO recipe_lines (variant_id, item_id, qty) VALUES ($1, $2, $3)",
                    uuid.UUID(v),
                    uuid.UUID(items[i]),
                    per,
                )
        for i, (usable, expired, wanted_held) in enumerate(stock):
            iid = uuid.UUID(items[i])
            await conn.execute("DELETE FROM inventory_batches WHERE outlet_id = $1 AND item_id = $2", o, iid)
            held = min(wanted_held, usable + expired)  # the CHECK: reserved <= on_hand
            await conn.execute(
                "INSERT INTO inventory_stock (id, outlet_id, item_id, on_hand, reserved, reorder_level, low_alerted,"
                " version) VALUES (gen_random_uuid(), $1, $2, $3, $4, 0, false, 1)"
                " ON CONFLICT (outlet_id, item_id) DO UPDATE SET on_hand = $3, reserved = $4",
                o,
                iid,
                usable + expired,
                held,
            )
            for qty, exp in ((usable, date.today() + timedelta(days=400)), (expired, yesterday)):
                if qty:
                    await conn.execute(
                        "INSERT INTO inventory_batches (id, outlet_id, item_id, source, qty_received, qty_remaining,"
                        " expires_on) VALUES (gen_random_uuid(), $1, $2, 'ADJUSTMENT', $3, $3, $4)",
                        o,
                        iid,
                        qty,
                        exp,
                    )
        free = [usable + expired - min(held, usable + expired) - expired for usable, expired, held in stock]
        portions = dict(
            await conn.fetch(
                "SELECT variant_id, portions FROM variant_portions($1, $2)", o, [uuid.UUID(v) for v in variants]
            )
        )
        for v, rec, q in zip(variants, recipes, qtys, strict=True):
            model = min((max(free[i], 0) // per for i, per in rec.items()), default=None)  # None: untracked
            got = portions.get(uuid.UUID(v))
            assert (None if got is None else int(got)) == model, (rec, stock, got, model)
            needs = {uuid.UUID(items[i]): per * q for i, per in rec.items()}
            short = await conn.fetch(
                "SELECT item_id FROM stock_shortage($1, $2, $3)", o, list(needs), list(needs.values())
            )
            hold_ok = not short  # what checkout's hold decides
            assert hold_ok == (model is None or model >= q), (rec, stock, q)
        # the cart: every line together, ingredients summed (what one checkout of the whole cart would hold)
        total: dict[int, int] = {}
        for rec, q in zip(recipes, qtys, strict=True):
            for i, per in rec.items():
                total[i] = total.get(i, 0) + per * q
        short_items = {i for i, need in total.items() if free[i] < need}
        expected = {variants[n] for n, rec in enumerate(recipes) if short_items & set(rec)}
        got_cart = {
            str(r["variant_id"])
            for r in await conn.fetch(
                "SELECT variant_id FROM cart_shortage($1, $2, $3)", o, [uuid.UUID(v) for v in variants], qtys
            )
        }
        assert got_cart == expected, (recipes, stock, qtys)
        await tx.rollback()
    finally:
        await conn.close()


_ONCE: dict[Any, Any] = {}  # Hypothesis runs every example in ONE test call: build the shop and items once


async def _shop_once(app: DbApp) -> Shop:
    if _ONCE.get("app") is not app:
        _ONCE.clear()
        _ONCE["app"] = app
        _ONCE["shop"] = await ready_shop(app)
    shop: Shop = _ONCE["shop"]
    return shop


async def _items_once(app: DbApp, s: Shop) -> list[str]:
    if "items" not in _ONCE:
        _ONCE["items"] = [await item(app, s.root, f"PROP-{n}") for n in range(ITEMS)]
    found: list[str] = _ONCE["items"]
    return found
