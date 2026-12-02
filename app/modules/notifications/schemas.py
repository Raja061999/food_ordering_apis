"""
PURPOSE:    Notification API schemas (Phase 10a-1, ADR 0048): the admin test send and one delivery's log entry.
LAYER:      modules / notifications (HTTP schemas)
DEPENDS ON: pydantic, notifications.models, static_data.notifications / notification_templates
USED BY:    notifications.router_admin

PII: a delivery shows the MASKED destination only, and never `params` (what the template showed) or the body.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from app.common.static_data.notification_templates import Channel, NotificationEvent
from app.common.static_data.notifications import DeliveryState, Reason, RecipientKind
from app.modules.notifications.models import NotificationDelivery


class TestSendIn(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [{"channels": ["email", "in_app"]}]})

    channels: list[Channel] = Field(
        min_length=1,
        max_length=len(Channel),
        description="Channels to test; the message goes to YOUR OWN phone / email / inbox (never to anyone else)",
        examples=[["sms", "email"]],
    )


class QueuedOut(BaseModel):
    channel: Channel = Field(description="The channel this delivery goes out on", examples=["email"])
    delivery_id: uuid.UUID = Field(description="Read it at GET /notifications/deliveries/{delivery_id}")


class TestSendOut(BaseModel):
    queued: list[QueuedOut] = Field(description="One delivery per channel asked for")


class DeliveryOut(BaseModel):
    """One message on one channel: where it is in the pipeline and how it ended."""

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "id": "019390a2-6c1e-7c3a-9f3b-1d2e3f4a5b6c",
                    "event": "TEST",
                    "channel": "email",
                    "recipient_kind": "admin",
                    "recipient_id": "019390a2-0000-7000-8000-000000000001",
                    "direct": False,
                    "state": "SENT",
                    "reason": None,
                    "provider_code": None,
                    "attempts": 1,
                    "destination_masked": "a***@example.com",
                    "provider": "mock",
                    "provider_message_id": "mock-3f2a9c1b7d4e5f60a1b2",
                    "expires_at": None,
                    "created_at": "2026-12-02T10:00:00Z",
                    "sent_at": "2026-12-02T10:00:01Z",
                }
            ]
        }
    )

    id: uuid.UUID = Field(description="Delivery id (also the provider's idempotency key)")
    event: NotificationEvent = Field(description="What the message is about")
    channel: Channel
    recipient_kind: RecipientKind | None = Field(description="Whose account (null: a direct code to a new contact)")
    recipient_id: uuid.UUID | None
    direct: bool = Field(description="Sent directly from the request (a code or a link): never through Kafka")
    state: DeliveryState
    reason: Reason | None = Field(description="Why it ended FAILED / EXPIRED / SKIPPED, or went back to QUEUED")
    provider_code: str | None = Field(description="The provider's refusal code (PROVIDER_REJECTED)")
    attempts: int = Field(description="Send attempts so far (claims)")
    destination_masked: str | None = Field(description="Where it went, masked (set when an attempt was made)")
    provider: str | None
    provider_message_id: str | None
    expires_at: datetime | None = Field(description="Dropped (EXPIRED) if not sent by then")
    created_at: datetime
    sent_at: datetime | None

    @classmethod
    def of(cls, row: NotificationDelivery) -> DeliveryOut:
        return cls(
            id=row.id,
            event=NotificationEvent(row.event),
            channel=Channel(row.channel),
            recipient_kind=RecipientKind(row.recipient_kind) if row.recipient_kind else None,
            recipient_id=row.recipient_id,
            direct=row.direct,
            state=DeliveryState(row.state),
            reason=Reason(row.reason) if row.reason else None,
            provider_code=row.provider_code,
            attempts=row.attempts,
            destination_masked=row.destination_masked,
            provider=row.provider,
            provider_message_id=row.provider_message_id,
            expires_at=row.expires_at,
            created_at=row.created_at,
            sent_at=row.sent_at,
        )
