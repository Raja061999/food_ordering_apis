"""
PURPOSE:    Delivery worker process (9a, ADR 0040): the `delivery-dispatch` consumer of foodapp.orders.events.v1 (a
            DELIVERY order reaching PREPARING -> its delivery in the queue), the DISPATCH LOOP (expire overdue
            offers, offer queued deliveries to one rider each, every DELIVERY_DISPATCH_INTERVAL_S), 9c-2a, the
            `rider-earnings` consumer of foodapp.delivery.events.v1 (a finished delivery -> its rider's EARNING) and,
            9c-2b-2, the `rider-payouts` consumer (an approved payout batch -> its lines sent to the bank).
LAYER:      workers
DEPENDS ON: workers.runner, modules.delivery (consumer, earnings_consumer, payout_consumer, dispatch)
USED BY:    `uv run python -m workers.delivery_worker` (scale out: the loop takes deliveries FOR UPDATE SKIP LOCKED, so
            replicas share the queue without offering anything twice; the consumer scales with partitions)
"""

from __future__ import annotations

import asyncio
import contextlib

from app.core.config import Settings
from app.core.container import AppContainer
from app.core.logging import get_logger
from app.messaging.consumer_loop import consumer_tasks
from app.messaging.producer import EventProducer
from app.modules.delivery.consumer import DeliveryCreationConsumer
from app.modules.delivery.dispatch import run_dispatch_pass
from app.modules.delivery.earnings_consumer import RiderEarningsConsumer
from app.modules.delivery.payout_consumer import RiderPayoutSenderConsumer
from workers.runner import Task, after_ready, run_service

log = get_logger()


def dispatch_loop(settings: Settings, container: AppContainer) -> Task:
    async def run(stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await run_dispatch_pass(container.session_factory, settings)
            except Exception as exc:  # noqa: BLE001 - a failed pass (DB blip) must not kill the loop; the next retries
                log.error("delivery.dispatch_pass_failed", error=type(exc).__name__)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=settings.DELIVERY_DISPATCH_INTERVAL_S)

    return run


def build(settings: Settings, container: AppContainer, producer: EventProducer, ready: asyncio.Event) -> list[Task]:
    consumers = [
        DeliveryCreationConsumer(settings, producer, session_factory=container.session_factory),
        RiderEarningsConsumer(settings, producer, session_factory=container.session_factory),  # 9c-2a
        RiderPayoutSenderConsumer(settings, producer, session_factory=container.session_factory),  # 9c-2b-2
    ]
    tasks = [after_ready(ready, task) for consumer in consumers for task in consumer_tasks(consumer)]
    return [*tasks, dispatch_loop(settings, container)]


if __name__ == "__main__":
    settings = Settings()
    asyncio.run(
        run_service(build, service_name="food-delivery-worker", metrics_port=settings.DELIVERY_WORKER_METRICS_PORT)
    )
