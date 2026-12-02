"""
PURPOSE:    Shared setup for ONLINE checkout tests: drive the mock provider (pay / decline / outage) over its dev
            endpoints and deliver foodapp.payments.events.v1 outbox rows to the REAL PaymentEventsConsumer without a
            broker (the same envelope the publisher builds), optionally twice or in a chosen order.
LAYER:      tests
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.common.static_data.kafka_topics import Topic
from app.messaging.base_consumer import InboundRecord, Outcome
from app.messaging.outbox import OutboxEvent
from app.messaging.outbox_publisher import to_envelope
from app.modules.payments.consumer import PaymentEventsConsumer
from tests.conftest import DbApp, make_settings

MOCK = "/debug/mock-gateway"


class NoPublisher:
    """The consumer never needs to forward in these tests (no retry tiers)."""

    async def publish_raw(self, topic: str, **k: Any) -> Any:  # pragma: no cover
        raise AssertionError(f"unexpected forward to {topic}")


@asynccontextmanager
async def payments_consumer(app: DbApp, **overrides: Any) -> AsyncIterator[PaymentEventsConsumer]:
    engine = create_async_engine(app.db.app_url)
    settings = make_settings(DATABASE_URL=app.db.app_url, **overrides)
    consumer = PaymentEventsConsumer(
        settings, NoPublisher(), session_factory=async_sessionmaker(engine, expire_on_commit=False)
    )
    try:
        yield consumer
    finally:
        await consumer.gateway.aclose()  # it owns the mock provider's pool
        await engine.dispose()


async def pending_events(consumer: PaymentEventsConsumer) -> list[OutboxEvent]:
    async with consumer.session_factory() as session:
        rows = await session.scalars(
            select(OutboxEvent)
            .where(OutboxEvent.topic == Topic.PAYMENTS_EVENTS.value, OutboxEvent.published_at.is_(None))
            .order_by(OutboxEvent.seq)
        )
        return list(rows.all())


async def deliver(consumer: PaymentEventsConsumer, rows: Sequence[OutboxEvent] | None = None) -> list[Outcome]:
    """Deliver rows (default: every pending payment event, in commit order) and mark them published."""
    rows = list(rows) if rows is not None else await pending_events(consumer)
    outcomes = []
    for row in rows:
        envelope = to_envelope(row, "test")
        record = InboundRecord(
            topic=row.topic, partition=0, offset=row.seq, key=row.aggregate_id.encode(), value=None, headers=[]
        )
        outcomes.append(await consumer.consume(envelope, record))
        async with consumer.session_factory() as session, session.begin():
            await session.execute(
                update(OutboxEvent).where(OutboxEvent.id == row.id).values(published_at=row.created_at)
            )
    return outcomes


async def pay(app: DbApp, ref: str, outcome: str = "succeed", expect: int = 200) -> dict[str, Any]:
    resp = await app.client.post(f"{MOCK}/intents/{ref}/{outcome}")
    assert resp.status_code == expect, resp.text
    data: dict[str, Any] = resp.json()["data"] if expect == 200 else resp.json()["errors"][0]
    return data


async def gateway_control(app: DbApp, *, down: bool = False, latency_ms: int = 0) -> None:
    resp = await app.client.put(f"{MOCK}/control", json={"down": down, "latency_ms": latency_ms})
    assert resp.status_code == 200, resp.text


def ref_of(pending: dict[str, Any]) -> str:
    """The provider's reference from a 202 answer's pay_url (the last path segment)."""
    return str(pending["data"]["payment"]["pay_url"]).rstrip("/").rsplit("/", 1)[-1]
