"""
PURPOSE:    Notification persistence (Phase 10a-1, ADR 0048):
              - notification_deliveries: ONE message on ONE channel for one recipient, from request to outcome. It is
                the command's state (claimed, sent, failed ...), the delivery log ("what did we send, when, through
                which provider") and, for the in_app channel, the inbox entry itself;
              - mock_notify_messages / mock_notify_control: the SIMULATED provider's own state ("their database",
                like mock_bank_*): what it accepted, keyed by our idempotency key, and its switches (per channel).
LAYER:      modules / notifications (persistence)
DEPENDS ON: common.base.models, static_data.notifications / notification_templates
USED BY:    modules.notifications (service, dispatch, providers, router), migration 0050

RULES (enforced by the DATABASE):
  - a queued message carries no destination: the phone / email is read from the account at SEND time (a changed
    number is honoured, a deleted account is skipped, and no contact detail is copied into a log table); only the
    MASKED destination is stored once sent;
  - `params` never holds a secret: SECRET events are sent directly (static_data.notifications.SECRET_EVENTS) and
    their rows have empty params (CHECK direct_has_no_params);
  - SENT has sent_at; SENDING has a lease (claimed_until); every state / channel / kind is from the static lists;
  - (dedupe_key, channel) is unique: a job or a consumer asking twice for the same fact creates ONE message.
PII: `params` holds what the template shows (a first name, an order number), never a code, a link token or an
     address. The mock provider stores a SHA-256 of the body, never the body (the dev mailbox in Redis holds the last
     body per destination for 10 minutes, as before).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Index,
    Integer,
    String,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.common.base.models import Base, UUIDPrimaryKeyMixin
from app.common.static_data.notification_templates import Channel, NotificationEvent
from app.common.static_data.notifications import MASKED_DESTINATION_MAX, DeliveryState, Reason, RecipientKind


def _in(column: str, values: Any) -> str:
    return f"{column} IN (" + ", ".join(f"'{v.value}'" for v in values) + ")"


class NotificationDelivery(UUIDPrimaryKeyMixin, Base):
    """One message on one channel. `id` is also the provider's idempotency key (the same id = the same message)."""

    __tablename__ = "notification_deliveries"

    event: Mapped[str] = mapped_column(String(40), nullable=False)
    channel: Mapped[str] = mapped_column(String(12), nullable=False)
    # who it is for; NULL only for a DIRECT message to a destination with no account yet (sign-up OTP)
    recipient_kind: Mapped[str | None] = mapped_column(String(8), default=None)
    recipient_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    direct: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    params: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    dedupe_key: Mapped[str | None] = mapped_column(String(120), default=None)
    state: Mapped[str] = mapped_column(String(10), nullable=False, default=DeliveryState.QUEUED.value)
    reason: Mapped[str | None] = mapped_column(String(24), default=None)
    provider_code: Mapped[str | None] = mapped_column(String(40), default=None)  # the provider's refusal code
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    claimed_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    destination_masked: Mapped[str | None] = mapped_column(String(MASKED_DESTINATION_MAX), default=None)
    provider: Mapped[str | None] = mapped_column(String(20), default=None)
    provider_message_id: Mapped[str | None] = mapped_column(String(80), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)

    __table_args__ = (
        CheckConstraint(_in("state", DeliveryState), name="state"),
        CheckConstraint(_in("channel", Channel), name="channel"),
        CheckConstraint(_in("event", NotificationEvent), name="event"),
        CheckConstraint(f"reason IS NULL OR {_in('reason', Reason)}", name="reason"),
        CheckConstraint(f"recipient_kind IS NULL OR {_in('recipient_kind', RecipientKind)}", name="recipient_kind"),
        CheckConstraint("(recipient_kind IS NULL) = (recipient_id IS NULL)", name="recipient_pair"),
        CheckConstraint("direct OR recipient_id IS NOT NULL", name="queued_has_recipient"),
        CheckConstraint("NOT direct OR params = '{}'::jsonb", name="direct_has_no_params"),
        CheckConstraint("attempts >= 0", name="attempts"),
        CheckConstraint("state <> 'SENT' OR sent_at IS NOT NULL", name="sent_has_time"),
        CheckConstraint("state <> 'SENDING' OR claimed_until IS NOT NULL", name="sending_has_lease"),
        # PERF: BRIN on the append-only creation time (SPEC 2.5: notification logs): "the last day / week" ranges for
        # the stuck check and reports, a few pages instead of a B-tree over every message ever sent.
        Index("ix_notification_deliveries_created_brin", "created_at", postgresql_using="brin"),
        # PERF: the stuck check and the open backlog: only QUEUED / SENDING rows (a tiny fraction) are in it.
        Index(
            "ix_notification_deliveries_open",
            "channel",
            "created_at",
            postgresql_where=text("state IN ('QUEUED', 'SENDING')"),
        ),
        # PERF: one person's messages, newest first (the 10a-2 inbox and the admin log view, keyset by id).
        Index(
            "ix_notification_deliveries_recipient",
            "recipient_kind",
            "recipient_id",
            text("id DESC"),
            postgresql_where=text("recipient_id IS NOT NULL"),
        ),
        # RULE: the same fact asked twice (a job re-run, a redelivered event) is ONE message per channel.
        Index(
            "uq_notification_deliveries_dedupe",
            "dedupe_key",
            "channel",
            unique=True,
            postgresql_where=text("dedupe_key IS NOT NULL"),
        ),
    )


class MockNotifyMessage(Base):
    """The SIMULATED provider's accepted messages: idempotent on our key (the same key is the same message)."""

    __tablename__ = "mock_notify_messages"

    idempotency_key: Mapped[str] = mapped_column(String(80), primary_key=True)
    provider_message_id: Mapped[str] = mapped_column(String(80), nullable=False)
    channel: Mapped[str] = mapped_column(String(12), nullable=False)
    destination_masked: Mapped[str] = mapped_column(String(MASKED_DESTINATION_MAX), nullable=False)
    body_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    calls: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")  # same key, again
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class MockNotifyControl(Base):
    """
    The simulated provider's switches, ONE ROW PER CHANNEL (a slow SMS provider is not a slow email provider):
    `down` (every call fails: an outage), `latency_ms` (accepted, then answered this late: a slow provider; past the
    send timeout it is a lost answer), `reject` (every message refused: a permanent "no").
    """

    __tablename__ = "mock_notify_control"

    channel: Mapped[str] = mapped_column(String(12), primary_key=True)
    down: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    latency_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    reject: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")

    __table_args__ = (
        CheckConstraint(_in("channel", Channel), name="channel"),
        CheckConstraint("latency_ms BETWEEN 0 AND 60000", name="latency"),
    )
