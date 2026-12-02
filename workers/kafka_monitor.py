"""
PURPOSE:    Kafka monitor process: the lag exporter (every registered consumer group, from the OUTSIDE) and the DLQ
            tracker (dead_letters ledger + arrival metric). Separate from the consumers on purpose: a stopped consumer
            cannot report its own lag.
LAYER:      workers
DEPENDS ON: workers.runner, messaging.lag_exporter, messaging.dlq_tracker, the consumer classes (group registry)
USED BY:    `uv run python -m workers.kafka_monitor` (one replica is enough; metrics on :59103/metrics)
"""

from __future__ import annotations

import asyncio

from app.common.static_data.kafka_topics import RETRY_SUFFIXES
from app.core.config import Settings
from app.core.container import AppContainer
from app.messaging.base_consumer import BaseKafkaConsumer
from app.messaging.consumer_loop import tier_name
from app.messaging.dlq_tracker import DlqTracker, dlq_topics
from app.messaging.lag_exporter import LagExporter
from app.messaging.producer import EventProducer
from app.modules.media.consumers import FileProcessingConsumer, FilesProcessedListener
from workers.runner import Task, run_service

# Every consumer class that runs in production (bounded label set for the lag metrics).
CONSUMERS: tuple[type[BaseKafkaConsumer], ...] = (FileProcessingConsumer, FilesProcessedListener)


def monitored_groups() -> dict[str, tuple[str, ...]]:
    """{group: topics} for every consumer: its base group and each `{group}.retry.{tier}` delay group."""
    groups: dict[str, tuple[str, ...]] = {}
    for cls in CONSUMERS:
        groups[cls.group_id] = cls.topics
        for suffix in RETRY_SUFFIXES:
            groups[f"{cls.group_id}.retry.{tier_name(suffix)}"] = tuple(f"{t}{suffix}" for t in cls.topics)
    groups[DlqTracker.group_id] = tuple(dlq_topics())
    return groups


def build(settings: Settings, container: AppContainer, producer: EventProducer, ready: asyncio.Event) -> list[Task]:
    exporter = LagExporter(settings, monitored_groups(), container.session_factory)
    tracker = DlqTracker(settings, container.session_factory)
    return [exporter.run, tracker.run]


if __name__ == "__main__":
    settings = Settings()
    asyncio.run(run_service(build, service_name="food-kafka-monitor", metrics_port=settings.KAFKA_MONITOR_METRICS_PORT))
