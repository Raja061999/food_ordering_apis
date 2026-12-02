"""
Rider payouts at the bank through REAL Kafka and a REAL process (Phase 9c-2b-2, ADR 0046). A batch is approved
through the API; its RiderPayoutApproved (from the outbox) is published to a private topic family and consumed by
the REAL RiderPayoutSenderConsumer with the REAL local bank (the simulated bank on its own pool, behind the guard):
  - `kill -9` of the worker IN THE MIDDLE of a batch. A run claims up to CHUNK lines at once (APPROVED -> SENDING,
    committed) before calling the bank line by line, so the kill leaves some lines PAID and the rest SENDING: one
    maybe in flight at the bank (its transfer may have been made), the others claimed but never sent. A new member of
    the same group gets the event again (the offset was never committed) and finds nothing APPROVED: it sends nothing.
    The job then ASKS the bank about every SENDING line and sends the same key only where the bank never received it.
    Every line is paid by ONE transfer at the bank; the batch completes once (one RiderPayoutCompleted).
Ends with THE pay invariant and the verifier.
"""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
from collections.abc import AsyncIterator
from typing import Any, ClassVar

import pytest
from prometheus_client import REGISTRY

from app.messaging.consumer_loop import consumer_loops
from app.messaging.producer import EventProducer
from app.modules.delivery.pay_jobs import verify_rider_earnings
from app.modules.delivery.payout_consumer import RiderPayoutSenderConsumer
from tests.conftest import REQUIRE_KAFKA, DbAppFactory, make_settings
from tests.integration.cart_support import db_rows
from tests.integration.kafka_support import BOOTSTRAP, ROOT, create_topic_family, delete_topics, run_id, wait_until
from tests.integration.rider_pay_support import (
    PayFleet,
    age_sent,
    bank_control,
    delivery_events,
    lines_of,
    pay_fleet,
    pay_invariant,
    publish_delivery_events,
    send_job,
)

pytestmark = [pytest.mark.db, pytest.mark.kafka]

LINES = 6
LATENCY_MS = 400  # per bank call: the batch takes a few seconds, so the kill lands in the middle of it


@pytest.fixture
async def k(make_db_app: DbAppFactory) -> AsyncIterator[dict[str, Any]]:
    import socket  # noqa: PLC0415

    host, _, port = BOOTSTRAP.partition(":")
    try:
        socket.create_connection((host, int(port)), timeout=1).close()
    except OSError:
        if REQUIRE_KAFKA:
            pytest.fail(f"Kafka not reachable at {BOOTSTRAP} (REQUIRE_KAFKA=1)")
        pytest.skip("Kafka not reachable")
    app = await make_db_app(
        RATE_LIMIT_AUTH=1000, RATE_LIMIT_ADMIN=100_000, RATE_LIMIT_DEFAULT=100_000, RATE_LIMIT_USER=100_000
    )
    run = run_id()
    topic = f"foodapp.test.payouts.{run}.v1"
    family = await create_topic_family(topic)
    try:
        yield {"p": await pay_fleet(app), "topic": topic, "group": f"t-payouts-{run}"}
    finally:
        await delete_topics(family)


def outcomes(group: str, outcome: str) -> float:
    return REGISTRY.get_sample_value("kafka_consumer_outcomes_total", {"group": group, "outcome": outcome}) or 0


async def statuses(p: PayFleet, batch_id: str) -> list[str]:
    return [x["status"] for x in await lines_of(p.app, batch_id)]


async def transfers_per_line(p: PayFleet, batch_id: str) -> list[int]:
    rows = await db_rows(
        p.app.db,
        "SELECT (SELECT count(*) FROM mock_bank_transfers t WHERE t.idempotency_key = l.id::text) AS n"
        " FROM rider_payout_lines l WHERE l.batch_id = $1::uuid",
        batch_id,
    )
    return [r["n"] for r in rows]


@pytest.mark.timeout(240)
async def test_kill_9_in_the_middle_of_a_batch_pays_every_line_once_and_completes_once(k: dict[str, Any]) -> None:
    p: PayFleet = k["p"]
    topic, group = k["topic"], k["group"]
    settings = make_settings(DATABASE_URL=p.app.db.app_url, KAFKA_BOOTSTRAP_SERVERS=BOOTSTRAP)
    batch, _ = await p.approved(*(20_000 + 1_000 * n for n in range(LINES)))
    await bank_control(p.app, latency_ms=LATENCY_MS)
    worker = subprocess.Popen(  # noqa: S603, ASYNC220 - a REAL process we can SIGKILL; fixed argv, no secrets in it
        [sys.executable, "-m", "tests.integration.payout_crash_worker", topic, group],
        cwd=ROOT,
        env={**os.environ, "PYTHONPATH": str(ROOT), "DATABASE_URL": p.app.db.app_url},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        async with EventProducer(settings) as producer:
            published = await publish_delivery_events(p, producer, topic)
            assert "RiderPayoutApproved" in {x.event_type for x in published}

            async def some_paid() -> bool:
                return "PAID" in await statuses(p, batch["id"])

            await wait_until(some_paid, within_s=60, every_s=0.05)
        assert worker.poll() is None
        worker.send_signal(signal.SIGKILL)  # kill -9 mid-batch: no settle of the line in flight, no offset commit
        assert worker.wait(timeout=10) == -signal.SIGKILL
    finally:
        if worker.poll() is None:
            worker.kill()
    at_kill = await statuses(p, batch["id"])
    assert "PAID" in at_kill and "SENDING" in at_kill, f"the kill must land mid-batch to test anything: {at_kill}"
    transfers_at_kill = sum(await transfers_per_line(p, batch["id"]))
    print(f"\n  at the kill: {sorted(at_kill)}")  # noqa: T201

    # a new member of the SAME group gets the uncommitted event again: nothing is APPROVED, so it sends nothing ...
    await bank_control(p.app)  # the bank at full speed again
    stop = asyncio.Event()
    async with EventProducer(settings) as producer:

        class Payouts(RiderPayoutSenderConsumer):
            topics: ClassVar[tuple[str, ...]] = (topic,)
            group_id: ClassVar[str] = group

        consumer = Payouts(settings, producer, session_factory=p.app.container.session_factory)
        task = asyncio.create_task(consumer_loops(consumer)[0].run(stop))

        before = outcomes(group, "PROCESSED")

        async def redelivered() -> bool:
            return outcomes(group, "PROCESSED") > before

        try:
            await wait_until(redelivered, within_s=90)  # the dead member's session timeout, then join
        finally:
            stop.set()
            await asyncio.wait_for(task, timeout=30)
            await consumer.bank.aclose()
    assert sum(await transfers_per_line(p, batch["id"])) == transfers_at_kill  # the redelivery sent nothing
    # ... and the job asks the bank about every line the kill left SENDING (the one in flight may have been made)
    await age_sent(p.app)
    await send_job(p.app)
    assert set(await statuses(p, batch["id"])) == {"PAID"}
    assert await transfers_per_line(p, batch["id"]) == [1] * LINES  # never two transfers for a line
    assert len(await delivery_events(p.app, "RiderPayoutCompleted")) == 1
    async with p.app.container.session_factory() as session, session.begin():
        assert await verify_rider_earnings(session, p.app.container.settings) == []
    await pay_invariant(p.app)
