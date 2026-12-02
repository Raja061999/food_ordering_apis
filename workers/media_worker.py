"""
PURPOSE:    Media worker process: the file processor (files.uploaded -> READY/REJECTED) and the files.processed
            listener (catalog cache invalidation), each with its base group + 3 retry-tier delay groups
            (`{group}.retry.5s|1m|10m`), all as tasks of ONE process.
LAYER:      workers
DEPENDS ON: workers.runner, modules.media.consumers, core.scanner, modules.media.imaging
USED BY:    `uv run python -m workers.media_worker` (scale out by adding processes: one partition per consumer)

Image CPU work runs in a process pool (IMAGE_WORKERS); scanning is I/O (clamd) or the mock.
"""

from __future__ import annotations

import asyncio

from app.core.config import Settings
from app.core.container import AppContainer
from app.core.scanner import build_scanner
from app.messaging.consumer_loop import consumer_tasks
from app.messaging.producer import EventProducer
from app.modules.media.consumers import FileProcessingConsumer, FilesProcessedListener
from app.modules.media.imaging import ImageProcessor
from workers.runner import Task, after_ready, run_service


def build(settings: Settings, container: AppContainer, producer: EventProducer, ready: asyncio.Event) -> list[Task]:
    images = ImageProcessor(settings.IMAGE_WORKERS, settings.IMAGE_MAX_PIXELS, settings.IMAGE_PROCESS_TIMEOUT_S)
    processor = FileProcessingConsumer(
        settings,
        producer,
        session_factory=container.session_factory,
        storage=container.storage,
        scanner=build_scanner(settings),
        images=images,
    )
    listener = FilesProcessedListener(
        settings, producer, session_factory=container.session_factory, events=container.events
    )

    processor_tasks = consumer_tasks(processor)  # base + .retry.5s / .1m / .10m delay groups, one process

    async def close_images_last(stop: asyncio.Event) -> None:
        await stop.wait()
        images.close()

    return [
        *(after_ready(ready, task) for task in processor_tasks),
        *(after_ready(ready, task) for task in consumer_tasks(listener)),
        close_images_last,
    ]


if __name__ == "__main__":
    settings = Settings()
    asyncio.run(run_service(build, service_name="food-media-worker", metrics_port=settings.MEDIA_WORKER_METRICS_PORT))
