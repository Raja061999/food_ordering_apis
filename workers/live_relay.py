"""
PURPOSE:    Live relay worker process (7b): the `live-relay` consumer of foodapp.kot.events.v1 and
            foodapp.orders.events.v1, which republishes kitchen and order status events on Redis pub/sub for the API
            processes' live WebSockets (KDS, customer order status).
LAYER:      workers
DEPENDS ON: workers.runner, app.live.relay
USED BY:    `uv run python -m workers.live_relay` (one or more processes; a duplicate frame is harmless)
"""

from __future__ import annotations

import asyncio

from app.core.config import Settings
from app.core.container import AppContainer
from app.live.relay import LiveRelayConsumer
from app.messaging.consumer_loop import consumer_tasks
from app.messaging.producer import EventProducer
from workers.runner import Task, after_ready, run_service


def build(settings: Settings, container: AppContainer, producer: EventProducer, ready: asyncio.Event) -> list[Task]:
    consumer = LiveRelayConsumer(settings, producer, redis=container.redis)
    return [after_ready(ready, task) for task in consumer_tasks(consumer)]


if __name__ == "__main__":
    settings = Settings()
    asyncio.run(run_service(build, service_name="food-live-relay", metrics_port=settings.LIVE_RELAY_METRICS_PORT))
