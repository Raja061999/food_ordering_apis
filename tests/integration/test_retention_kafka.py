"""The dedupe invariant reads the ACTUAL broker configs (not our constants): a topic whose real retention.ms +
segment.ms outlives DEDUPE_RETENTION_DAYS makes the guarded prune refuse and the gauge drop to 0; shortening the
topic on the broker makes it pass. Kafka unreachable = refuse (fail closed)."""

from __future__ import annotations

import socket
from collections.abc import AsyncIterator

import pytest
from aiokafka.admin import AIOKafkaAdminClient, NewTopic
from aiokafka.admin.config_resource import ConfigResource, ConfigResourceType
from prometheus_client import REGISTRY

from app.retention.invariant import CLEANER_MARGIN_MS, DAY_MS, check_dedupe_invariant
from tests.conftest import REQUIRE_KAFKA, make_settings
from tests.integration.kafka_support import BOOTSTRAP, delete_topics, run_id, wait_until

pytestmark = pytest.mark.kafka


@pytest.fixture
async def admin() -> AsyncIterator[AIOKafkaAdminClient]:
    host, _, port = BOOTSTRAP.partition(":")
    try:
        socket.create_connection((host, int(port)), timeout=1).close()
    except OSError:
        if REQUIRE_KAFKA:
            pytest.fail(f"Kafka not reachable at {BOOTSTRAP} (REQUIRE_KAFKA=1)")
        pytest.skip("Kafka not reachable")
    client = AIOKafkaAdminClient(bootstrap_servers=BOOTSTRAP, client_id="test-invariant")
    await client.start()
    try:
        yield client
    finally:
        await client.close()


async def test_the_invariant_follows_the_brokers_real_retention(admin: AIOKafkaAdminClient) -> None:
    topic = f"foodapp.test.{run_id()}.v1.dlq"
    configs = {"retention.ms": str(25 * DAY_MS), "segment.ms": str(7 * DAY_MS)}  # 25 d + an open 7 d segment
    await admin.create_topics([NewTopic(topic, num_partitions=1, replication_factor=1, topic_configs=configs)])
    settings = make_settings(KAFKA_BOOTSTRAP_SERVERS=BOOTSTRAP, DEDUPE_RETENTION_DAYS=30)
    try:

        async def visible() -> bool:  # metadata lags create_topics (seconds right after a broker restart)
            return topic in await admin.list_topics()

        await wait_until(visible, within_s=30, every_s=0.2)

        async def verdict_ok() -> bool:
            return (await check_dedupe_invariant(settings, names=[topic])).ok

        bad = await check_dedupe_invariant(settings, names=[topic])
        # retention.ms ALONE (25 d) would pass a naive check; the segment makes the real lifetime 32 d
        assert not bad.ok and bad.reason == "invariant" and bad.topic == topic
        assert bad.longest_lifetime_ms == 32 * DAY_MS + CLEANER_MARGIN_MS
        assert REGISTRY.get_sample_value("retention_dedupe_invariant_ok") == 0

        await admin.alter_configs(
            [
                ConfigResource(
                    ConfigResourceType.TOPIC,
                    topic,
                    configs={"retention.ms": str(14 * DAY_MS), "segment.ms": str(DAY_MS)},
                )
            ]
        )
        await wait_until(verdict_ok, within_s=20, every_s=0.2)  # alter_configs propagates asynchronously
        assert REGISTRY.get_sample_value("retention_dedupe_invariant_ok") == 1
    finally:
        await delete_topics([topic])


async def test_kafka_unreachable_fails_closed() -> None:
    settings = make_settings(KAFKA_BOOTSTRAP_SERVERS="127.0.0.1:9")  # nothing listens there
    verdict = await check_dedupe_invariant(settings)
    assert not verdict.ok and verdict.reason == "kafka_unreachable"


async def test_the_real_topic_registry_passes_on_the_dev_broker(admin: AIOKafkaAdminClient) -> None:
    verdict = await check_dedupe_invariant(make_settings(KAFKA_BOOTSTRAP_SERVERS=BOOTSTRAP))
    assert verdict.ok, verdict.describe()
    print(f"\n  {verdict.describe()}")  # noqa: T201 - shown in the verification run
