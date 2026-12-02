"""
PURPOSE:    Asking for a notification (Phase 10a-1, ADR 0048): one QUEUED delivery row per channel AND one
            NotificationRequested command per row in the outbox, both in the CALLER'S transaction. The command reaches
            foodapp.notifications.commands.v1 through the outbox publisher; each channel's consumer group sends its own.
LAYER:      modules / notifications (application)
DEPENDS ON: notifications.models, messaging.outbox (OutboxMessage), static_data.notifications / notification_templates
USED BY:    notifications.router_admin (test send); 10a-2: the event router (domain events -> notifications), jobs

RULES:
  - SECRET events are refused here (ValueError): they never enter the outbox / Kafka (senders.notify sends them);
  - every channel asked for must have a template for the event (checked here, at the source, not by a consumer);
  - `params` are what the template shows: never a secret, never a contact detail (the destination is read from the
    account at send time);
  - `dedupe_key`: the same fact asked twice (a job re-run, a redelivered domain event) creates ONE message per
    channel (unique index; ON CONFLICT DO NOTHING); the second ask writes no command either;
  - the command's event_id IS the delivery id, and its partition key is the recipient: one person's messages stay in
    order per channel.
ASYNC: NotificationRequested {delivery_id, channel, event} on foodapp.notifications.commands.v1 (no PII in Kafka).
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from sqlalchemy import func
from sqlalchemy.dialects.postgresql import insert

from app.common.ids import uuid7
from app.common.static_data.kafka_topics import Topic
from app.common.static_data.notification_templates import TEMPLATES, Channel, NotificationEvent
from app.common.static_data.notifications import (
    NOTIFICATION_AGGREGATE,
    NOTIFICATION_REQUESTED,
    SECRET_EVENTS,
    DeliveryState,
    RecipientKind,
)
from app.core.uow import UnitOfWork
from app.messaging.outbox import OutboxMessage
from app.modules.notifications.models import NotificationDelivery

MAX_PARAM_CHARS = 200  # a template parameter is a name or a number, not a document


@dataclass(frozen=True, slots=True)
class NotificationRequest:
    """What to tell whom, on which channels."""

    event: NotificationEvent
    recipient_kind: RecipientKind
    recipient_id: uuid.UUID
    channels: Sequence[Channel]
    params: Mapping[str, Any] = field(default_factory=dict)
    expires_in: timedelta | None = None  # stale after this: EXPIRED instead of sent late
    dedupe_key: str | None = None


@dataclass(frozen=True, slots=True)
class Queued:
    channel: Channel
    delivery_id: uuid.UUID


def check(req: NotificationRequest) -> None:
    """Refuse what must never be queued (a programming error: raised, never a 4xx)."""
    if req.event in SECRET_EVENTS:
        raise ValueError(f"{req.event.value} carries a secret: send it directly (senders.notify), never queue it")
    if not req.channels or len(set(req.channels)) != len(req.channels):
        raise ValueError("channels must be a non-empty list without repeats")
    missing = [c.value for c in req.channels if (req.event, c) not in TEMPLATES]
    if missing:
        raise ValueError(f"no template for {req.event.value} on {missing}")
    for key, value in req.params.items():
        if not key.isidentifier() or not isinstance(value, str | int) or len(str(value)) > MAX_PARAM_CHARS:
            raise ValueError(f"bad template parameter {key!r}")


async def request_notification(uow: UnitOfWork, req: NotificationRequest) -> list[Queued]:
    """
    Queue `req` in the caller's transaction (nothing is sent before its COMMIT). Returns the deliveries created
    (fewer than the channels when a dedupe_key was already used).
    """
    check(req)
    queued: list[Queued] = []
    for channel in req.channels:
        delivery_id = uuid7()
        stmt = (
            insert(NotificationDelivery)
            .values(
                id=delivery_id,
                event=req.event.value,
                channel=channel.value,
                recipient_kind=req.recipient_kind.value,
                recipient_id=req.recipient_id,
                params=dict(req.params),
                dedupe_key=req.dedupe_key,
                state=DeliveryState.QUEUED.value,
                expires_at=(func.now() + req.expires_in) if req.expires_in else None,
            )
            .on_conflict_do_nothing(
                index_elements=["dedupe_key", "channel"], index_where=NotificationDelivery.dedupe_key.isnot(None)
            )
            .returning(NotificationDelivery.id)
        )
        if (await uow.session.execute(stmt)).first() is None:
            continue  # RULE: this fact was already asked for on this channel
        # ASYNC: the command, in the SAME transaction (outbox): committed together or not at all
        uow.add_event(
            OutboxMessage(
                topic=Topic.NOTIFICATIONS_COMMANDS.value,
                event_type=NOTIFICATION_REQUESTED,
                aggregate_type=NOTIFICATION_AGGREGATE,
                aggregate_id=str(req.recipient_id),
                payload={"delivery_id": str(delivery_id), "channel": channel.value, "event": req.event.value},
                event_id=delivery_id,
            )
        )
        queued.append(Queued(channel, delivery_id))
    return queued
