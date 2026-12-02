"""
The outlet order flow and the kitchen (7a) on Postgres, through the API and the real KOT consumer:
accept -> OrderConfirmed -> one KOT per station (routing: product, category, MAIN fallback), numbered per outlet per
day, auto-assigned (least load / skill match); chef start / done move the order (PREPARING, READY); handover
DELIVERED; reject (coupon + stock back, refund due, refund job); staff cancel voids open tickets; the auto-reject
job; duplicate / reordered events; claim, void, reprint, priority; assign / revoke / undo commands; outlet scope.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.db import build_session_factory
from app.messaging.base_consumer import Outcome
from app.modules.orders.outlet import auto_reject_stale
from app.modules.payments.dependencies import build_gateway
from app.modules.payments.refunds import run_refunds
from tests.conftest import DbApp, DbAppFactory, make_settings
from tests.integration.cart_support import db_rows, db_val
from tests.integration.coupon_support import sql
from tests.integration.kitchen_support import (
    accepted_with_kots,
    add_chef,
    add_station,
    deliver,
    kitchen,
    kot_consumer,
    order_events,
    route_category,
)

pytestmark = pytest.mark.db


@pytest.fixture
async def kapp(make_db_app: DbAppFactory) -> DbApp:
    return await make_db_app(RATE_LIMIT_AUTH=1000)  # every test logs several staff members in


async def timeline(app: DbApp, order_id: str) -> list[tuple[str | None, str, str]]:
    rows = await db_rows(
        app.db,
        "SELECT from_status, to_status, actor_type FROM order_status_log WHERE order_id = $1 ORDER BY created_at, id",
        uuid.UUID(order_id),
    )
    return [(r["from_status"], r["to_status"], r["actor_type"]) for r in rows]


async def events_of(app: DbApp, aggregate_id: str) -> list[tuple[str, int]]:
    rows = await db_rows(
        app.db,
        "SELECT event_type, aggregate_version FROM outbox_events WHERE aggregate_id = $1 ORDER BY seq",
        aggregate_id,
    )
    return [(r["event_type"], r["aggregate_version"]) for r in rows]


# ---------------------------------------------------------------- the flagship flow
async def test_accept_routes_kots_per_station_and_the_order_follows_the_kitchen(kapp: DbApp) -> None:
    db_app = kapp
    k = await kitchen(db_app, chefs=[("TANDOOR",), ()])
    await add_station(k, "TANDOOR")
    await route_category(k, k.shop.biryani_cat, "TANDOOR")
    await route_category(k, k.shop.drinks_cat, "BAR")  # no BAR station at this outlet -> MAIN
    s = k.shop
    placed = await k.place((s.biryani_small, 2), (s.cola, 1))

    accepted = await k.accept(placed.order_id)
    detail = accepted.json()["data"]
    assert detail["status"] == "CONFIRMED" and detail["version"] == 2
    modify = await db_app.client.post(
        f"/api/v1/customer/orders/{placed.order_id}/cancel",
        headers={**placed.buyer.headers, "Idempotency-Key": "after-accept-1"},
        json={"reason": "CUSTOMER_CHANGED_MIND"},
    )
    assert modify.status_code == 409 and modify.json()["errors"][0]["code"] == "ORDER_NOT_CANCELLABLE"

    async with kot_consumer(db_app) as consumer:
        confirmed = await order_events(consumer, "OrderConfirmed")
        assert [e.aggregate_version for e in confirmed] == [2]
        assert await deliver(consumer, confirmed) == [Outcome.PROCESSED]
    tickets = await k.kots()
    by_station = {t["station_code"]: t for t in tickets}
    assert sorted(by_station) == ["MAIN", "TANDOOR"]
    assert [(t["station_code"], t["kot_no"]) for t in sorted(tickets, key=lambda t: t["kot_no"])] == [
        ("MAIN", 1),
        ("TANDOOR", 2),
    ]
    assert [(i["name"], i["qty"]) for i in by_station["MAIN"]["items"]] == [("Cola", 1)]
    assert [i["qty"] for i in by_station["TANDOOR"]["items"]] == [2]
    assert all(t["status"] == "QUEUED" and t["chef_id"] is not None for t in tickets)  # least-load auto-assign
    assert by_station["MAIN"]["chef_id"] != by_station["TANDOOR"]["chef_id"]  # the second ticket: the other chef

    chef_of = {c.chef_id: c for c in k.chefs}
    tandoor = by_station["TANDOOR"]
    started = await k.act(tandoor["id"], "start", chef_of[tandoor["chef_id"]])
    assert started["status"] == "IN_PROGRESS" and started["started_at"]
    assert await k.status_of(placed.order_id) == "PREPARING"  # the first ticket started
    await k.act(tandoor["id"], "done", chef_of[tandoor["chef_id"]])
    assert await k.status_of(placed.order_id) == "PREPARING"  # MAIN still queued
    main = by_station["MAIN"]
    await k.act(main["id"], "start", chef_of[main["chef_id"]])
    await k.act(main["id"], "done", chef_of[main["chef_id"]])
    assert await k.status_of(placed.order_id) == "READY"

    # 9c-1: a COD handover without a rider leg puts the cash into the staff member's open POS drawer
    opened = await db_app.client.post(
        f"/api/v1/admin/outlets/{k.outlet}/pos/shifts", headers=k.manager.headers, json={"opening_float_paise": 0}
    )
    assert opened.status_code == 201, opened.text
    handed = await db_app.client.post(
        k.orders(f"/{placed.order_id}/status"), headers=k.manager.headers, json={"to": "DELIVERED"}
    )
    assert handed.status_code == 200, handed.text
    assert await timeline(db_app, placed.order_id) == [
        (None, "PENDING", "CUSTOMER"),
        ("PENDING", "CONFIRMED", "ADMIN"),
        ("CONFIRMED", "PREPARING", "ADMIN"),
        ("PREPARING", "READY", "ADMIN"),
        ("READY", "DELIVERED", "ADMIN"),
    ]
    assert [e for e in await events_of(db_app, placed.order_id)] == [
        ("OrderPlaced", 1),
        ("OrderConfirmed", 2),
        ("OrderStatusChanged", 3),
        ("OrderStatusChanged", 4),
        ("OrderStatusChanged", 5),
    ]
    assert await events_of(db_app, tandoor["id"]) == [("KotCreated", 1), ("KotStarted", 2), ("KotDone", 3)]
    actions = await db_rows(
        db_app.db, "SELECT action FROM audit_logs WHERE action LIKE 'order.%' OR action LIKE 'kot.%'"
    )
    assert sorted(r["action"] for r in actions) == sorted(
        ["order.accept", "kot.start", "kot.done", "kot.start", "kot.done", "order.status"]
    )


# ---------------------------------------------------------------- reject / staff cancel / auto-reject
async def test_reject_gives_back_coupon_and_stock_and_the_refund_job_pays_back(kapp: DbApp) -> None:
    k = await kitchen(kapp)
    placed = await k.place((k.shop.biryani_small, 1), method="ONLINE", coupon="REJECTME")
    captured = placed.detail["captured_paise"]
    assert captured > 0 and placed.detail["coupon_code"] == "REJECTME"
    url = k.orders(f"/{placed.order_id}/reject")
    timeout = await kapp.client.post(url, headers=k.manager.headers, json={"reason": "ACCEPT_TIMEOUT"})
    assert timeout.status_code == 422  # the job's reason, not staff's
    stale = await kapp.client.post(
        url, headers=k.manager.headers, json={"reason": "OUTLET_BUSY", "expected_version": placed.version + 1}
    )
    assert stale.status_code == 409 and stale.json()["errors"][0]["code"] == "STALE_VERSION"
    resp = await kapp.client.post(
        url, headers=k.manager.headers, json={"reason": "OUTLET_BUSY", "expected_version": placed.version}
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert (data["status"], data["reject_reason"], data["refund_due_paise"]) == ("REJECTED", "OUTLET_BUSY", captured)
    assert data["rejected_at"] is not None and data["cancelled_at"] is None
    use = (await db_rows(kapp.db, "SELECT state, release_reason FROM coupon_redemptions"))[0]
    assert (use["state"], use["release_reason"]) == ("RELEASED", "ORDER_REJECTED")
    seen = await kapp.client.get(f"/api/v1/customer/orders/{placed.order_id}", headers=placed.buyer.headers)
    assert seen.json()["data"]["reject_reason"] == "OUTLET_BUSY"  # the customer sees why
    again = await kapp.client.post(k.orders(f"/{placed.order_id}/accept"), headers=k.manager.headers, json={})
    assert again.status_code == 409 and again.json()["errors"][0]["code"] == "INVALID_STATE_TRANSITION"

    settings = make_settings(DATABASE_URL=kapp.db.app_url)
    engine = create_async_engine(kapp.db.app_url)
    gateway = build_gateway(settings)
    try:
        run = await run_refunds(build_session_factory(engine), settings, gateway)
    finally:
        await gateway.aclose()
        await engine.dispose()
    assert run.succeeded == 1, run
    row = await db_rows(kapp.db, "SELECT status, payment_status, refund_due_paise, refunds_issued_paise FROM orders")
    # D4 (6a): only a CANCELLED order becomes REFUNDED; a rejected one stays REJECTED with its money back
    assert dict(row[0]) == {
        "status": "REJECTED",
        "payment_status": "REFUNDED",
        "refund_due_paise": 0,
        "refunds_issued_paise": captured,
    }
    assert [e for e, _ in await events_of(kapp, placed.order_id)] == [
        "OrderPlaced",
        "OrderRejected",
        "RefundRequested",
        "RefundSucceeded",
    ]


async def test_staff_cancel_voids_the_open_tickets_and_keeps_the_cooked_one(kapp: DbApp) -> None:
    k = await kitchen(kapp)
    await add_station(k, "TANDOOR")
    await route_category(k, k.shop.biryani_cat, "TANDOOR")
    placed, tickets = await accepted_with_kots(k, (k.shop.biryani_small, 1), (k.shop.cola, 1))
    chef = k.chefs[0]
    assert all(t["chef_id"] == chef.chef_id for t in tickets)  # one chef on shift: both auto-assigned to them
    by_station = {t["station_code"]: t for t in tickets}
    await k.act(by_station["MAIN"]["id"], "start", chef)
    await k.act(by_station["MAIN"]["id"], "done", chef)
    reject = await kapp.client.post(
        k.orders(f"/{placed.order_id}/reject"), headers=k.manager.headers, json={"reason": "OTHER"}
    )
    assert reject.status_code == 409  # PREPARING: not rejectable any more
    cashier = await kapp.client.post(
        k.orders(f"/{placed.order_id}/cancel"), headers=k.cashier.headers, json={"reason": "OTHER"}
    )
    assert cashier.status_code == 403  # a cashier has no order:cancel
    resp = await kapp.client.post(
        k.orders(f"/{placed.order_id}/cancel"), headers=k.manager.headers, json={"reason": "ITEM_OUT_OF_STOCK"}
    )
    assert resp.status_code == 200, resp.text
    assert (resp.json()["data"]["status"], resp.json()["data"]["cancel_reason"]) == ("CANCELLED", "ITEM_OUT_OF_STOCK")
    after = {t["station_code"]: t for t in await k.kots(status=["DONE", "VOID"])}
    assert after["MAIN"]["status"] == "DONE"  # a cooked ticket is never voided
    assert (after["TANDOOR"]["status"], after["TANDOOR"]["void_reason"]) == (
        "VOID",
        "order cancelled: ITEM_OUT_OF_STOCK",
    )
    assert await k.kots() == []  # nothing open
    assert ("KotVoided", 2) in await events_of(kapp, by_station["TANDOOR"]["id"])


async def test_auto_reject_takes_only_stale_pending_orders(kapp: DbApp) -> None:
    k = await kitchen(kapp)
    stale = await k.place((k.shop.cola, 1))
    fresh = await k.place((k.shop.cola, 1))
    accepted = await k.place((k.shop.cola, 1))
    await k.accept(accepted.order_id)
    await sql(
        kapp.db,
        "UPDATE orders SET pending_at = now() - interval '11 minutes' WHERE id = ANY($1::uuid[])",
        [uuid.UUID(stale.order_id), uuid.UUID(accepted.order_id)],
    )
    settings = make_settings(DATABASE_URL=kapp.db.app_url)
    engine = create_async_engine(kapp.db.app_url)
    try:
        run = await auto_reject_stale(build_session_factory(engine), settings)
        again = await auto_reject_stale(build_session_factory(engine), settings)
    finally:
        await engine.dispose()
    assert (run.rejected, run.order_ids) == (1, [stale.order_id])
    assert again.rejected == 0
    assert [await k.status_of(o.order_id) for o in (stale, fresh, accepted)] == ["REJECTED", "PENDING", "CONFIRMED"]
    assert (await timeline(kapp, stale.order_id))[-1] == ("PENDING", "REJECTED", "SYSTEM")
    reason = await db_val(kapp.db, "SELECT reject_reason FROM orders WHERE id = $1", uuid.UUID(stale.order_id))
    assert reason == "ACCEPT_TIMEOUT"
    queue = (await kapp.client.get(k.orders(), headers=k.manager.headers, params={"status": "PENDING"})).json()
    assert [o["id"] for o in queue["data"]] == [fresh.order_id] and queue["data"][0]["accept_by"] is not None


# ---------------------------------------------------------------- events: duplicates, reordering
async def test_duplicate_and_late_order_confirmed_events_create_nothing_more(kapp: DbApp) -> None:
    k = await kitchen(kapp)
    placed = await k.place((k.shop.cola, 1))
    await k.accept(placed.order_id)
    async with kot_consumer(kapp) as consumer:
        rows = await order_events(consumer, "OrderConfirmed")
        assert await deliver(consumer, rows) == [Outcome.PROCESSED]
        assert await deliver(consumer, rows) == [Outcome.DUPLICATE]  # the dedupe marker
        await sql(kapp.db, "DELETE FROM processed_events")  # a redelivery whose marker is gone: (order, station) holds
        assert await deliver(consumer, rows) == [Outcome.PROCESSED]
    assert await db_val(kapp.db, "SELECT count(*) FROM kots") == 1

    late = await k.place((k.shop.cola, 1))
    await k.accept(late.order_id)
    cancelled = await kapp.client.post(
        k.orders(f"/{late.order_id}/cancel"), headers=k.manager.headers, json={"reason": "OUTLET_CLOSED"}
    )
    assert cancelled.status_code == 200, cancelled.text
    async with kot_consumer(kapp) as consumer:  # its OrderConfirmed consumed AFTER the cancel (lag / reordering)
        mine = [e for e in await order_events(consumer) if e.aggregate_id == late.order_id]
        assert [e.event_type for e in mine] == ["OrderPlaced", "OrderConfirmed", "OrderCancelled"]
        assert await deliver(consumer, list(reversed(mine))) == [Outcome.PROCESSED] * 3
    assert await db_val(kapp.db, "SELECT count(*) FROM kots WHERE order_id = $1", uuid.UUID(late.order_id)) == 0
    # one marker per OrderConfirmed (the first order's redelivery + the late one's); other event types leave none
    assert await db_val(kapp.db, "SELECT count(*) FROM processed_events") == 2


# ---------------------------------------------------------------- chef commands
async def test_assign_revoke_and_undo_are_commands_with_a_log(kapp: DbApp) -> None:
    k = await kitchen(kapp, chefs=[(), ()])
    off = await add_chef(k, on_shift=False)
    _, (ticket,) = await accepted_with_kots(k, (k.shop.cola, 1))
    first = ticket["chef_id"]
    other = next(c.chef_id for c in k.chefs[:2] if c.chef_id != first)
    url = k.kitchen(f"/kots/{ticket['id']}")
    h = k.kitchen_manager.headers
    no = await kapp.client.post(f"{url}/assign", headers=k.chefs[0].headers, json={"chef_id": other})
    assert no.status_code == 403  # a chef has no order:assign_chef
    off_shift = await kapp.client.post(f"{url}/assign", headers=h, json={"chef_id": off.chef_id})
    assert off_shift.status_code == 409 and off_shift.json()["errors"][0]["code"] == "CHEF_NOT_ON_SHIFT"
    assigned = await kapp.client.post(f"{url}/assign", headers=h, json={"chef_id": other})
    assert assigned.status_code == 200, assigned.text
    command = assigned.json()["data"]
    assert command["params"] == {"kot_id": ticket["id"], "before_chef_id": first, "after_chef_id": other}
    undone = await kapp.client.post(k.kitchen(f"/commands/{command['id']}/undo"), headers=h)
    assert undone.status_code == 200, undone.text
    assert undone.json()["data"]["undoes_id"] == command["id"]
    assert (await k.kots())[0]["chef_id"] == first
    twice = await kapp.client.post(k.kitchen(f"/commands/{command['id']}/undo"), headers=h)
    assert twice.status_code == 409 and twice.json()["errors"][0]["code"] == "COMMAND_NOT_UNDOABLE"
    undo_of_undo = await kapp.client.post(k.kitchen(f"/commands/{undone.json()['data']['id']}/undo"), headers=h)
    assert undo_of_undo.status_code == 409

    revoked = await kapp.client.post(f"{url}/revoke", headers=h)
    assert revoked.status_code == 200 and (await k.kots())[0]["chef_id"] is None
    assert (await kapp.client.post(f"{url}/revoke", headers=h)).status_code == 409  # nothing to revoke
    assert (await kapp.client.post(f"{url}/assign", headers=h, json={"chef_id": other})).status_code == 200
    stale_undo = await kapp.client.post(k.kitchen(f"/commands/{revoked.json()['data']['id']}/undo"), headers=h)
    assert stale_undo.status_code == 409  # the ticket no longer shows what the revoke did

    history = (await kapp.client.get(k.kitchen("/commands"), headers=h, params={"kot_id": ticket["id"]})).json()
    assert [c["kind"] for c in reversed(history["data"])] == [
        "ASSIGN_CHEF",
        "ASSIGN_CHEF",
        "REVOKE_CHEF",
        "ASSIGN_CHEF",
    ]
    audited = await db_rows(kapp.db, "SELECT action FROM audit_logs WHERE action LIKE 'kitchen.command%'")
    assert sorted(r["action"] for r in audited) == ["kitchen.command"] * 3 + ["kitchen.command.undo"]


# ---------------------------------------------------------------- tickets: claim, ownership, void, reprint, priority
async def test_claim_ownership_void_reprint_and_priority(make_db_app: DbAppFactory) -> None:
    app = await make_db_app(RATE_LIMIT_AUTH=1000, KITCHEN_AUTO_ASSIGN=False)
    k = await kitchen(app, chefs=[("TANDOOR",), (), ("GRILL",)], KITCHEN_AUTO_ASSIGN=False)
    await add_station(k, "TANDOOR")
    await route_category(k, k.shop.biryani_cat, "TANDOOR")
    await accepted_with_kots(k, (k.shop.cola, 1))
    await accepted_with_kots(k, (k.shop.biryani_small, 1), (k.shop.cola, 1))
    tickets = await k.kots()
    assert len(tickets) == 3 and all(t["chef_id"] is None for t in tickets)  # auto-assign off: all claimable
    tandoor = next(t for t in tickets if t["station_code"] == "TANDOOR")
    rush = await app.client.put(
        k.kitchen(f"/kots/{tandoor['id']}/priority"), headers=k.kitchen_manager.headers, json={"priority": 2}
    )
    assert rush.status_code == 200 and rush.json()["data"]["priority"] == 2
    assert (await k.kots())[0]["id"] == tandoor["id"]  # the queue: priority first
    specialist, generalist, griller = k.chefs
    claim = k.kitchen("/kots/claim")

    async def claim_as(chef: Any) -> dict[str, Any] | None:
        resp = await app.client.post(claim, headers=chef.headers)
        assert resp.status_code == 200, resp.text
        data: dict[str, Any] | None = resp.json()["data"]
        return data

    first_main = await claim_as(griller)  # GRILL only: not the RUSH TANDOOR ticket, the oldest MAIN (everyone's)
    assert first_main is not None and first_main["station_code"] == "MAIN" and first_main["chef_id"] == griller.chef_id
    got = await claim_as(specialist)
    assert got is not None and got["id"] == tandoor["id"]  # RUSH first for a chef who can cook it
    second_main = await claim_as(generalist)  # no skills = any station
    assert second_main is not None and second_main["kot_no"] > first_main["kot_no"]  # same priority: oldest first
    assert await claim_as(generalist) is None  # nothing left

    blocked = await app.client.post(k.kitchen(f"/kots/{tandoor['id']}/start"), headers=generalist.headers, json={})
    assert blocked.status_code == 409 and blocked.json()["errors"][0]["code"] == "KOT_ASSIGNED_TO_OTHER"
    no_profile = await app.client.post(claim, headers=k.cashier.headers)
    assert no_profile.status_code == 403  # a cashier has no kot:update
    managed = await k.act(tandoor["id"], "start", k.kitchen_manager)  # kitchen:manage may work anyone's ticket
    assert managed["chef_id"] == specialist.chef_id
    stale = await k.act(tandoor["id"], "done", specialist, expect=409, expected_version=managed["version"] - 1)
    assert stale["code"] == "STALE_VERSION"
    done = await k.act(tandoor["id"], "done", specialist, expected_version=managed["version"])
    voided_done = await k.act(tandoor["id"], "void", k.kitchen_manager, expect=409, reason="too late now")
    assert voided_done["code"] == "INVALID_STATE_TRANSITION"
    printed = await k.act(tandoor["id"], "reprint", k.cashier)
    assert printed["print_count"] == done["print_count"] + 1 == 2
    assert (await k.act(first_main["id"], "void", k.cashier, expect=403))["code"] == "PERMISSION_DENIED"
    voided = await k.act(first_main["id"], "void", k.kitchen_manager, reason="customer allergy: remade")
    assert voided["status"] == "VOID"
    assert (await k.act(first_main["id"], "reprint", k.cashier, expect=409))["code"] == "INVALID_STATE_TRANSITION"


async def test_outlet_scope_and_skill_match(make_db_app: DbAppFactory) -> None:
    app = await make_db_app(RATE_LIMIT_AUTH=1000, KITCHEN_ASSIGN_STRATEGY="skill_match")
    k = await kitchen(app, chefs=[(), ("TANDOOR",), ("GRILL",)], KITCHEN_ASSIGN_STRATEGY="skill_match")
    await add_station(k, "TANDOOR")
    await route_category(k, k.shop.biryani_cat, "TANDOOR")
    generalist, specialist, griller = k.chefs
    first = second = third = None
    for _ in range(3):
        _, (ticket,) = await accepted_with_kots(k, (k.shop.biryani_small, 1))
        first, second, third = second, third, ticket["chef_id"]
    # skill match: a TANDOOR ticket goes to a chef who can cook it (TANDOOR listed, or no skills = any station),
    # least loaded first; the GRILL chef never gets one although they are the least loaded for the third ticket
    assert {first, second} == {generalist.chef_id, specialist.chef_id} and third in (first, second)
    assert griller.chef_id not in (first, second, third)
    _, (main,) = await accepted_with_kots(k, (k.shop.cola, 1))
    assert main["chef_id"] == griller.chef_id  # MAIN is everyone's: the least loaded chef (the griller) gets it

    other = k.shop.other_outlet
    elsewhere = await app.client.get(k.kitchen("/kots", outlet=other), headers=generalist.headers)
    assert elsewhere.status_code == 403  # a chef of this outlet only
    order_elsewhere = await app.client.get(k.orders(f"/{main['order_id']}", outlet=other), headers=k.shop.root)
    assert order_elsewhere.status_code == 404  # another outlet's order: not found, even for head office
    kot_elsewhere = await app.client.get(k.kitchen(f"/kots/{main['id']}", outlet=other), headers=k.shop.root)
    assert kot_elsewhere.status_code == 404
    pending = await k.place((k.shop.cola, 1))
    accept_elsewhere = await app.client.post(
        k.orders(f"/{pending.order_id}/accept", outlet=other), headers=k.shop.root, json={}
    )
    assert accept_elsewhere.status_code == 404 and await k.status_of(pending.order_id) == "PENDING"
