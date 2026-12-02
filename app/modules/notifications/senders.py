"""
PURPOSE:    Notification senders (Phase 10a-1, ADR 0048):
              - BaseNotificationSender, a TEMPLATE METHOD: validate -> render -> send -> log, one subclass per channel
                (SMS, email, push, WhatsApp, in_app) filling in the channel's own validate / render;
              - NotificationSenderCreator, a FACTORY METHOD: one creator per channel decides which sender (bound to
                the channel's guarded provider) to build; `notify()` is the DIRECT path for secret-bearing messages
                (OTP, POS wallet OTP, admin invites), sent from the request after COMMIT and still logged.
LAYER:      modules / notifications
DEPENDS ON: notifications.providers (port + guard), notifications.journal (the log step), static_data
USED BY:    notifications.dispatch (the channel consumers), modules.auth.otp, modules.auth.invites, pos.payments
            (through OtpService), examples/patterns/02 + 15 (standalone demos)

SAFETY: senders log the channel, the event, a MASKED destination and ids; never the body (it may hold a code) and
never `params`. A direct message's row has no params (the secret exists only in memory and, with the mock provider
in dev / test, in the 10-minute Redis mailbox).
"""

from __future__ import annotations

import re
import string
import time
import uuid
from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, ClassVar

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.common.static_data.notification_templates import TEMPLATES, Channel, NotificationEvent
from app.common.static_data.notifications import (
    DEFAULT_EMAIL_SUBJECT,
    EMAIL_SUBJECTS,
    PUSH_TITLE_MAX,
    SECRET_EVENTS,
    SMS_MAX_CHARS,
    DeliveryState,
    Reason,
    RecipientKind,
)
from app.core.config import Settings
from app.core.logging import LoggerName, get_logger
from app.core.metrics import NOTIFICATION_DELIVERIES, NOTIFICATION_SEND_SECONDS
from app.modules.notifications import journal
from app.modules.notifications.providers import (
    INBOX,
    ChannelProvider,
    NoProviderError,
    ProviderNotCalledError,
    ProviderRejectedError,
    ProviderUnavailableError,
    Rendered,
    dev_mailbox_key,
    mask_destination,
    notification_providers,
)

log = get_logger(LoggerName.INTEGRATION)
E164 = re.compile(r"^\+[1-9]\d{7,14}$")
EMAIL = re.compile(r"^[^@\s]{1,64}@[^@\s]+\.[^@\s]{2,}$")
_FORMATTER = string.Formatter()

__all__ = [  # dev_mailbox_key is re-exported: api.dev_tools reads the mailbox through this module since Phase 2a
    "CREATORS",
    "BaseNotificationSender",
    "Outgoing",
    "SendOutcome",
    "creator_for",
    "dev_mailbox_key",
    "render_template",
]


class InvalidDestinationError(Exception):
    """The destination does not have the channel's shape (a bad phone / email stored on the account)."""


class RenderError(Exception):
    """The template cannot be rendered with these parameters (a missing parameter, a body over the channel's limit)."""


class OutcomeKind(StrEnum):
    SENT = "sent"
    FAILED = "failed"
    SKIPPED = "skipped"
    NOT_CALLED = "released"  # nothing was sent: the delivery goes back to QUEUED
    UNKNOWN = "unknown"  # no answer: retried with the same key


@dataclass(frozen=True, slots=True)
class Outgoing:
    """One message to deliver: a claimed delivery (queued path) or a pre-rendered secret (direct path)."""

    delivery_id: uuid.UUID  # also the provider's idempotency key
    attempts: int  # the claim's attempt (guards the log step's write)
    channel: Channel
    event: NotificationEvent
    destination: str
    params: Mapping[str, Any]
    body: str | None = None  # DIRECT only: already rendered (it holds the secret); never stored
    last_attempt: bool = False  # no answer on the last allowed attempt -> FAILED (RETRIES_EXHAUSTED)

    @property
    def direct(self) -> bool:
        return self.body is not None


@dataclass(frozen=True, slots=True)
class SendOutcome:
    kind: OutcomeKind
    reason: Reason | None = None
    provider: str | None = None
    message_id: str | None = None
    provider_code: str | None = None
    destination_masked: str | None = None
    owned: bool = True  # False: another attempt owns the row now; our outcome was not recorded
    give_up: bool = False  # FAILED after the last retry: the command itself goes on to the DLQ (replayable)

    @property
    def retry(self) -> bool:
        """Must the command be retried (through the Kafka retry tiers)? Only when nothing final was recorded."""
        return self.kind in (OutcomeKind.NOT_CALLED, OutcomeKind.UNKNOWN)


def render_template(template: str, params: Mapping[str, Any]) -> str:
    """
    `str.format` with PLAIN field names only. SAFETY: a field like `{x.__class__}` or `{x[0]}` is refused even in a
    static template, so the 10a-2 DB overrides (admin-editable) can never reach an object's attributes.
    """
    for _, field, spec, conversion in _FORMATTER.parse(template):
        if field is None:
            continue
        if not field.isidentifier() or spec or conversion:
            raise RenderError(f"unsupported placeholder {{{field}}}")
        if field not in params:
            raise RenderError(f"missing parameter {field!r}")
    return template.format_map({k: str(v) for k, v in params.items()})


# ============================================================================================== the Template Method
class BaseNotificationSender(ABC):
    """
    PATTERN: Template Method. `deliver()` fixes the algorithm: validate -> render -> send -> log. Channels override
        `validate()` (the destination's shape) and `shape()` (subject / title / limits); `send()` and `log()` are
        shared: the guarded provider call and the delivery log's write with its attempt guard.

    WHY: five channels must map provider outcomes to the SAME states (sent, refused, unknown, never called), measure
        the same metrics and write the log the same way; only "what is a valid phone / email" and "what does an
        email / push need besides a body" differ. Writing the outcome handling once means a channel cannot forget
        the attempt guard or log a body.

    HOW TO EXTEND: subclass, set `channel`, implement `validate()` and `shape()`; register a creator in CREATORS.

    USED BY: NotificationSenderCreator.create_sender (all channels), notifications.dispatch, the direct path.
    """

    channel: ClassVar[Channel]

    def __init__(self, provider: ChannelProvider, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self.provider = provider
        self.session_factory = session_factory

    # ------------------------------------------------------------ the template method
    async def deliver(self, out: Outgoing) -> SendOutcome:
        """Deliver one claimed message and record its outcome. Never raises for a provider outcome."""
        started = time.perf_counter()
        masked = mask_destination(self.channel, out.destination)
        try:
            destination = self.validate(out.destination)  # STEP 1
            content = self.render(out)  # STEP 2
        except InvalidDestinationError:
            outcome = SendOutcome(OutcomeKind.FAILED, Reason.INVALID_DESTINATION, destination_masked=masked)
        except RenderError as exc:
            log.error("notification.render_failed", channel=self.channel.value, notification_event=out.event.value,
                      error=str(exc))  # fmt: skip
            outcome = SendOutcome(OutcomeKind.FAILED, Reason.RENDER_ERROR, destination_masked=masked)
        else:
            outcome = await self.send(destination, content, out, masked)  # STEP 3
        NOTIFICATION_SEND_SECONDS.labels(channel=self.channel.value).observe(time.perf_counter() - started)
        return await self.log(out, outcome)  # STEP 4

    # ------------------------------------------------------------ channel hooks
    @abstractmethod
    def validate(self, destination: str) -> str:
        """The destination in the channel's canonical shape. Raises InvalidDestinationError."""

    @abstractmethod
    def shape(self, event: NotificationEvent, body: str) -> Rendered:
        """The channel's message (subject, title, length limits) around a rendered body. Raises RenderError."""

    # ------------------------------------------------------------ shared steps
    def render(self, out: Outgoing) -> Rendered:
        if out.body is not None:  # direct path: rendered by the caller (the secret never left its memory)
            return self.shape(out.event, out.body)
        template = TEMPLATES.get((out.event, self.channel))
        if template is None:
            raise RenderError(f"no template for {out.event.value} on {self.channel.value}")
        return self.shape(out.event, render_template(template, out.params))

    async def send(self, destination: str, content: Rendered, out: Outgoing, masked: str) -> SendOutcome:
        try:
            receipt = await self.provider.deliver(self.channel, destination, content, str(out.delivery_id))
        except ProviderRejectedError as exc:
            return SendOutcome(OutcomeKind.FAILED, Reason.PROVIDER_REJECTED, self.provider.name, None, exc.code, masked)
        except NoProviderError:
            return SendOutcome(OutcomeKind.SKIPPED, Reason.NO_PROVIDER, self.provider.name, destination_masked=masked)
        except ProviderUnavailableError as exc:
            kind = OutcomeKind.NOT_CALLED if isinstance(exc, ProviderNotCalledError) else OutcomeKind.UNKNOWN
            if out.direct:  # RULE: nobody retries a direct (secret) message: it fails on the record, now
                reason = Reason.NOT_CALLED if kind is OutcomeKind.NOT_CALLED else Reason.PROVIDER_UNAVAILABLE
                return SendOutcome(OutcomeKind.FAILED, reason, self.provider.name, destination_masked=masked)
            if out.last_attempt:  # the last retry tier: FAILED on the record, the command goes to the DLQ
                return SendOutcome(OutcomeKind.FAILED, Reason.RETRIES_EXHAUSTED, self.provider.name,
                                   destination_masked=masked, give_up=True)  # fmt: skip
            return SendOutcome(kind, Reason.NOT_CALLED if kind is OutcomeKind.NOT_CALLED else None, self.provider.name,
                               destination_masked=masked)  # fmt: skip
        return SendOutcome(OutcomeKind.SENT, None, receipt.provider, receipt.message_id, destination_masked=masked)

    async def log(self, out: Outgoing, outcome: SendOutcome) -> SendOutcome:
        """The delivery log: the outcome on the row (guarded by the claim's attempt), a metric, a masked log line."""
        f, rid, n = self.session_factory, out.delivery_id, out.attempts
        if outcome.kind is OutcomeKind.NOT_CALLED:
            owned = await journal.release(f, rid, n)
        elif outcome.kind is OutcomeKind.UNKNOWN:
            owned = await journal.end_lease(f, rid, n)
        else:
            state = {
                OutcomeKind.SENT: DeliveryState.SENT,
                OutcomeKind.SKIPPED: DeliveryState.SKIPPED,
            }.get(outcome.kind, DeliveryState.FAILED)
            owned = await journal.record(
                f,
                rid,
                n,
                state=state,
                reason=outcome.reason,
                provider=outcome.provider,
                provider_message_id=outcome.message_id,
                provider_code=outcome.provider_code,
                destination_masked=outcome.destination_masked,
            )
        label = outcome.kind.value if owned else "duplicate"
        NOTIFICATION_DELIVERIES.labels(channel=self.channel.value, outcome=label).inc()
        log.info(
            "notification.delivered",
            channel=self.channel.value,
            notification_event=out.event.value,
            delivery_id=str(rid),
            attempt=n,
            outcome=label,
            reason=outcome.reason.value if outcome.reason else None,
            recipient=outcome.destination_masked,
            provider=outcome.provider,
        )
        if not owned:
            return SendOutcome(OutcomeKind.SENT, owned=False)  # another attempt owns it: nothing for us to retry
        return outcome


# ---------------------------------------------------------------------------------------------- the channels
class SmsSender(BaseNotificationSender):
    channel = Channel.SMS

    def validate(self, destination: str) -> str:
        if not E164.match(destination):
            raise InvalidDestinationError("not an E.164 number")
        return destination

    def shape(self, event: NotificationEvent, body: str) -> Rendered:
        if len(body) > SMS_MAX_CHARS:  # RULE: a template bug, never silently truncated (a cut code is a wrong code)
            raise RenderError(f"SMS body over {SMS_MAX_CHARS} chars")
        return Rendered(body=body)


class WhatsAppSender(SmsSender):
    channel = Channel.WHATSAPP

    def shape(self, event: NotificationEvent, body: str) -> Rendered:
        # WhatsApp business messages outside a chat window must use a pre-approved template: its name is the event
        return Rendered(body=body, template=event.value.lower())


class EmailSender(BaseNotificationSender):
    channel = Channel.EMAIL

    def validate(self, destination: str) -> str:
        if not EMAIL.match(destination):
            raise InvalidDestinationError("not an email address")
        return destination.lower()

    def shape(self, event: NotificationEvent, body: str) -> Rendered:
        return Rendered(body=body, subject=EMAIL_SUBJECTS.get(event, DEFAULT_EMAIL_SUBJECT))


class PushSender(BaseNotificationSender):
    channel = Channel.PUSH

    def validate(self, destination: str) -> str:
        if not destination or len(destination) > 4096 or any(c.isspace() for c in destination):
            raise InvalidDestinationError("not a device token")
        return destination

    def shape(self, event: NotificationEvent, body: str) -> Rendered:
        return Rendered(body=body, title=EMAIL_SUBJECTS.get(event, DEFAULT_EMAIL_SUBJECT)[:PUSH_TITLE_MAX])


class InAppSender(BaseNotificationSender):
    channel = Channel.IN_APP

    def validate(self, destination: str) -> str:
        if destination != INBOX:
            raise InvalidDestinationError("in_app messages go to the recipient's inbox")
        return destination

    def shape(self, event: NotificationEvent, body: str) -> Rendered:
        return Rendered(body=body, title=EMAIL_SUBJECTS.get(event, DEFAULT_EMAIL_SUBJECT))


# ============================================================================================== the Factory Method
class NotificationSenderCreator(ABC):
    """
    PATTERN: Factory Method. `create_sender()` is the factory method; `notify()` (the direct path) is the creator
        logic shared by every channel: open a log row, deliver through the created sender, return the outcome.

    WHY: callers (OTP, invites, the channel consumers) must not care whether an SMS goes through the simulated
        provider, MSG91 or nothing at all; they depend on `creator_for(channel, container)`. Adding a channel or a
        provider never touches them.

    HOW TO EXTEND: new channel -> a BaseNotificationSender subclass + a creator returning it, registered in CREATORS.
        New provider -> app.infra.factory returns it for its family; no creator changes.

    USED BY: modules.auth.otp, modules.auth.invites (direct), notifications.consumer (queued). Standalone demo:
        examples/patterns/02_factory_method.py.
    """

    channel: ClassVar[Channel]
    sender_class: ClassVar[type[BaseNotificationSender]]

    def __init__(self, container: Any) -> None:
        self.container = container
        self.settings: Settings = container.settings

    def create_sender(self) -> BaseNotificationSender:
        """Factory method: this channel's sender, bound to its guarded provider (one bulkhead per channel)."""
        provider = notification_providers(self.container).for_channel(self.channel)
        return self.sender_class(provider, self.container.session_factory)

    async def notify(
        self,
        destination: str,
        body: str,
        *,
        event: NotificationEvent,
        recipient: tuple[RecipientKind, uuid.UUID] | None = None,
    ) -> SendOutcome:
        """
        DIRECT path (secret-bearing messages only): send now, from the caller, and log it.

        RULE: only SECRET_EVENTS come here; everything else goes through notifications.service (outbox -> Kafka).
        No retry tiers: an OTP that cannot be sent now is asked for again by its user (a late code is useless).
        """
        if event not in SECRET_EVENTS:
            raise ValueError(f"{event.value} is not a secret-bearing event: queue it (notifications.service)")
        delivery_id = await journal.open_direct(
            self.container.session_factory,
            event=event,
            channel=self.channel,
            recipient=recipient,
            lease_s=self.settings.NOTIFICATION_SEND_LEASE_S,
        )
        out = Outgoing(delivery_id, 1, self.channel, event, destination, {}, body=body, last_attempt=True)
        return await self.create_sender().deliver(out)


class SmsCreator(NotificationSenderCreator):
    channel = Channel.SMS
    sender_class = SmsSender


class EmailCreator(NotificationSenderCreator):
    channel = Channel.EMAIL
    sender_class = EmailSender


class PushCreator(NotificationSenderCreator):
    channel = Channel.PUSH
    sender_class = PushSender


class WhatsAppCreator(NotificationSenderCreator):
    channel = Channel.WHATSAPP
    sender_class = WhatsAppSender


class InAppCreator(NotificationSenderCreator):
    channel = Channel.IN_APP
    sender_class = InAppSender


CREATORS: dict[Channel, type[NotificationSenderCreator]] = {
    Channel.SMS: SmsCreator,
    Channel.EMAIL: EmailCreator,
    Channel.PUSH: PushCreator,
    Channel.WHATSAPP: WhatsAppCreator,
    Channel.IN_APP: InAppCreator,
}


def creator_for(channel: Channel, container: Any) -> NotificationSenderCreator:
    """Resolve the creator for a channel."""
    return CREATORS[channel](container)
