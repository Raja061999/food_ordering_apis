"""
7c-1 concurrency on Postgres, through the API (each request its own pooled connection):
  - two terminals adding to ONE bill at once: every add lands once, quantities add up (the bill row lock);
  - a cashier tapping "open shift" twice at once: one shift (the partial UNIQUE index), one 409;
  - "send" twice at once: one order (the bill lock + uq_orders_pos_bill);
  - two undos at once: two different commands are undone (LIFO under the lock), never the same one twice.
"""

from __future__ import annotations

import asyncio

import pytest

from tests.conftest import DbApp, DbAppFactory
from tests.integration.cart_support import db_val
from tests.integration.pos_support import pos

pytestmark = pytest.mark.db


@pytest.fixture
async def papp(make_db_app: DbAppFactory) -> DbApp:
    return await make_db_app(RATE_LIMIT_AUTH=1000, RATE_LIMIT_ADMIN=10_000)


async def test_two_terminals_adding_to_one_bill_lose_nothing(papp: DbApp) -> None:
    p = await pos(papp)
    s, c, c2 = p.k.shop, p.k.cashier, p.cashier2
    await p.shift(c)
    await p.shift(c2)
    bill = await p.bill(c)
    url = p.url(f"/bills/{bill['id']}/items")
    calls = [
        papp.client.post(url, headers=who.headers, json={"variant_id": variant, "qty": 1})
        for who in (c, c2)
        for variant in (s.cola, s.biryani_small)
        for _ in range(5)
    ]
    results = await asyncio.gather(*calls)
    assert [r.status_code for r in results] == [200] * 20, [r.text for r in results if r.status_code != 200]
    view = await p.call("GET", f"/bills/{bill['id']}", c)
    assert sorted((ln["variant_id"], ln["qty"]) for ln in view["lines"]) == sorted(
        [(s.cola, 10), (s.biryani_small, 10)]
    )  # two lines (merged), every add counted
    assert view["version"] == 21  # 1 at open + 20 serialised changes
    assert await db_val(papp.db, "SELECT count(*) FROM command_log WHERE kind = 'ADD_ITEM'") == 20


async def test_a_double_open_shift_opens_one(papp: DbApp) -> None:
    p = await pos(papp)
    c = p.k.cashier
    a, b = await asyncio.gather(
        papp.client.post(p.url("/shifts"), headers=c.headers, json={"opening_float_paise": 100}),
        papp.client.post(p.url("/shifts"), headers=c.headers, json={"opening_float_paise": 100}),
    )
    assert sorted([a.status_code, b.status_code]) == [201, 409]
    assert await db_val(papp.db, "SELECT count(*) FROM pos_shifts WHERE status = 'OPEN'") == 1


async def test_a_double_send_makes_one_order_and_concurrent_undos_undo_two_commands(papp: DbApp) -> None:
    p = await pos(papp)
    s, c = p.k.shop, p.k.cashier
    await p.shift(c)
    bill = await p.bill(c)
    for variant in (s.cola, s.biryani_small, s.biryani_large):
        await p.add(bill, c, variant, 1)
    undo = p.url(f"/bills/{bill['id']}/undo")
    u1, u2 = await asyncio.gather(
        papp.client.post(undo, headers=c.headers, json={}), papp.client.post(undo, headers=c.headers, json={})
    )
    assert (u1.status_code, u2.status_code) == (200, 200)
    left = await p.call("GET", f"/bills/{bill['id']}", c)
    assert [ln["variant_id"] for ln in left["lines"]] == [s.cola]  # the last two adds undone, each once
    undone = await db_val(papp.db, "SELECT count(DISTINCT undoes_id) FROM command_log WHERE undoes_id IS NOT NULL")
    assert undone == 2
    send = p.url(f"/bills/{bill['id']}/send")
    r1, r2 = await asyncio.gather(
        papp.client.post(send, headers=c.headers, json={}), papp.client.post(send, headers=c.headers, json={})
    )
    assert (r1.status_code, r2.status_code) == (200, 200)
    assert r1.json()["data"]["order_id"] == r2.json()["data"]["order_id"]
    assert await db_val(papp.db, "SELECT count(*) FROM orders WHERE channel = 'POS'") == 1
    assert await db_val(papp.db, "SELECT count(*) FROM outbox_events WHERE event_type = 'OrderConfirmed'") == 1
