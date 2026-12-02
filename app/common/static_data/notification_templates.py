"""
PURPOSE:    Built-in notification templates per (event, channel). DB overrides take precedence (Phase 10).
LAYER:      common / static_data
DEPENDS ON: stdlib only
USED BY:    notifications module (Template Method senders: render step), auth (OTP, invites), pos (wallet OTP)

RULE: templates use `str.format` placeholders only, never user-controlled format strings.
"""

from __future__ import annotations

from enum import StrEnum
from types import MappingProxyType


class Channel(StrEnum):
    """Delivery channel; each has its own Kafka consumer group (Bulkhead)."""

    SMS = "sms"
    EMAIL = "email"
    PUSH = "push"
    WHATSAPP = "whatsapp"
    IN_APP = "in_app"


class NotificationEvent(StrEnum):
    """Business events that can notify someone."""

    OTP = "OTP"
    POS_WALLET_OTP = "POS_WALLET_OTP"  # 7c-2: the customer approves a wallet payment at the counter
    ORDER_PLACED = "ORDER_PLACED"
    ORDER_CONFIRMED = "ORDER_CONFIRMED"
    ORDER_OUT_FOR_DELIVERY = "ORDER_OUT_FOR_DELIVERY"
    ORDER_DELIVERED = "ORDER_DELIVERED"
    ORDER_CANCELLED = "ORDER_CANCELLED"
    REFUND_PROCESSED = "REFUND_PROCESSED"
    ADMIN_INVITE = "ADMIN_INVITE"
    TEST = "TEST"  # 10a-1: an admin checks that a channel works end to end (sent to themselves)


TEMPLATES: MappingProxyType[tuple[NotificationEvent, Channel], str] = MappingProxyType(
    {
        (NotificationEvent.OTP, Channel.SMS): "{otp} is your verification code. Valid for {ttl_minutes} min.",
        (NotificationEvent.OTP, Channel.EMAIL): "Your verification code is {otp}. It expires in {ttl_minutes} min.",
        (NotificationEvent.POS_WALLET_OTP, Channel.SMS): (
            "{otp} approves a wallet payment of Rs {amount} at {outlet_name}. Share it only with the cashier serving"
            " you. Valid for {ttl_minutes} min."
        ),
        (NotificationEvent.ORDER_PLACED, Channel.SMS): "Order {order_no} placed. Total Rs {total}.",
        (NotificationEvent.ORDER_PLACED, Channel.EMAIL): "Thanks! Your order {order_no} has been placed.",
        (NotificationEvent.ORDER_CONFIRMED, Channel.PUSH): "Order {order_no} confirmed by {outlet_name}.",
        (
            NotificationEvent.ORDER_OUT_FOR_DELIVERY,
            Channel.PUSH,
        ): "{rider_name} is on the way with {order_no}.",
        (NotificationEvent.ORDER_DELIVERED, Channel.PUSH): "Order {order_no} delivered. Enjoy your meal!",
        (NotificationEvent.ORDER_CANCELLED, Channel.SMS): "Order {order_no} was cancelled.",
        (NotificationEvent.ADMIN_INVITE, Channel.EMAIL): (
            "{inviter} invited you to the Food Ordering admin. Set your password here (valid {ttl_hours} h): {link}"
        ),
        (
            NotificationEvent.REFUND_PROCESSED,
            Channel.EMAIL,
        ): "Refund of Rs {amount} for {order_no} processed.",
        # 10a-1: one per channel, so an admin can test every channel end to end
        (NotificationEvent.TEST, Channel.SMS): "Test SMS from Food Ordering for {name}. This channel works.",
        (NotificationEvent.TEST, Channel.EMAIL): "Hello {name}, this test email shows that email delivery works.",
        (NotificationEvent.TEST, Channel.PUSH): "Test push for {name}: push delivery works.",
        (NotificationEvent.TEST, Channel.WHATSAPP): "Test WhatsApp message for {name}: this channel works.",
        (NotificationEvent.TEST, Channel.IN_APP): "Test in-app notice for {name}: the inbox works.",
    }
)
