"""
Expired stock is not usable (Phase 8c-2 Part 0, ADR 0037), on Postgres through the API:
  - ONE definition (`inventory_batch_expired`): use-by is INCLUSIVE (usable all of its day), judged in the OUTLET's
    local date from the DB clock: two outlets whose local dates differ right now disagree about the same batch;
  - a sale never consumes an expired batch while usable stock exists (FEFO would otherwise take it first: it expires
    earliest), and the availability check counts usable stock only: only expired stock left = OUT_OF_STOCK;
  - a hold placed before its batch's use-by midnight that outlives the usable stock is the ONE last-resort case: usable
    batches first, then the expired one, counted in inventory_expired_consumed_total;
  - a transfer never sends expired stock (only usable free stock travels);
  - receiving uses the same outlet-local date (today's use-by accepted, yesterday's refused).
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import date, timedelta

import asyncpg
import pytest

from app.core.metrics import INVENTORY_EXPIRED_CONSUMED
from tests.conftest import DbApp, DbAppFactory
from tests.integration.cart_support import CART, db_rows, db_val
from tests.integration.cart_support import item as cart_item
from tests.integration.checkout_support import buyer, checkout
from tests.integration.inventory_support import (
    adjust,
    books,
    deduct_consumer,
    deliver,
    item,
    recipe,
    status_events,
)
from tests.integration.kitchen_support import Kitchen, kitchen
from tests.integration.order_change_support import key
from tests.integration.purchasing_support import line, soon
from tests.integration.stock_moves_support import moves

pytestmark = pytest.mark.db


@pytest.fixture
async def iapp(make_db_app: DbAppFactory) -> DbApp:
    return await make_db_app(RATE_LIMIT_AUTH=1000, RATE_LIMIT_ADMIN=10_000)


async def local_today(app: DbApp, outlet: str) -> date:
    today: date = await db_val(app.db, "SELECT outlet_local_date($1)", uuid.UUID(outlet))
    return today


async def cook(app: DbApp, k: Kitchen, order_id: str) -> None:
    await k.accept(order_id)
    resp = await app.client.post(k.orders(f"/{order_id}/status"), headers=k.manager.headers, json={"to": "PREPARING"})
    assert resp.status_code == 200, resp.text
    async with deduct_consumer(app) as consumer:
        await deliver(consumer, await status_events(consumer, "PREPARING"))


async def consumed_from(app: DbApp, item_id: str) -> list[tuple[uuid.UUID, int]]:
    rows = await db_rows(
        app.db,
        "SELECT batch_id, on_hand_delta FROM stock_ledger WHERE kind = 'CONSUME' AND item_id = $1 ORDER BY id",
        uuid.UUID(item_id),
    )
    return [(r["batch_id"], r["on_hand_delta"]) for r in rows]


async def batch_of(app: DbApp, outlet: str, item_id: str, expires_on: date) -> uuid.UUID:
    bid: uuid.UUID = await db_val(
        app.db,
        "SELECT id FROM inventory_batches WHERE outlet_id = $1 AND item_id = $2 AND expires_on = $3",
        uuid.UUID(outlet),
        uuid.UUID(item_id),
        expires_on,
    )
    return bid


# ================================================================ the definition
async def test_use_by_is_inclusive_and_judged_in_each_outlets_local_date(iapp: DbApp) -> None:
    k = await kitchen(iapp, chefs=())
    early, late = k.shop.outlet, k.shop.other_outlet
    # UTC+14 and UTC-11: 25 hours apart, so their local dates differ at every instant
    await db_val(iapp.db, "UPDATE outlets SET timezone = 'Pacific/Kiritimati' WHERE id = $1", uuid.UUID(early))
    await db_val(iapp.db, "UPDATE outlets SET timezone = 'Pacific/Pago_Pago' WHERE id = $1", uuid.UUID(late))
    ahead, behind = await local_today(iapp, early), await local_today(iapp, late)
    assert ahead > behind
    expired = "SELECT inventory_batch_expired($1, $2)"
    assert await db_val(iapp.db, expired, behind, uuid.UUID(late)) is False  # its own use-by day: still usable
    assert await db_val(iapp.db, expired, behind, uuid.UUID(early)) is True  # the same date, a day later there
    assert await db_val(iapp.db, expired, behind - timedelta(days=1), uuid.UUID(late)) is True
    assert await db_val(iapp.db, expired, None, uuid.UUID(early)) is False  # no use-by date: never expires


# ================================================================ selling and cooking
async def test_a_sale_never_consumes_an_expired_batch_and_only_expired_is_out_of_stock(iapp: DbApp) -> None:
    k = await kitchen(iapp, chefs=())
    s, root, outlet = k.shop, k.shop.root, k.shop.outlet
    chicken = await item(iapp, root, "CHICKEN")  # FEFO: the expired batch expires earliest, so FEFO alone took it
    await recipe(iapp, root, s.biryani_small, (chicken, 100))
    yesterday = await local_today(iapp, outlet) - timedelta(days=1)
    await adjust(iapp, root, outlet, chicken, 150, expires_on=yesterday)
    await adjust(iapp, root, outlet, chicken, 250, expires_on=soon(5))
    stale = await batch_of(iapp, outlet, chicken, yesterday)
    late = await buyer(iapp, s, "+919800000071", (s.biryani_small, 1))  # its cart is filled while 2 are free

    placed = await k.place((s.biryani_small, 2))
    await cook(iapp, k, placed.order_id)
    assert all(b != stale for b, _ in await consumed_from(iapp, chicken))  # only the usable batch was cooked
    assert sum(q for _, q in await consumed_from(iapp, chicken)) == -200
    assert await db_val(iapp.db, "SELECT qty_remaining FROM inventory_batches WHERE id = $1", stale) == 150
    assert await books(iapp, outlet, chicken) == {"on_hand": 200, "reserved": 0}

    # 200 on hand, 50 usable: a portion of 100 is refused although on_hand - reserved = 200 (add-to-cart and checkout)
    other = await buyer(iapp, s, "+919800000072")
    added = await iapp.client.post(f"{CART}/items", headers=other.headers, json=cart_item(outlet, s.biryani_small, 1))
    assert added.status_code == 409 and added.json()["data"] == {"max_line_qty": 0, "current_line_qty": 0}, added.text
    refused = await checkout(iapp, late, key("expired-only"))
    assert refused.status_code == 409 and refused.json()["errors"][0]["code"] == "OUT_OF_STOCK", refused.text
    assert await books(iapp, outlet, chicken) == {"on_hand": 200, "reserved": 0}


async def test_a_hold_that_outlives_its_usable_stock_takes_usable_first_then_expired(iapp: DbApp) -> None:
    k = await kitchen(iapp, chefs=())
    s, root, outlet = k.shop, k.shop.root, k.shop.outlet
    chicken = await item(iapp, root, "CHICKEN")
    await recipe(iapp, root, s.biryani_small, (chicken, 100))
    today = await local_today(iapp, outlet)
    await adjust(iapp, root, outlet, chicken, 150, expires_on=today)  # usable today (inclusive)
    await adjust(iapp, root, outlet, chicken, 100, expires_on=soon(5))
    placed = await k.place((s.biryani_small, 2))  # 200 held while both batches were usable
    first = await batch_of(iapp, outlet, chicken, today)
    later = await batch_of(iapp, outlet, chicken, soon(5))
    # the local midnight passes before the kitchen starts cooking (the date moved back a day, as time would move on)
    await db_val(iapp.db, "UPDATE inventory_batches SET expires_on = $2 WHERE id = $1", first, today - timedelta(1))
    before = INVENTORY_EXPIRED_CONSUMED._value.get()
    await cook(iapp, k, placed.order_id)
    assert await consumed_from(iapp, chicken) == [(later, -100), (first, -100)]  # usable first, expired last
    assert INVENTORY_EXPIRED_CONSUMED._value.get() - before == 100
    assert await books(iapp, outlet, chicken) == {"on_hand": 50, "reserved": 0}


# ================================================================ transfers and receiving
async def test_a_transfer_never_sends_expired_stock(iapp: DbApp) -> None:
    m = await moves(iapp)
    root, chicken = m.b.root, m.b.chicken
    yesterday = await local_today(iapp, m.a) - timedelta(days=1)
    await adjust(iapp, root, m.a, chicken, 500, expires_on=yesterday)
    await adjust(iapp, root, m.a, chicken, 200, expires_on=soon(4))
    too_much = await m.send((chicken, 300))
    assert too_much.status_code == 409 and too_much.json()["errors"][0]["code"] == "STOCK_BELOW_RESERVED"
    t = await m.sent((chicken, 200))
    stale = await batch_of(iapp, m.a, chicken, yesterday)
    sources = await db_rows(
        iapp.db,
        "SELECT p.source_batch_id FROM stock_transfer_portions p JOIN stock_transfer_lines l ON l.id = p.line_id"
        " WHERE l.transfer_id = $1",
        uuid.UUID(t["id"]),
    )
    assert sources and all(r["source_batch_id"] != stale for r in sources)
    assert await books(iapp, m.a, chicken) == {"on_hand": 500, "reserved": 0}  # only the expired 500 stays


async def test_receiving_judges_use_by_in_the_outlets_local_date(iapp: DbApp) -> None:
    m = await moves(iapp)
    today = await local_today(iapp, m.a)
    for expires_on, status in ((today, 201), (today - timedelta(days=1), 422)):
        po = await m.b.approved((m.b.chicken, 1, 1000, 25000))
        resp = await m.b.receive(po, line(po, m.b.chicken, 1, expires_on=expires_on.isoformat()))
        assert resp.status_code == status, resp.text


# ================================================================ the lock and the snapshot (8c-3a Part 0)
async def test_a_hold_that_waited_for_the_lock_sees_stock_that_expired_meanwhile(iapp: DbApp) -> None:
    """
    READ COMMITTED: a statement that waits on a row lock returns the row's NEW version, but its subqueries keep the
    statement's OLD snapshot. Free stock must be read AFTER the lock (its own statement), or a hold that waited
    behind a transaction that made stock unusable still counts it (8c-3a Part 0: it did, and oversold).
    """
    k = await kitchen(iapp, chefs=())
    s, root, outlet = k.shop, k.shop.root, k.shop.outlet
    chicken = await item(iapp, root, "CHICKEN")
    await recipe(iapp, root, s.biryani_small, (chicken, 100))
    await adjust(iapp, root, outlet, chicken, 400, expires_on=soon(5))
    late = await buyer(iapp, s, "+919800000081", (s.biryani_small, 4))  # wants all 400: the cart check passes
    only = await batch_of(iapp, outlet, chicken, soon(5))
    yesterday = await local_today(iapp, outlet) - timedelta(days=1)
    conn = await asyncpg.connect(iapp.db.admin_url.replace("postgresql+asyncpg", "postgresql"))
    try:
        tx = conn.transaction()
        await tx.start()
        await conn.execute(
            "SELECT 1 FROM inventory_stock WHERE outlet_id = $1 AND item_id = $2 FOR UPDATE",
            uuid.UUID(outlet),
            uuid.UUID(chicken),
        )
        # an ops correction under the stock row lock: the batch's real use-by date was yesterday
        await conn.execute("UPDATE inventory_batches SET expires_on = $2 WHERE id = $1", only, yesterday)
        attempt = asyncio.create_task(checkout(iapp, late, key("waited")))
        await asyncio.sleep(1.0)  # the checkout passed the cart check and now waits on the stock row
        assert not attempt.done()
        await tx.commit()
        resp = await attempt
    finally:
        await conn.close()
    # nothing usable is left: the hold, reading free AFTER the lock, refuses
    assert resp.status_code == 409 and resp.json()["errors"][0]["code"] == "OUT_OF_STOCK", resp.text
