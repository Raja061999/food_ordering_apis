"""
PURPOSE:    Shared bootstrap for Kafka worker processes: settings, logging, tracing, AppContainer, producer,
            signal handling and graceful shutdown.
LAYER:      workers
DEPENDS ON: core.config, core.logging, core.tracing, core.container, messaging.producer, messaging.base_consumer
USED BY:    workers/*.py

Graceful shutdown: SIGTERM (k8s) / SIGINT (Ctrl+C) set a stop event; the consumer finishes its current batch,
commits, leaves the group, then the producer flushes and tracing exports buffered spans.
"""

from __future__ import annotations

import asyncio
import contextlib
import signal
from collections.abc import Callable, Coroutine
from typing import Any

from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from app.core.config import Settings
from app.core.container import AppContainer
from app.core.logging import configure_logging, get_logger
from app.core.tracing import setup_tracing, shutdown_tracing
from app.messaging.base_consumer import BaseKafkaConsumer
from app.messaging.consumer_loop import consumer_tasks
from app.messaging.producer import EventProducer
from app.modules.catalog.listeners import register_listeners
from app.modules.flags.service import FlagService

log = get_logger()

ConsumerFactory = Callable[[Settings, AppContainer, EventProducer], BaseKafkaConsumer]


async def run_consumer(factory: ConsumerFactory, *, service_name: str) -> None:
    """Build the process singletons, run the consumer until a stop signal, then tear down in reverse order."""
    settings = Settings()
    configure_logging(settings)
    provider = setup_tracing(settings, service_name=service_name)
    container = AppContainer.create(settings, tracer_provider=provider)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)

    try:
        async with EventProducer(settings, client_id=service_name) as producer:
            consumer = factory(settings, container, producer)
            # base loop + one delay loop per retry tier, as tasks of THIS process
            await asyncio.gather(*(task(stop) for task in consumer_tasks(consumer)))
    finally:
        await container.close()
        shutdown_tracing()
        log.info("worker.exited", service=service_name)


Task = Callable[[asyncio.Event], Coroutine[Any, Any, None]]
TasksFactory = Callable[[Settings, AppContainer, EventProducer, asyncio.Event], list[Task]]


async def start_producer(producer: EventProducer, stop: asyncio.Event, ready: asyncio.Event) -> None:
    """
    Start the producer, retrying with backoff while Kafka is down (a worker must come up during a Kafka outage:
    e.g. the outbox publisher keeps reporting its backlog). Sets `ready` once connected; consumers wait for it.
    """
    delay = 1.0
    while not stop.is_set():
        try:
            await producer.start()
            ready.set()
            log.info("worker.kafka_connected")
            return
        except Exception as exc:  # noqa: BLE001 - KafkaConnectionError & co: retry
            log.warning("worker.kafka_unavailable", error=type(exc).__name__, retry_in_s=delay)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=delay)
            delay = min(30.0, delay * 2)


async def run_service(build: TasksFactory, *, service_name: str, metrics_port: int | None) -> None:
    """
    Generic worker process: singletons, /metrics, producer (started with retries), N concurrent tasks until SIGTERM,
    then graceful shutdown in reverse order. Every task receives the same stop event and must return promptly.
    """
    settings = Settings()
    configure_logging(settings)
    provider = setup_tracing(settings, service_name=service_name)
    container = AppContainer.create(settings, tracer_provider=provider)
    register_listeners(container)  # same Observer wiring as the API (CatalogChanged -> cache invalidation)
    container.flags = FlagService(settings, container.session_factory, container.redis)
    await container.flags.start()  # same flag snapshot + refresh as the API (workers evaluate flags too)
    metrics_server = await serve_metrics(metrics_port) if metrics_port else None
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    producer = EventProducer(settings, client_id=service_name)
    log.info("worker.starting", service=service_name, metrics_port=metrics_port)
    try:
        ready = asyncio.Event()
        starter = asyncio.create_task(start_producer(producer, stop, ready))
        tasks = [asyncio.create_task(task(stop)) for task in build(settings, container, producer, ready)]
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
        for finished in done:
            if finished.exception():
                stop.set()
                log.error("worker.task_crashed", error=type(finished.exception()).__name__)
        await asyncio.gather(*tasks, return_exceptions=True)
        starter.cancel()
    finally:
        await producer.stop()
        if metrics_server is not None:
            metrics_server.close()
        await container.flags.stop()
        await container.close()
        shutdown_tracing()
        log.info("worker.exited", service=service_name)


def after_ready(ready: asyncio.Event, run: Task) -> Task:
    """Wrap a task so it starts only once Kafka is connected (consumers forward retries through the producer)."""

    async def wrapped(stop: asyncio.Event) -> None:
        waiter = asyncio.create_task(ready.wait())
        stopper = asyncio.create_task(stop.wait())
        await asyncio.wait({waiter, stopper}, return_when=asyncio.FIRST_COMPLETED)
        waiter.cancel()
        stopper.cancel()
        if ready.is_set() and not stop.is_set():
            await run(stop)

    return wrapped


async def serve_metrics(port: int, host: str = "0.0.0.0") -> asyncio.Server:  # noqa: S104 - scraped by Prometheus
    """
    Minimal asyncio HTTP server for GET /metrics (Prometheus text format).

    WHY not prometheus_client.start_http_server: it uses http.server, whose server_bind() calls socket.getfqdn();
    on a host with slow reverse DNS that blocked worker startup for ~35 s (measured). This answers every request
    with the registry and never resolves names.
    """

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            request_line = await asyncio.wait_for(reader.readline(), timeout=5)
            while (await asyncio.wait_for(reader.readline(), timeout=5)) not in (b"\r\n", b"\n", b""):
                pass  # drain headers
            if request_line.split(b" ")[1:2] == [b"/metrics"]:
                body, status = generate_latest(), b"200 OK"
            else:
                body, status = b"not found\n", b"404 Not Found"
            writer.write(
                b"HTTP/1.1 "
                + status
                + b"\r\nContent-Type: "
                + CONTENT_TYPE_LATEST.encode()
                + b"\r\nContent-Length: "
                + str(len(body)).encode()
                + b"\r\nConnection: close\r\n\r\n"
                + body
            )
            await writer.drain()
        except (TimeoutError, ConnectionError):
            pass
        finally:
            writer.close()

    return await asyncio.start_server(handle, host, port)
