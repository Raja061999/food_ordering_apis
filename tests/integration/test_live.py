"""
Live streams (7b) through a REAL server (uvicorn) and a real WebSocket client, on Postgres + the shared fakeredis:
the kitchen display (snapshot -> KOT events relayed Kafka-side by the REAL relay consumer -> Redis pub/sub -> every API
process), one station's filter, stale / duplicate frames dropped, resync after a gap, Redis down -> degraded +
snapshots; the auth handshake (timeout, bad first frame, bad token, wrong audience, foreign Origin, outlet scope,
IDOR on the customer stream), the session re-check (logout -> 4001) and expiry; caps and slow clients; the
customer's order status stream.
"""

from __future__ import annotations

import asyncio
import uuid

import pytest
import websockets

from app.common.static_data.live import LiveStream
from app.live.hub import publish
from tests.conftest import CUSTOMER_ORIGIN, DbApp, DbAppFactory
from tests.integration.coupon_support import customer
from tests.integration.kitchen_support import accepted_with_kots, add_station, kitchen, route_category
from tests.integration.live_support import (
    KITCHEN_WS,
    ORDER_WS,
    bearer,
    closed_with,
    frame,
    relay,
    relay_pending,
    serve,
    socket,
)

pytestmark = pytest.mark.db
FAST = {"RATE_LIMIT_AUTH": 1000, "LIVE_PING_S": 30.0}


async def two_apps(make_db_app: DbAppFactory, **overrides: object) -> tuple[DbApp, DbApp]:
    """Two API 'processes' on the same database and the same Redis (each its own container + hub)."""
    return await make_db_app(**FAST, **overrides), await make_db_app(**FAST, **overrides)


# ---------------------------------------------------------------- the kitchen display
async def test_kds_snapshot_then_events_reach_screens_on_every_api_process(make_db_app: DbAppFactory) -> None:
    a, b = await two_apps(make_db_app)
    k = await kitchen(a)
    placed, (ticket,) = await accepted_with_kots(k, (k.shop.cola, 1))
    path = KITCHEN_WS.format(outlet=k.outlet)
    async with relay(a) as consumer, serve(a) as on_a, serve(b) as on_b:
        await relay_pending(a, consumer)  # what happened before anyone watched: the snapshot covers it
        async with (
            socket(on_a, path, bearer(k.manager.headers)) as screen_a,
            socket(on_b, path, bearer(k.kitchen_manager.headers)) as screen_b,
        ):
            for ws in (screen_a, screen_b):
                snap = await frame(ws, "snapshot")
                assert [t["id"] for t in snap["kots"]] == [ticket["id"]] and snap["kots"][0]["version"] == 1
                assert {s["station_code"]: (s["queued"], s["cooking"]) for s in snap["load"]}["MAIN"] == (1, 0)
            chef = k.chefs[0]
            await k.act(ticket["id"], "start", chef)  # through app A's HTTP API
            assert await relay_pending(a, consumer)  # KotStarted (+ the order's status change on its own channel)
            for ws in (screen_a, screen_b):  # process A AND process B push it
                event = await frame(ws, "event")
                assert (event["event"], event["aggregate_id"], event["version"]) == ("KotStarted", ticket["id"], 2)
                assert event["data"]["status"] == "IN_PROGRESS" and event["data"]["order_id"] == placed.order_id


async def test_station_filter_stale_duplicates_and_resync_after_a_gap(make_db_app: DbAppFactory) -> None:
    app = await make_db_app(**FAST)
    k = await kitchen(app)
    await add_station(k, "TANDOOR")
    await route_category(k, k.shop.biryani_cat, "TANDOOR")
    _, tickets = await accepted_with_kots(k, (k.shop.biryani_small, 1), (k.shop.cola, 1))
    by_station = {t["station_code"]: t for t in tickets}
    hub = app.container.live
    async with relay(app) as consumer, serve(app) as base:
        await relay_pending(app, consumer)
        path = KITCHEN_WS.format(outlet=k.outlet)
        async with (
            socket(base, path + "?station=TANDOOR", bearer(k.manager.headers)) as tandoor,
            socket(base, path, bearer(k.manager.headers)) as everything,
        ):
            assert [t["station_code"] for t in (await frame(tandoor, "snapshot"))["kots"]] == ["TANDOOR"]
            await frame(everything, "snapshot")
            chef = k.chefs[0]
            await k.act(by_station["MAIN"]["id"], "start", chef)
            await k.act(by_station["TANDOOR"]["id"], "start", chef)
            await relay_pending(app, consumer, mark=False)
            await relay_pending(app, consumer)  # every frame delivered TWICE (at-least-once relay)
            got = [(await frame(everything, "event"))["aggregate_id"] for _ in range(2)]
            assert sorted(got) == sorted([by_station["MAIN"]["id"], by_station["TANDOOR"]["id"]])
            only = await frame(tandoor, "event")
            assert only["aggregate_id"] == by_station["TANDOOR"]["id"]  # the station filter
            stale = {"type": "event", "event": "KotQueued", "aggregate_id": by_station["MAIN"]["id"], "version": 1}
            await publish(hub.redis, app.container.settings, LiveStream.KITCHEN, k.outlet, stale)  # older: dropped
            sentinel = {"type": "event", "event": "Sentinel", "aggregate_id": "x", "version": 1, "data": {}}
            await publish(hub.redis, app.container.settings, LiveStream.KITCHEN, k.outlet, sentinel)
            assert (await frame(everything, "event"))["event"] == "Sentinel"  # the duplicates and the stale one: gone
            before = hub.epoch
            hub.epoch += 1  # what a resubscription after a Redis gap does
            snap = await frame(everything, "snapshot", within=3)
            assert {t["status"] for t in snap["kots"]} == {"IN_PROGRESS"} and hub.epoch == before + 1


async def test_redis_down_sends_degraded_and_snapshots_keep_the_screen_true(make_db_app: DbAppFactory) -> None:
    app = await make_db_app(**FAST, LIVE_DEGRADED_RESYNC_S=0.5)
    k = await kitchen(app)
    _, (ticket,) = await accepted_with_kots(k, (k.shop.cola, 1))
    hub = app.container.live
    async with serve(app) as base, socket(base, KITCHEN_WS.format(outlet=k.outlet), bearer(k.manager.headers)) as ws:
        assert (await frame(ws, "snapshot"))["kots"][0]["status"] == "QUEUED"
        hub._set_subscribed(False)  # the subscription dropped (as when Redis goes away)
        assert (await frame(ws))["type"] == "degraded"
        await k.act(ticket["id"], "start", k.chefs[0])  # no relay, no pub/sub: only Postgres knows
        snap = await frame(ws, "snapshot", within=3)  # the degraded resync interval
        assert snap["kots"][0]["status"] == "IN_PROGRESS"


# ---------------------------------------------------------------- the handshake and the session
async def test_the_auth_handshake_refuses_everything_but_a_valid_token_with_permission(
    make_db_app: DbAppFactory,
) -> None:
    app = await make_db_app(**FAST, LIVE_AUTH_TIMEOUT_S=0.5)
    k = await kitchen(app)
    path = KITCHEN_WS.format(outlet=k.outlet)
    elsewhere = KITCHEN_WS.format(outlet=k.shop.other_outlet)
    customer_headers, _ = await customer(app, phone="+919876500001")
    async with serve(app) as base:
        async with socket(base, path, None) as silent:
            assert await closed_with(silent) == 4408  # no auth message in time
        async with socket(base, path, None, first={"type": "hello"}) as rude:
            assert await closed_with(rude) == 4400
        async with socket(base, path, "not-a-token") as forged:
            assert await closed_with(forged) == 4401
        async with socket(base, path, bearer(customer_headers)) as wrong_audience:
            assert await closed_with(wrong_audience) == 4401
        async with socket(base, elsewhere, bearer(k.chefs[0].headers)) as other_outlet:
            assert await closed_with(other_outlet) == 4403  # no kot:read at that outlet
        unknown = KITCHEN_WS.format(outlet=uuid.uuid4())
        async with socket(base, unknown, bearer(k.shop.root)) as nowhere:
            assert await closed_with(nowhere) == 4404
        with pytest.raises(websockets.InvalidStatus) as refused:
            async with socket(base, path, bearer(k.manager.headers), origin="https://evil.example"):
                pass
        assert refused.value.response.status_code == 403  # a foreign Origin never gets a socket
        async with socket(base, path, bearer(k.chefs[0].headers), origin=None) as native:  # no Origin: an app
            assert (await frame(native, "snapshot"))["outlet_id"] == k.outlet


async def test_logout_ends_the_stream_and_caps_refuse_extra_sockets(make_db_app: DbAppFactory) -> None:
    app = await make_db_app(**FAST, LIVE_REAUTH_S=0.5, LIVE_MAX_PER_SUBJECT=2)
    k = await kitchen(app)
    path = KITCHEN_WS.format(outlet=k.outlet)
    async with serve(app) as base:
        token = bearer(k.manager.headers)
        async with socket(base, path, token) as one, socket(base, path, token) as two:
            await frame(one, "snapshot")
            await frame(two, "snapshot")
            async with socket(base, path, token) as three:
                assert await closed_with(three) == 1013  # LIVE_MAX_PER_SUBJECT
            out = await app.client.post("/api/v1/admin/auth/logout", headers=k.manager.headers)
            assert out.status_code == 200, out.text
            assert await closed_with(one, within=5) == 4001  # the periodic re-check sees the revoked session
            assert await closed_with(two, within=5) == 4001
    assert app.container.live.connections == 0


async def test_a_slow_client_is_closed_instead_of_buffering_forever(make_db_app: DbAppFactory) -> None:
    app = await make_db_app(**FAST, LIVE_SEND_BUFFER=2)
    k = await kitchen(app)
    hub = app.container.live
    async with serve(app) as base, socket(base, KITCHEN_WS.format(outlet=k.outlet), bearer(k.manager.headers)) as ws:
        await frame(ws, "snapshot")
        frames = [{"type": "event", "aggregate_id": f"a{i}", "version": 1, "data": {}} for i in range(50)]
        for f in frames:  # synchronously, faster than any socket drains: the bounded buffer overflows
            hub.dispatch(LiveStream.KITCHEN, k.outlet, f)
        assert await closed_with(ws) == 1013
    assert hub.connections == 0


# ---------------------------------------------------------------- the customer's order status
async def test_the_customer_follows_their_order_and_nobody_elses(make_db_app: DbAppFactory) -> None:
    app = await make_db_app(**FAST)
    k = await kitchen(app)
    placed = await k.place((k.shop.cola, 1))
    other = await k.place((k.shop.cola, 1))
    async with relay(app) as consumer, serve(app) as base:
        await relay_pending(app, consumer)
        mine = ORDER_WS.format(order=placed.order_id)
        async with socket(base, mine, bearer(placed.buyer.headers), origin=CUSTOMER_ORIGIN) as ws:
            snap = await frame(ws, "snapshot")
            assert (snap["status"], snap["version"]) == ("PENDING", 1)
            await k.accept(placed.order_id)
            await relay_pending(app, consumer)
            event = await frame(ws, "event")
            assert (event["event"], event["version"], event["data"]["status"]) == ("OrderConfirmed", 2, "CONFIRMED")
            assert "customer_name" not in str(event) and "address" not in str(event)
        theirs = ORDER_WS.format(order=other.order_id)
        async with socket(base, theirs, bearer(placed.buyer.headers), origin=CUSTOMER_ORIGIN) as idor:
            assert await closed_with(idor) == 4404  # someone else's order: not found
        async with socket(base, mine, bearer(k.manager.headers), origin=CUSTOMER_ORIGIN) as staff_token:
            assert await closed_with(staff_token) == 4401  # an admin token on the customer surface


async def test_two_screens_of_one_process_share_one_subscription(make_db_app: DbAppFactory) -> None:
    app = await make_db_app(**FAST)
    k = await kitchen(app)
    hub = app.container.live
    path = KITCHEN_WS.format(outlet=k.outlet)
    async with serve(app) as base:
        async with socket(base, path, bearer(k.manager.headers)) as one:
            await frame(one, "snapshot")
            async with socket(base, path, bearer(k.kitchen_manager.headers)) as two:
                await frame(two, "snapshot")
                assert hub.connections == 2 and hub.subscribed
        for _ in range(50):
            if hub.connections == 0:
                break
            await asyncio.sleep(0.05)
        assert hub.connections == 0  # unregistered on close
