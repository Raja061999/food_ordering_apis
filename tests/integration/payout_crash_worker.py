"""
PURPOSE:    A REAL worker process for the rider-payouts SIGKILL test (9c-2b-2, ADR 0046): runs the REAL
            RiderPayoutSenderConsumer (with the REAL bank of the local family: the simulated bank on its own pool,
            behind the guard) on a private topic / group, until the parent kills it in the middle of a batch.
LAYER:      tests
Usage:      DATABASE_URL=<app-role url> python -m tests.integration.payout_crash_worker <topic> <group>
            (the URL travels in the environment, never in argv: argv is visible to every local user in `ps`)
"""

from __future__ import annotations

import asyncio
import os
import sys
from typing import ClassVar

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.messaging.consumer_loop import consumer_loops
from app.messaging.producer import EventProducer
from app.modules.delivery.payout_consumer import RiderPayoutSenderConsumer
from tests.conftest import make_settings
from tests.integration.kafka_support import BOOTSTRAP


async def main(topic: str, group: str) -> None:
    db_url = os.environ["DATABASE_URL"]
    settings = make_settings(DATABASE_URL=db_url, KAFKA_BOOTSTRAP_SERVERS=BOOTSTRAP)

    class Payouts(RiderPayoutSenderConsumer):
        topics: ClassVar[tuple[str, ...]] = (topic,)
        group_id: ClassVar[str] = group

    engine = create_async_engine(db_url)
    async with EventProducer(settings) as producer:
        consumer = Payouts(settings, producer, session_factory=async_sessionmaker(engine, expire_on_commit=False))
        await consumer_loops(consumer)[0].run(asyncio.Event())  # the parent kills us mid-batch


if __name__ == "__main__":
    asyncio.run(main(*sys.argv[1:3]))
