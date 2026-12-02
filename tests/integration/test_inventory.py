"""
Inventory (Phase 8a) on Postgres, through the API: the ingredient catalogue and recipes (head office), opening stock and
adjustments by FEFO / FIFO, an order holding its ingredients at checkout and consuming them (FEFO) when cooking starts
(the `inventory-deduct` consumer, exactly once), out of stock at checkout / modify / the counter, release on a cancel
before cooking and consumption on a cancel after it, low-stock events once per crossing, adjustments never below what
orders hold, the optimistic reorder level, the append-only ledger, outlet scope. After each scenario the books agree:
the ledger replays to the stock row and the batches add up to on_hand.
"""

from __future__ import annotations

import uuid
from datetime import date

import asyncpg
import pytest

from app.messaging.base_consumer import Outcome
from tests.conftest import DbApp, DbAppFactory
from tests.integration.cart_support import db_rows, db_val
from tests.integration.checkout_support import buyer, checkout
from tests.integration.inventory_support import (
    INV,
    adjust,
    books,
    call,
    deduct_consumer,
    deliver,
    item,
    outlet_inv,
    recipe,
    status_events,
    stock,
    stock_low_events,
)
from tests.integration.kitchen_support import kitchen, staff
from tests.integration.order_change_support import key, modify
from tests.integration.pos_support import pos
from tests.integration.purchasing_support import soon
from tests.integration.test_cart_pricing import make_combo

pytestmark = pytest.mark.db


@pytest.fixture
async def iapp(make_db_app: DbAppFactory) -> DbApp:
    return await make_db_app(RATE_LIMIT_AUTH=1000, RATE_LIMIT_ADMIN=10_000)


async def test_catalogue_recipes_and_adjustments_by_fefo_and_fifo(iapp: DbApp) -> None:
    k = await kitchen(iapp, chefs=())
    s, root, outlet = k.shop, k.shop.root, k.shop.outlet
    chicken = await item(iapp, root, "CHICKEN")
    rice = await item(iapp, root, "RICE", rule="FIFO")
    dup = await call(iapp, "POST", f"{INV}/items", root, 409, code="chicken", name="Again", unit="g")
    assert dup["code"] == "CONFLICT"
    oil = await item(iapp, root, "OIL", unit="ml")
    await call(iapp, "PATCH", f"{INV}/items/{oil}", root, is_active=False)
    bad = await recipe(iapp, root, s.biryani_small, (oil, 10), expect=422)
    assert bad["code"] == "RECIPE_INVALID"  # inactive ingredient
    twice = await recipe(iapp, root, s.biryani_small, (rice, 10), (rice, 5), expect=422)
    assert twice["code"] == "RECIPE_INVALID"
    set_ = await recipe(iapp, root, s.biryani_small, (rice, 150), (chicken, 100))
    assert set_["tracked"] and sorted((x["code"], x["qty"]) for x in set_["lines"]) == [("CHICKEN", 100), ("RICE", 150)]
    unit_change = await call(iapp, "PATCH", f"{INV}/items/{rice}", root, 422, unit="kg")
    assert unit_change["code"] == "VALIDATION_ERROR"  # the unit never changes
    by_kitchen_manager = await call(iapp, "PUT", f"{INV}/recipes/{s.cola}", k.kitchen_manager.headers, 403, lines=[])
    assert by_kitchen_manager["code"] == "PERMISSION_DENIED"  # recipes are head office's (shared by every outlet)

    # chicken (FEFO): three batches, the one expiring first goes first, no expiry date last
    await adjust(iapp, root, outlet, chicken, 1000, expires_on=date(2026, 11, 20), reason="Opening stock")
    await adjust(iapp, root, outlet, chicken, 500, expires_on=date(2026, 11, 10))
    await adjust(iapp, root, outlet, chicken, 300)
    view = await stock(iapp, root, outlet, chicken)
    assert [(b["expires_on"], b["qty_remaining"]) for b in view["batches"]] == [
        ("2026-11-10", 500),
        ("2026-11-20", 1000),
        (None, 300),
    ]
    out = await adjust(iapp, root, outlet, chicken, -600, reason="Dropped a tray")
    assert (out["on_hand"], out["available"]) == (1200, 1200)
    view = await stock(iapp, root, outlet, chicken)
    assert [(b["expires_on"], b["qty_remaining"]) for b in view["batches"]] == [("2026-11-20", 900), (None, 300)]
    # rice (FIFO): the first received goes first, whatever its date
    await adjust(iapp, root, outlet, rice, 1000, expires_on=date(2027, 1, 1))
    await adjust(iapp, root, outlet, rice, 1000, expires_on=date(2026, 12, 1))
    await adjust(iapp, root, outlet, rice, -1200)
    view = await stock(iapp, root, outlet, rice)
    assert [(b["expires_on"], b["qty_remaining"]) for b in view["batches"]] == [("2026-12-01", 800)]

    kinds = [r["kind"] for r in await call(iapp, "GET", f"{outlet_inv(outlet)}/stock/{chicken}/ledger", root)]
    assert kinds == ["ADJUST_OUT", "ADJUST_OUT", "ADJUST_IN", "ADJUST_IN", "OPENING"]  # newest first, one per batch
    assert await books(iapp, outlet, chicken) == {"on_hand": 1200, "reserved": 0}
    assert await books(iapp, outlet, rice) == {"on_hand": 800, "reserved": 0}
    listing = await call(iapp, "GET", f"{outlet_inv(outlet)}/stock", k.kitchen_manager.headers)
    assert [x["code"] for x in listing] == ["CHICKEN", "RICE"]


async def test_outlet_scope_and_an_append_only_ledger(iapp: DbApp) -> None:
    k = await kitchen(iapp, chefs=())
    s, root, outlet = k.shop, k.shop.root, k.shop.outlet
    chicken = await item(iapp, root, "CHICKEN")
    await adjust(iapp, root, outlet, chicken, 500)
    elsewhere = await staff(iapp, "INVENTORY_MANAGER", s.other_outlet)
    blocked = await call(iapp, "GET", f"{outlet_inv(outlet)}/stock", elsewhere.headers, 403)
    assert blocked["code"] == "PERMISSION_DENIED"  # another outlet's stock
    await call(iapp, "GET", f"{INV}/items", elsewhere.headers)  # the catalogue: readable from any outlet
    conn = await asyncpg.connect(iapp.db.admin_url.replace("postgresql+asyncpg://", "postgresql://"))
    try:
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await conn.execute("UPDATE stock_ledger SET on_hand_delta = 0")
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await conn.execute("DELETE FROM stock_ledger")
    finally:
        await conn.close()
    assert await db_val(iapp.db, "SELECT count(*) FROM audit_logs WHERE action = 'inventory.stock.adjust'") == 1


async def test_an_order_holds_its_ingredients_and_cooking_consumes_them_fefo(iapp: DbApp) -> None:
    k = await kitchen(iapp, chefs=())
    s, root, outlet = k.shop, k.shop.root, k.shop.outlet
    chicken, rice = await item(iapp, root, "CHICKEN"), await item(iapp, root, "RICE", rule="FIFO")
    await recipe(iapp, root, s.biryani_small, (rice, 150), (chicken, 100))
    # use-by dates relative to today (8c-2: a batch past its date is no longer usable, so a fixed date would rot)
    await adjust(iapp, root, outlet, chicken, 150, expires_on=soon(1))
    await adjust(iapp, root, outlet, chicken, 1000, expires_on=soon(18))
    await adjust(iapp, root, outlet, rice, 5000)

    placed = await k.place((s.biryani_small, 2), (s.cola, 1))  # cola has no recipe: untracked
    held = await stock(iapp, root, outlet, chicken)
    assert (held["on_hand"], held["reserved"], held["available"]) == (1150, 200, 950)
    hold = (await db_rows(iapp.db, "SELECT id, status, key FROM stock_holds"))[0]
    assert hold["status"] == "HELD" and hold["key"].startswith("checkout:")
    await k.accept(placed.order_id)
    async with deduct_consumer(iapp) as consumer:
        assert await deliver(consumer, await status_events(consumer)) == []  # CONFIRMED is not cooking yet
        resp = await iapp.client.post(
            k.orders(f"/{placed.order_id}/status"), headers=k.manager.headers, json={"to": "PREPARING"}
        )
        assert resp.status_code == 200, resp.text
        started = await status_events(consumer, "PREPARING")
        assert await deliver(consumer, [*started, *started]) == [Outcome.PROCESSED, Outcome.DUPLICATE]
    after = await stock(iapp, root, outlet, chicken)
    assert (after["on_hand"], after["reserved"]) == (950, 0)
    # FEFO: the 150 expiring tomorrow first, then 50 of the later batch
    assert [(b["expires_on"], b["qty_remaining"]) for b in after["batches"]] == [(soon(18).isoformat(), 950)]
    consumed = await db_rows(
        iapp.db,
        "SELECT on_hand_delta FROM stock_ledger WHERE kind = 'CONSUME' AND item_id = $1 ORDER BY id",
        uuid.UUID(chicken),
    )
    assert [r["on_hand_delta"] for r in consumed] == [-150, -50]
    assert (await db_rows(iapp.db, "SELECT status, order_id FROM stock_holds"))[0]["status"] == "CONSUMED"
    assert await books(iapp, outlet, chicken) == {"on_hand": 950, "reserved": 0}
    assert await books(iapp, outlet, rice) == {"on_hand": 4700, "reserved": 0}
    # a later status (READY) or a cancel attempt changes nothing: the hold is spent
    resp = await iapp.client.post(
        k.orders(f"/{placed.order_id}/status"), headers=k.manager.headers, json={"to": "READY"}
    )
    assert resp.status_code == 200
    async with deduct_consumer(iapp) as consumer:
        assert await deliver(consumer, await status_events(consumer, "READY")) == [Outcome.PROCESSED]
    assert await books(iapp, outlet, chicken) == {"on_hand": 950, "reserved": 0}


async def test_out_of_stock_release_before_cooking_and_consume_after(iapp: DbApp) -> None:
    p = await pos(iapp, chefs=())
    k = p.k
    s, root, outlet = k.shop, k.shop.root, k.shop.outlet
    chicken = await item(iapp, root, "CHICKEN")
    await recipe(iapp, root, s.biryani_small, (chicken, 100))
    await adjust(iapp, root, outlet, chicken, 250)

    # the late buyer fills the cart while stock is free (8c-3a: adding when it is not is refused at once)
    late = await buyer(iapp, s, "+919800000002", (s.biryani_small, 1))
    first = await k.place((s.biryani_small, 2))  # holds 200 of 250
    refused = await checkout(iapp, late, key("oos"))
    assert refused.status_code == 409 and refused.json()["errors"][0]["code"] == "OUT_OF_STOCK", refused.text
    grow = await modify(iapp, first, [(s.biryani_small, 3)])
    assert grow.status_code == 409 and grow.json()["errors"][0]["code"] == "OUT_OF_STOCK", grow.text
    shrink = await modify(iapp, first, [(s.biryani_small, 1)])
    assert shrink.status_code == 200, shrink.text
    assert (await stock(iapp, root, outlet, chicken))["reserved"] == 100  # the hold followed the order
    cancelled = await iapp.client.post(
        f"/api/v1/customer/orders/{first.order_id}/cancel",
        headers={**first.buyer.headers, "Idempotency-Key": key("cancel")},
        json={"reason": "CUSTOMER_CHANGED_MIND"},
    )
    assert cancelled.status_code == 200, cancelled.text
    assert (await stock(iapp, root, outlet, chicken))["reserved"] == 0  # released before cooking
    ok = await checkout(iapp, late, key("oos-again"))
    assert ok.status_code == 201, ok.text
    late_order = ok.json()["data"]["order"]["id"]

    # cooking started, then the outlet cancels BEFORE the consumer got there: the food was made -> consumed
    await k.accept(late_order)
    await iapp.client.post(k.orders(f"/{late_order}/status"), headers=k.manager.headers, json={"to": "PREPARING"})
    staff_cancel = await iapp.client.post(
        k.orders(f"/{late_order}/cancel"), headers=k.manager.headers, json={"reason": "OTHER"}
    )
    assert staff_cancel.status_code == 200, staff_cancel.text
    assert await books(iapp, outlet, chicken) == {"on_hand": 150, "reserved": 0}
    async with deduct_consumer(iapp) as consumer:  # the consumer then finds the hold spent: no double deduction
        await deliver(consumer, await status_events(consumer, "PREPARING"))
    assert await books(iapp, outlet, chicken) == {"on_hand": 150, "reserved": 0}

    # the counter: a bill needing more than is left is refused at send; voided before cooking -> released
    await p.shift(p.k.cashier)  # the same outlet: 150 left, none held
    too_much = await p.bill(p.k.cashier)
    await p.add(too_much, p.k.cashier, p.k.shop.biryani_small, 2)
    no = await p.call("POST", f"/bills/{too_much['id']}/send", p.k.cashier, 409)
    assert no["code"] == "OUT_OF_STOCK"
    one = await p.sent(p.k.cashier, (p.k.shop.biryani_small, 1))
    assert (await stock(iapp, root, p.k.outlet, chicken))["reserved"] == 100
    await p.call("POST", f"/bills/{one['id']}/void", p.k.manager, reason="customer left")
    assert await books(iapp, p.k.outlet, chicken) == {"on_hand": 150, "reserved": 0}


async def test_low_stock_once_per_crossing_and_adjustments_never_below_holds(iapp: DbApp) -> None:
    k = await kitchen(iapp, chefs=())
    s, root, outlet = k.shop, k.shop.root, k.shop.outlet
    chicken = await item(iapp, root, "CHICKEN")
    await recipe(iapp, root, s.biryani_small, (chicken, 100))
    await adjust(iapp, root, outlet, chicken, 1000)
    stale = await iapp.client.put(
        f"{outlet_inv(outlet)}/stock/{chicken}/reorder-level",
        headers=root,
        json={"reorder_level": 750, "expected_version": 99},
    )
    assert stale.status_code == 409 and stale.json()["errors"][0]["code"] == "STALE_VERSION"
    await call(iapp, "PUT", f"{outlet_inv(outlet)}/stock/{chicken}/reorder-level", root, reorder_level=750)

    await k.place((s.biryani_small, 2))  # available 800: still above 750
    assert await stock_low_events(iapp) == []
    await k.place((s.biryani_small, 1))  # available 700: crossed
    await k.place((s.biryani_small, 1))  # available 600: still low, no second event
    events = await stock_low_events(iapp)
    assert [(e["available"], e["reorder_level"]) for e in events] == [(700, 750)]
    refused = await adjust(iapp, root, outlet, chicken, -700, expect=409)
    assert refused["code"] == "STOCK_BELOW_RESERVED"  # 400 are held by orders: at most 600 can go
    await adjust(iapp, root, outlet, chicken, -600)
    assert (await stock(iapp, root, outlet, chicken))["available"] == 0
    await adjust(iapp, root, outlet, chicken, 2000)  # back above: re-armed
    assert (await stock(iapp, root, outlet, chicken))["low"] is False
    await adjust(iapp, root, outlet, chicken, -1500)  # crossed again
    assert len(await stock_low_events(iapp)) == 2
    assert await books(iapp, outlet, chicken) == {"on_hand": 900, "reserved": 400}


async def test_a_combo_holds_its_components_recipes_unless_it_has_its_own(iapp: DbApp) -> None:
    k = await kitchen(iapp, chefs=())
    s, root, outlet = k.shop, k.shop.root, k.shop.outlet
    meal = await make_combo(iapp, s)  # biryani_small + cola
    chicken, syrup = await item(iapp, root, "CHICKEN"), await item(iapp, root, "SYRUP", unit="ml")
    await recipe(iapp, root, s.biryani_small, (chicken, 100))
    await recipe(iapp, root, s.cola, (syrup, 30))
    for ingredient in (chicken, syrup):
        await adjust(iapp, root, outlet, ingredient, 10_000)
    await k.place((meal, 2), (s.biryani_small, 1))
    assert (await stock(iapp, root, outlet, chicken))["reserved"] == 2 * 100 + 100  # via the combo + directly
    assert (await stock(iapp, root, outlet, syrup))["reserved"] == 2 * 30
    await recipe(iapp, root, meal, (chicken, 250))  # the combo's OWN recipe now wins over its components'
    await k.place((meal, 1))
    assert (await stock(iapp, root, outlet, chicken))["reserved"] == 300 + 250
    assert (await stock(iapp, root, outlet, syrup))["reserved"] == 60
    assert await books(iapp, outlet, chicken) == {"on_hand": 10_000, "reserved": 550}
