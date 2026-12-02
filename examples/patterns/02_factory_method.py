"""
PURPOSE:    Standalone demo of the Factory Method pattern with notification senders. No framework. Run:
                uv run python examples/patterns/02_factory_method.py
LAYER:      examples
DEPENDS ON: stdlib only
USED BY:    docs/PATTERNS.md, tests/unit/test_pattern_demos.py.
            Real usage: modules/notifications (Phase 10), report generators (Phase 11).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass


@dataclass(frozen=True)
class Message:
    """What to send, channel-agnostic."""

    recipient: str
    body: str


class NotificationSender(ABC):
    """Product interface: every channel sends a Message and returns a provider message id."""

    @abstractmethod
    def send(self, message: Message) -> str:
        """Deliver and return a provider id."""


class SmsSender(NotificationSender):
    def send(self, message: Message) -> str:
        return f"sms:{message.recipient}:{len(message.body[:160])}"  # SMS truncates at 160 chars


class EmailSender(NotificationSender):
    def send(self, message: Message) -> str:
        return f"email:{message.recipient}"


class PushSender(NotificationSender):
    def send(self, message: Message) -> str:
        return f"push:{message.recipient}"


class WhatsAppSender(NotificationSender):
    def send(self, message: Message) -> str:
        return f"whatsapp:{message.recipient}"


class NotificationSenderCreator(ABC):
    """
    PATTERN: Factory Method. `create_sender()` is the factory method; `notify()` is creator logic that works with
        any sender without knowing its concrete class.

    WHY: the notification pipeline (render -> send -> log) is identical for every channel; only the sender
        differs. Callers depend on the creator, so adding a channel never touches the pipeline.

    HOW TO EXTEND: add a NotificationSender subclass and a creator subclass that returns it, then register the
        creator for its channel (static_data.notification_templates.Channel).

    USED BY: this demo; modules/notifications per-channel consumers (Phase 10).
    """

    @abstractmethod
    def create_sender(self) -> NotificationSender:
        """Factory method: subclasses decide which concrete sender to build."""

    def notify(self, recipient: str, body: str) -> str:
        """Creator logic shared by all channels."""
        sender = self.create_sender()
        return sender.send(Message(recipient=recipient, body=body.strip()))


class SmsCreator(NotificationSenderCreator):
    def create_sender(self) -> NotificationSender:
        return SmsSender()


class EmailCreator(NotificationSenderCreator):
    def create_sender(self) -> NotificationSender:
        return EmailSender()


class PushCreator(NotificationSenderCreator):
    def create_sender(self) -> NotificationSender:
        return PushSender()


class WhatsAppCreator(NotificationSenderCreator):
    def create_sender(self) -> NotificationSender:
        return WhatsAppSender()


CREATORS: dict[str, NotificationSenderCreator] = {
    "sms": SmsCreator(),
    "email": EmailCreator(),
    "push": PushCreator(),
    "whatsapp": WhatsAppCreator(),
}


if __name__ == "__main__":
    for channel, creator in CREATORS.items():
        print(f"{channel:9} -> {creator.notify('+91-98xxxxxx01', '  Order FO-1042 is out for delivery  ')}")
