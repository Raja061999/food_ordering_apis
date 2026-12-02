"""
PURPOSE:    A REAL worker process for the SIGKILL test: consumes `topic` in group `group` with the DB-backed test
            consumer. After its apply() transaction COMMITS (the side effect exists), it writes `marker` and then
            blocks BEFORE the Kafka offset commit, so the parent can `kill -9` it at exactly that point.
LAYER:      tests
Usage:      python -m tests.integration.crash_worker <app_db_url> <topic> <group> <marker_path>
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.messaging.consumer_loop import consumer_loops
from app.messaging.envelope import EventEnvelope
from app.messaging.producer import EventProducer
from tests.conftest import make_settings
from tests.integration.kafka_support import BOOTSTRAP, effect_consumer


async def main(db_url: str, topic: str, group: str, marker: str) -> None:
    settings = make_settings(DATABASE_URL=db_url, KAFKA_BOOTSTRAP_SERVERS=BOOTSTRAP)

    async def hang_after_commit(envelope: EventEnvelope) -> None:
        Path(marker).write_text(str(envelope.event_id))  # noqa: ASYNC240 - tiny marker; the DB effect is committed
        await asyncio.Event().wait()  # never reaches the Kafka offset commit: the parent kills us here

    cls = effect_consumer(topic=topic, group=group, on_committed=hang_after_commit)
    engine = create_async_engine(db_url)
    async with EventProducer(settings) as producer:
        consumer = cls(settings, producer, session_factory=async_sessionmaker(engine, expire_on_commit=False))
        await consumer_loops(consumer)[0].run(asyncio.Event())


if __name__ == "__main__":
    asyncio.run(main(*sys.argv[1:5]))
