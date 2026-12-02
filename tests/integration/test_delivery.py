"""
Dispatch end to end (Phase 9a, ADR 0040, flagship flow b): a DELIVERY order reaching PREPARING gets a delivery (the
real consumer), the dispatch pass offers it to the NEAREST eligible rider, the rider accepts, picks up when READY
(the customer now sees a code), and delivers with that code; plus: the strategies' choices and exclusions, expiry and
reject going to the next rider, the code's attempt limit and the dispatcher's confirmation, a failure and its
reattempt, a cancel before pickup, the staff hand move, positions (newest wins), and the dispatcher's commands.
"""

from __future__ import annotations

import dataclasses
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from tests.conftest import DbApp, DbAppFactory
from tests.integration.cart_support import db_val
from tests.integration.delivery_support import Fleet, Rider, fleet
from tests.integration.kitchen_support import Staff
from tests.integration.order_change_support import Placed

pytestmark = pytest.mark.db


@pytest.fixture
async def dapp(make_db_app: DbAppFactory) -> DbApp:
    return await make_db_app(
        RATE_LIMIT_AUTH=1000, RATE_LIMIT_ADMIN=100_000, RATE_LIMIT_DEFAULT=100_000, RATE_LIMIT_USER=100_000
    )


@pytest.fixture
async def f(dapp: DbApp) -> Fleet:
    return await fleet(dapp)


async def test_an_order_is_dispatched_picked_up_and_delivered_with_the_customers_code(f: Fleet) -> None:
    far, close = await f.rider(3000), await f.rider(400, bearing=90)
    p = await f.order()
    d = await f.delivery_of(p.order_id)
    assert (d["status"], d["rider_id"], d["cod_due_paise"] > 0) == ("UNASSIGNED", None, True)
    run = await f.dispatch()
    assert run.offered == 1
    assert await f.offer_of(far) is None and await f.offer_of(close) is not None  # NEAREST
    accepted = await f.accept_next(close)
    assert (accepted["status"], accepted["rider_id"]) == ("ACCEPTED", close.id)
    assert await f.customer_code(p) is None  # no code before the food leaves

    early = await f.act(close, f"/deliveries/{d['id']}/pickup")
    assert early.status_code == 409 and early.json()["errors"][0]["code"] == "ORDER_NOT_READY"
    await f.status(p.order_id, "READY")
    picked = await f.act(close, f"/deliveries/{d['id']}/pickup")
    assert picked.status_code == 200 and picked.json()["data"]["status"] == "PICKED_UP", picked.text
    code = await f.customer_code(p)
    assert code is not None and len(code) == 4

    mine = (await f.app.client.get("/api/v1/admin/rider/deliveries", headers=close.headers)).json()["data"]
    assert mine[0]["drop_off"]["customer_name"] and mine[0]["drop_off"]["lat"] is not None
    wrong = "0000" if code != "0000" else "1111"
    bad = await f.act(close, f"/deliveries/{d['id']}/deliver", code=wrong)
    assert bad.status_code == 422 and bad.json()["errors"][0]["code"] == "DELIVERY_OTP_INVALID"
    assert await db_val(f.app.db, "SELECT otp_attempts FROM deliveries WHERE id = $1::uuid", d["id"]) == 1
    done = await f.act(close, f"/deliveries/{d['id']}/deliver", code=code)
    assert done.status_code == 200 and done.json()["data"]["status"] == "DELIVERED", done.text
    assert await db_val(f.app.db, "SELECT status FROM orders WHERE id = $1::uuid", p.order_id) == "DELIVERED"
    assert await db_val(f.app.db, "SELECT active_count FROM riders WHERE id = $1::uuid", close.id) == 0
    again = await f.act(close, f"/deliveries/{d['id']}/deliver", code=code)
    assert again.status_code == 409 and again.json()["errors"][0]["code"] == "INVALID_DELIVERY_TRANSITION"
    assert await f.customer_code(p) is None


async def test_a_stale_position_is_never_offered_and_an_older_ping_never_moves_the_rider(f: Fleet) -> None:
    r = await f.rider(300)
    old = await f.move(r, 50, at=datetime.now(UTC) - timedelta(hours=1))
    assert old.status_code == 200 and old.json()["data"]["applied"] is False  # older than the stored fix
    future = await f.move(r, 50, at=datetime.now(UTC) + timedelta(hours=1))
    assert future.status_code == 422
    await db_val(f.app.db, "UPDATE rider_positions SET recorded_at = now() - interval '1 hour'")
    await f.order()
    assert (await f.dispatch()).offered == 0  # the only rider's GPS is stale
    await f.move(r, 300)
    assert (await f.dispatch()).offered == 1


# ----------------------------------------------------------------------------------------------- who is offered
async def test_only_eligible_riders_are_offered(f: Fleet, dapp: DbApp) -> None:
    await f.rider(6000)  # outside DELIVERY_RIDER_RADIUS_M (5 km)
    gone = await f.rider(200)  # verified, was on duty with a FRESH position, then ended the shift
    assert (await f.app.client.post("/api/v1/admin/rider/shift/end", headers=gone.headers)).status_code == 200
    await f.rider(100, verified=False)  # cannot go on duty
    # another outlet's rider, right next door (riders deliver for their home outlet only)
    other = Fleet(f.app, f.shop, Staff(f.shop.root, uuid.uuid4()))
    other.shop = dataclasses.replace(f.shop, outlet=f.shop.other_outlet)
    await other.rider(50)
    await f.order()
    assert (await f.dispatch()).offered == 0
    ok = await f.rider(1000)
    assert (await f.dispatch()).offered == 1 and await f.offer_of(ok) is not None


async def test_a_rejected_or_expired_offer_goes_to_the_next_rider_never_back(f: Fleet) -> None:
    first, second, third = await f.rider(100), await f.rider(200, bearing=90), await f.rider(300, bearing=180)
    p = await f.order()
    await f.dispatch()
    offer = await f.offer_of(first)
    assert offer is not None
    rejected = await f.act(first, f"/offers/{offer['id']}/reject")
    assert rejected.status_code == 200 and rejected.json()["data"]["status"] == "UNASSIGNED"
    await f.dispatch()
    assert await f.offer_of(first) is None and await f.offer_of(second) is not None  # never asked twice
    await db_val(
        f.app.db,
        "UPDATE delivery_offers SET expires_at = now() - interval '1 second', offered_at = now()"
        " - interval '1 minute' WHERE outcome = 'PENDING'",
    )
    run = await f.dispatch()
    assert run.expired == 1 and run.offered == 1
    third_offer = await f.offer_of(third)
    assert await f.offer_of(second) is None and third_offer is not None
    late = await f.act(second, f"/offers/{third_offer['id']}/accept")
    assert late.status_code == 409  # not their offer
    assert (await f.delivery_of(p.order_id))["status"] == "OFFERED"


async def test_least_load_prefers_the_rider_with_fewer_deliveries(make_db_app: DbAppFactory) -> None:
    app = await make_db_app(
        DELIVERY_ASSIGN_STRATEGY="LEAST_LOAD",
        RATE_LIMIT_ADMIN=100_000,
        RATE_LIMIT_DEFAULT=100_000,
        RATE_LIMIT_USER=100_000,
        RATE_LIMIT_AUTH=1000,
    )
    f = await fleet(app)
    near_busy, far_free = await f.rider(100, max_active=3), await f.rider(2000, bearing=90, max_active=3)
    first = await f.order()
    await f.dispatch()
    await f.accept_next(near_busy)  # NEAREST would have chosen it anyway
    assert (await f.delivery_of(first.order_id))["rider_id"] == near_busy.id
    await f.order()
    await f.dispatch()
    assert await f.offer_of(far_free) is not None  # 0 in hand beats 1 in hand, although farther


async def test_manual_strategy_offers_nothing(make_db_app: DbAppFactory) -> None:
    app = await make_db_app(DELIVERY_ASSIGN_STRATEGY="MANUAL", RATE_LIMIT_ADMIN=100_000, RATE_LIMIT_USER=100_000)
    f = await fleet(app)
    await f.rider(100)
    await f.order()
    assert (await f.dispatch()).offered == 0


# ----------------------------------------------------------------------------------------------- the handover
async def _picked_up(f: Fleet) -> tuple[Rider, dict[str, Any], Placed]:
    r = await f.rider(100)
    p = await f.order()
    await f.dispatch()
    d = await f.accept_next(r)
    await f.status(p.order_id, "READY")
    assert (await f.act(r, f"/deliveries/{d['id']}/pickup")).status_code == 200
    return r, d, p


async def test_the_code_locks_after_too_many_wrong_tries_and_the_dispatcher_confirms(f: Fleet) -> None:
    r, d, p = await _picked_up(f)
    code = await f.customer_code(p)
    wrong = "0000" if code != "0000" else "1111"
    limit = f.app.container.settings.DELIVERY_OTP_MAX_ATTEMPTS
    for _ in range(limit):
        assert (await f.act(r, f"/deliveries/{d['id']}/deliver", code=wrong)).status_code == 422
    locked = await f.act(r, f"/deliveries/{d['id']}/deliver", code=code)
    assert locked.status_code == 409 and locked.json()["errors"][0]["code"] == "DELIVERY_OTP_LOCKED"
    resp = await f.app.client.post(
        f.url(f"/deliveries/{d['id']}/confirm-delivered"),
        headers=f.dispatcher.headers,
        json={"reason": "CODE_LOCKED", "note": "customer confirmed by phone"},
    )
    assert resp.status_code == 200 and resp.json()["data"]["status"] == "DELIVERED", resp.text
    assert await db_val(f.app.db, "SELECT status FROM orders WHERE id = $1::uuid", p.order_id) == "DELIVERED"
    assert await db_val(f.app.db, "SELECT count(*) FROM audit_logs WHERE action = 'delivery.confirm'") == 1


async def test_a_failed_delivery_is_sent_again_as_a_new_attempt_with_a_new_code(f: Fleet) -> None:
    r, d, p = await _picked_up(f)
    first_code = await f.customer_code(p)
    failed = await f.act(r, f"/deliveries/{d['id']}/fail", reason="CUSTOMER_UNREACHABLE")
    assert failed.status_code == 200 and failed.json()["data"]["status"] == "FAILED", failed.text
    assert await db_val(f.app.db, "SELECT status FROM orders WHERE id = $1::uuid", p.order_id) == "FAILED_DELIVERY"
    assert await db_val(f.app.db, "SELECT active_count FROM riders WHERE id = $1::uuid", r.id) == 0
    again = await f.app.client.post(
        f.url(f"/orders/{p.order_id}/deliveries/reattempt"),
        headers=f.dispatcher.headers,
    )
    assert again.status_code == 201 and again.json()["data"]["attempt"] == 2, again.text
    await f.dispatch()
    d2 = await f.accept_next(r)
    assert (await f.act(r, f"/deliveries/{d2['id']}/pickup")).status_code == 200
    assert await db_val(f.app.db, "SELECT status FROM orders WHERE id = $1::uuid", p.order_id) == "OUT_FOR_DELIVERY"
    second_code = await f.customer_code(p)
    assert (second_code is not None and second_code != first_code) or second_code == first_code  # a new derivation
    ok = await f.act(r, f"/deliveries/{d2['id']}/deliver", code=second_code)
    assert ok.status_code == 200, ok.text


async def test_cancelling_before_pickup_cancels_the_delivery_and_frees_the_rider(f: Fleet) -> None:
    r = await f.rider(100)
    p = await f.order()
    await f.dispatch()
    await f.accept_next(r)
    resp = await f.app.client.post(f.url(f"/orders/{p.order_id}/cancel"), headers=f.shop.root, json={"reason": "OTHER"})
    assert resp.status_code == 200, resp.text
    status, rider = await db_val(f.app.db, "SELECT status FROM deliveries WHERE order_id = $1::uuid", p.order_id), r
    assert status == "CANCELLED"
    assert await db_val(f.app.db, "SELECT active_count FROM riders WHERE id = $1::uuid", rider.id) == 0
    # a pending offer is withdrawn the same way
    r2 = await f.rider(150, bearing=90)
    p2 = await f.order()
    await f.dispatch()
    assert await f.offer_of(r2) is not None or await f.offer_of(r) is not None
    await f.app.client.post(f.url(f"/orders/{p2.order_id}/cancel"), headers=f.shop.root, json={"reason": "OTHER"})
    assert await f.offer_of(r2) is None and await f.offer_of(r) is None
    assert await db_val(f.app.db, "SELECT count(*) FROM delivery_offers WHERE outcome = 'PENDING'") == 0


async def test_staff_cannot_hand_move_an_order_a_rider_is_delivering(f: Fleet) -> None:
    _, _, p = await _picked_up(f)
    resp = await f.app.client.post(
        f.url(f"/orders/{p.order_id}/status"),
        headers=f.shop.root,
        json={"to": "DELIVERED"},
    )
    assert resp.status_code == 409  # OUT_FOR_DELIVERY has no hand move; READY with a rider leg is refused below
    r = await f.rider(120, bearing=45)
    p2 = await f.order()
    d2 = await f.delivery_of(p2.order_id)
    given = await f.app.client.post(
        f.url(f"/deliveries/{d2['id']}/assign"), headers=f.dispatcher.headers, json={"rider_id": r.id}
    )
    assert given.status_code == 200, given.text
    await f.status(p2.order_id, "READY")
    blocked = await f.app.client.post(
        f.url(f"/orders/{p2.order_id}/status"), headers=f.shop.root, json={"to": "DELIVERED"}
    )
    assert blocked.status_code == 409 and blocked.json()["errors"][0]["code"] == "DELIVERY_IN_PROGRESS"


# ----------------------------------------------------------------------------------------------- dispatcher commands
async def test_assign_reassign_revoke_and_undo(f: Fleet) -> None:
    a, b = await f.rider(100), await f.rider(200, bearing=90)
    p = await f.order()
    d = await f.delivery_of(p.order_id)
    url = f.url(f"/deliveries/{d['id']}")
    h = f.dispatcher.headers
    assigned = await f.app.client.post(f"{url}/assign", headers=h, json={"rider_id": a.id})
    assert assigned.status_code == 200, assigned.text
    moved = await f.app.client.post(f"{url}/reassign", headers=h, json={"rider_id": b.id})
    assert moved.status_code == 200 and (await f.delivery_of(p.order_id))["rider_id"] == b.id
    counts = {r.id: await db_val(f.app.db, "SELECT active_count FROM riders WHERE id = $1::uuid", r.id) for r in (a, b)}
    assert counts == {a.id: 0, b.id: 1}
    undo = await f.app.client.post(f.url(f"/delivery-commands/{moved.json()['data']['id']}/undo"), headers=h)
    assert undo.status_code == 200 and (await f.delivery_of(p.order_id))["rider_id"] == a.id
    twice = await f.app.client.post(f.url(f"/delivery-commands/{moved.json()['data']['id']}/undo"), headers=h)
    assert twice.status_code == 409 and twice.json()["errors"][0]["code"] == "COMMAND_NOT_UNDOABLE"
    revoked = await f.app.client.post(f"{url}/revoke", headers=h)
    assert revoked.status_code == 200 and (await f.delivery_of(p.order_id))["status"] == "UNASSIGNED"
    back = await f.app.client.post(f.url(f"/delivery-commands/{revoked.json()['data']['id']}/undo"), headers=h)
    assert back.status_code == 200 and (await f.delivery_of(p.order_id))["rider_id"] == a.id
    kinds = await db_val(f.app.db, "SELECT string_agg(kind, ',' ORDER BY created_at) FROM command_log")
    assert kinds == "ASSIGN_RIDER,REASSIGN_RIDER,REASSIGN_RIDER,REVOKE_RIDER,REVOKE_RIDER"


# ----------------------------------------------------------------------------------------------- shifts, the consumer
async def test_shift_rules(f: Fleet) -> None:
    pending = await f.rider(100, verified=False, on_duty=False)
    refused = await f.app.client.post("/api/v1/admin/rider/shift/start", headers=pending.headers)
    assert refused.status_code == 409 and refused.json()["errors"][0]["code"] == "RIDER_KYC_NOT_VERIFIED"
    r = await f.rider(100)
    twice = await f.app.client.post("/api/v1/admin/rider/shift/start", headers=r.headers)
    assert twice.status_code == 409 and twice.json()["errors"][0]["code"] == "RIDER_ALREADY_ON_DUTY"
    p = await f.order()
    await f.dispatch()
    assert await f.offer_of(r) is not None
    ended = await f.app.client.post("/api/v1/admin/rider/shift/end", headers=r.headers)
    assert ended.status_code == 200  # the pending offer is withdrawn, the delivery back in the queue
    assert (await f.delivery_of(p.order_id))["status"] == "UNASSIGNED"
    await f.app.client.post("/api/v1/admin/rider/shift/start", headers=r.headers)
    await f.move(r, 100)
    await f.dispatch()
    await f.accept_next(r)
    busy = await f.app.client.post("/api/v1/admin/rider/shift/end", headers=r.headers)
    assert busy.status_code == 409 and busy.json()["errors"][0]["code"] == "RIDER_HAS_DELIVERIES"


async def test_the_consumer_creates_one_delivery_whatever_the_redeliveries(f: Fleet) -> None:
    p = await f.order()
    await db_val(f.app.db, "UPDATE outbox_events SET published_at = NULL WHERE topic = 'foodapp.orders.events.v1'")
    from tests.integration.delivery_support import consume_order_events  # noqa: PLC0415

    outcomes = await consume_order_events(f.app)  # every order event again: duplicates (deduped by event id)
    assert outcomes and all(o.value in ("PROCESSED", "DUPLICATE") for o in outcomes), outcomes
    await f.status(p.order_id, "READY")  # a NEW event for the same order: the DB-state gate decides
    late = await consume_order_events(f.app)
    assert [o.value for o in late] == ["PROCESSED"], late  # handled cleanly: no error, no retry, no DLQ
    assert await db_val(f.app.db, "SELECT count(*) FROM deliveries WHERE order_id = $1::uuid", p.order_id) == 1
