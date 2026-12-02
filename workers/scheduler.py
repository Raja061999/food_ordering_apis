"""
PURPOSE:    The scheduler process: campaigns for the leader lock; while leader, runs the registered maintenance jobs
            (scheduler.registry) on their schedules. Run 2+ replicas for availability: the others are hot standbys.
LAYER:      workers
DEPENDS ON: workers.runner (bootstrap, /metrics, graceful shutdown), scheduler.runtime
USED BY:    `uv run python -m workers.scheduler` (metrics on :59104/metrics; SCHEDULER_DATABASE_URL = a DIRECT DSN)

Shutdown (SIGTERM): the leader cancels running jobs (recorded CANCELLED), unlocks, and a standby takes over within
one standby retry (ADR 0016).
"""

from __future__ import annotations

import asyncio

from app.core.config import Settings
from app.core.container import AppContainer
from app.messaging.producer import EventProducer
from app.scheduler.runtime import build_scheduler
from workers.runner import Task, run_service


def build(settings: Settings, container: AppContainer, producer: EventProducer, ready: asyncio.Event) -> list[Task]:
    leader, scheduler = build_scheduler(
        settings, container.engine, container.session_factory, storage=container.storage
    )

    async def campaign(stop: asyncio.Event) -> None:
        await leader.run(stop, scheduler.lead)

    return [campaign]


if __name__ == "__main__":
    settings = Settings()
    asyncio.run(run_service(build, service_name="food-scheduler", metrics_port=settings.SCHEDULER_METRICS_PORT))
