"""
PURPOSE:    Notifications worker process (Phase 10a-1, ADR 0048): one consumer GROUP per channel of
            foodapp.notifications.commands.v1 (notify-sms, notify-email, notify-push, notify-whatsapp, notify-in_app),
            each with its own base loop + three retry-tier loops and its own guarded provider (bulkhead + breaker).
LAYER:      workers
DEPENDS ON: workers.runner, modules.notifications (consumer, senders)
USED BY:    `uv run python -m workers.notifications_worker` (NOTIFICATION_CHANNELS picks the channels: run SMS in its
            own process to isolate a slow vendor even from this process's CPU; replicas scale with partitions)
"""

from __future__ import annotations

import asyncio

from app.common.static_data.notification_templates import Channel
from app.core.config import Settings
from app.core.container import AppContainer
from app.messaging.consumer_loop import consumer_tasks
from app.messaging.producer import EventProducer
from app.modules.notifications.consumer import CHANNEL_CONSUMERS
from app.modules.notifications.senders import creator_for
from workers.runner import Task, after_ready, run_service


def channels_of(settings: Settings) -> list[Channel]:
    """The channels this process consumes (NOTIFICATION_CHANNELS, comma-separated). Unknown names fail at start."""
    names = [n.strip() for n in settings.NOTIFICATION_CHANNELS.split(",") if n.strip()]
    return [Channel(n) for n in dict.fromkeys(names)]


def build(settings: Settings, container: AppContainer, producer: EventProducer, ready: asyncio.Event) -> list[Task]:
    tasks: list[Task] = []
    for channel in channels_of(settings):
        # PATTERN: Factory Method: the channel's creator builds its sender on its own guarded provider
        sender = creator_for(channel, container).create_sender()
        consumer = CHANNEL_CONSUMERS[channel](
            settings, producer, session_factory=container.session_factory, sender=sender
        )
        tasks += [after_ready(ready, task) for task in consumer_tasks(consumer)]
    return tasks


if __name__ == "__main__":
    settings = Settings()
    asyncio.run(
        run_service(
            build, service_name="food-notifications-worker", metrics_port=settings.NOTIFICATIONS_WORKER_METRICS_PORT
        )
    )
