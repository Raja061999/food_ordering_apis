"""
Phase 8c-1 stock counts on Postgres (ADR 0036), through the admin API:
  - a full count is BLIND while OPEN; each line keeps the system quantity of the moment it was counted, so stock that
    moves while people count is kept: posting applies counted - system to TODAY's stock; a loss is valued at batch
    cost by the item's rule; the books agree; StockCounted;
  - a cycle count that FINDS stock: a COUNT batch costed at the newest shelf cost; found stock with no known cost
    needs four eyes, and the opener, a counter and the submitter are all refused (403); head office posts; the DB
    CHECK backs the opener / submitter;
  - refusals: permissions, nothing to count, one live count per outlet, an item not on the count, uncounted lines,
    another outlet's count, counting after submit, a stale version, posting below what orders hold (409, naming the
    item), cancel (nothing applied; a new count may start), a large loss posted by a second inventory manager.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import asyncpg
import pytest

from tests.conftest import DbApp, DbAppFactory
from tests.integration.cart_support import db_rows, db_val
from tests.integration.inventory_support import books, call, item, outlet_inv, recipe, stock
from tests.integration.purchasing_support import soon
from tests.integration.stock_counts_support import counting, lines_of
from tests.integration.test_stock_moves import _hold

pytestmark = pytest.mark.db


@pytest.fixture
async def mapp(make_db_app: DbAppFactory) -> DbApp:
    return await make_db_app(RATE_LIMIT_AUTH=1000, RATE_LIMIT_ADMIN=10_000)


async def _events(app: DbApp, event_type: str) -> list[dict[str, Any]]:
    rows = await db_rows(app.db, "SELECT payload FROM outbox_events WHERE event_type = $1 ORDER BY seq", event_type)
    return [json.loads(r["payload"]) if isinstance(r["payload"], str) else r["payload"] for r in rows]


async def test_a_blind_full_count_keeps_what_moved_while_counting(mapp: DbApp) -> None:
    k = await counting(mapp)
    b = k.m.b
    await k.m.grn(b.chicken, 6000, 150000, soon(3))
    await k.m.grn(b.chicken, 4000, 120000, soon(9))
    await k.m.grn(b.rice, 10000, 60000)
    c = await k.open(note="month end")
    assert (c["status"], c["full"], c["counted_lines"]) == ("OPEN", True, 0)
    assert set(lines_of(c)) == {b.chicken, b.rice}
    c = await k.record(c, (b.chicken, 9500))  # 500 g missing (the system has 10000 now)
    blind = lines_of(c)[b.chicken]
    assert (blind["counted_qty"], blind["system_qty"], blind["variance_qty"]) == (9500, None, None)  # blind
    # the kitchen keeps working: 1 kg thrown away AFTER the chicken was counted
    await k.m.waste(b.chicken, 1000, "SPOILED")
    c = await k.record(c, (b.rice, 10000))
    c = await k.step(c, "submit")
    seen = lines_of(c)
    assert (seen[b.chicken]["system_qty"], seen[b.chicken]["variance_qty"]) == (10000, -500)
    assert (seen[b.rice]["system_qty"], seen[b.rice]["variance_qty"]) == (10000, 0)
    # small (Rs 125 < Rs 2,000): the person who counted may post it
    c = await k.step(c, "post")
    assert (c["status"], c["loss_value_paise"], c["gain_value_paise"], c["needs_review"]) == ("POSTED", 12500, 0, False)
    posted = lines_of(c)
    assert (posted[b.chicken]["applied_qty"], posted[b.chicken]["value_paise"]) == (-500, 12500)
    assert (posted[b.rice]["applied_qty"], posted[b.rice]["value_paise"]) == (0, 0)
    # 10000 - 1000 wasted meanwhile - 500 the count found missing (the waste was NOT undone by the count)
    assert await books(mapp, k.a, b.chicken) == {"on_hand": 8500, "reserved": 0}
    assert await books(mapp, k.a, b.rice) == {"on_hand": 10000, "reserved": 0}
    detail = await stock(mapp, k.buyer.headers, k.a, b.chicken)
    assert [(x["qty_remaining"], x["value_paise"]) for x in detail["batches"]] == [(4500, 112500), (4000, 120000)]
    ledger = await call(mapp, "GET", f"{outlet_inv(k.a)}/stock/{b.chicken}/ledger", k.buyer.headers)
    assert [(x["kind"], x["on_hand_delta"]) for x in ledger if x["kind"].startswith("COUNT")] == [("COUNT_OUT", -500)]
    events = await _events(mapp, "StockCounted")
    assert [(e["loss_value_paise"], [ln["qty"] for ln in e["lines"]]) for e in events] == [(12500, [-500])]
    listed = await call(mapp, "GET", f"{outlet_inv(k.a)}/counts?status=POSTED", b.approver.headers)  # read only
    assert [x["id"] for x in listed] == [c["id"]]
    assert (await k.step(c, "post", expect=409))["code"] == "INVALID_STATE_TRANSITION"  # posted once only
    actions = await db_rows(mapp.db, "SELECT action FROM audit_logs WHERE action LIKE 'inventory.count.%' ORDER BY id")
    assert [r["action"].removeprefix("inventory.count.") for r in actions] == [
        "open",
        "record",
        "record",
        "submit",
        "post",
    ]


async def test_found_stock_is_costed_at_the_shelf_and_unknown_cost_needs_four_eyes(mapp: DbApp) -> None:
    k = await counting(mapp)
    b = k.m.b
    await k.m.grn(b.rice, 10000, 60000)
    salt = await item(mapp, b.root, "SALT-8C1")  # never stocked at A: no stock row, no cost known
    c = await k.open(b.rice, salt)
    assert (c["full"], sorted(lines_of(c))) == (False, sorted([b.rice, salt]))
    await k.record(c, (b.rice, 10200))  # the buyer counts rice: +200 g
    c = await k.record(c, (salt, 500), who=k.second)  # the second manager counts the salt: +500 g of unknown cost
    c = await k.step(c, "submit")
    for who in (k.buyer, k.second):  # opener + submitter, and a counter
        assert (await k.step(c, "post", who=who, expect=403))["code"] == "COUNT_SELF_APPROVAL"
    assert await books(mapp, k.a, b.rice) == {"on_hand": 10000, "reserved": 0}  # nothing applied by the refusals
    c = await k.step(c, "post", who=b.root)  # head office: did not open, count or submit it
    assert (c["loss_value_paise"], c["gain_value_paise"], c["needs_review"]) == (0, 1200, True)
    posted = lines_of(c)
    assert (posted[b.rice]["applied_qty"], posted[b.rice]["value_paise"], posted[b.rice]["unvalued_qty"]) == (
        200,
        1200,  # 200 g at the shelf cost: Rs 600 / 10 kg
        0,
    )
    assert (posted[salt]["applied_qty"], posted[salt]["value_paise"], posted[salt]["unvalued_qty"]) == (500, 0, 500)
    rice = await stock(mapp, k.buyer.headers, k.a, b.rice)
    assert sorted((x["source"], x["qty_remaining"], x["cost_paise"]) for x in rice["batches"]) == [
        ("COUNT", 200, 1200),
        ("GRN", 10000, 60000),
    ]
    assert await books(mapp, k.a, salt) == {"on_hand": 500, "reserved": 0}
    salt_batches = await stock(mapp, k.buyer.headers, k.a, salt)
    assert [(x["source"], x["cost_paise"]) for x in salt_batches["batches"]] == [("COUNT", None)]
    # the database refuses a posted large count whose poster opened or submitted it
    with pytest.raises(asyncpg.CheckViolationError):
        await db_val(mapp.db, "UPDATE stock_counts SET posted_by = opened_by WHERE id = $1", uuid.UUID(c["id"]))


async def test_refusals_cancel_and_a_large_loss_posted_by_a_second_manager(mapp: DbApp) -> None:
    k = await counting(mapp)
    b = k.m.b
    assert (await k.open(who=b.approver, expect=403))["code"] == "PERMISSION_DENIED"  # inventory:read only
    assert (await k.open(expect=422))["code"] == "COUNT_INVALID"  # nothing stocked here yet
    await k.m.grn(b.chicken, 10000, 500000, soon(5))  # Rs 50 per 100 g
    c = await k.open()
    assert (await k.open(b.rice, expect=409))["code"] == "COUNT_ALREADY_OPEN"  # one live count per outlet
    assert (await k.record(c, (b.rice, 5), expect=422))["code"] == "COUNT_INVALID"  # rice is not on this count
    assert (await k.step(c, "submit", expect=422))["code"] == "COUNT_INVALID"  # chicken not counted yet
    other = await call(
        mapp, "GET", f"{outlet_inv(k.m.other)}/counts/{c['id']}", k.m.b_manager.headers, 404
    )  # another outlet's count does not exist there
    assert other["code"] == "NOT_FOUND"
    c = await k.record(c, (b.chicken, 2000))
    assert (await k.step({**c, "version": c["version"] + 3}, "submit", expect=409))["code"] == "STALE_VERSION"
    c = await k.step(c, "submit")
    assert (await k.record(c, (b.chicken, 2100), expect=409))["code"] == "INVALID_STATE_TRANSITION"
    # never below what open orders hold: 3 portions x 1 kg held, the count would leave 2 kg
    await recipe(mapp, b.root, b.shop.biryani_small, (b.chicken, 1000))
    await _hold(mapp, k.a, b.shop.biryani_small, 3)
    code = await db_val(mapp.db, "SELECT code FROM inventory_items WHERE id = $1", uuid.UUID(b.chicken))
    refused = await k.step(c, "post", who=k.second, expect=409)
    assert refused["code"] == "STOCK_BELOW_RESERVED" and code in refused["detail"], refused
    # cancel: nothing was applied; a new count may start
    gone = await k.step(c, "cancel", reason="recount after dinner")
    assert (gone["status"], gone["cancel_reason"]) == ("CANCELLED", "recount after dinner")
    assert (await k.step(gone, "post", who=k.second, expect=409))["code"] == "INVALID_STATE_TRANSITION"
    assert await books(mapp, k.a, b.chicken) == {"on_hand": 10000, "reserved": 3000}
    # a large loss (4.1 kg = Rs 2,050 > Rs 2,000): the counter may not post it, a second manager may
    c = await k.open(b.chicken)
    c = await k.record(c, (b.chicken, 5900))
    c = await k.step(c, "submit")
    assert (await k.step(c, "post", expect=403))["code"] == "COUNT_SELF_APPROVAL"
    c = await k.step(c, "post", who=k.second)
    assert (c["loss_value_paise"], c["needs_review"], c["posted_by"]) == (205000, True, str(k.second.admin_id))
    assert await books(mapp, k.a, b.chicken) == {"on_hand": 5900, "reserved": 3000}
    states = await db_rows(mapp.db, "SELECT status FROM stock_counts ORDER BY id")
    assert [r["status"] for r in states] == ["CANCELLED", "POSTED"]
