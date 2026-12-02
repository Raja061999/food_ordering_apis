"""
PURPOSE:    Payments worker process (5b-2): the `checkout-payments` consumer of foodapp.payments.events.v1 (base group +
            3 retry-tier delay groups), which applies the provider's outcome to checkout sagas and runs them on.
LAYER:      workers
DEPENDS ON: workers.runner, modules.payments.consumer
USED BY:    `uv run python -m workers.payments_worker` (scale out by adding processes: one partition per consumer)
"""

from __future__ import annotations

import asyncio

from app.core.config import Settings
from app.core.container import AppContainer
from app.messaging.consumer_loop import consumer_tasks
from app.messaging.producer import EventProducer
from app.modules.payments.consumer import PaymentEventsConsumer
from workers.runner import Task, after_ready, run_service


def build(settings: Settings, container: AppContainer, producer: EventProducer, ready: asyncio.Event) -> list[Task]:
    consumer = PaymentEventsConsumer(settings, producer, session_factory=container.session_factory)
    return [after_ready(ready, task) for task in consumer_tasks(consumer)]


if __name__ == "__main__":
    settings = Settings()
    asyncio.run(
        run_service(build, service_name="food-payments-worker", metrics_port=settings.PAYMENTS_WORKER_METRICS_PORT)
    )
