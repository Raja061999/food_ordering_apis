"""
Rider earnings through REAL Kafka and a REAL process (Phase 9c-2a, ADR 0044). The deliveries are real (the API, the
outbox); their DeliveryDelivered events are published to a private topic family and consumed by the REAL
RiderEarningsConsumer (only the topic and the group are overridden):
  - a delivery with no rate card WAITS (rider_earnings_pending, no EARNING); publishing the card prices it;
  - a delivered event becomes ONE EARNING; the same event published again (a redelivery) is a DUPLICATE: still one;
  - `kill -9` of a worker AFTER the EARNING committed and BEFORE the Kafka offset commit: a new member of the same
    group gets the record again, sees the dedupe marker (DUPLICATE), and the rider is paid exactly once.
Each test ends with THE pay invariant and the verifier.
"""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, ClassVar

import pytest
from prometheus_client import REGISTRY

from app.common.static_data.delivery import DELIVERY_DELIVERED
from app.messaging.consumer_loop import consumer_loops
from app.messaging.outbox import OutboxEvent
from app.messaging.outbox_publisher import to_envelope
from app.messaging.producer import EventProducer
from app.modules.delivery.earnings_consumer import RiderEarningsConsumer
from app.modules.delivery.pay_jobs import verify_rider_earnings
from tests.conftest import REQUIRE_KAFKA, DbAppFactory, make_settings
from tests.integration.cart_support import db_val
from tests.integration.kafka_support import BOOTSTRAP, ROOT, create_topic_family, delete_topics, run_id, wait_until
from tests.integration.rider_pay_support import PayFleet, pay_fleet, pay_invariant, publish_delivery_events

pytestmark = [pytest.mark.db, pytest.mark.kafka]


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
    topic = f"foodapp.test.earnings.{run}.v1"
    family = await create_topic_family(topic)
    try:
        yield {"p": await pay_fleet(app), "topic": topic, "group": f"t-earnings-{run}"}
    finally:
        await delete_topics(family)


def consumer_class(topic: str, group: str) -> type[RiderEarningsConsumer]:
    class Earnings(RiderEarningsConsumer):  # the REAL consumer; only where it reads from is private
        topics: ClassVar[tuple[str, ...]] = (topic,)
        group_id: ClassVar[str] = group

    return Earnings


async def republish(producer: EventProducer, topic: str, row: OutboxEvent) -> None:
    env = to_envelope(row, "test")  # the SAME event id: what a redelivery looks like to the consumer
    await producer.publish_raw(topic, value=env.to_bytes(), key=env.key(), headers=env.headers())


def outcomes(group: str, outcome: str) -> float:
    return REGISTRY.get_sample_value("kafka_consumer_outcomes_total", {"group": group, "outcome": outcome}) or 0


async def earnings_of(p: PayFleet, delivery_id: str) -> int:
    return int(
        await db_val(
            p.app.db,
            "SELECT count(*) FROM rider_earnings_ledger WHERE delivery_id = $1::uuid AND kind = 'EARNING'",
            delivery_id,
        )
    )


async def waiting(p: PayFleet, delivery_id: str) -> bool:
    return bool(
        await db_val(p.app.db, "SELECT count(*) FROM rider_earnings_pending WHERE delivery_id = $1::uuid", delivery_id)
    )


async def settled(p: PayFleet) -> None:
    async with p.app.container.session_factory() as session, session.begin():
        assert await verify_rider_earnings(session, p.app.container.settings) == []
    await pay_invariant(p.app)


@pytest.mark.timeout(180)
async def test_a_waiting_delivery_is_priced_by_the_card_and_a_redelivery_pays_nothing_twice(k: dict[str, Any]) -> None:
    p: PayFleet = k["p"]
    topic, group = k["topic"], k["group"]
    settings = make_settings(DATABASE_URL=p.app.db.app_url, KAFKA_BOOTSTRAP_SERVERS=BOOTSTRAP)
    r = await p.c.f.rider(100, max_active=2)
    _, first = await p.c.delivered(r)  # no rate card yet
    stop = asyncio.Event()
    async with EventProducer(settings) as producer:
        cls = consumer_class(topic, group)
        loop = consumer_loops(cls(settings, producer, session_factory=p.app.container.session_factory))[0]
        task = asyncio.create_task(loop.run(stop))
        try:
            await publish_delivery_events(p, producer, topic)

            async def first_waits() -> bool:
                return await waiting(p, first["id"])

            await wait_until(first_waits, within_s=60)
            assert await earnings_of(p, first["id"]) == 0  # never an EARNING of 0: it waits for a card
            assert (
                await p.card(base_paise=10_000, effective_from="2020-01-01T00:00:00Z")
            ).status_code == 201  # a back-dated FIRST card covers the waiting delivery; its publish prices it
            assert await earnings_of(p, first["id"]) == 1 and not await waiting(p, first["id"])

            _, second = await p.c.delivered(r)
            [delivered] = [
                x for x in await publish_delivery_events(p, producer, topic) if x.event_type == DELIVERY_DELIVERED
            ]

            async def second_paid() -> bool:
                return await earnings_of(p, second["id"]) == 1

            await wait_until(second_paid, within_s=60)
            before = outcomes(group, "DUPLICATE")
            await republish(producer, topic, delivered)

            async def redelivery_seen() -> bool:
                return outcomes(group, "DUPLICATE") > before

            await wait_until(redelivery_seen, within_s=60)
        finally:
            stop.set()
            await asyncio.wait_for(task, timeout=30)
    assert await earnings_of(p, second["id"]) == 1  # the redelivery paid nothing
    assert (await p.earnings(r))["earnings_balance_paise"] == 20_000
    await settled(p)


@pytest.mark.timeout(240)
async def test_kill_9_after_the_earning_committed_before_the_offset_commit_pays_the_rider_once(
    k: dict[str, Any], tmp_path: Path
) -> None:
    p: PayFleet = k["p"]
    topic, group = k["topic"], k["group"]
    marker = tmp_path / "committed.marker"
    settings = make_settings(DATABASE_URL=p.app.db.app_url, KAFKA_BOOTSTRAP_SERVERS=BOOTSTRAP)
    assert (await p.card(base_paise=10_000)).status_code == 201
    r = await p.c.f.rider(100, max_active=2)
    _, d = await p.c.delivered(r)
    worker = subprocess.Popen(  # noqa: S603, ASYNC220 - a REAL process we can SIGKILL; fixed argv, no secrets in it
        [sys.executable, "-m", "tests.integration.earnings_crash_worker", topic, group, str(marker)],
        cwd=ROOT,
        env={**os.environ, "PYTHONPATH": str(ROOT), "DATABASE_URL": p.app.db.app_url},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        async with EventProducer(settings) as producer:
            await publish_delivery_events(p, producer, topic)

            async def earning_committed() -> bool:
                return marker.exists() and await earnings_of(p, d["id"]) == 1

            await wait_until(earning_committed, within_s=60)
        assert worker.poll() is None  # alive, blocked before the offset commit
        worker.send_signal(signal.SIGKILL)  # kill -9: no cleanup, no offset commit, no graceful leave
        assert worker.wait(timeout=10) == -signal.SIGKILL
    finally:
        if worker.poll() is None:
            worker.kill()

    # a new member of the SAME group gets the uncommitted record again ...
    before = outcomes(group, "DUPLICATE")
    stop = asyncio.Event()
    async with EventProducer(settings) as producer:
        cls = consumer_class(topic, group)
        loop = consumer_loops(cls(settings, producer, session_factory=p.app.container.session_factory))[0]
        task = asyncio.create_task(loop.run(stop))

        async def redelivered_as_duplicate() -> bool:
            return outcomes(group, "DUPLICATE") > before

        try:
            await wait_until(redelivered_as_duplicate, within_s=90)  # the dead member's session timeout, then join
        finally:
            stop.set()
            await asyncio.wait_for(task, timeout=30)
    # ... and the rider was paid exactly once
    assert await earnings_of(p, d["id"]) == 1
    assert (await p.earnings(r))["earnings_balance_paise"] == 10_000
    await settled(p)
