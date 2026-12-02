"""
PURPOSE:    Live delivery tracking (9b-2, ADR 0042):
              - LocationFanout: after a ping's COMMIT, the rider's newest position goes to the outlet's dispatchers
                (FLEET) and, per delivery the rider holds, to that order's customer (DELIVERY: status + ETA, and the
                position only after pickup); throttled per rider across all API processes;
              - three feeds (sockets): FleetFeed (dispatchers), DeliveryTrackFeed (the order's customer), RiderFeed
                (the rider's own offers and deliveries; its events come through the live relay from delivery.events).
LAYER:      modules / delivery (live streams)
DEPENDS ON: live (hub, session), delivery (riders, eta, models), orders.models, rbac
USED BY:    delivery.facade (fan-out after commit), delivery.router_admin / router_rider, orders.router (websockets)

PRIVACY (a rider's position is PII):
  - dispatchers: the positions of THEIR outlet's on-duty riders (delivery:read at that outlet);
  - the customer: NEVER the rider's id; the rider's position ONLY while their food is on the way (PICKED_UP),
    rounded to CUSTOMER_COORD_DECIMALS (~11 m); before pickup, the status and an ETA only; nothing once finished
    (only held deliveries are published);
  - positions are never logged; the delivery code is never in a frame.
REDIS: pub/sub only (fire-and-forget). The throttle is a key with a TTL, not a queue. A frame that is throttled,
       unheard or lost is replaced by the next ping or the socket's periodic snapshot from Postgres.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, ClassVar

import orjson
from redis.asyncio import Redis
from sqlalchemy import func, select

from app.common.static_data.cache_keys import KeyPurpose, infra_key
from app.common.static_data.delivery import RIDER_HOLDING, DeliveryStatus, OfferOutcome
from app.common.static_data.live import LiveClose, LiveMessage, LiveStream
from app.common.static_data.permissions_catalogue import Permission
from app.core.config import Settings
from app.core.container import AppContainer
from app.core.logging import get_logger
from app.core.metrics import LIVE_LOCATION_FANOUT
from app.core.surfaces import Surface
from app.live.hub import channel
from app.live.session import LiveDeniedError, LiveFeed, Snapshot
from app.modules.auth.principal import Principal
from app.modules.delivery.eta import EtaInput, EtaStrategy, StraightLineEta
from app.modules.delivery.models import Delivery, DeliveryOffer, Rider, RiderPosition
from app.modules.delivery.riders import PositionWrite
from app.modules.orders.models import Order
from app.modules.outlets.models import Outlet
from app.modules.rbac.cache import PermissionCacheProxy

log = get_logger()

CUSTOMER_COORD_DECIMALS = 4  # ~11 m: enough to watch the bike come, not a precise trace of a person
RIDER_MOVED = "RiderMoved"
ETA_UPDATED = "EtaUpdated"
PHASE: dict[str, str] = {DeliveryStatus.ACCEPTED: "TO_OUTLET", DeliveryStatus.PICKED_UP: "TO_CUSTOMER"}

# ONE round trip: the per-rider throttle (SET NX PX) and, only if it was free, every publish. -1 = throttled, else
# how many subscribed processes received the frames (0 = nobody watching). (Standalone Redis: PUBLISH inside a
# script is fine; on Redis Cluster the channels would need sharded pub/sub.)
_FANOUT_LUA = """
if not redis.call('SET', KEYS[1], '1', 'NX', 'PX', ARGV[1]) then return -1 end
local n = 0
for i = 2, #ARGV, 2 do n = n + redis.call('PUBLISH', ARGV[i], ARGV[i + 1]) end
return n
"""


def eta_strategy(settings: Settings) -> EtaStrategy:
    return StraightLineEta(settings.DELIVERY_ETA_ROAD_FACTOR)


def _ms(at: datetime) -> int:
    return int(at.timestamp() * 1000)


def customer_view(
    eta: EtaStrategy,
    *,
    delivery_id: uuid.UUID,
    status: str,
    position: tuple[float, float] | None,
    recorded_at: datetime | None,
    vehicle: str,
    speed_kmh: float | None,
    outlet: tuple[float, float] | None,
    drop_off: tuple[float, float] | None,
) -> dict[str, Any]:
    """What the customer may see of a delivery (PURE, see PRIVACY): status, phase, ETA; the position after pickup."""
    view: dict[str, Any] = {"delivery_id": str(delivery_id), "status": status, "phase": PHASE.get(status)}
    held = status in RIDER_HOLDING
    if held and position is not None and drop_off is not None:
        legs = (
            [position, drop_off]
            if status == DeliveryStatus.PICKED_UP or outlet is None
            else [position, outlet, drop_off]
        )
        view["eta_s"] = eta.seconds(EtaInput(legs, vehicle, speed_kmh))
        view["as_of"] = recorded_at.isoformat() if recorded_at else None
    else:
        view["eta_s"] = None
    if status == DeliveryStatus.PICKED_UP and position is not None:
        view["lat"] = round(position[0], CUSTOMER_COORD_DECIMALS)
        view["lng"] = round(position[1], CUSTOMER_COORD_DECIMALS)
    return view


class LocationFanout:
    """
    PATTERN:      Observer (the publishing side), run as an after-commit hook of the ping's unit of work.
    WHY:          Pings are the hottest write; routing them through Kafka (outbox -> relay) would add a durable copy,
                  seconds of lag and broker load for frames that are stale a few seconds later anyway. Published
                  ONLY after the commit, so no screen ever shows a position the database does not have.
    HOW TO EXTEND: a new audience = another (stream, key, frame) in frames(); the throttle and the single round
                  trip stay. A routing-based ETA = another EtaStrategy.
    USED BY:      delivery.facade (report_fixes / report_position)
    """

    def __init__(self, settings: Settings, redis: Redis, eta: EtaStrategy | None = None) -> None:
        self.settings = settings
        self.redis = redis
        self.eta = eta or eta_strategy(settings)

    def frames(self, write: PositionWrite) -> list[tuple[LiveStream, str, dict[str, Any]]]:
        """(stream, channel key, frame) for each audience of this ping. PURE (unit-tested)."""
        rider, fix = write.rider, write.newest
        if rider is None or fix is None or not write.applied:
            return []  # an older batch than the stored position moves nobody's screen
        version = _ms(fix.recorded_at)
        out: list[tuple[LiveStream, str, dict[str, Any]]] = []
        if rider.on_duty:
            out.append(
                (
                    LiveStream.FLEET,
                    str(rider.home_outlet_id),
                    {
                        "type": LiveMessage.EVENT.value,
                        "stream": LiveStream.FLEET.value,
                        "event": RIDER_MOVED,
                        "aggregate_id": f"pos:{rider.id}",
                        "version": version,
                        "data": {
                            "rider_id": str(rider.id),
                            "lat": fix.lat,
                            "lng": fix.lng,
                            "recorded_at": fix.recorded_at.isoformat(),
                            "speed_kmh": fix.speed_kmh,
                            "holding": len(write.held),
                        },
                    },
                )
            )
        for held in write.held:
            view = customer_view(
                self.eta,
                delivery_id=held.delivery_id,
                status=held.status,
                position=(fix.lat, fix.lng),
                recorded_at=fix.recorded_at,
                vehicle=rider.vehicle,
                speed_kmh=fix.speed_kmh,
                outlet=held.outlet,
                drop_off=held.drop_off,
            )
            out.append(
                (
                    LiveStream.DELIVERY,
                    str(held.order_id),
                    {
                        "type": LiveMessage.EVENT.value,
                        "stream": LiveStream.DELIVERY.value,
                        "event": RIDER_MOVED if held.status == DeliveryStatus.PICKED_UP else ETA_UPDATED,
                        "aggregate_id": f"eta:{held.delivery_id}",
                        "version": version,
                        "data": view,
                    },
                )
            )
        return out

    async def publish(self, rider_id: uuid.UUID, frames: list[tuple[LiveStream, str, dict[str, Any]]]) -> str:
        """Throttle + publish in one round trip. Never raises (a ping never fails because of its live frames).
        The frames are built BEFORE the commit (from loaded rows); this runs after it (an after-commit hook)."""
        if not frames:
            return "skipped"
        throttle = infra_key(self.settings.ENV.value, KeyPurpose.LIVE_THROTTLE, str(rider_id))
        args: list[str | bytes | int] = [int(self.settings.LIVE_LOCATION_MIN_INTERVAL_S * 1000)]
        for stream, key, frame in frames:
            args += [channel(self.settings, stream, key), orjson.dumps(frame)]
        try:
            result: Any = await self.redis.eval(_FANOUT_LUA, 1, throttle, *args)
        except Exception as exc:  # noqa: BLE001 - ephemeral: dropped, counted; the snapshot repairs the screens
            LIVE_LOCATION_FANOUT.labels(outcome="failed").inc()
            log.warning("live.location_fanout_failed", error=type(exc).__name__)  # never the position
            return "failed"
        outcome = "throttled" if int(result) < 0 else ("published" if int(result) else "no_listener")
        LIVE_LOCATION_FANOUT.labels(outcome=outcome).inc()
        return outcome


# ================================================================================================ the feeds
async def _outlet_permission(container: AppContainer, principal: Principal, raw: str | None, perm: str) -> uuid.UUID:
    try:
        outlet_id = uuid.UUID(raw or "")
    except ValueError:
        raise LiveDeniedError(LiveClose.NOT_FOUND, "unknown outlet") from None
    c = container
    effective = await PermissionCacheProxy(c.redis, c.settings, c.session_factory).get(principal.subject_id)
    if not effective.allows(perm, str(outlet_id)):
        raise LiveDeniedError(LiveClose.FORBIDDEN, f"missing permission {perm}")
    async with c.session_factory() as session:
        outlet = await session.get(Outlet, outlet_id)
    if outlet is None or outlet.deleted_at is not None:
        raise LiveDeniedError(LiveClose.NOT_FOUND, "unknown outlet")
    return outlet_id


class FleetFeed(LiveFeed):
    """
    The outlet's on-duty riders for its dispatchers: `WS /api/v1/admin/outlets/{outlet_id}/riders/stream`.
    Snapshot = every on-duty rider with the latest position and load; live = RiderMoved per rider (throttled).
    RULE: delivery:read at THIS outlet (4403 without, 4404 unknown outlet).
    """

    stream: ClassVar[LiveStream] = LiveStream.FLEET
    surface: ClassVar[Surface] = Surface.ADMIN

    async def authorize(self, principal: Principal) -> str:
        return str(
            await _outlet_permission(self.container, principal, self.params.get("outlet_id"), Permission.DELIVERY_READ)
        )

    async def snapshot(self, key: str) -> Snapshot:
        point = func.geometry(RiderPosition.location)
        async with self.container.session_factory() as session:
            rows = (
                await session.execute(  # PERF: ix_riders_home_outlet, then the rider_positions PK
                    select(
                        Rider.id,
                        Rider.vehicle,
                        Rider.active_count,
                        Rider.max_active,
                        func.ST_Y(point),
                        func.ST_X(point),
                        RiderPosition.recorded_at,
                    )
                    .outerjoin(RiderPosition, RiderPosition.rider_id == Rider.id)
                    .where(Rider.home_outlet_id == uuid.UUID(key), Rider.on_duty, Rider.is_active)
                    .order_by(Rider.id)
                )
            ).all()
        riders = [
            {
                "rider_id": str(rid),
                "vehicle": vehicle,
                "holding": active,
                "max_active": cap,
                "lat": lat,
                "lng": lng,
                "recorded_at": at.isoformat() if at else None,
            }
            for rid, vehicle, active, cap, lat, lng, at in rows
        ]
        versions = {f"pos:{rid}": _ms(at) for rid, *_, at in rows if at is not None}
        return Snapshot(data={"outlet_id": key, "riders": riders}, versions=versions)


class DeliveryTrackFeed(LiveFeed):
    """
    One order's delivery for its customer: `WS /api/v1/customer/orders/{order_id}/delivery/stream`.
    Snapshot = the latest delivery attempt's status, phase, ETA (and the rider's position after pickup); live = its
    status events (relay) and the rider's EtaUpdated / RiderMoved frames (LocationFanout). See PRIVACY.
    RULE: the order's own customer only (someone else's order -> 4404, as on HTTP).
    """

    stream: ClassVar[LiveStream] = LiveStream.DELIVERY
    surface: ClassVar[Surface] = Surface.CUSTOMER

    async def authorize(self, principal: Principal) -> str:
        try:
            order_id = uuid.UUID(self.params["order_id"])
        except (KeyError, ValueError):
            raise LiveDeniedError(LiveClose.NOT_FOUND, "order not found") from None
        async with self.container.session_factory() as session:
            owner = await session.scalar(select(Order.customer_id).where(Order.id == order_id))
        if owner != principal.subject_id:
            raise LiveDeniedError(LiveClose.NOT_FOUND, "order not found")
        return str(order_id)

    async def snapshot(self, key: str) -> Snapshot:
        order_id = uuid.UUID(key)
        drop = func.geometry(Order.delivery_location)
        outlet_point = func.geometry(Outlet.location)
        pos = func.geometry(RiderPosition.location)
        async with self.container.session_factory() as session:
            row = (
                await session.execute(  # PERF: uq_deliveries_order_attempt (latest attempt first)
                    select(
                        Delivery.id,
                        Delivery.status,
                        Delivery.version,
                        Rider.vehicle,
                        func.ST_Y(pos),
                        func.ST_X(pos),
                        RiderPosition.recorded_at,
                        func.ST_Y(outlet_point),
                        func.ST_X(outlet_point),
                        func.ST_Y(drop),
                        func.ST_X(drop),
                    )
                    .join(Order, Order.id == Delivery.order_id)
                    .join(Outlet, Outlet.id == Delivery.outlet_id)
                    .outerjoin(Rider, Rider.id == Delivery.rider_id)
                    .outerjoin(RiderPosition, RiderPosition.rider_id == Delivery.rider_id)
                    .where(Delivery.order_id == order_id)
                    .order_by(Delivery.attempt.desc())
                    .limit(1)
                )
            ).first()
        if row is None:
            return Snapshot(data={"order_id": key, "delivery": None})
        did, status, version, vehicle, lat, lng, at, olat, olng, dlat, dlng = row
        view = customer_view(
            eta_strategy(self.container.settings),
            delivery_id=did,
            status=status,
            position=None if lat is None else (lat, lng),
            recorded_at=at,
            vehicle=vehicle or "",
            speed_kmh=None,
            outlet=None if olat is None else (olat, olng),
            drop_off=None if dlat is None else (dlat, dlng),
        )
        versions = {str(did): version}
        if at is not None and status in RIDER_HOLDING:
            versions[f"eta:{did}"] = _ms(at)
        return Snapshot(data={"order_id": key, "delivery": {**view, "version": version}}, versions=versions)


class RiderFeed(LiveFeed):
    """
    The rider's own offers and deliveries: `WS /api/v1/admin/rider/stream` (9b-2: the offer PUSH; polling
    GET /rider/offers still works). Snapshot = the open offer(s) with expires_at (DB clock) + the deliveries in hand;
    live = DeliveryOffered / Assigned / Unassigned / PickedUp / Delivered / Failed / Cancelled concerning this rider
    (relay). RULE: rider:self and an active rider profile (4403 otherwise); the channel is the caller's own.
    """

    stream: ClassVar[LiveStream] = LiveStream.RIDER
    surface: ClassVar[Surface] = Surface.ADMIN

    async def authorize(self, principal: Principal) -> str:
        c = self.container
        effective = await PermissionCacheProxy(c.redis, c.settings, c.session_factory).get(principal.subject_id)
        if not effective.allows_somewhere(Permission.RIDER_SELF):
            raise LiveDeniedError(LiveClose.FORBIDDEN, f"missing permission {Permission.RIDER_SELF.value}")
        async with c.session_factory() as session:
            rider = await session.scalar(select(Rider).where(Rider.admin_user_id == principal.subject_id))
        if rider is None or not rider.is_active:
            raise LiveDeniedError(LiveClose.FORBIDDEN, "no rider profile")
        return str(rider.id)

    async def snapshot(self, key: str) -> Snapshot:
        rider_id = uuid.UUID(key)
        async with self.container.session_factory() as session:
            offers = (
                await session.execute(  # PERF: uq_delivery_offers_rider_pending (partial)
                    select(DeliveryOffer, Delivery.version, Delivery.outlet_id)
                    .join(Delivery, Delivery.id == DeliveryOffer.delivery_id)
                    .where(DeliveryOffer.rider_id == rider_id, DeliveryOffer.outcome == OfferOutcome.PENDING)
                )
            ).all()
            held = (
                await session.scalars(  # PERF: ix_deliveries_rider_holding
                    select(Delivery)
                    .where(Delivery.rider_id == rider_id, Delivery.status.in_(sorted(RIDER_HOLDING)))
                    .order_by(Delivery.assigned_at)
                )
            ).all()
            data = {
                "rider_id": key,
                "offers": [
                    {
                        "id": str(o.id),
                        "delivery_id": str(o.delivery_id),
                        "outlet_id": str(outlet),
                        "offered_at": o.offered_at.isoformat(),
                        "expires_at": o.expires_at.isoformat(),
                    }
                    for o, _, outlet in offers
                ],
                "deliveries": [
                    {"id": str(d.id), "order_id": str(d.order_id), "status": d.status, "version": d.version}
                    for d in held
                ],
            }
            versions = {str(o.delivery_id): v for o, v, _ in offers} | {str(d.id): d.version for d in held}
        return Snapshot(data=data, versions=versions)
