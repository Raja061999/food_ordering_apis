"""
PURPOSE:    Inventory worker process (8a): the `inventory-deduct` consumer of foodapp.orders.events.v1 (base group + the
            retry-tier delay groups), which turns an order's stock hold into batch deductions when cooking starts.
LAYER:      workers
DEPENDS ON: workers.runner, modules.inventory.consumer
USED BY:    `uv run python -m workers.inventory_worker` (scale out by adding processes: one partition per consumer)
"""

from __future__ import annotations

import asyncio

from app.core.config import Settings
from app.core.container import AppContainer
from app.messaging.consumer_loop import consumer_tasks
from app.messaging.producer import EventProducer
from app.modules.inventory.consumer import InventoryDeductionConsumer
from workers.runner import Task, after_ready, run_service


def build(settings: Settings, container: AppContainer, producer: EventProducer, ready: asyncio.Event) -> list[Task]:
    consumer = InventoryDeductionConsumer(settings, producer, session_factory=container.session_factory)
    return [after_ready(ready, task) for task in consumer_tasks(consumer)]


if __name__ == "__main__":
    settings = Settings()
    asyncio.run(
        run_service(build, service_name="food-inventory-worker", metrics_port=settings.INVENTORY_WORKER_METRICS_PORT)
    )
