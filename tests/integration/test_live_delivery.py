"""
Live delivery tracking (Phase 9b-2, ADR 0042) through a REAL server (uvicorn) and real WebSocket clients, on Postgres
+ the shared fakeredis:
  - the dispatcher's map: snapshot of the outlet's on-duty riders, a ping through API process A reaches a screen on
    process B after the commit, ONE frame per rider per interval across processes (the throttle), outlet-scoped;
  - the customer's delivery: before pickup only the status + ETA (never a position), after pickup the position
    (rounded) + ETA, status events from the relay, nothing once delivered, never the rider's id or the code;
    a reassignment switches the rider whose pings reach the customer; someone else's order -> 4404;
  - the rider's offer push: DeliveryOffered (with the DB-clock expires_at) reaches the offered rider only; a
    dispatcher's assign withdraws it (the rider is told); a non-rider is refused.
"""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime
from typing import Any

import pytest

from tests.conftest import CUSTOMER_ORIGIN, DbApp, DbAppFactory
from tests.integration.cart_support import db_val
from tests.integration.delivery_support import RIDER, Fleet, Rider, fleet, near
from tests.integration.kitchen_support import staff
from tests.integration.live_support import (
    DELIVERY_WS,
    FLEET_WS,
    RIDER_WS,
    bearer,
    closed_with,
    frame,
    quiet,
    relay,
    relay_pending,
    serve,
    socket,
)

pytestmark = pytest.mark.db
INTERVAL = 0.5
FAST = {
    "RATE_LIMIT_AUTH": 1000,
    "RATE_LIMIT_ADMIN": 100_000,
    "LIVE_PING_S": 30.0,
    "LIVE_LOCATION_MIN_INTERVAL_S": INTERVAL,
}


async def ping(f: Fleet, r: Rider, metres: float, bearing: float = 0.0, *, app: DbApp | None = None) -> Any:
    """One fix `metres` from the outlet, after the throttle window of the previous one has passed."""
    await asyncio.sleep(INTERVAL + 0.15)
    lat, lng = near(metres, bearing)
    fix = {"lat": lat, "lng": lng, "recorded_at": datetime.now(UTC).isoformat(), "speed_kmh": 20}
    resp = await (app or f.app).client.post(f"{RIDER}/locations", headers=r.headers, json={"fixes": [fix]})
    assert resp.status_code == 200 and resp.json()["data"]["latest_applied"], resp.text
    return lat, lng


# ---------------------------------------------------------------- the dispatcher's map
async def test_a_ping_reaches_dispatchers_on_every_process_once_per_interval(make_db_app: DbAppFactory) -> None:
    a = await make_db_app(**FAST)
    b = await make_db_app(**FAST)
    f = await fleet(a)
    r = await f.rider(300)
    off = await f.rider(400, on_duty=False)
    path = FLEET_WS.format(outlet=f.outlet)
    async with serve(b) as on_b, socket(on_b, path, bearer(f.dispatcher.headers)) as ws:
        snap = await frame(ws, "snapshot")
        assert [x["rider_id"] for x in snap["riders"]] == [r.id] and off.id not in str(snap)  # on duty only
        assert snap["riders"][0]["lat"] is not None and snap["riders"][0]["holding"] == 0
        lat, lng = await ping(f, r, 350)  # through process A's HTTP API
        moved = await frame(ws, "event")  # ... pushed by process B
        assert (moved["event"], moved["aggregate_id"]) == ("RiderMoved", f"pos:{r.id}")
        assert (moved["data"]["lat"], moved["data"]["lng"]) == (lat, lng)
        # the throttle is shared: two pings inside one interval, through A then B -> one frame
        await ping(f, r, 360)
        t0 = time.monotonic()
        assert (await frame(ws, "event"))["data"]["lat"] == near(360)[0]
        lat_b, _ = near(370)
        fast = {"lat": lat_b, "lng": near(370)[1], "recorded_at": datetime.now(UTC).isoformat()}
        ok = await b.client.post(f"{RIDER}/locations", headers=r.headers, json={"fixes": [fast]})
        assert ok.status_code == 200 and time.monotonic() - t0 < INTERVAL
        assert await quiet(ws, within=INTERVAL / 2)  # throttled: the ping is stored, not pushed
        assert await db_val(a.db, "SELECT count(*) FROM rider_locations WHERE rider_id = $1::uuid", r.id) >= 4
    elsewhere = await staff(a, "DELIVERY_MANAGER", f.shop.other_outlet)
    rider_token = bearer(r.headers)
    async with serve(a) as base:
        async with socket(base, path, bearer(elsewhere.headers)) as other:
            assert await closed_with(other) == 4403  # another outlet's dispatcher
        async with socket(base, path, rider_token) as rider_ws:
            assert await closed_with(rider_ws) == 4403  # a rider is not a dispatcher


# ---------------------------------------------------------------- the customer's delivery
async def test_the_customer_sees_the_eta_before_pickup_and_the_rider_only_after(make_db_app: DbAppFactory) -> None:
    app = await make_db_app(**FAST)
    f = await fleet(app)
    r = await f.rider(300)
    p = await f.order()
    await f.dispatch()
    d = await f.accept_next(r)
    path = DELIVERY_WS.format(order=p.order_id)
    async with relay(app) as consumer, serve(app) as base:
        await relay_pending(app, consumer)
        async with socket(base, path, bearer(p.buyer.headers), origin=CUSTOMER_ORIGIN) as ws:
            snap = (await frame(ws, "snapshot"))["delivery"]
            assert (snap["status"], snap["phase"]) == ("ACCEPTED", "TO_OUTLET") and snap["eta_s"] > 0
            assert "lat" not in snap and r.id not in str(snap)
            await ping(f, r, 200)
            eta = await frame(ws, "event")
            assert (eta["event"], eta["data"]["phase"]) == ("EtaUpdated", "TO_OUTLET")
            assert "lat" not in eta["data"] and r.id not in str(eta)  # before pickup: never where the rider is
            await f.status(p.order_id, "READY")
            assert (await f.act(r, f"/deliveries/{d['id']}/pickup")).status_code == 200
            await relay_pending(app, consumer)
            status = await frame(ws, "event")
            assert (status["event"], status["data"]["status"]) == ("DeliveryPickedUp", "PICKED_UP")
            assert r.id not in str(status) and "code" not in status["data"]
            lat, lng = await ping(f, r, 600, 90)
            moved = await frame(ws, "event")
            assert (moved["event"], moved["data"]["phase"]) == ("RiderMoved", "TO_CUSTOMER")
            assert (moved["data"]["lat"], moved["data"]["lng"]) == (round(lat, 4), round(lng, 4))  # ~11 m
            assert moved["data"]["eta_s"] >= 0 and r.id not in str(moved)
            code = await f.customer_code(p)
            assert code is not None and f'"{code}"' not in str(moved) and "code" not in moved["data"]
            assert (await f.act(r, f"/deliveries/{d['id']}/deliver", code=code)).status_code == 200
            await relay_pending(app, consumer)
            delivered = await frame(ws, "event")
            assert delivered["data"]["status"] == "DELIVERED" and "code" not in delivered["data"]
            await ping(f, r, 650)
            assert await quiet(ws)  # delivered: the rider's pings no longer reach this customer
        async with socket(base, path, bearer(p.buyer.headers), origin=CUSTOMER_ORIGIN) as again:
            done = (await frame(again, "snapshot"))["delivery"]
            assert (done["status"], done["eta_s"]) == ("DELIVERED", None) and "lat" not in done
        other = await f.order()
        theirs = DELIVERY_WS.format(order=other.order_id)
        async with socket(base, theirs, bearer(p.buyer.headers), origin=CUSTOMER_ORIGIN) as idor:
            assert await closed_with(idor) == 4404


async def test_a_reassignment_switches_whose_pings_reach_the_customer(make_db_app: DbAppFactory) -> None:
    app = await make_db_app(**FAST)
    f = await fleet(app)
    first, second = await f.rider(300), await f.rider(2000)
    p = await f.order()
    await f.dispatch()
    d = await f.accept_next(first)  # reassigning is for an ACCEPTED delivery (before pickup)
    path = DELIVERY_WS.format(order=p.order_id)
    async with serve(app) as base, socket(base, path, bearer(p.buyer.headers), origin=CUSTOMER_ORIGIN) as ws:
        assert (await frame(ws, "snapshot"))["delivery"]["status"] == "ACCEPTED"
        await ping(f, first, 500)
        near_eta = (await frame(ws, "event"))["data"]["eta_s"]
        moved = await app.client.post(
            f.url(f"/deliveries/{d['id']}/reassign"), headers=f.dispatcher.headers, json={"rider_id": second.id}
        )
        assert moved.status_code == 200, moved.text
        await ping(f, first, 450)
        assert await quiet(ws)  # the old rider no longer carries it
        await ping(f, second, 2500)
        far_eta = (await frame(ws, "event"))["data"]["eta_s"]
        assert far_eta > near_eta  # the new rider's ride to the outlet, from 2.5 km
    assert first.id != second.id


# ---------------------------------------------------------------- the rider's offer push
async def test_an_offer_is_pushed_to_that_rider_and_its_withdrawal_too(make_db_app: DbAppFactory) -> None:
    app = await make_db_app(**FAST)
    f = await fleet(app)
    close, far = await f.rider(200), await f.rider(3000)
    async with (
        relay(app) as consumer,
        serve(app) as base,
        socket(base, RIDER_WS, bearer(close.headers)) as mine,
        socket(base, RIDER_WS, bearer(far.headers)) as theirs,
    ):
        for ws in (mine, theirs):
            assert (await frame(ws, "snapshot"))["offers"] == []
        p = await f.order()
        await f.dispatch()  # NEAREST: offered to `close`
        t0 = time.monotonic()
        await relay_pending(app, consumer)
        offered = await frame(mine, "event", within=1.0)  # pushed, not polled
        assert time.monotonic() - t0 < 1.0
        assert (offered["event"], offered["data"]["yours"]) == ("DeliveryOffered", True)
        db_expiry = await db_val(
            app.db, "SELECT expires_at FROM delivery_offers WHERE id = $1::uuid", offered["data"]["offer_id"]
        )
        assert datetime.fromisoformat(offered["data"]["expires_at"]) == db_expiry  # the DB clock's
        assert await quiet(theirs, within=0.5)  # nobody else hears about an offer
        d = await f.delivery_of(p.order_id)
        given = await app.client.post(
            f.url(f"/deliveries/{d['id']}/assign"), headers=f.dispatcher.headers, json={"rider_id": far.id}
        )
        assert given.status_code == 200, given.text
        await relay_pending(app, consumer)
        gone = await frame(mine, "event")
        assert (gone["event"], gone["data"]["yours"]) == ("DeliveryAssigned", False)  # the offer was withdrawn
        got = await frame(theirs, "event")
        assert (got["event"], got["data"]["yours"], got["data"]["status"]) == ("DeliveryAssigned", True, "ACCEPTED")
        async with socket(base, RIDER_WS, bearer(far.headers)) as fresh:
            snap = await frame(fresh, "snapshot")
            assert [x["id"] for x in snap["deliveries"]] == [d["id"]] and snap["offers"] == []
        async with socket(base, RIDER_WS, bearer(f.dispatcher.headers)) as not_a_rider:
            assert await closed_with(not_a_rider) == 4403


# ---------------------------------------------------------------- cost
async def test_a_ping_while_carrying_deliveries_still_costs_five_statements(make_db_app: DbAppFactory) -> None:
    app = await make_db_app(**FAST)
    f = await fleet(app)
    r = await f.rider(300, max_active=2)
    for _ in range(2):  # two deliveries in hand: the held-delivery join adds rows, not statements
        await f.order()
        await f.dispatch()
        await f.accept_next(r)
    await asyncio.sleep(INTERVAL + 0.15)
    lat, lng = near(320)
    fix = {"lat": lat, "lng": lng, "recorded_at": datetime.now(UTC).isoformat()}
    resp = await app.client.post(f"{RIDER}/locations", headers=r.headers, json={"fixes": [fix]})
    assert resp.status_code == 200 and resp.headers["X-DB-Query-Count"] == "5"
