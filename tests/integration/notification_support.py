"""
Helpers for the notification pipeline tests (Phase 10a-1, ADR 0048): an admin with a phone, the commands in the
outbox, a channel consumer run in-process on a command (with a recording publisher for retries / DLQ), the
simulated provider's switches and records.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select, update

from app.common.static_data.kafka_topics import Topic
from app.common.static_data.notification_templates import Channel
from app.messaging.base_consumer import InboundRecord, Outcome
from app.messaging.envelope import Header, KafkaHeaders
from app.messaging.outbox import OutboxEvent
from app.messaging.outbox_publisher import to_envelope
from app.messaging.retry_policy import RetryPolicy
from app.modules.notifications.consumer import CHANNEL_CONSUMERS, NotificationChannelConsumer
from app.modules.notifications.senders import creator_for
from tests.conftest import DbApp
from tests.integration.cart_support import db_rows, db_val
from tests.integration.kitchen_support import Staff, staff

ADMIN_PHONE = "+919812345678"


@dataclass
class Forwarded:
    topic: str
    headers: KafkaHeaders


@dataclass
class RecordingPublisher:
    """Captures what a consumer forwards (retry tiers, DLQ) instead of a broker."""

    sent: list[Forwarded] = field(default_factory=list)

    async def publish_raw(self, topic: str, *, value: bytes | None, key: bytes | None, headers: KafkaHeaders) -> None:
        self.sent.append(Forwarded(topic, headers))


async def head_office(app: DbApp, *, phone: str | None = ADMIN_PHONE) -> Staff:
    """An ADMIN (holds notification:manage) with a phone on the account."""
    who = await staff(app, "ADMIN", None)
    await db_val(app.db, "UPDATE admin_users SET phone = $1 WHERE id = $2 RETURNING id", phone, who.admin_id)
    return who


async def send_test(app: DbApp, who: Staff, *channels: str) -> dict[str, str]:
    resp = await app.client.post(
        "/api/v1/admin/notifications/test", headers=who.headers, json={"channels": list(channels)}
    )
    assert resp.status_code == 202, resp.text
    return {q["channel"]: q["delivery_id"] for q in resp.json()["data"]["queued"]}


async def commands(app: DbApp) -> list[OutboxEvent]:
    """The notification commands in the outbox, oldest first."""
    async with app.container.session_factory() as session:
        return list(
            (
                await session.scalars(
                    select(OutboxEvent)
                    .where(OutboxEvent.topic == Topic.NOTIFICATIONS_COMMANDS.value)
                    .order_by(OutboxEvent.seq)
                )
            ).all()
        )


def record_of(row: OutboxEvent, *, attempt: int = 1, replay: bool = False, offset: int = 0) -> InboundRecord:
    """The command as a Kafka record would carry it (the outbox publisher's envelope)."""
    env = to_envelope(row, "test")
    headers: KafkaHeaders = [*env.headers()]
    if attempt > 1:
        headers.append((Header.ATTEMPT.value, str(attempt).encode()))
    if replay:
        headers.append((Header.REPLAY_COUNT.value, b"1"))
    return InboundRecord(
        topic=Topic.NOTIFICATIONS_COMMANDS.value,
        partition=0,
        offset=offset,
        key=env.key(),
        value=env.to_bytes(),
        headers=headers,
    )


def consumer_for(app: DbApp, channel: Channel, publisher: Any = None) -> NotificationChannelConsumer:
    """The REAL channel consumer with the REAL sender on the process's guarded provider (the simulated one)."""
    container = app.container
    sender = creator_for(channel, container).create_sender()
    return CHANNEL_CONSUMERS[channel](
        container.settings,
        publisher or RecordingPublisher(),
        session_factory=container.session_factory,
        sender=sender,
        retry_policy=RetryPolicy(max_attempts=4, delay_scale=0.001, jitter=0),
    )


async def consume(app: DbApp, row: OutboxEvent, **kw: Any) -> Outcome:
    """Process one command with the consumer of ITS channel."""
    channel = Channel(row.payload["channel"])
    return await consumer_for(app, channel, kw.pop("publisher", None)).process(record_of(row, **kw))


async def consume_all(app: DbApp) -> list[Outcome]:
    return [await consume(app, row) for row in await commands(app)]


async def delivery(app: DbApp, delivery_id: str | uuid.UUID) -> dict[str, Any]:
    [row] = await db_rows(app.db, "SELECT * FROM notification_deliveries WHERE id = $1::uuid", str(delivery_id))
    return dict(row)


async def provider_calls(app: DbApp, delivery_id: str | uuid.UUID) -> int | None:
    """How many times the simulated provider was called with this key (None: never)."""
    return await db_val(  # type: ignore[no-any-return]
        app.db, "SELECT calls FROM mock_notify_messages WHERE idempotency_key = $1", str(delivery_id)
    )


async def provider_control(app: DbApp, channel: str, **switches: Any) -> None:
    resp = await app.client.put("/debug/mock-notify/control", json={"channel": channel, **switches})
    assert resp.status_code == 200, resp.text


async def lease_ran_out(app: DbApp, delivery_id: str | uuid.UUID) -> None:
    """As if the consumer holding the claim had died: its lease is in the past."""
    from app.modules.notifications.models import NotificationDelivery  # noqa: PLC0415

    async with app.container.session_factory() as session, session.begin():
        await session.execute(
            update(NotificationDelivery)
            .where(NotificationDelivery.id == uuid.UUID(str(delivery_id)))
            .values(claimed_until=NotificationDelivery.created_at)
        )
