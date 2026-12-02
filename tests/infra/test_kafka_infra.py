"""Real Kafka: topics exist, an envelope round-trips through BaseKafkaConsumer, a poison message lands in the DLQ."""

from __future__ import annotations

import asyncio
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
from aiokafka import AIOKafkaConsumer

from app.common.ids import uuid7
from app.common.static_data.kafka_topics import Topic
from app.core.config import Settings
from app.messaging.base_consumer import BaseKafkaConsumer, ConsumerOrdering, InboundRecord
from app.messaging.consumer_loop import consumer_loops
from app.messaging.dlq import DeadLetter
from app.messaging.envelope import EventEnvelope
from app.messaging.producer import EventProducer
from tests.infra.conftest import require_kafka
from tests.integration.kafka_support import create_topic_family, delete_topics

pytestmark = [pytest.mark.infra, pytest.mark.kafka]
ROOT = Path(__file__).resolve().parents[2]


class CollectingConsumer(BaseKafkaConsumer):
    """Fresh consumer group per test run; records the event ids it handled."""

    topics = (Topic.DEMO_PING.value,)
    group_id = f"test.infra.{uuid.uuid4().hex[:8]}"
    ordering = ConsumerOrdering.COMMUTATIVE

    def __init__(self, settings: Settings, producer: EventProducer, target: str, done: asyncio.Event) -> None:
        super().__init__(settings, producer)
        self.target, self.done = target, done

    async def handle(self, envelope: EventEnvelope, record: InboundRecord) -> None:
        if envelope.payload.get("mode") not in (None, "ok"):
            return  # older demo messages in the topic; not under test here
        if str(envelope.event_id) == self.target:
            self.done.set()


async def test_roundtrip_and_poison_to_dlq(live_settings: Settings) -> None:
    require_kafka(live_settings)
    created = subprocess.run(
        [sys.executable, "scripts/kafka_create_topics.py"], cwd=ROOT, check=False, capture_output=True, text=True
    )
    assert created.returncode == 0 and "validation: OK" in created.stdout, created.stdout + created.stderr

    # A PRIVATE topic family: a fresh group must not replay the shared demo topic's growing history (that made this
    # test slow and flaky as poison messages from earlier runs accumulated).
    topic = f"foodapp.test.infra-{uuid.uuid4().hex[:8]}.v1"
    family = await create_topic_family(topic)
    poison_key = f"poison-{uuid.uuid4().hex}".encode()
    try:
        async with EventProducer(live_settings, client_id="infra-test") as producer:
            envelope = EventEnvelope.new(
                event_type="DemoPing",
                aggregate_type="demo",
                aggregate_id=str(uuid7()),
                producer="infra-test",
                payload={"mode": "ok"},
            )
            await producer.publish(topic, envelope)
            await producer.publish_raw(topic, value=b"\x00garbage", key=poison_key, headers=[])

            done, stop = asyncio.Event(), asyncio.Event()
            consumer_cls = type("PrivateCollectingConsumer", (CollectingConsumer,), {"topics": (topic,)})
            consumer = consumer_cls(live_settings, producer, str(envelope.event_id), done)
            task = asyncio.create_task(consumer_loops(consumer)[0].run(stop))  # the base loop
            try:
                await asyncio.wait_for(done.wait(), timeout=30)
            finally:
                stop.set()
                await asyncio.wait_for(task, timeout=15)

        dlq = AIOKafkaConsumer(
            f"{topic}.dlq",
            bootstrap_servers=live_settings.KAFKA_BOOTSTRAP_SERVERS,
            group_id=f"test.dlq.{uuid.uuid4().hex[:8]}",
            auto_offset_reset="earliest",
        )
        await dlq.start()
        try:
            found: DeadLetter | None = None
            async with asyncio.timeout(20):
                while found is None:
                    for records in (await dlq.getmany(timeout_ms=1000)).values():
                        for record in records:
                            if record.key == poison_key:
                                assert record.value == b"\x00garbage"  # original bytes preserved for replay
                                found = DeadLetter.from_headers(list(record.headers))
            assert found.reason == "POISON"
            assert found.original_topic == topic
        finally:
            await dlq.stop()
    finally:
        await delete_topics(family)
