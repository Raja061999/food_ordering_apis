"""
PURPOSE:    Billing worker process (7c-2): the `invoicing` consumer of foodapp.orders.events.v1 (base group + the
            retry-tier delay groups), which issues the GST invoice of an online order once it is DELIVERED.
LAYER:      workers
DEPENDS ON: workers.runner, modules.invoices.consumer
USED BY:    `uv run python -m workers.billing_worker` (scale out by adding processes: one partition per consumer)
"""

from __future__ import annotations

import asyncio

from app.core.config import Settings
from app.core.container import AppContainer
from app.messaging.consumer_loop import consumer_tasks
from app.messaging.producer import EventProducer
from app.modules.invoices.consumer import InvoicingConsumer
from workers.runner import Task, after_ready, run_service


def build(settings: Settings, container: AppContainer, producer: EventProducer, ready: asyncio.Event) -> list[Task]:
    consumer = InvoicingConsumer(settings, producer, session_factory=container.session_factory)
    return [after_ready(ready, task) for task in consumer_tasks(consumer)]


if __name__ == "__main__":
    settings = Settings()
    asyncio.run(
        run_service(build, service_name="food-billing-worker", metrics_port=settings.BILLING_WORKER_METRICS_PORT)
    )
