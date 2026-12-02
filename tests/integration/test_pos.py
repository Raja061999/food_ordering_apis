"""
POS (7c-1) on Postgres, through the API: shifts (one open per cashier, cash in / out), counter bills edited by undoable
Commands (add / merge / change / remove, discount within the cap, hold / resume across cashiers, void), LIFO undo,
send to the kitchen (a POS order born CONFIRMED -> OrderConfirmed -> the 7a KOT consumer), a sent bill's void (order
cancelled, tickets voided), outlet scope and permissions, sold-out lines.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from app.messaging.base_consumer import Outcome
from tests.conftest import DbApp, DbAppFactory
from tests.integration.cart_support import db_rows, db_val
from tests.integration.kitchen_support import deliver, kot_consumer, order_events
from tests.integration.pos_support import pos

pytestmark = pytest.mark.db


@pytest.fixture
async def papp(make_db_app: DbAppFactory) -> DbApp:
    return await make_db_app(RATE_LIMIT_AUTH=1000)


async def test_a_takeaway_bill_from_shift_to_kitchen(papp: DbApp) -> None:
    p = await pos(papp)
    s, cashier = p.k.shop, p.k.cashier
    none_yet = await p.call("POST", "/bills", cashier, 409, fulfilment="TAKEAWAY")
    assert none_yet["code"] == "POS_SHIFT_REQUIRED"
    shift = await p.shift(cashier)
    assert (shift["status"], shift["expected_cash_paise"]) == ("OPEN", 200_000)
    bill = await p.bill(cashier, customer_name="Ravi")
    assert (bill["status"], bill["lines"], bill["sendable"]) == ("OPEN", [], False)
    bill = await p.add(bill, cashier, s.cola, 2)
    bill = await p.add(bill, cashier, s.biryani_small, 1)
    bill = await p.add(bill, cashier, s.cola, 1)  # the same variant: adds up on its line
    assert [(ln["line_no"], ln["qty"]) for ln in bill["lines"]] == [(1, 3), (2, 1)]
    bill = await p.call("PATCH", f"/bills/{bill['id']}/items/2", cashier, qty=2)
    bill = await p.call("PUT", f"/bills/{bill['id']}/discount", cashier, percent_bps=1000)
    pricing = bill["pricing"]
    gross = 3 * 5000 + 2 * 19900
    assert pricing["items_subtotal_paise"] == gross and pricing["item_discount_paise"] == gross // 10
    assert sum(ln["discount_paise"] for ln in pricing["lines"]) == gross // 10  # allocated across the lines
    fees = {f["kind"]: f for f in pricing["fees"]}
    assert fees["DELIVERY"]["net_paise"] == 0 and fees["PACKAGING"]["net_paise"] > 0  # takeaway: packed
    assert (pricing["supply_kind"], pricing["place_of_supply_assumed"]) == ("INTRA_STATE", False)
    assert bill["sendable"] is True

    sent = await p.call("POST", f"/bills/{bill['id']}/send", cashier)
    order_id = sent["order_id"]
    assert sent["status"] == "SENT" and order_id
    again = await p.call("POST", f"/bills/{bill['id']}/send", cashier)
    assert again["order_id"] == order_id  # a double tap: the same order
    assert await db_val(papp.db, "SELECT count(*) FROM orders WHERE channel = 'POS'") == 1
    late = await p.add(sent, cashier, s.cola, 1, expect=409)
    assert late["code"] == "POS_BILL_NOT_EDITABLE"
    order = (
        await db_rows(
            papp.db,
            "SELECT status, channel, fulfilment, customer_id, customer_name, payment_method, payment_status,"
            " item_discount_paise, coupon_id, grand_total_paise, payable_paise, pos_bill_id FROM orders WHERE id = $1",
            uuid.UUID(order_id),
        )
    )[0]
    assert (order["status"], order["channel"], order["fulfilment"]) == ("CONFIRMED", "POS", "TAKEAWAY")
    assert (order["customer_id"], order["customer_name"], order["payment_method"]) == (None, "Ravi", None)
    assert (order["payment_status"], order["item_discount_paise"], order["coupon_id"]) == ("PENDING", gross // 10, None)
    assert order["payable_paise"] == order["grand_total_paise"] == pricing["grand_total_paise"]
    assert str(order["pos_bill_id"]) == bill["id"]
    async with kot_consumer(papp) as consumer:
        confirmed = await order_events(consumer, "OrderConfirmed")
        assert [(e.aggregate_version, e.payload["channel"], e.payload["fulfilment"]) for e in confirmed] == [
            (1, "POS", "TAKEAWAY")
        ]
        assert await deliver(consumer, confirmed) == [Outcome.PROCESSED]
    tickets = await p.k.kots()
    assert [(t["order_id"], sorted(i["qty"] for i in t["items"])) for t in tickets] == [(order_id, [2, 3])]
    history = await p.call("GET", f"/bills/{bill['id']}/commands", cashier)
    assert [c["kind"] for c in history] == ["ADD_ITEM", "ADD_ITEM", "ADD_ITEM", "CHANGE_QTY", "APPLY_DISCOUNT"]
    audit = await db_rows(papp.db, "SELECT action, count(*) n FROM audit_logs WHERE action LIKE 'pos.%' GROUP BY 1")
    assert {r["action"]: r["n"] for r in audit} == {
        "pos.shift.open": 1,
        "pos.bill.open": 1,
        "pos.bill.command": 5,
        "pos.bill.send": 2,
    }


async def test_a_stale_screen_is_refused_even_after_a_line_only_change(papp: DbApp) -> None:
    p = await pos(papp)
    s, c = p.k.shop, p.k.cashier
    await p.shift(c)
    bill = await p.bill(c)
    v = bill["version"]
    bill = await p.add(bill, c, s.cola, 2, expected_version=v)
    stale = await p.add(bill, c, s.cola, 1, expected_version=v, expect=409)
    assert stale["code"] == "STALE_VERSION"
    merged_from = bill["version"]
    bill = await p.add(bill, c, s.cola, 1)  # merges into line 1: only the LINE row changes ...
    line_only = await p.call("PATCH", f"/bills/{bill['id']}/items/1", c, 409, qty=5, expected_version=merged_from)
    assert line_only["code"] == "STALE_VERSION"  # ... and the bill's version still moved


async def test_undo_is_lifo_and_puts_back_exactly_what_changed(papp: DbApp) -> None:
    p = await pos(papp)
    s, c = p.k.shop, p.k.cashier
    await p.shift(c)
    bill = await p.bill(c)
    b = bill["id"]
    bill = await p.add(bill, c, s.cola, 1)  # line 1
    bill = await p.add(bill, c, s.biryani_small, 1)  # line 2
    bill = await p.call("PATCH", f"/bills/{b}/items/2", c, qty=3)
    bill = await p.call("DELETE", f"/bills/{b}/items/1", c)
    assert [(ln["line_no"], ln["qty"]) for ln in bill["lines"]] == [(2, 3)]
    steps = []
    for _ in range(4):
        bill = await p.call("POST", f"/bills/{b}/undo", c)
        steps.append([(ln["line_no"], ln["qty"]) for ln in bill["lines"]])
    assert steps == [
        [(1, 1), (2, 3)],  # the removed line is back, with its own line number
        [(1, 1), (2, 1)],  # the quantity change undone
        [(1, 1)],  # the second add undone
        [],  # the first add undone
    ]
    nothing = await p.call("POST", f"/bills/{b}/undo", c, 409)
    assert nothing["code"] == "COMMAND_NOT_UNDOABLE"
    bill = await p.add(bill, c, s.cola, 2)
    bill = await p.call("POST", f"/bills/{b}/hold", c)
    assert bill["status"] == "HELD"
    bill = await p.call("POST", f"/bills/{b}/undo", c)
    assert bill["status"] == "OPEN"  # undoing a hold resumes it
    kinds = [x["kind"] for x in await p.call("GET", f"/bills/{b}/commands", c)]
    assert kinds.count("ADD_ITEM") == 5 and kinds.count("HOLD_BILL") == 2  # 3 adds + 2 undo rows (same kind)


async def test_held_bills_move_to_the_resuming_cashier_and_need_a_shift(papp: DbApp) -> None:
    p = await pos(papp)
    s = p.k.shop
    first, second = p.k.cashier, p.cashier2
    mine = await p.shift(first)
    bill = await p.bill(first, "DINE_IN", table_no="T4")
    await p.add(bill, first, s.cola, 1)
    held = await p.call("POST", f"/bills/{bill['id']}/hold", first)
    assert held["shift_id"] == mine["id"]
    listed = await p.call("GET", "/bills?status=HELD", second)
    assert [x["id"] for x in listed] == [bill["id"]]
    no_shift = await p.call("POST", f"/bills/{bill['id']}/resume", second, 409)
    assert no_shift["code"] == "POS_SHIFT_REQUIRED"
    theirs = await p.shift(second)
    resumed = await p.call("POST", f"/bills/{bill['id']}/resume", second)
    assert (resumed["status"], resumed["shift_id"]) == ("OPEN", theirs["id"])  # whoever finishes the sale owns it
    priced = await p.call("GET", f"/bills/{bill['id']}", second)
    fees = {f["kind"]: f["net_paise"] for f in priced["pricing"]["fees"]}
    assert fees == {"PACKAGING": 0, "DELIVERY": 0}  # dine-in: nothing packed
    no_table = await papp.client.post(p.url("/bills"), headers=first.headers, json={"fulfilment": "DINE_IN"})
    assert no_table.status_code == 422


async def test_discount_cap_permissions_and_outlet_scope(papp: DbApp) -> None:
    p = await pos(papp)
    s, c, mgr = p.k.shop, p.k.cashier, p.k.manager
    await p.shift(c)
    bill = await p.bill(c)
    await p.add(bill, c, s.cola, 1)
    too_much = await p.call("PUT", f"/bills/{bill['id']}/discount", c, 403, percent_bps=2500)
    assert too_much["code"] == "POS_DISCOUNT_LIMIT"
    chef = p.k.chefs[0]
    assert (await p.call("PUT", f"/bills/{bill['id']}/discount", chef, 403, percent_bps=500))["code"] == (
        "PERMISSION_DENIED"
    )
    cashier_void = await p.call("POST", f"/bills/{bill['id']}/void", c, 403, reason="changed mind")
    assert cashier_void["code"] == "PERMISSION_DENIED"  # pos:void: managers
    other = p.k.shop.other_outlet
    assert (await p.call("GET", f"/bills/{bill['id']}", c, 403, outlet=other))["code"] == "PERMISSION_DENIED"
    by_root = await papp.client.get(p.url(f"/bills/{bill['id']}", outlet=other), headers=p.k.shop.root)
    assert by_root.status_code == 404  # another outlet's bill: not found, even for head office
    voided = await p.call("POST", f"/bills/{bill['id']}/void", mgr, reason="customer left")  # no drawer needed
    assert (voided["status"], voided["void_reason"]) == ("VOID", "customer left")
    undo = await p.call("POST", f"/bills/{bill['id']}/undo", c, 409)
    assert undo["code"] == "COMMAND_NOT_UNDOABLE"  # a void is never undone


async def test_voiding_a_sent_bill_cancels_its_order_and_tickets(papp: DbApp) -> None:
    p = await pos(papp)
    s, c, mgr = p.k.shop, p.k.cashier, p.k.manager
    await p.shift(c)
    sent: list[dict[str, Any]] = []
    for _ in range(2):
        bill = await p.bill(c)
        await p.add(bill, c, s.cola, 1)
        sent.append(await p.call("POST", f"/bills/{bill['id']}/send", c))
    async with kot_consumer(papp) as consumer:
        await deliver(consumer, await order_events(consumer, "OrderConfirmed"))
    tickets = {t["order_id"]: t for t in await p.k.kots()}
    first, second = sent
    voided = await p.call("POST", f"/bills/{first['id']}/void", mgr, reason="wrong order")
    assert voided["status"] == "VOID"
    assert await p.k.status_of(first["order_id"]) == "CANCELLED"
    cancelled_ticket = await papp.client.get(
        p.k.kitchen(f"/kots/{tickets[first['order_id']]['id']}"), headers=p.k.kitchen_manager.headers
    )
    assert cancelled_ticket.json()["data"]["status"] == "VOID"
    staff_cancel = await papp.client.post(
        p.k.orders(f"/{second['order_id']}/cancel"), headers=mgr.headers, json={"reason": "OTHER"}
    )
    assert staff_cancel.status_code == 409  # a counter order is cancelled through its bill
    chef = p.k.chefs[0]
    t2 = tickets[second["order_id"]]
    await p.k.act(t2["id"], "start", chef)
    await p.k.act(t2["id"], "done", chef)
    assert await p.k.status_of(second["order_id"]) == "READY"
    too_late = await p.call("POST", f"/bills/{second['id']}/void", mgr, 409, reason="too late")
    assert too_late["code"] == "COMMAND_NOT_UNDOABLE"  # the food is made


async def test_shifts_one_open_per_cashier_and_the_drawer(papp: DbApp) -> None:
    p = await pos(papp)
    c, c2 = p.k.cashier, p.cashier2
    shift = await p.shift(c, 100_000)
    twice = await p.call("POST", "/shifts", c, 409, opening_float_paise=5)
    assert twice["code"] == "POS_SHIFT_ALREADY_OPEN"
    other = await p.shift(c2, 50_000)
    assert other["id"] != shift["id"]  # one per CASHIER
    after = await p.call("POST", f"/shifts/{shift['id']}/cash", c, kind="CASH_IN", amount_paise=20_000, reason="float")
    after = await p.call("POST", f"/shifts/{shift['id']}/cash", c, kind="CASH_OUT", amount_paise=30_000, reason="milk")
    assert (after["cash_in_paise"], after["cash_out_paise"], after["expected_cash_paise"]) == (20_000, 30_000, 90_000)
    overdraw = await p.call(
        "POST", f"/shifts/{shift['id']}/cash", c, 409, kind="CASH_OUT", amount_paise=90_001, reason="all of it"
    )
    assert overdraw["code"] == "INVALID_STATE_TRANSITION"
    not_mine = await p.call(
        "POST", f"/shifts/{other['id']}/cash", c, 404, kind="CASH_IN", amount_paise=1, reason="someone's drawer"
    )
    assert not_mine["code"] == "NOT_FOUND"
    current = await p.call("GET", "/shifts/current", c)
    assert current["expected_cash_paise"] == 90_000
    assert await p.call("GET", "/shifts/current", p.k.manager) is None


async def test_sold_out_items_cannot_be_added_or_sent(papp: DbApp) -> None:
    p = await pos(papp)
    s, c, km = p.k.shop, p.k.cashier, p.k.kitchen_manager
    await p.shift(c)
    bill = await p.bill(c)
    await p.add(bill, c, s.cola, 1)
    await p.add(bill, c, s.biryani_small, 1)
    out = await papp.client.put(p.k.kitchen(f"/availability/{s.cola}"), headers=km.headers, json={"available": False})
    assert out.status_code == 200
    refused = await p.add(bill, c, s.cola, 1, expect=409)
    assert refused["code"] == "PRODUCT_UNAVAILABLE"
    view = await p.call("GET", f"/bills/{bill['id']}", c)
    assert [ln["available"] for ln in view["lines"]] == [False, True] and view["sendable"] is False
    blocked = await p.call("POST", f"/bills/{bill['id']}/send", c, 422)
    assert blocked["code"] == "POS_BILL_BLOCKED"
    await p.call("DELETE", f"/bills/{bill['id']}/items/1", c)
    sent = await p.call("POST", f"/bills/{bill['id']}/send", c)
    assert sent["status"] == "SENT"
    empty = await p.bill(c)
    assert (await p.call("POST", f"/bills/{empty['id']}/send", c, 422))["code"] == "POS_BILL_EMPTY"


async def test_the_float_and_cash_movements_respect_the_configured_limit(make_db_app: DbAppFactory) -> None:
    app = await make_db_app(RATE_LIMIT_AUTH=1000, POS_MAX_FLOAT_PAISE=50_000)
    p = await pos(app)
    c = p.k.cashier
    big = await p.call("POST", "/shifts", c, 422, opening_float_paise=50_001)
    assert big["code"] == "POS_BILL_LIMIT"
    shift = await p.shift(c, 50_000)
    too_much = await p.call(
        "POST", f"/shifts/{shift['id']}/cash", c, 422, kind="CASH_IN", amount_paise=50_001, reason="a big top-up"
    )
    assert too_much["code"] == "POS_BILL_LIMIT"
