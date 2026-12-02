"""
PURPOSE:    Static rules of the notification pipeline (Phase 10a-1, ADR 0048): the delivery states and their
            transitions, who can be notified, which events carry a SECRET (and so never travel through Kafka), the
            outcome reasons stored on a delivery, the command's event type and the email subjects.
LAYER:      common / static_data
DEPENDS ON: static_data.notification_templates (Channel, NotificationEvent)
USED BY:    modules.notifications (service, dispatch, senders, consumer, router), migration 0050 (frozen copies)
"""

from __future__ import annotations

from enum import StrEnum
from types import MappingProxyType

from app.common.static_data.notification_templates import Channel, NotificationEvent

NOTIFICATION_REQUESTED = "NotificationRequested"  # the command on foodapp.notifications.commands.v1
NOTIFICATION_AGGREGATE = "notification_recipient"  # partition key = the recipient: one person's messages in order


class DeliveryState(StrEnum):
    """
    One message on one channel (`notification_deliveries.state`).

    QUEUED -> SENDING -> SENT is the happy path. SENDING carries a lease (`claimed_until`): a consumer that dies
    mid-call leaves it SENDING, and the redelivered command claims it again once the lease has passed.
    """

    QUEUED = "QUEUED"  # written with its command (same transaction); not tried yet, or released (call never made)
    SENDING = "SENDING"  # claimed by one consumer until claimed_until; the provider call may be in flight
    SENT = "SENT"  # the provider accepted it (in-app: it is in the inbox)
    FAILED = "FAILED"  # the provider refused it, it cannot be rendered / addressed, or its retries ran out
    EXPIRED = "EXPIRED"  # not sent before expires_at: stale news is dropped, never sent late
    SKIPPED = "SKIPPED"  # nobody to send it to: no destination on this channel, the account is gone, no provider


TRANSITIONS: MappingProxyType[DeliveryState, frozenset[DeliveryState]] = MappingProxyType(
    {
        DeliveryState.QUEUED: frozenset(
            {DeliveryState.SENDING, DeliveryState.EXPIRED, DeliveryState.SKIPPED, DeliveryState.FAILED}
        ),
        DeliveryState.SENDING: frozenset(
            {DeliveryState.SENT, DeliveryState.FAILED, DeliveryState.QUEUED, DeliveryState.SENDING}
        ),
        DeliveryState.FAILED: frozenset({DeliveryState.SENDING}),  # ONLY a DLQ replay of a REPLAYABLE failure
        DeliveryState.SENT: frozenset(),
        DeliveryState.EXPIRED: frozenset(),
        DeliveryState.SKIPPED: frozenset(),
    }
)
# "Done" for a normal delivery of the command (a FAILED one moves again only through a DLQ replay)
FINAL_STATES = frozenset({DeliveryState.SENT, DeliveryState.FAILED, DeliveryState.EXPIRED, DeliveryState.SKIPPED})
OPEN_STATES = frozenset({DeliveryState.QUEUED, DeliveryState.SENDING})


class RecipientKind(StrEnum):
    """Whose account the message is for (the destination is read from that account at SEND time)."""

    CUSTOMER = "customer"
    ADMIN = "admin"  # staff incl. riders (admin_users)


class Reason(StrEnum):
    """Why a delivery ended FAILED / EXPIRED / SKIPPED (or why it went back to QUEUED). Stored, never free text."""

    NO_DESTINATION = "NO_DESTINATION"  # the account has no phone / email / device for this channel
    RECIPIENT_GONE = "RECIPIENT_GONE"  # the account was deleted (or never existed)
    NO_PROVIDER = "NO_PROVIDER"  # no provider configured for the channel (the cloud family today): dropped, logged
    INVALID_DESTINATION = "INVALID_DESTINATION"  # the stored phone / email does not have the channel's shape
    RENDER_ERROR = "RENDER_ERROR"  # the template needs a parameter the request did not carry (a code bug)
    PROVIDER_REJECTED = "PROVIDER_REJECTED"  # the provider answered no (provider_code says why): never retried
    RETRIES_EXHAUSTED = "RETRIES_EXHAUSTED"  # the provider stayed unreachable through every retry tier -> DLQ
    EXPIRED = "EXPIRED"
    NOT_CALLED = "NOT_CALLED"  # released to QUEUED: the call was never made (breaker open, bulkhead full)
    PROVIDER_UNAVAILABLE = "PROVIDER_UNAVAILABLE"  # a DIRECT send got no answer (no retry tiers on that path)


# A DLQ replay may send these again (the cause was outside the message: a fixed bug, a recovered provider).
REPLAYABLE_REASONS = frozenset({Reason.RETRIES_EXHAUSTED, Reason.RENDER_ERROR})

# RULE: events whose message carries a SECRET (a one-time code, a single-use link). They are sent DIRECTLY from the
# request (after COMMIT) and never through the outbox / Kafka: a secret must not sit in outbox_events, the Kafka log,
# a retry topic or the DLQ, and a code delivered by the 10-minute retry tier would already be expired (ADR 0048).
# Their delivery row is still written (the log), without parameters and with a masked destination.
SECRET_EVENTS: frozenset[NotificationEvent] = frozenset(
    {NotificationEvent.OTP, NotificationEvent.POS_WALLET_OTP, NotificationEvent.ADMIN_INVITE}
)

# Channels that can carry each kind of recipient's messages today (push needs registered devices: 10a-2).
CHANNELS: tuple[Channel, ...] = tuple(Channel)

EMAIL_SUBJECTS: MappingProxyType[NotificationEvent, str] = MappingProxyType(
    {
        NotificationEvent.OTP: "Your verification code",
        NotificationEvent.ADMIN_INVITE: "You are invited to the Food Ordering admin",
        NotificationEvent.ORDER_PLACED: "Order placed",
        NotificationEvent.REFUND_PROCESSED: "Refund processed",
        NotificationEvent.TEST: "Test notification",
    }
)
DEFAULT_EMAIL_SUBJECT = "Food Ordering"

# Channel limits (validated / applied by the channel senders)
SMS_MAX_CHARS = 480  # 3 concatenated segments; longer bodies are a template bug (render fails, never truncated)
PUSH_TITLE_MAX = 60
MASKED_DESTINATION_MAX = 64
