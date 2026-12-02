"""
7b units (no DB, no network): the relay's routing (which events reach which channel, with the version), the per-socket
mailbox (stale / duplicate versions dropped, the bounded buffer, the station filter), the hub's caps and channel
names, and the protocol constants.
"""

from __future__ import annotations

import uuid

import pytest

from app.common.static_data.live import ORDER_STATUS_EVENTS, LiveClose, LiveStream
from app.live.hub import LiveConnection, LiveHub, TooManyConnectionsError, channel
from app.live.relay import frame_for
from app.messaging.envelope import EventEnvelope
from tests.conftest import make_settings


def env(aggregate_type: str, event_type: str, version: int, **payload: object) -> EventEnvelope:
    return EventEnvelope(
        event_type=event_type,
        aggregate_type=aggregate_type,
        aggregate_id=str(payload.pop("aggregate_id", uuid.uuid4())),
        producer="test",
        aggregate_version=version,
        payload=dict(payload),
    )


def test_the_relay_routes_kots_by_outlet_and_status_events_by_order() -> None:
    outlet = str(uuid.uuid4())
    kot = frame_for(env("kot", "KotStarted", 2, outlet_id=outlet, station_code="MAIN"))
    assert kot is not None and kot[0] is LiveStream.KITCHEN and kot[1] == outlet
    assert kot[2]["version"] == 2 and kot[2]["event"] == "KotStarted" and kot[2]["data"]["station_code"] == "MAIN"
    order = env("order", "OrderConfirmed", 2, outlet_id=outlet)
    routed = frame_for(order)
    assert routed is not None and routed[0] is LiveStream.ORDER and routed[1] == order.aggregate_id
    assert frame_for(env("order", "RefundSucceeded", 4)) is None  # not a status change
    assert frame_for(env("order", "OrderPlaced", 1)) is None  # the customer has the order already (201)
    assert frame_for(env("kot", "KotCreated", 1)) is None  # no outlet: nowhere to send it
    assert frame_for(env("file", "FileUploaded", 1)) is None
    assert "OrderStatusChanged" in ORDER_STATUS_EVENTS


def test_a_socket_drops_stale_and_duplicate_versions_and_filters_stations() -> None:
    conn = LiveConnection(LiveStream.KITCHEN, "o", uuid.uuid4(), buffer=10)
    conn.seed({"k1": 3})
    assert not conn.offer({"aggregate_id": "k1", "version": 3})  # what the snapshot already showed
    assert not conn.offer({"aggregate_id": "k1", "version": 2})  # older
    assert conn.offer({"aggregate_id": "k1", "version": 4})
    assert not conn.offer({"aggregate_id": "k1", "version": 4})  # a duplicate delivery
    assert conn.offer({"aggregate_id": "k2", "version": 1})  # a ticket created after the snapshot
    assert conn.offer({"type": "degraded"})  # no version: always delivered
    conn.filter = lambda f: (f.get("data") or {}).get("station_code") == "TANDOOR"
    assert not conn.offer({"aggregate_id": "k3", "version": 1, "data": {"station_code": "MAIN"}})
    assert conn.queue.qsize() == 3


def test_a_full_buffer_marks_the_socket_for_closing_instead_of_growing() -> None:
    conn = LiveConnection(LiveStream.ORDER, "o", uuid.uuid4(), buffer=2)
    assert conn.offer({"n": 1}) and conn.offer({"n": 2})
    assert not conn.offer({"n": 3}) and conn.overflowed.is_set() and conn.queue.qsize() == 2


def test_the_hub_caps_sockets_per_subject_and_per_process() -> None:
    settings = make_settings(LIVE_MAX_CONNECTIONS=3, LIVE_MAX_PER_SUBJECT=2)
    hub = LiveHub(settings, redis=None)  # type: ignore[arg-type]  # no subscription in this test
    user, other = uuid.uuid4(), uuid.uuid4()
    a, b = (LiveConnection(LiveStream.KITCHEN, "o", user, 5) for _ in range(2))
    hub.register(a)
    hub.register(b)
    with pytest.raises(TooManyConnectionsError):
        hub.register(LiveConnection(LiveStream.KITCHEN, "o", user, 5))  # per subject
    hub.register(LiveConnection(LiveStream.ORDER, "x", other, 5))
    with pytest.raises(TooManyConnectionsError):
        hub.register(LiveConnection(LiveStream.ORDER, "y", uuid.uuid4(), 5))  # per process
    assert hub.dispatch(LiveStream.KITCHEN, "o", {"aggregate_id": "k", "version": 1}) == 2
    hub.unregister(a)
    hub.unregister(a)  # idempotent
    assert hub.connections == 2 and hub.dispatch(LiveStream.KITCHEN, "nobody", {}) == 0


def test_channels_are_namespaced_per_environment_and_codes_are_application_range() -> None:
    assert channel(make_settings(), LiveStream.KITCHEN, "abc") == "app:test:live:kitchen:abc"
    assert all(4000 <= c < 5000 for c in LiveClose if c.name not in ("TRY_AGAIN", "RESTART"))
