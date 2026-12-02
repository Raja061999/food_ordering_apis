"""
PURPOSE:    Topic registry with per-topic partition count and retention, derived from static_data.kafka_topics,
            used to create topics explicitly (auto-create is disabled on the broker).
LAYER:      messaging
DEPENDS ON: static_data.kafka_topics
USED BY:    scripts/kafka_create_topics.py, tests

PERF: partitions bound consumer parallelism per group (one consumer per partition). Orders get the most because
      they are the hottest stream; retry/DLQ topics are low volume. Partition counts can grow, never shrink, and
      growing re-maps keys to partitions, so per-aggregate ordering breaks across the change (docs/MESSAGING.md).
"""

from __future__ import annotations

from dataclasses import dataclass

from app.common.static_data.kafka_topics import Topic, dlq_topic, retry_topics

DAY_MS = 24 * 60 * 60 * 1000


@dataclass(frozen=True, slots=True)
class TopicSpec:
    """How to create one topic."""

    name: str
    partitions: int
    retention_ms: int
    # Production: replication_factor=3 + min.insync.replicas=2 with acks=all. Local single broker: 1.
    replication_factor: int = 1


_PARTITIONS: dict[Topic, int] = {
    Topic.ORDERS_EVENTS: 12,
    Topic.PAYMENTS_EVENTS: 6,
    Topic.KOT_EVENTS: 6,
    Topic.DELIVERY_EVENTS: 6,
    Topic.NOTIFICATIONS_COMMANDS: 6,
}
DEFAULT_PARTITIONS = 3
PRIMARY_RETENTION_MS = 7 * DAY_MS
RETRY_RETENTION_MS = 3 * DAY_MS
DLQ_RETENTION_MS = 14 * DAY_MS  # long enough for a human to inspect and replay (= the DLQ replay window)
LONGEST_RETENTION_DAYS = max(PRIMARY_RETENTION_MS, RETRY_RETENTION_MS, DLQ_RETENTION_MS) // DAY_MS

# Minimums enforced by `check_topics` (creation script + every consumer at startup). Retry topics must keep a
# record far longer than the longest delay (10 min) so a stopped tier consumer loses nothing; DLQs long enough to
# replay after a weekend + investigation.
MIN_PRIMARY_RETENTION_MS = DAY_MS
MIN_RETRY_RETENTION_MS = DAY_MS
MIN_DLQ_RETENTION_MS = 14 * DAY_MS


def topic_specs() -> list[TopicSpec]:
    """Every topic the system uses: primaries, their retry tiers and DLQs."""
    specs: list[TopicSpec] = []
    for topic in Topic:
        partitions = _PARTITIONS.get(topic, DEFAULT_PARTITIONS)
        specs.append(TopicSpec(topic.value, partitions, PRIMARY_RETENTION_MS))
        specs += [TopicSpec(name, partitions, RETRY_RETENTION_MS) for name in retry_topics(topic)]
        specs.append(TopicSpec(dlq_topic(topic), 1, DLQ_RETENTION_MS))
    return specs
