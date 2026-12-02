"""
PURPOSE:    Helpers for the Phase 4a real-Kafka failure tests: a DB-backed consumer whose effect is a row in
            `test_effects` (so "exactly-once effect" is countable), publishing helpers, polling waits (no fixed sleeps).
LAYER:      tests
"""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, ClassVar

import asyncpg
from sqlalchemy import text

from app.common.static_data.kafka_topics import Topic
from app.core.uow import UnitOfWork
from app.messaging.base_consumer import ConsumerOrdering, InboundRecord
from app.messaging.envelope import EventEnvelope, Header, KafkaHeaders, header_value
from app.messaging.idempotent import IdempotentDbConsumer
from app.messaging.producer import EventProducer

BOOTSTRAP = os.environ.get("KAFKA_BOOTSTRAP_SERVERS", "localhost:59092")
TOPIC = Topic.DEMO_PING.value
EFFECTS_DDL = (
    "CREATE TABLE IF NOT EXISTS test_effects "
    "(event_id uuid PRIMARY KEY, run text NOT NULL, aggregate_id text NOT NULL, version int, "
    "at timestamptz DEFAULT now())"
)


async def wait_until(predicate: Callable[[], Awaitable[bool]], *, within_s: float, every_s: float = 0.02) -> float:
    """Poll `predicate` until true; return the elapsed seconds. AssertionError on timeout (never a fixed sleep)."""
    start = time.monotonic()
    while not await predicate():
        if time.monotonic() - start > within_s:
            raise AssertionError(f"condition not reached within {within_s} s")
        await asyncio.sleep(every_s)
    return time.monotonic() - start


Attempt = tuple[float, str, int, str | None, str]  # (wall time, topic, attempt, x-not-before, payload n)


async def create_topic_family(name: str, partitions: int = 3) -> list[str]:
    """A private primary + retry tiers + DLQ for one test (isolation: a fresh group never replays shared history)."""
    from aiokafka.admin import AIOKafkaAdminClient, NewTopic  # noqa: PLC0415

    from app.common.static_data.kafka_topics import DLQ_SUFFIX, RETRY_SUFFIXES  # noqa: PLC0415
    from app.messaging.topics import DLQ_RETENTION_MS, PRIMARY_RETENTION_MS, RETRY_RETENTION_MS  # noqa: PLC0415

    family = [(name, partitions, PRIMARY_RETENTION_MS)]
    family += [(f"{name}{s}", partitions, RETRY_RETENTION_MS) for s in RETRY_SUFFIXES]
    family.append((f"{name}{DLQ_SUFFIX}", 1, DLQ_RETENTION_MS))
    admin = AIOKafkaAdminClient(bootstrap_servers=BOOTSTRAP)
    await admin.start()
    try:
        await admin.create_topics(
            [
                NewTopic(t, p, 1, topic_configs={"retention.ms": str(r), "cleanup.policy": "delete"})
                for t, p, r in family
            ]
        )
    finally:
        await admin.close()
    return [t for t, _, _ in family]


async def delete_topics(names: list[str]) -> None:
    from aiokafka.admin import AIOKafkaAdminClient  # noqa: PLC0415

    admin = AIOKafkaAdminClient(bootstrap_servers=BOOTSTRAP)
    await admin.start()
    try:
        await admin.delete_topics(names)
    finally:
        await admin.close()


def effect_consumer(
    *,
    group: str,
    topic: str = TOPIC,
    ordering_mode: ConsumerOrdering = ConsumerOrdering.COMMUTATIVE,
    fail: Callable[[EventEnvelope, InboundRecord], Exception | None] | None = None,
    on_committed: Callable[[EventEnvelope], Awaitable[None]] | None = None,
    log: list[Attempt] | None = None,
) -> type[IdempotentDbConsumer]:
    """A consumer class with a fresh group: prepare() may fail on demand; apply() inserts the test_effects row."""

    class EffectConsumer(IdempotentDbConsumer):
        topics: ClassVar[tuple[str, ...]] = (topic,)
        group_id: ClassVar[str] = group
        ordering: ClassVar[ConsumerOrdering] = ordering_mode
        max_records: ClassVar[int] = 50

        async def prepare(self, envelope: EventEnvelope, record: InboundRecord) -> Any:
            if log is not None:
                not_before = header_value(record.headers, Header.NOT_BEFORE.value)
                log.append((time.time(), record.topic, record.attempt, not_before, str(envelope.payload.get("n"))))
            if fail is not None and (exc := fail(envelope, record)) is not None:
                raise exc
            return None

        async def apply(self, uow: UnitOfWork, envelope: EventEnvelope, prepared: Any) -> None:
            await uow.session.execute(
                text("INSERT INTO test_effects (event_id, run, aggregate_id, version) VALUES (:e, :r, :a, :v)"),
                {
                    "e": envelope.event_id,
                    "r": str(envelope.payload.get("run")),
                    "a": envelope.aggregate_id,
                    "v": envelope.aggregate_version,
                },
            )

        async def after_commit(self, envelope: EventEnvelope, prepared: Any) -> None:
            if on_committed is not None:
                await on_committed(envelope)

    return EffectConsumer


def envelope(
    run: str, n: int, *, aggregate: str | None = None, version: int | None = None, **payload: Any
) -> EventEnvelope:
    return EventEnvelope(
        event_type="DemoPing",
        aggregate_type="demo",
        aggregate_id=aggregate or f"{run}-agg-{n}",
        producer="test",
        aggregate_version=version,
        payload={"run": run, "n": n, **payload},
    )


async def publish(
    producer: EventProducer, *, env: EventEnvelope, topic: str = TOPIC, headers: KafkaHeaders | None = None
) -> None:
    await producer.publish_raw(topic, value=env.to_bytes(), key=env.key(), headers=[*env.headers(), *(headers or [])])


async def effects(admin_url: str, run: str) -> list[asyncpg.Record]:
    conn = await asyncpg.connect(admin_url.replace("postgresql+asyncpg://", "postgresql://"))
    try:
        rows: list[asyncpg.Record] = await conn.fetch(
            "SELECT event_id, aggregate_id, version FROM test_effects WHERE run = $1 ORDER BY at", run
        )
        return rows
    finally:
        await conn.close()


async def ensure_effects_table(admin_url: str) -> None:
    conn = await asyncpg.connect(admin_url.replace("postgresql+asyncpg://", "postgresql://"))
    try:
        await conn.execute(EFFECTS_DDL)  # DML for the app role comes from the scratch DB's default privileges
    finally:
        await conn.close()


def run_id() -> str:
    return uuid.uuid4().hex[:10]


ROOT = Path(__file__).resolve().parents[2]
