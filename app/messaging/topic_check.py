"""
PURPOSE:    Validate the LIVE Kafka topic configuration against the registry: every topic exists, retention is at least
            the minimum for its kind (primary / retry tier / DLQ), cleanup.policy is `delete`, and a retry tier has as
            many partitions as its primary.
LAYER:      messaging
DEPENDS ON: aiokafka admin client, messaging.topics
USED BY:    scripts/kafka_create_topics.py (after creation; `--fix` raises low retention), every consumer at startup
            (BaseKafkaConsumer refuses to consume from a misconfigured topic), tests

WHY at startup too: a topic created by hand (or by an old script) with the broker default retention can silently
drop retry-tier records before their consumer gets to them, or DLQ records before a human replays them.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from aiokafka.admin import AIOKafkaAdminClient
from aiokafka.admin.config_resource import ConfigResource, ConfigResourceType

from app.common.static_data.kafka_topics import DLQ_SUFFIX, RETRY_SUFFIXES
from app.messaging.retry_policy import base_topic
from app.messaging.topics import MIN_DLQ_RETENTION_MS, MIN_PRIMARY_RETENTION_MS, MIN_RETRY_RETENTION_MS


class TopicConfigError(RuntimeError):
    """The live topic configuration is unsafe; consuming would risk losing records."""


@dataclass(frozen=True, slots=True)
class TopicProblem:
    topic: str
    problem: str

    def __str__(self) -> str:
        return f"{self.topic}: {self.problem}"


def kind_of(topic: str) -> str:
    if topic.endswith(DLQ_SUFFIX):
        return "dlq"
    if topic.endswith(RETRY_SUFFIXES):
        return "retry"
    return "primary"


def minimum_retention_ms(topic: str) -> int:
    return {"dlq": MIN_DLQ_RETENTION_MS, "retry": MIN_RETRY_RETENTION_MS}.get(kind_of(topic), MIN_PRIMARY_RETENTION_MS)


async def check_topics(admin: AIOKafkaAdminClient, names: Iterable[str]) -> list[TopicProblem]:
    """Every problem found (empty = safe). One metadata + one config round trip for all topics."""
    wanted = sorted(set(names))
    existing = set(await admin.list_topics())
    problems = [
        TopicProblem(t, "missing (auto-create is disabled: run scripts/kafka_create_topics.py)")
        for t in wanted
        if t not in existing
    ]
    present = [t for t in wanted if t in existing]
    if not present:
        return problems
    responses = await admin.describe_configs([ConfigResource(ConfigResourceType.TOPIC, t) for t in present])
    for response in responses:
        for resource in response.to_object()["resources"]:
            topic = resource["resource_name"]
            entries = {e["config_names"]: e["config_value"] for e in resource["config_entries"]}
            retention = int(entries.get("retention.ms", "0"))
            minimum = minimum_retention_ms(topic)
            if retention != -1 and retention < minimum:  # -1 = infinite
                problems.append(
                    TopicProblem(topic, f"retention.ms={retention} < {minimum} required for a {kind_of(topic)} topic")
                )
            if "delete" not in entries.get("cleanup.policy", "delete"):
                problems.append(TopicProblem(topic, f"cleanup.policy={entries['cleanup.policy']} (must delete)"))
    partitions = {d["topic"]: len(d["partitions"]) for d in await admin.describe_topics(present)}
    for topic in present:
        if kind_of(topic) == "retry":
            primary = base_topic(topic)
            if primary in partitions and partitions[topic] != partitions[primary]:
                problems.append(
                    TopicProblem(topic, f"{partitions[topic]} partitions != {partitions[primary]} of {primary}")
                )
    return problems


async def ensure_topics(bootstrap_servers: str, names: Iterable[str], *, client_id: str) -> None:
    """Raise TopicConfigError listing every problem (startup guard)."""
    admin = AIOKafkaAdminClient(bootstrap_servers=bootstrap_servers, client_id=f"{client_id}-topic-check")
    await admin.start()
    try:
        problems = await check_topics(admin, names)
    finally:
        await admin.close()
    if problems:
        raise TopicConfigError("unsafe Kafka topic configuration: " + "; ".join(map(str, problems)))
