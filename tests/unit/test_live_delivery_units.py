"""
9b-2 units (no DB, no network): the ETA (distance, road factor, believable speed, legs before / after pickup), what
the customer may see (no position before pickup, rounded after, nothing of the rider), the ping fan-out's audiences
(none for an ignored older ping, no map frame off duty, one customer frame per held delivery), its failure mode
(Redis down -> counted, never raised), and the relay's routing of delivery events (an offer reaches only its rider).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest

from app.common.static_data.live import LiveStream
from app.live.relay import frames_for
from app.messaging.envelope import EventEnvelope
from app.modules.delivery.eta import EtaInput, StraightLineEta, haversine_m
from app.modules.delivery.live import LocationFanout, customer_view
from app.modules.delivery.models import Rider
from app.modules.delivery.riders import Fix, HeldDelivery, PositionWrite
from tests.conftest import make_settings

OUTLET = (12.9716, 77.5946)
ONE_KM_NORTH = (OUTLET[0] + 1000 / 111_195, OUTLET[1])
DROP = (OUTLET[0] + 2000 / 111_195, OUTLET[1])
ETA = StraightLineEta(1.35)


# ---------------------------------------------------------------- the ETA
def test_the_eta_is_straight_line_times_the_road_factor_at_a_believable_speed() -> None:
    assert haversine_m(OUTLET, ONE_KM_NORTH) == pytest.approx(1000, abs=1)
    # 1 km x 1.35 at a motorbike's 25 km/h = 194 s; the device's own 15 km/h when believable
    assert ETA.seconds(EtaInput([OUTLET, ONE_KM_NORTH], "MOTORBIKE")) == pytest.approx(194, abs=1)
    assert ETA.seconds(EtaInput([OUTLET, ONE_KM_NORTH], "MOTORBIKE", 15)) == pytest.approx(324, abs=1)
    assert ETA.seconds(EtaInput([OUTLET, ONE_KM_NORTH], "MOTORBIKE", 0)) == pytest.approx(194, abs=1)  # standing
    assert ETA.seconds(EtaInput([OUTLET, ONE_KM_NORTH], "BICYCLE", 140)) == pytest.approx(405, abs=1)  # GPS glitch
    assert ETA.seconds(EtaInput([OUTLET, OUTLET], "CAR")) == 0


def test_before_pickup_the_customer_gets_an_eta_via_the_outlet_and_no_position() -> None:
    kw: dict[str, Any] = {
        "delivery_id": uuid.uuid4(),
        "position": ONE_KM_NORTH,
        "recorded_at": datetime.now(UTC),
        "vehicle": "MOTORBIKE",
        "speed_kmh": None,
        "outlet": OUTLET,
        "drop_off": DROP,
    }
    before = customer_view(ETA, status="ACCEPTED", **kw)
    assert before["phase"] == "TO_OUTLET" and "lat" not in before and "lng" not in before
    assert before["eta_s"] == pytest.approx(194 * 3, abs=2)  # 1 km back to the outlet, then 2 km out
    after = customer_view(ETA, status="PICKED_UP", **kw)
    assert after["phase"] == "TO_CUSTOMER" and after["eta_s"] == pytest.approx(194, abs=1)  # straight to the door
    assert (after["lat"], after["lng"]) == (round(ONE_KM_NORTH[0], 4), round(ONE_KM_NORTH[1], 4))
    done = customer_view(ETA, status="DELIVERED", **kw)
    assert done["eta_s"] is None and "lat" not in done


# ---------------------------------------------------------------- the fan-out
def _write(*, applied: bool = True, on_duty: bool = True, held: int = 1, status: str = "PICKED_UP") -> PositionWrite:
    rider = Rider(
        id=uuid.uuid4(), admin_user_id=uuid.uuid4(), home_outlet_id=uuid.uuid4(), vehicle="SCOOTER", on_duty=on_duty
    )
    fix = Fix(ONE_KM_NORTH[0], ONE_KM_NORTH[1], datetime.now(UTC), speed_kmh=18)
    deliveries = tuple(HeldDelivery(uuid.uuid4(), uuid.uuid4(), status, OUTLET, DROP) for _ in range(held))
    return PositionWrite(applied, fix.recorded_at, 1, rider=rider, newest=fix, held=deliveries)


def test_a_ping_goes_to_the_map_and_to_each_held_deliverys_customer() -> None:
    fanout = LocationFanout(make_settings(), redis=None)  # type: ignore[arg-type]  # frames() is pure
    w = _write(held=2)
    assert w.rider is not None
    frames = fanout.frames(w)
    assert [(s, k) for s, k, _ in frames] == [
        (LiveStream.FLEET, str(w.rider.home_outlet_id)),
        *((LiveStream.DELIVERY, str(h.order_id)) for h in w.held),
    ]
    for _, _, frame in frames[1:]:
        assert str(w.rider.id) not in str(frame)  # the customer never learns who the rider is
    assert fanout.frames(_write(applied=False)) == []  # an older batch than the stored position: nobody moves
    off = fanout.frames(_write(on_duty=False))
    assert [s for s, _, _ in off] == [LiveStream.DELIVERY]  # off duty: not on the map
    before = fanout.frames(_write(status="ACCEPTED"))[1][2]
    assert before["event"] == "EtaUpdated" and "lat" not in before["data"]


class _DownRedis:
    async def eval(self, *_: object) -> Any:
        raise ConnectionError("redis down")


async def test_redis_down_drops_the_frames_and_never_fails_the_ping() -> None:
    fanout = LocationFanout(make_settings(), redis=_DownRedis())  # type: ignore[arg-type]
    w = _write()
    assert w.rider is not None
    assert await fanout.publish(w.rider.id, fanout.frames(w)) == "failed"
    assert await fanout.publish(w.rider.id, []) == "skipped"


# ---------------------------------------------------------------- the relay
def env(event_type: str, version: int, **payload: object) -> EventEnvelope:
    return EventEnvelope(
        event_type=event_type,
        aggregate_type="delivery",
        aggregate_id=str(payload.get("delivery_id")),
        producer="test",
        aggregate_version=version,
        payload=dict(payload),
    )


def test_an_offer_reaches_only_its_rider_and_status_changes_reach_the_customer_without_the_rider() -> None:
    a, b, order, delivery = (str(uuid.uuid4()) for _ in range(4))
    base = {"delivery_id": delivery, "order_id": order, "outlet_id": str(uuid.uuid4())}
    offered = frames_for(env("DeliveryOffered", 2, **base, status="OFFERED", rider_id=None, offered_rider_id=a))
    assert [(s, k) for s, k, _ in offered] == [(LiveStream.RIDER, a)]  # not a customer event, nobody else
    assert offered[0][2]["data"]["yours"] is True
    assigned = frames_for(
        env("DeliveryAssigned", 3, **base, status="ACCEPTED", rider_id=b, withdrawn_rider_id=a, by="dispatcher")
    )
    routed = {(s, k): f for s, k, f in assigned}
    assert set(routed) == {(LiveStream.RIDER, a), (LiveStream.RIDER, b), (LiveStream.DELIVERY, order)}
    assert routed[(LiveStream.RIDER, a)]["data"]["yours"] is False and routed[(LiveStream.RIDER, b)]["data"]["yours"]
    customer = routed[(LiveStream.DELIVERY, order)]
    assert a not in str(customer) and b not in str(customer) and customer["version"] == 3
    assert frames_for(env("DeliveryCreated", 1, **base, status="UNASSIGNED", rider_id=None)) == []


def test_one_published_frame_is_serialized_once_for_every_socket_of_its_channel() -> None:
    from app.live.hub import LiveConnection, LiveHub  # noqa: PLC0415

    hub = LiveHub(make_settings(), redis=None)  # type: ignore[arg-type]  # dispatch() needs no Redis
    screens = [LiveConnection(LiveStream.FLEET, "o", uuid.uuid4(), buffer=10) for _ in range(3)]
    for conn in screens:
        hub.register(conn)
    raw = b'{"type":"event","aggregate_id":"pos:r","version":5}'
    assert hub.dispatch(LiveStream.FLEET, "o", {"aggregate_id": "pos:r", "version": 5}, raw) == 3
    assert all(conn.queue.get_nowait() is raw for conn in screens)  # the same bytes: no per-socket dumps
    assert hub.dispatch(LiveStream.FLEET, "o", {"aggregate_id": "pos:r", "version": 5}, raw) == 0  # stale
