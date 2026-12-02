"""
Phase 8b-2 wastage and transfers on Postgres (ADR 0035), through the admin API:
  - wastage: by the item's rule or from a named batch, valued at batch cost (uncosted stock counted apart), never
    below what orders hold, TRANSIT_LOSS never by hand, the list with totals per reason, append-only;
  - a transfer received in full: the destination's batches keep each source batch's use-by date, arrival and cost
    share; value conserved; books at BOTH outlets;
  - a short receipt: what is short is the stock that would have gone last (earliest use-by first); the loss is the
    SOURCE's TRANSIT_LOSS wastage, at cost; value conserved;
  - a cancel: everything back into its original batches; each end can only do its own step;
  - dispatch refusals, permissions and the Idempotency-Key.
"""

from __future__ import annotations

import json
import uuid
from datetime import date, timedelta
from typing import Any

import asyncpg
import pytest

from app.core.uow import UnitOfWork
from app.modules.checkout.stock import StockLine
from app.modules.inventory.stock import InventoryStockPort
from tests.conftest import DbApp, DbAppFactory
from tests.integration.cart_support import db_rows, db_val
from tests.integration.inventory_support import adjust, books, call, outlet_inv, recipe, stock
from tests.integration.purchasing_support import soon
from tests.integration.stock_moves_support import conserved, moves, tkey

pytestmark = pytest.mark.db


@pytest.fixture
async def mapp(make_db_app: DbAppFactory) -> DbApp:
    return await make_db_app(RATE_LIMIT_AUTH=1000, RATE_LIMIT_ADMIN=10_000)


async def _events(app: DbApp, event_type: str) -> list[dict[str, Any]]:
    rows = await db_rows(app.db, "SELECT payload FROM outbox_events WHERE event_type = $1 ORDER BY seq", event_type)
    return [json.loads(r["payload"]) if isinstance(r["payload"], str) else r["payload"] for r in rows]


async def _hold(app: DbApp, outlet: str, variant: str, qty: int, key: str = "checkout:held-by-test") -> None:
    async with UnitOfWork(app.container.session_factory) as uow:
        await InventoryStockPort().reserve(uow.session, key, uuid.UUID(outlet), [StockLine(uuid.UUID(variant), qty)])
        await uow.commit()


# ================================================================ wastage
async def test_wastage_by_rule_or_batch_at_cost_never_below_holds(mapp: DbApp) -> None:
    m = await moves(mapp)
    b = m.b
    await adjust(mapp, b.root, m.a, b.chicken, 1000, expires_on=date.today() + timedelta(days=1))  # no cost known
    await m.grn(b.chicken, 6000, 150000, soon(3))
    late = await m.grn(b.chicken, 4000, 120000, soon(9))
    # by the rule (FEFO): the uncosted 1000 expiring tomorrow, then 500 of the 6 kg batch (500 / 6000 of Rs 1500)
    spoiled = await m.waste(b.chicken, 1500, "SPOILED", note="fridge failed")
    assert (spoiled["value_paise"], spoiled["unvalued_qty"], spoiled["batch_id"]) == (12500, 1000, None)
    # from a named batch
    expired = await m.waste(b.chicken, 1000, "EXPIRED", batch_id=late)
    assert (expired["value_paise"], expired["batch_id"]) == (30000, late)
    detail = await stock(mapp, b.buyer.headers, m.a, b.chicken)
    assert [(x["qty_remaining"], x["value_paise"]) for x in detail["batches"]] == [(5500, 137500), (3000, 90000)]
    assert (await m.waste(b.chicken, 3001, batch_id=late, expect=422))["code"] == "WASTAGE_INVALID"  # holds 3000
    # never below what orders hold: 8500 on hand, 7000 held -> 1500 may go, not 1501
    await recipe(mapp, b.root, b.shop.biryani_small, (b.chicken, 1000))
    await _hold(mapp, m.a, b.shop.biryani_small, 7)
    assert (await m.waste(b.chicken, 1501, expect=409))["code"] == "STOCK_BELOW_RESERVED"
    # a named batch must be this item's here and hold the quantity; TRANSIT_LOSS is never typed in
    rice = await m.grn(b.rice, 5000, 30000)
    assert (await m.waste(b.chicken, 10, batch_id=rice, expect=422))["code"] == "WASTAGE_INVALID"
    assert (await m.waste(b.chicken, 10, "TRANSIT_LOSS", expect=422))["code"] == "WASTAGE_INVALID"
    # the outlet manager does not hold inventory:wastage; the kitchen manager does (used above)
    assert (await m.waste(b.chicken, 10, who=b.approver, expect=403))["code"] == "PERMISSION_DENIED"
    assert await books(mapp, m.a, b.chicken) == {"on_hand": 8500, "reserved": 7000}
    listed = await call(mapp, "GET", f"{outlet_inv(m.a)}/wastage", b.approver.headers)
    assert [(t["reason"], t["value_paise"], t["entries"]) for t in listed["totals"]] == [
        ("EXPIRED", 30000, 1),
        ("SPOILED", 12500, 1),
    ]
    assert [e["reason"] for e in listed["entries"]] == ["EXPIRED", "SPOILED"]  # newest first
    only = await call(mapp, "GET", f"{outlet_inv(m.a)}/wastage?reason=EXPIRED", b.approver.headers)
    assert [t["reason"] for t in only["totals"]] == ["EXPIRED"] and len(only["entries"]) == 1
    ledger = await call(mapp, "GET", f"{outlet_inv(m.a)}/stock/{b.chicken}/ledger", b.buyer.headers)
    assert [x["kind"] for x in ledger if x["kind"] == "WASTAGE"] == ["WASTAGE"] * 3  # one per batch touched
    assert [e["value_paise"] for e in await _events(mapp, "WastageRecorded")] == [12500, 30000]
    for sql in ("UPDATE wastage_entries SET value_paise = 0", "DELETE FROM wastage_entries"):
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await db_val(mapp.db, sql)


# ================================================================ transfers
async def test_a_transfer_received_in_full_carries_dates_costs_and_arrival(mapp: DbApp) -> None:
    m = await moves(mapp)
    b = m.b
    first = await m.grn(b.chicken, 6000, 150000, soon(3))
    await m.grn(b.chicken, 4000, 120000, soon(9))
    rice = await m.grn(b.rice, 10000, 60000)
    t = await m.sent((b.chicken, 7000), (b.rice, 4000))
    assert (t["status"], t["value_paise"], t["replayed"]) == ("IN_TRANSIT", 150000 + 30000 + 24000, False)
    chicken_line = next(ln for ln in t["lines"] if ln["item_id"] == b.chicken)
    assert [(p["source_batch_id"] == first, p["qty"], p["cost_paise"]) for p in chicken_line["portions"]] == [
        (True, 6000, 150000),
        (False, 1000, 30000),
    ]
    assert await books(mapp, m.a, b.chicken) == {"on_hand": 3000, "reserved": 0}
    assert await books(mapp, m.a, b.rice) == {"on_hand": 6000, "reserved": 0}
    # B's manager sees it as incoming; A's lists it as outgoing
    incoming = await call(mapp, "GET", f"{outlet_inv(m.other)}/transfers?direction=in", m.b_manager.headers)
    assert [x["id"] for x in incoming] == [t["id"]]
    assert await call(mapp, "GET", f"{outlet_inv(m.other)}/transfers?direction=out", m.b_manager.headers) == []
    got = await m.receive(t)
    assert (got["status"], got["received_value_paise"]) == ("RECEIVED", t["value_paise"])
    assert await conserved(mapp, t["id"]) == {"sent": 204000, "arrived": 204000, "lost": 0, "lost_qty": 0}
    at_b = await stock(mapp, m.b_manager.headers, m.other, b.chicken)
    assert [(x["source"], x["expires_on"], x["qty_remaining"], x["cost_paise"]) for x in at_b["batches"]] == [
        ("TRANSFER_IN", soon(3).isoformat(), 6000, 150000),
        ("TRANSFER_IN", soon(9).isoformat(), 1000, 30000),
    ]
    arrival = await db_rows(
        mapp.db,
        "SELECT a.received_at = b.received_at AS same FROM inventory_batches a, inventory_batches b"
        " WHERE a.id = $1 AND b.outlet_id = $2 AND b.item_id = $3",
        uuid.UUID(rice),
        uuid.UUID(m.other),
        uuid.UUID(b.rice),
    )
    assert [r["same"] for r in arrival] == [True]  # FIFO order carries on at B
    for outlet, item in ((m.a, b.chicken), (m.a, b.rice), (m.other, b.chicken), (m.other, b.rice)):
        await books(mapp, outlet, item)
    assert await books(mapp, m.other, b.rice) == {"on_hand": 4000, "reserved": 0}
    kinds = {
        x["kind"]
        for x in await call(mapp, "GET", f"{outlet_inv(m.other)}/stock/{b.chicken}/ledger", m.b_manager.headers)
    }
    assert kinds == {"TRANSFER_IN"}
    assert [e["status"] for e in await _events(mapp, "TransferDispatched")] == ["IN_TRANSIT"]
    assert [e["status"] for e in await _events(mapp, "TransferReceived")] == ["RECEIVED"]
    # final: neither end can move it again
    assert (await m.receive(got, expect=409))["code"] == "INVALID_STATE_TRANSITION"
    assert (await m.cancel(got, expect=409))["code"] == "INVALID_STATE_TRANSITION"


async def test_a_short_receipt_is_the_sources_transit_loss_at_cost(mapp: DbApp) -> None:
    m = await moves(mapp)
    b = m.b
    await m.grn(b.chicken, 6000, 150000, soon(3))
    await m.grn(b.chicken, 4000, 120000, soon(9))
    t = await m.sent((b.chicken, 8000))  # 6000 of the first batch (Rs 1500) + 2000 of the second (Rs 600)
    got = await m.receive(t, (b.chicken, 5000))  # 3 kg missing: what would have gone last is what is short
    portions = got["lines"][0]["portions"]
    assert [(p["qty"], p["qty_received"]) for p in portions] == [(6000, 5000), (2000, 0)]
    assert await conserved(mapp, t["id"]) == {"sent": 210000, "arrived": 125000, "lost": 85000, "lost_qty": 3000}
    at_b = await stock(mapp, m.b_manager.headers, m.other, b.chicken)
    assert [(x["expires_on"], x["qty_remaining"], x["cost_paise"]) for x in at_b["batches"]] == [
        (soon(3).isoformat(), 5000, 125000)
    ]
    loss = await call(mapp, "GET", f"{outlet_inv(m.a)}/wastage?reason=TRANSIT_LOSS", b.buyer.headers)
    assert [(e["qty"], e["value_paise"], e["transfer_id"]) for e in loss["entries"]] == [(3000, 85000, t["id"])]
    assert await call(mapp, "GET", f"{outlet_inv(m.other)}/wastage", m.b_manager.headers) == {
        "totals": [],
        "entries": [],
    }
    assert [e["reason"] for e in await _events(mapp, "WastageRecorded")] == ["TRANSIT_LOSS"]
    assert await books(mapp, m.a, b.chicken) == {"on_hand": 2000, "reserved": 0}
    assert await books(mapp, m.other, b.chicken) == {"on_hand": 5000, "reserved": 0}
    # more than was sent / an item not on it
    t2 = await m.sent((b.chicken, 500))
    assert (await m.receive(t2, (b.chicken, 501), expect=422))["code"] == "TRANSFER_INVALID"
    assert (await m.receive(t2, (b.rice, 0), expect=422))["code"] == "TRANSFER_INVALID"


async def test_a_cancel_puts_everything_back_in_its_batches(mapp: DbApp) -> None:
    m = await moves(mapp)
    b = m.b
    batch = await m.grn(b.chicken, 6000, 150000, soon(3))
    t = await m.sent((b.chicken, 4000))
    assert await books(mapp, m.a, b.chicken) == {"on_hand": 2000, "reserved": 0}
    # each end does its own step only: the destination cannot cancel, the source cannot receive
    wrong_cancel = await call(
        mapp,
        "POST",
        f"{outlet_inv(m.other)}/transfers/{t['id']}/cancel",
        m.b_manager.headers,
        404,
        version=t["version"],
        reason="not mine",
    )
    assert wrong_cancel["code"] == "NOT_FOUND"
    wrong_receive = await call(
        mapp, "POST", f"{outlet_inv(m.a)}/transfers/{t['id']}/receive", b.buyer.headers, 404, version=t["version"]
    )
    assert wrong_receive["code"] == "NOT_FOUND"
    assert (await m.cancel({**t, "version": t["version"] + 5}, expect=409))["code"] == "STALE_VERSION"
    done = await m.cancel(t)
    assert (done["status"], done["cancel_reason"]) == ("CANCELLED", "not needed any more")
    detail = await stock(mapp, b.buyer.headers, m.a, b.chicken)
    assert [(x["id"], x["qty_remaining"], x["value_paise"]) for x in detail["batches"]] == [(batch, 6000, 150000)]
    assert await books(mapp, m.a, b.chicken) == {"on_hand": 6000, "reserved": 0}
    assert await conserved(mapp, t["id"]) == {"sent": 100000, "arrived": 0, "lost": 0, "lost_qty": 0}
    assert (await m.receive(done, expect=409))["code"] == "INVALID_STATE_TRANSITION"
    assert await db_val(mapp.db, "SELECT count(*) FROM inventory_stock WHERE outlet_id = $1", uuid.UUID(m.other)) == 0
    assert [e["status"] for e in await _events(mapp, "TransferCancelled")] == ["CANCELLED"]


async def test_dispatch_refusals_permissions_and_the_idempotency_key(mapp: DbApp) -> None:
    m = await moves(mapp)
    b = m.b
    await m.grn(b.chicken, 6000, 150000, soon(3))

    async def refused(resp: Any, status: int, code: str) -> None:
        assert resp.status_code == status, resp.text
        assert resp.json()["errors"][0]["code"] == code

    await refused(await m.send((b.chicken, 10), to=m.a), 422, "TRANSFER_INVALID")
    await refused(await m.send((b.chicken, 10), to=str(uuid.uuid4())), 422, "TRANSFER_INVALID")
    await refused(await m.send((b.chicken, 10), (b.chicken, 5)), 422, "TRANSFER_INVALID")
    await refused(await m.send((b.chicken, 6001)), 409, "STOCK_BELOW_RESERVED")
    await refused(await m.send((b.rice, 1)), 409, "STOCK_BELOW_RESERVED")  # no stock of it here at all
    await refused(await m.send((b.chicken, 10), who=m.b_manager), 403, "PERMISSION_DENIED")  # B's staff at A
    await refused(await m.send((b.chicken, 10), who=m.a_kitchen), 403, "PERMISSION_DENIED")  # no transfer right
    assert await db_val(mapp.db, "SELECT count(*) FROM stock_transfers") == 0
    idem = tkey()
    first = await m.send((b.chicken, 1000), idem=idem)
    again = await m.send((b.chicken, 1000), idem=idem)
    assert first.status_code == again.status_code == 201, again.text
    assert again.json()["data"]["replayed"] is True and again.json()["data"]["id"] == first.json()["data"]["id"]
    await refused(await m.send((b.chicken, 999), idem=idem), 409, "IDEMPOTENCY_KEY_REUSED")
    assert await db_val(mapp.db, "SELECT count(*) FROM stock_transfers") == 1
    assert await books(mapp, m.a, b.chicken) == {"on_hand": 5000, "reserved": 0}
    audits = await db_val(mapp.db, "SELECT count(*) FROM audit_logs WHERE action = 'inventory.transfer.dispatch'")
    assert audits == 1
