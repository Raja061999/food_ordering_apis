"""
PURPOSE:    The `live-relay` consumer (7b, ADR 0030): KOT events (foodapp.kot.events.v1) -> the outlet kitchen channel,
            order status events (foodapp.orders.events.v1) -> that order's channel, and (9b-2, ADR 0042) delivery
            events (foodapp.delivery.events.v1) -> the riders they concern (the offer push) and the order's
            customer delivery channel (status only), as compact frames on Redis pub/sub. Every API process's
            LiveHub receives them and feeds its sockets. (Rider PINGS do not come this way: delivery.live
            publishes them directly after commit.)
LAYER:      live (consumer)
DEPENDS ON: messaging.base_consumer, live.hub (publish), static_data (kafka_topics, live)
USED BY:    workers.live_relay

ORDERING: COMMUTATIVE, no dedupe table: a frame carries its aggregate version and every socket drops what is not
          newer, so a duplicate or reordered delivery changes nothing on a screen.
FAILURE:  Redis down -> the frame is DROPPED (counted, warned), never retried through Kafka: a live frame that arrives
          minutes later is worse than none, and the sockets' periodic / post-gap snapshot from Postgres repairs the
          screen (the hub is "degraded" meanwhile). Kafka keeps the event for every other consumer.
"""

from __future__ import annotations

from typing import Any, ClassVar

from redis.asyncio import Redis

from app.common.static_data.delivery import DELIVERY_OFFERED
from app.common.static_data.kafka_topics import Topic
from app.common.static_data.live import DELIVERY_CUSTOMER_EVENTS, ORDER_STATUS_EVENTS, LiveMessage, LiveStream
from app.core.config import Settings
from app.core.logging import get_logger
from app.core.metrics import LIVE_RELAY
from app.live.hub import publish
from app.messaging.base_consumer import BaseKafkaConsumer, ConsumerOrdering, InboundRecord, Publisher
from app.messaging.envelope import EventEnvelope

log = get_logger()


Routed = tuple[LiveStream, str, dict[str, Any]]


def _frame(stream: LiveStream, envelope: EventEnvelope, data: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": LiveMessage.EVENT.value,
        "stream": stream.value,
        "event": envelope.event_type,
        "aggregate_id": envelope.aggregate_id,
        "version": envelope.aggregate_version,
        "data": data,
    }


def _delivery_frames(envelope: EventEnvelope) -> list[Routed]:
    """9b-2: a delivery event -> every rider it concerns + the order's customer (never the rider id or the code)."""
    p = envelope.payload
    out: list[Routed] = []
    # every rider the event names: the holder, the one offered (a DeliveryOffered names ONLY them), the one a revoke
    # took it from, the one whose pending offer it withdrew
    riders = {p.get(k) for k in ("rider_id", "offered_rider_id", "previous_rider_id", "withdrawn_rider_id")} - {None}
    for rider in sorted(str(r) for r in riders):
        data = {k: p.get(k) for k in ("delivery_id", "order_id", "outlet_id", "status", "offer_id", "expires_at")} | {
            "yours": str(p.get("rider_id")) == rider or (envelope.event_type == DELIVERY_OFFERED)
        }
        out.append((LiveStream.RIDER, rider, _frame(LiveStream.RIDER, envelope, data)))
    if envelope.event_type in DELIVERY_CUSTOMER_EVENTS and p.get("order_id"):
        data = {"delivery_id": p.get("delivery_id"), "status": p.get("status"), "attempt": p.get("attempt")}
        out.append((LiveStream.DELIVERY, str(p["order_id"]), _frame(LiveStream.DELIVERY, envelope, data)))
    return out


def frames_for(envelope: EventEnvelope) -> list[Routed]:
    """Every (stream, channel key, frame) an event goes to (none: no live stream shows it). PURE (unit-tested)."""
    payload = envelope.payload
    if envelope.aggregate_type == "delivery":
        return _delivery_frames(envelope)
    if envelope.aggregate_type == "kot":
        stream, key = LiveStream.KITCHEN, payload.get("outlet_id")
    elif envelope.aggregate_type == "order" and envelope.event_type in ORDER_STATUS_EVENTS:
        stream, key = LiveStream.ORDER, envelope.aggregate_id
    else:
        return []
    if not key:
        return []
    return [(stream, str(key), _frame(stream, envelope, payload))]


def frame_for(envelope: EventEnvelope) -> Routed | None:
    """The single frame of a kitchen / order event (7b callers); delivery events may have several: frames_for."""
    routed = frames_for(envelope)
    return routed[0] if routed else None


class LiveRelayConsumer(BaseKafkaConsumer):
    """Kafka -> Redis pub/sub for the live streams (see module docstring)."""

    topics: ClassVar[tuple[str, ...]] = (Topic.KOT_EVENTS.value, Topic.ORDERS_EVENTS.value, Topic.DELIVERY_EVENTS.value)
    group_id: ClassVar[str] = "live-relay"
    ordering: ClassVar[ConsumerOrdering] = ConsumerOrdering.COMMUTATIVE

    def __init__(self, settings: Settings, publisher: Publisher, *, redis: Redis, **kw: Any) -> None:
        super().__init__(settings, publisher, **kw)
        self.redis = redis

    async def handle(self, envelope: EventEnvelope, record: InboundRecord) -> None:
        for stream, key, frame in frames_for(envelope):
            try:
                listeners = await publish(self.redis, self.settings, stream, key, frame)
            except Exception as exc:  # noqa: BLE001 - ephemeral by design: drop, never retry a live frame (docstring)
                LIVE_RELAY.labels(stream=stream.value, outcome="failed").inc()
                log.warning("live.relay_dropped", stream=stream.value, error=type(exc).__name__)
                continue
            LIVE_RELAY.labels(stream=stream.value, outcome="published" if listeners else "skipped").inc()
