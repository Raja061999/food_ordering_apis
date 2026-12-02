"""
PURPOSE:    The channel consumers of foodapp.notifications.commands.v1 (Phase 10a-1, ADR 0048): ONE consumer group
            per channel (notify-sms, notify-email, notify-push, notify-whatsapp, notify-in_app). Each takes the
            commands of its own channel and dispatches them: claim -> deliver (validate -> render -> send -> log).
LAYER:      modules / notifications (consumer)
DEPENDS ON: messaging.base_consumer, notifications.journal / senders
USED BY:    workers.notifications_worker, tests

PATTERN: Bulkhead. A slow or dead SMS provider holds back only the notify-sms group (its partitions, its retry
tiers, its provider slots and breaker); email, push, WhatsApp and the inbox keep their own pace. Every group reads
the whole topic and acknowledges other channels' commands without a write (one command per channel is cheap; it
keeps one topic as SPEC 2.8 names it). The retry tiers are shared topics too, read by each group's own tier groups:
a retried SMS command is skipped the same way by the email tiers.
WHY NO DEDUPE MARKER: the effect is idempotent by the delivery row (claim under its row lock; a settled row is a
duplicate; a running lease is "busy" -> retried later), like the payout sender. processed_events would add a
transaction and protect nothing.
ORDERING: COMMUTATIVE (each command is about its own delivery row; there is no state to overwrite).
FAILURES: no answer from the provider -> the retry tiers (same key; the last tier fails it on the record and the
command lands in the DLQ, replayable once the provider is back); a refusal is an OUTCOME (FAILED, acknowledged);
a malformed command is poison (DLQ).
"""

from __future__ import annotations

import uuid
from typing import ClassVar

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.common.static_data.kafka_topics import Topic
from app.common.static_data.notification_templates import Channel
from app.common.static_data.notifications import NOTIFICATION_REQUESTED
from app.core.config import Settings
from app.core.metrics import NOTIFICATION_DELIVERIES
from app.messaging.base_consumer import BaseKafkaConsumer, ConsumerOrdering, InboundRecord, Publisher
from app.messaging.envelope import EventEnvelope, Header, header_value
from app.messaging.retry_policy import NonRetryableError, RetryableError, RetryPolicy
from app.modules.notifications import journal
from app.modules.notifications.senders import BaseNotificationSender, Outgoing


class DeliveryBusyError(RetryableError):
    """Another consumer holds this delivery's lease: look again after the retry tier's delay."""


class ProviderNoAnswerError(RetryableError):
    """The provider did not answer (or was not called): retried with the same key."""


async def dispatch(
    factory: async_sessionmaker[AsyncSession],
    sender: BaseNotificationSender,
    delivery_id: uuid.UUID,
    *,
    lease_s: int,
    last_attempt: bool,
    replay: bool,
) -> str:
    """
    One command: claim the delivery (row lock, short transaction) -> deliver with NO transaction open.
    Returns the outcome label; raises a RetryableError when the command must come back later.
    """
    claimed = await journal.claim(factory, delivery_id, lease_s=lease_s, replay=replay)  # STEP 1
    if claimed.claim is None:
        if claimed.outcome == "busy":
            raise DeliveryBusyError(f"delivery {delivery_id} is being sent by another consumer")
        NOTIFICATION_DELIVERIES.labels(channel=sender.channel.value, outcome=claimed.outcome).inc()
        return claimed.outcome
    c = claimed.claim
    out = Outgoing(c.id, c.attempts, c.channel, c.event, c.destination, c.params, last_attempt=last_attempt)
    outcome = await sender.deliver(out)  # STEP 2: validate -> render -> send -> log
    if outcome.retry:
        raise ProviderNoAnswerError(f"{sender.channel.value} provider: {outcome.kind.value}")
    if outcome.give_up:  # FAILED on the record; the command goes on to the DLQ (a replay sends it again)
        raise NonRetryableError(f"{sender.channel.value} provider unreachable through every retry")
    return outcome.kind.value


class NotificationChannelConsumer(BaseKafkaConsumer):
    """NotificationRequested for THIS channel -> dispatch. Other channels' commands are acknowledged untouched."""

    abstract_consumer: ClassVar[bool] = True
    topics: ClassVar[tuple[str, ...]] = (Topic.NOTIFICATIONS_COMMANDS.value,)
    ordering: ClassVar[ConsumerOrdering] = ConsumerOrdering.COMMUTATIVE
    channel: ClassVar[Channel]

    def __init__(
        self,
        settings: Settings,
        publisher: Publisher,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        sender: BaseNotificationSender,
        retry_policy: RetryPolicy | None = None,
    ) -> None:
        super().__init__(settings, publisher, retry_policy=retry_policy)
        self.session_factory = session_factory
        self.sender = sender  # lives as long as the worker: one bulkhead + breaker per channel per process

    async def handle(self, envelope: EventEnvelope, record: InboundRecord) -> None:
        if envelope.event_type != NOTIFICATION_REQUESTED or envelope.payload.get("channel") != self.channel.value:
            return  # another channel's command: acknowledged, nothing written
        try:
            delivery_id = uuid.UUID(envelope.payload["delivery_id"])
        except (ValueError, KeyError, TypeError) as exc:
            raise NonRetryableError(f"bad {envelope.event_type}: {type(exc).__name__}") from exc  # poison -> DLQ
        await dispatch(
            self.session_factory,
            self.sender,
            delivery_id,
            lease_s=self.settings.NOTIFICATION_SEND_LEASE_S,
            # the retry policy DLQs after max_attempts: on that attempt a provider with no answer is FAILED on the
            # record first (RETRIES_EXHAUSTED), so the row never stays open behind a dead-lettered command
            last_attempt=record.attempt >= self.retry_policy.max_attempts,
            replay=header_value(record.headers, Header.REPLAY_COUNT.value) is not None,
        )


class SmsConsumer(NotificationChannelConsumer):
    channel = Channel.SMS
    group_id = "notify-sms"


class EmailConsumer(NotificationChannelConsumer):
    channel = Channel.EMAIL
    group_id = "notify-email"


class PushConsumer(NotificationChannelConsumer):
    channel = Channel.PUSH
    group_id = "notify-push"


class WhatsAppConsumer(NotificationChannelConsumer):
    channel = Channel.WHATSAPP
    group_id = "notify-whatsapp"


class InAppConsumer(NotificationChannelConsumer):
    channel = Channel.IN_APP
    group_id = "notify-in_app"


CHANNEL_CONSUMERS: dict[Channel, type[NotificationChannelConsumer]] = {
    c.channel: c for c in (SmsConsumer, EmailConsumer, PushConsumer, WhatsAppConsumer, InAppConsumer)
}
