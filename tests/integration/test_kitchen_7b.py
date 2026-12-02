"""
7b on Postgres, through the API: station capacity (a start beyond it -> 409, managers may, the load view), "sold
out" from the kitchen (the SAME per-outlet availability customers' carts and checkout read; the PENDING orders that
contain it), and the auto-reject cutoff ORDER_AUTO_REJECT_NOT_BEFORE.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.db import build_session_factory
from app.modules.orders.outlet import auto_reject_stale
from tests.conftest import DbApp, DbAppFactory, make_settings
from tests.integration.cart_support import CART, db_rows, db_val, item
from tests.integration.coupon_support import sql
from tests.integration.kitchen_support import accepted_with_kots, kitchen, route_category

pytestmark = pytest.mark.db


@pytest.fixture
async def kapp(make_db_app: DbAppFactory) -> DbApp:
    return await make_db_app(RATE_LIMIT_AUTH=1000)


async def test_station_capacity_refuses_a_start_beyond_it_but_not_a_manager(kapp: DbApp) -> None:
    k = await kitchen(kapp, chefs=[(), ()])
    created = await kapp.client.post(
        k.kitchen("/stations"),
        headers=k.kitchen_manager.headers,
        json={"code": "TANDOOR", "name": "Tandoor", "capacity": 1},
    )
    assert created.status_code == 201 and created.json()["data"]["capacity"] == 1
    await route_category(k, k.shop.biryani_cat, "TANDOOR")
    tickets = []
    for _ in range(3):
        _, (t,) = await accepted_with_kots(k, (k.shop.biryani_small, 1))
        tickets.append(t)
    chef_of = {c.chef_id: c for c in k.chefs}
    first = await k.act(tickets[0]["id"], "start", chef_of[tickets[0]["chef_id"]])
    assert first["status"] == "IN_PROGRESS"
    full = await k.act(tickets[1]["id"], "start", chef_of[tickets[1]["chef_id"]], expect=409)
    assert full["code"] == "STATION_AT_CAPACITY"
    rush = await k.act(tickets[1]["id"], "start", k.kitchen_manager)  # kitchen:manage may go beyond (a rush)
    assert rush["status"] == "IN_PROGRESS"
    load = (await kapp.client.get(k.kitchen("/load"), headers=k.chefs[0].headers)).json()["data"]
    assert {r["station_code"]: (r["capacity"], r["queued"], r["cooking"]) for r in load} == {
        "MAIN": (None, 0, 0),
        "TANDOOR": (1, 1, 2),
    }
    await k.act(tickets[0]["id"], "done", chef_of[tickets[0]["chef_id"]])
    await k.act(tickets[1]["id"], "done", k.kitchen_manager)
    third = await k.act(tickets[2]["id"], "start", chef_of[tickets[2]["chef_id"]])  # a free slot again
    assert third["status"] == "IN_PROGRESS"
    station_id = created.json()["data"]["id"]
    lifted = await kapp.client.patch(
        k.kitchen(f"/stations/{station_id}"),
        headers=k.kitchen_manager.headers,
        json={"version": created.json()["data"]["version"], "capacity": None},
    )
    assert lifted.status_code == 200 and lifted.json()["data"]["capacity"] is None
    bad = await kapp.client.post(
        k.kitchen("/stations"),
        headers=k.kitchen_manager.headers,
        json={"code": "GRILL", "name": "Grill", "capacity": 0},
    )
    assert bad.status_code == 422


async def test_sold_out_from_the_kitchen_is_what_customers_see(kapp: DbApp) -> None:
    k = await kitchen(kapp)
    s = k.shop
    pending = await k.place((s.cola, 1), (s.biryani_small, 1))
    url = k.kitchen(f"/availability/{s.cola}")
    cashier = await kapp.client.put(url, headers=k.cashier.headers, json={"available": False})
    assert cashier.status_code == 403  # kitchen:manage
    out = await kapp.client.put(url, headers=k.kitchen_manager.headers, json={"available": False})
    assert out.status_code == 200, out.text
    assert out.json()["data"]["pending_orders"] == [pending.order_id]  # staff decide what to do with it
    added = await kapp.client.post(f"{CART}/items", headers=pending.buyer.headers, json=item(k.outlet, s.cola, 1))
    assert added.status_code == 409 and added.json()["errors"][0]["code"] == "PRODUCT_UNAVAILABLE"  # customers see it
    override = await db_rows(
        kapp.db,
        "SELECT is_available, price_paise FROM outlet_variant_overrides WHERE variant_id = $1",
        uuid.UUID(s.cola),
    )
    assert [(r["is_available"], r["price_paise"]) for r in override] == [(False, None)]  # the price is untouched
    back = await kapp.client.put(url, headers=k.kitchen_manager.headers, json={"available": True})
    assert back.status_code == 200 and back.json()["data"]["available"] is True
    again = await kapp.client.post(f"{CART}/items", headers=pending.buyer.headers, json=item(k.outlet, s.cola, 1))
    assert again.status_code == 200, again.text  # back on sale at once (the outlet's catalog cache was bumped)
    assert await db_val(kapp.db, "SELECT count(*) FROM audit_logs WHERE action = 'outlet_override.set'") == 2


async def test_auto_reject_leaves_orders_older_than_the_cutoff_to_staff(kapp: DbApp) -> None:
    k = await kitchen(kapp)
    backlog = await k.place((k.shop.cola, 1), (k.shop.biryani_small, 1))
    recent = await k.place((k.shop.cola, 1), (k.shop.biryani_small, 1))
    await sql(kapp.db, "UPDATE orders SET pending_at = '2026-01-01' WHERE id = $1", uuid.UUID(backlog.order_id))
    await sql(
        kapp.db,
        "UPDATE orders SET pending_at = now() - interval '11 minutes' WHERE id = $1",
        uuid.UUID(recent.order_id),
    )
    cutoff = datetime.now(UTC) - timedelta(days=1)  # "the outlet queue went live yesterday"
    settings = make_settings(DATABASE_URL=kapp.db.app_url, ORDER_AUTO_REJECT_NOT_BEFORE=cutoff)
    engine = create_async_engine(kapp.db.app_url)
    try:
        run = await auto_reject_stale(build_session_factory(engine), settings)
    finally:
        await engine.dispose()
    assert run.order_ids == [recent.order_id]
    assert [await k.status_of(o.order_id) for o in (backlog, recent)] == ["PENDING", "REJECTED"]
