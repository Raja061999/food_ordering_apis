"""
PURPOSE:    A REAL worker process for the rider-earnings SIGKILL test (9c-2a, ADR 0044): runs the REAL
            RiderEarningsConsumer on a private topic / group. After a delivery's EARNING transaction COMMITS (the
            ledger row, the balance and the dedupe marker exist), it writes `marker` and blocks BEFORE the Kafka offset
            commit, so the parent can `kill -9` it at exactly that point.
LAYER:      tests
Usage:      DATABASE_URL=<app-role url> python -m tests.integration.earnings_crash_worker <topic> <group> <marker>
            (the URL travels in the environment, never in argv: argv is visible to every local user in `ps`)
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from typing import Any, ClassVar

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.messaging.consumer_loop import consumer_loops
from app.messaging.envelope import EventEnvelope
from app.messaging.producer import EventProducer
from app.modules.delivery.earnings_consumer import RiderEarningsConsumer
from tests.conftest import make_settings
from tests.integration.kafka_support import BOOTSTRAP


async def main(topic: str, group: str, marker: str) -> None:
    db_url = os.environ["DATABASE_URL"]
    settings = make_settings(DATABASE_URL=db_url, KAFKA_BOOTSTRAP_SERVERS=BOOTSTRAP)

    class HangingEarnings(RiderEarningsConsumer):
        topics: ClassVar[tuple[str, ...]] = (topic,)
        group_id: ClassVar[str] = group

        async def after_commit(self, envelope: EventEnvelope, prepared: Any) -> None:
            Path(marker).write_text(str(envelope.event_id))  # noqa: ASYNC240 - tiny marker; the earning is committed
            await asyncio.Event().wait()  # never reaches the Kafka offset commit: the parent kills us here

    engine = create_async_engine(db_url)
    async with EventProducer(settings) as producer:
        consumer = HangingEarnings(
            settings, producer, session_factory=async_sessionmaker(engine, expire_on_commit=False)
        )
        await consumer_loops(consumer)[0].run(asyncio.Event())


if __name__ == "__main__":
    asyncio.run(main(*sys.argv[1:4]))
