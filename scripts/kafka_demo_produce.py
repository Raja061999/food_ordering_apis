"""
PURPOSE:    Dev-only: publish demo events to `foodapp.demo.ping.v1` to exercise the consumer template.
LAYER:      scripts
DEPENDS ON: messaging.producer, messaging.envelope, core.tracing
USED BY:    `uv run python scripts/kafka_demo_produce.py --mode ok|transient|permanent|poison [--count N]`

Each publish runs inside a span, so with OTEL_ENABLED=true the producer and the consumer appear in ONE trace.
"""

from __future__ import annotations

import argparse
import asyncio

from opentelemetry import trace

from app.common.ids import uuid7
from app.common.static_data.kafka_topics import Topic
from app.core.config import Settings
from app.core.logging import configure_logging, get_logger
from app.core.tracing import current_trace_ids, setup_tracing, shutdown_tracing
from app.messaging.envelope import EventEnvelope
from app.messaging.producer import EventProducer

log = get_logger()


async def main(mode: str, count: int) -> None:
    """Publish `count` demo events in the given mode."""
    settings = Settings()
    configure_logging(settings)
    setup_tracing(settings, service_name="food-demo-producer")
    tracer = trace.get_tracer("scripts.kafka_demo_produce")
    try:
        async with EventProducer(settings, client_id="food-demo-producer") as producer:
            for _ in range(count):
                with tracer.start_as_current_span("demo.publish_ping"):
                    if mode == "poison":
                        meta = await producer.publish_raw(
                            Topic.DEMO_PING.value, value=b"{not json", key=b"poison", headers=[]
                        )
                        log.info(
                            "demo.published",
                            mode=mode,
                            partition=meta.partition,
                            offset=meta.offset,
                            **current_trace_ids(),
                        )
                        continue
                    envelope = EventEnvelope.new(
                        event_type="DemoPing",
                        aggregate_type="demo",
                        aggregate_id=str(uuid7()),
                        producer="food-demo-producer",
                        payload={"mode": mode},
                    )
                    meta = await producer.publish(Topic.DEMO_PING.value, envelope)
                    log.info(
                        "demo.published",
                        mode=mode,
                        event_id=str(envelope.event_id),
                        partition=meta.partition,
                        offset=meta.offset,
                        **current_trace_ids(),
                    )
    finally:
        shutdown_tracing()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=["ok", "transient", "permanent", "poison"], default="ok")
    parser.add_argument("--count", type=int, default=1)
    args = parser.parse_args()
    asyncio.run(main(args.mode, args.count))
