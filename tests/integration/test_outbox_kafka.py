"""Outbox publisher + media consumer against a REAL Kafka broker: per-aggregate order and SPEC 2.8 envelope, rows
marked published only after the ack, Kafka down at completion (upload still succeeds, backlog grows, drains after
recovery), and the full flow upload -> outbox -> Kafka -> file processor -> READY (+ files.processed).

Marked `kafka`: skipped when the broker is unreachable, FAILED instead when REQUIRE_KAFKA=1 (CI)."""

from __future__ import annotations

import asyncio
import os
import socket
import uuid
from typing import Any, ClassVar

import pytest
from aiokafka import AIOKafkaConsumer, TopicPartition
from aiokafka.admin import AIOKafkaAdminClient

from app.common.static_data.kafka_topics import Topic
from app.core.config import Settings
from app.core.db import build_engine, build_session_factory
from app.core.metrics import OUTBOX_BACKLOG
from app.core.scanner import MockScanner
from app.core.storage import S3StorageProvider
from app.core.uow import UnitOfWork
from app.messaging.consumer_loop import consumer_loops
from app.messaging.envelope import EventEnvelope
from app.messaging.outbox import OutboxMessage
from app.messaging.outbox_publisher import OutboxPublisher
from app.messaging.producer import EventProducer
from app.modules.media.consumers import FileProcessingConsumer
from app.modules.media.imaging import ImageProcessor
from tests.conftest import DbApp, DbAppFactory
from tests.integration.auth_helpers import bearer, db_fetch, login_admin, seed_admin
from tests.integration.media_support import media_settings
from tests.integration.s3_support import s3_settings
from tests.integration.test_media import photo, upload_file

pytestmark = [pytest.mark.db, pytest.mark.s3, pytest.mark.kafka]
BOOTSTRAP = os.environ.get("KAFKA_BOOTSTRAP_SERVERS", "localhost:59092")
REQUIRE_KAFKA = os.environ.get("REQUIRE_KAFKA") == "1"


@pytest.fixture(autouse=True)
def _kafka_reachable() -> None:
    host, _, port = BOOTSTRAP.split(",")[0].partition(":")
    try:
        with socket.create_connection((host, int(port or 9092)), timeout=1):
            return
    except OSError:
        if REQUIRE_KAFKA:
            pytest.fail(f"Kafka not reachable at {BOOTSTRAP} (REQUIRE_KAFKA=1)")
        pytest.skip(f"Kafka not reachable at {BOOTSTRAP} (docker compose --profile messaging up -d)")


@pytest.fixture
async def app(make_db_app: DbAppFactory, s3_bucket: str) -> DbApp:
    return await make_db_app(**s3_settings(s3_bucket))


def _settings(app: DbApp, bucket: str, **overrides: Any) -> Settings:
    return media_settings(app, bucket, **{"KAFKA_BOOTSTRAP_SERVERS": BOOTSTRAP, "OUTBOX_BATCH_SIZE": 50, **overrides})


async def _end_offsets(topic: str) -> dict[TopicPartition, int]:
    """Current end offset of every partition (read only what the test produces after this point)."""
    admin = AIOKafkaAdminClient(bootstrap_servers=BOOTSTRAP)
    await admin.start()
    try:
        described = await admin.describe_topics([topic])
    finally:
        await admin.close()
    parts = [TopicPartition(topic, p["partition"]) for p in described[0]["partitions"]]
    consumer = AIOKafkaConsumer(bootstrap_servers=BOOTSTRAP)
    await consumer.start()
    try:
        return dict(await consumer.end_offsets(parts))
    finally:
        await consumer.stop()


async def _read_since(topic: str, start: dict[TopicPartition, int], expected: int) -> list[Any]:
    consumer = AIOKafkaConsumer(bootstrap_servers=BOOTSTRAP, enable_auto_commit=False)
    await consumer.start()
    try:
        consumer.assign(list(start))
        for tp, offset in start.items():
            consumer.seek(tp, offset)
        records: list[Any] = []
        deadline = asyncio.get_running_loop().time() + 15
        while len(records) < expected and asyncio.get_running_loop().time() < deadline:
            batch = await consumer.getmany(timeout_ms=500)
            for recs in batch.values():
                records.extend(recs)
        return records
    finally:
        await consumer.stop()


async def _drain(publisher: OutboxPublisher) -> int:
    published = 0
    while True:
        batch = await publisher.publish_batch()
        published += batch.published
        if batch.claimed == 0:
            return published


async def test_publisher_orders_per_aggregate_and_marks_after_ack(app: DbApp, s3_bucket: str) -> None:
    settings = _settings(app, s3_bucket)
    topic = Topic.DEMO_PING.value
    start = await _end_offsets(topic)
    engine = build_engine(settings)
    factory = build_session_factory(engine)
    a, b = f"agg-a-{uuid.uuid4().hex[:6]}", f"agg-b-{uuid.uuid4().hex[:6]}"
    async with UnitOfWork(factory) as uow:  # interleaved: A1 B1 A2 B2 A3
        for agg, n in ((a, 1), (b, 1), (a, 2), (b, 2), (a, 3)):
            uow.add_event(
                OutboxMessage(topic=topic, event_type="Ping", aggregate_type="demo", aggregate_id=agg, payload={"n": n})
            )
        await uow.commit()
    async with EventProducer(settings) as producer:
        publisher = OutboxPublisher(factory, producer, settings)
        first = await publisher.publish_batch()
        assert (first.claimed, first.published) == (2, 2)  # only the HEAD of each aggregate per round
        assert await _drain(publisher) == 3
    await engine.dispose()
    rows = await db_fetch(app.db, "SELECT published_at, publish_attempts FROM outbox_events")
    assert all(r["published_at"] is not None for r in rows) and len(rows) == 5

    records = await _read_since(topic, start, 5)
    seen: dict[str, list[int]] = {}
    for rec in sorted(records, key=lambda r: (r.partition, r.offset)):
        env = EventEnvelope.from_bytes(rec.value)
        assert rec.key == env.aggregate_id.encode()  # partition key = aggregate id
        assert {"event_id", "event_type"} <= {k for k, _ in rec.headers}
        seen.setdefault(env.aggregate_id, []).append(env.payload["n"])
    assert seen[a] == [1, 2, 3] and seen[b] == [1, 2]


async def test_kafka_down_upload_succeeds_backlog_grows_then_drains(app: DbApp, s3_bucket: str) -> None:
    await seed_admin(app.db, email="k@example.com", roles=["SUPER_ADMIN"])
    h = bearer((await login_admin(app.client, email="k@example.com"))["access_token"])
    up = await upload_file(app, h, photo(80, 60))
    assert up["complete"].status_code == 200  # the API never talks to Kafka: completion cannot fail on it

    down = _settings(app, s3_bucket, KAFKA_BOOTSTRAP_SERVERS="127.0.0.1:1")  # nothing listens there
    engine = build_engine(down)
    factory = build_session_factory(engine)
    dead = EventProducer(down)
    with pytest.raises(Exception):  # noqa: B017 - the exact aiokafka error type is not the point
        await dead.start()
    publisher = OutboxPublisher(factory, dead, down)
    failed = await publisher.publish_batch()
    assert failed.published == 0 and failed.failed == 1
    backlog, age = await publisher.refresh_metrics()
    assert backlog == 1 and age >= 0 and OUTBOX_BACKLOG._value.get() == 1
    row = (await db_fetch(app.db, "SELECT published_at, publish_attempts, last_error FROM outbox_events"))[0]
    assert row["published_at"] is None and row["publish_attempts"] == 1 and row["last_error"]

    async with EventProducer(_settings(app, s3_bucket)) as producer:  # Kafka "recovers"
        recovered = OutboxPublisher(factory, producer, down)
        assert await _drain(recovered) == 1
        assert (await recovered.refresh_metrics())[0] == 0
    await engine.dispose()


class _TestProcessor(FileProcessingConsumer):
    group_id: ClassVar[str] = f"test-media-{uuid.uuid4().hex[:8]}"


async def test_full_flow_upload_to_ready_through_kafka(app: DbApp, s3_bucket: str) -> None:
    await seed_admin(app.db, email="flow@example.com", roles=["SUPER_ADMIN"])
    h = bearer((await login_admin(app.client, email="flow@example.com"))["access_token"])
    start = await _end_offsets(Topic.FILES_PROCESSED.value)
    up = await upload_file(app, h, photo(400, 300))
    upload_id = up["init"]["upload"]["id"]
    settings = _settings(app, s3_bucket)
    engine = build_engine(settings)
    factory = build_session_factory(engine)
    storage = S3StorageProvider(settings)
    images = ImageProcessor(1, settings.IMAGE_MAX_PIXELS, settings.IMAGE_PROCESS_TIMEOUT_S)
    stop = asyncio.Event()
    async with EventProducer(settings) as producer:
        publisher = OutboxPublisher(factory, producer, settings)
        consumer = _TestProcessor(
            settings, producer, session_factory=factory, storage=storage, scanner=MockScanner(), images=images
        )
        runner = asyncio.create_task(consumer_loops(consumer)[0].run(stop))  # the base loop
        try:
            await _drain(publisher)  # files.uploaded -> Kafka
            for _ in range(120):
                state = (await db_fetch(app.db, "SELECT state FROM file_uploads WHERE id = $1", uuid.UUID(upload_id)))[
                    0
                ]["state"]
                if state == "READY":
                    break
                await asyncio.sleep(0.25)
            assert state == "READY"
            await _drain(publisher)  # files.processed -> Kafka
        finally:
            stop.set()
            await runner
            images.close()
            await storage.close()
            await engine.dispose()
    processed = [EventEnvelope.from_bytes(r.value) for r in await _read_since(Topic.FILES_PROCESSED.value, start, 1)]
    mine = [e for e in processed if e.aggregate_id == upload_id]
    assert mine and mine[0].payload["state"] == "READY" and mine[0].payload["has_derivatives"] is True
