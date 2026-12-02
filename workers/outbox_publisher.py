"""
PURPOSE:    Outbox publisher worker process: publishes `outbox_events` to Kafka (messaging/outbox_publisher.py).
LAYER:      workers
DEPENDS ON: workers.runner, messaging.outbox_publisher
USED BY:    `uv run python -m workers.outbox_publisher` (k8s Deployment, 1+ replicas: SKIP LOCKED makes N safe)

Comes up even while Kafka is down: publishes fail, the backlog grows, `outbox_backlog` /
`outbox_oldest_unpublished_age_seconds` on :OUTBOX_PUBLISHER_METRICS_PORT/metrics show it, and it drains on recovery.
"""

from __future__ import annotations

import asyncio

from app.core.config import Settings
from app.core.container import AppContainer
from app.messaging.outbox_publisher import OutboxPublisher
from app.messaging.producer import EventProducer
from workers.runner import Task, run_service


def build(settings: Settings, container: AppContainer, producer: EventProducer, ready: asyncio.Event) -> list[Task]:
    publisher = OutboxPublisher(container.session_factory, producer, settings)
    return [publisher.run]


if __name__ == "__main__":
    settings = Settings()
    asyncio.run(
        run_service(build, service_name="food-outbox-publisher", metrics_port=settings.OUTBOX_PUBLISHER_METRICS_PORT)
    )
