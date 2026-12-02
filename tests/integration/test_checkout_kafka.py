"""
Checkout -> outbox -> REAL Kafka (5b-1): the OrderPlaced row written in the placement transaction is published to
foodapp.orders.events.v1, keyed by the order id, in the SPEC 2.8 envelope, carrying the request's trace context and
no PII.
"""

from __future__ import annotations

import pytest

from app.common.static_data.kafka_topics import Topic
from app.core.db import build_engine, build_session_factory
from app.messaging.envelope import EventEnvelope
from app.messaging.outbox_publisher import OutboxPublisher
from app.messaging.producer import EventProducer
from tests.conftest import DbApp, make_settings
from tests.integration.cart_support import db_rows
from tests.integration.checkout_support import buyer, checkout, ready_shop
from tests.integration.test_outbox_kafka import BOOTSTRAP, _drain, _end_offsets, _kafka_reachable, _read_since

pytestmark = [pytest.mark.db, pytest.mark.kafka]
__all__ = ["_kafka_reachable"]  # the autouse reachability fixture (fails under REQUIRE_KAFKA=1, else skips)


async def test_order_placed_reaches_kafka_with_the_order_id_as_key(db_app: DbApp) -> None:
    s = await ready_shop(db_app)
    b = await buyer(db_app, s, "+919876543201", (s.biryani_small, 1))
    resp = await checkout(db_app, b, "key-kafka-000001")
    assert resp.status_code == 201, resp.text
    order_id = resp.json()["data"]["order"]["id"]
    request_id = resp.headers["x-request-id"]

    topic = Topic.ORDERS_EVENTS.value
    start = await _end_offsets(topic)
    settings = make_settings(DATABASE_URL=db_app.db.app_url, KAFKA_BOOTSTRAP_SERVERS=BOOTSTRAP)
    engine = build_engine(settings)
    try:
        async with EventProducer(settings) as producer:
            assert await _drain(OutboxPublisher(build_session_factory(engine), producer, settings)) == 1
    finally:
        await engine.dispose()
    (row,) = await db_rows(db_app.db, "SELECT published_at FROM outbox_events")
    assert row["published_at"] is not None

    (rec,) = [r for r in await _read_since(topic, start, 1) if r.key == order_id.encode()]
    env = EventEnvelope.from_bytes(rec.value)
    assert (env.event_type, env.aggregate_type, env.aggregate_id) == ("OrderPlaced", "order", order_id)
    assert env.payload["order_id"] == order_id and env.payload["payment_method"] == "COD"
    assert env.payload["lines"] == [{"variant_id": s.biryani_small, "qty": 1}]
    assert env.request_id == request_id  # the checkout request's id travels with the event (one trace)
    raw = rec.value.decode()
    assert "Priya" not in raw and "Lotus" not in raw and "+91" not in raw  # no PII on the bus
