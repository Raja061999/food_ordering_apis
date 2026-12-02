"""
The notification pipeline through REAL Kafka (Phase 10a-1, ADR 0048): commands from the outbox published to a
private topic family and consumed by the REAL channel consumers (their own consumer groups) on the REAL simulated
provider:
  - BULKHEAD: the SMS provider answers in 1.5 s per message; six SMS + six emails are queued for one person (one
    partition). Every email is SENT while most SMS are still waiting: a slow vendor holds back only its own group;
  - RETRY TIERS: the WhatsApp provider is down when the command arrives; the command goes to `.retry.5s` (time
    compressed), the tier's own group waits for x-not-before, the provider is back by then, the message is SENT once.
"""

from __future__ import annotations

import asyncio
import socket
import time
from collections.abc import AsyncIterator
from typing import Any, ClassVar

import pytest

from app.messaging.consumer_loop import consumer_loops
from app.messaging.producer import EventProducer
from app.messaging.retry_policy import RetryPolicy
from app.modules.notifications.consumer import EmailConsumer, SmsConsumer, WhatsAppConsumer
from app.modules.notifications.senders import creator_for
from tests.conftest import REQUIRE_KAFKA, DbApp, DbAppFactory, make_settings
from tests.integration.cart_support import db_val
from tests.integration.kafka_support import BOOTSTRAP, create_topic_family, delete_topics, run_id, wait_until
from tests.integration.notification_support import (
    commands,
    head_office,
    provider_calls,
    provider_control,
    send_test,
)

pytestmark = [pytest.mark.db, pytest.mark.kafka]
SMS_LATENCY_MS = 1500
N = 6


@pytest.fixture
async def k(make_db_app: DbAppFactory) -> AsyncIterator[dict[str, Any]]:
    host, _, port = BOOTSTRAP.partition(":")
    try:
        socket.create_connection((host, int(port)), timeout=1).close()
    except OSError:
        if REQUIRE_KAFKA:
            pytest.fail(f"Kafka not reachable at {BOOTSTRAP} (REQUIRE_KAFKA=1)")
        pytest.skip("Kafka not reachable")
    app = await make_db_app(
        RATE_LIMIT_ADMIN=100_000, RATE_LIMIT_DEFAULT=100_000, RATE_LIMIT_USER=100_000, NOTIFICATION_SEND_TIMEOUT_S=5.0
    )
    run = run_id()
    topic = f"foodapp.test.notify.{run}.v1"
    family = await create_topic_family(topic)
    try:
        yield {"app": app, "topic": topic, "run": run}
    finally:
        await delete_topics(family)


async def publish_commands(app: DbApp, producer: EventProducer, topic: str) -> int:
    from app.messaging.outbox_publisher import to_envelope  # noqa: PLC0415

    rows = await commands(app)
    for row in rows:
        env = to_envelope(row, "test")
        await producer.publish_raw(topic, value=env.to_bytes(), key=env.key(), headers=env.headers())
    return len(rows)


def bound(base: type[Any], topic: str, group: str) -> type[Any]:
    class Bound(base):  # type: ignore[misc]
        topics: ClassVar[tuple[str, ...]] = (topic,)
        group_id: ClassVar[str] = group

    return Bound


async def sent(app: DbApp, channel: str) -> int:
    n: int = await db_val(
        app.db, "SELECT count(*) FROM notification_deliveries WHERE channel = $1 AND state = 'SENT'", channel
    )
    return n


@pytest.mark.timeout(120)
async def test_a_slow_sms_provider_never_holds_back_email(k: dict[str, Any]) -> None:
    app: DbApp = k["app"]
    settings = make_settings(DATABASE_URL=app.db.app_url, KAFKA_BOOTSTRAP_SERVERS=BOOTSTRAP)
    who = await head_office(app)
    for _ in range(N):
        await send_test(app, who, "sms", "email")
    await provider_control(app, "sms", latency_ms=SMS_LATENCY_MS)
    stop = asyncio.Event()
    container = app.container
    async with EventProducer(settings) as producer:
        assert await publish_commands(app, producer, k["topic"]) == 2 * N
        consumers = [
            bound(cls, k["topic"], f"t-notify-{ch}-{k['run']}")(
                container.settings,
                producer,
                session_factory=container.session_factory,
                sender=creator_for(cls.channel, container).create_sender(),
            )
            for cls, ch in ((SmsConsumer, "sms"), (EmailConsumer, "email"))
        ]
        tasks = [asyncio.create_task(consumer_loops(c)[0].run(stop)) for c in consumers]
        try:
            started = time.monotonic()

            async def emails_done() -> bool:
                return await sent(app, "email") == N

            await wait_until(emails_done, within_s=60, every_s=0.05)
            email_s = time.monotonic() - started
            sms_when_email_done = await sent(app, "sms")

            async def sms_done() -> bool:
                return await sent(app, "sms") == N

            await wait_until(sms_done, within_s=60, every_s=0.1)
            sms_s = time.monotonic() - started
        finally:
            stop.set()
            await asyncio.gather(*tasks)
    print(f"\n  emails all SENT after {email_s:.2f} s (SMS sent by then: {sms_when_email_done}/{N});"  # noqa: T201
          f" SMS all SENT after {sms_s:.2f} s")  # fmt: skip
    # the SMS group needs >= N x latency (one partition, in order); email never waited for it
    assert sms_s >= N * SMS_LATENCY_MS / 1000 * 0.9
    assert sms_when_email_done <= N // 2, "email should finish while SMS is still working through its queue"
    assert email_s < sms_s / 2


@pytest.mark.timeout(120)
async def test_a_command_rides_the_real_retry_tier_while_the_provider_is_down(k: dict[str, Any]) -> None:
    app: DbApp = k["app"]
    settings = make_settings(DATABASE_URL=app.db.app_url, KAFKA_BOOTSTRAP_SERVERS=BOOTSTRAP)
    ids = await send_test(app, await head_office(app), "whatsapp")
    await provider_control(app, "whatsapp", down=True)
    stop = asyncio.Event()
    container = app.container
    async with EventProducer(settings) as producer:
        consumer = bound(WhatsAppConsumer, k["topic"], f"t-notify-wa-{k['run']}")(
            container.settings,
            producer,
            session_factory=container.session_factory,
            sender=creator_for(WhatsAppConsumer.channel, container).create_sender(),
            retry_policy=RetryPolicy(max_attempts=4, delay_scale=0.4, jitter=0),  # .retry.5s -> 2 s
        )
        tasks = [asyncio.create_task(loop.run(stop)) for loop in consumer_loops(consumer)]
        try:
            await publish_commands(app, producer, k["topic"])

            async def claimed_once() -> bool:
                attempts: int = await db_val(
                    app.db, "SELECT attempts FROM notification_deliveries WHERE id = $1::uuid", ids["whatsapp"]
                )
                return attempts >= 1

            await wait_until(claimed_once, within_s=60, every_s=0.05)
            await provider_control(app, "whatsapp")  # back before the tier's x-not-before

            async def done() -> bool:
                return await sent(app, "whatsapp") == 1

            await wait_until(done, within_s=60, every_s=0.1)
        finally:
            stop.set()
            await asyncio.gather(*tasks)
    attempts = await db_val(app.db, "SELECT attempts FROM notification_deliveries WHERE id = $1::uuid", ids["whatsapp"])
    assert attempts == 2 and await provider_calls(app, ids["whatsapp"]) == 1
