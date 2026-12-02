"""
PURPOSE:    Support ticket categories with default priority and SLA.
LAYER:      common / static_data
DEPENDS ON: stdlib only
USED BY:    tickets module (Phase 10)
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType


class TicketPriority(StrEnum):
    """Ticket urgency."""

    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"
    URGENT = "URGENT"


class TicketCategory(StrEnum):
    """What the ticket is about."""

    ORDER_ISSUE = "ORDER_ISSUE"
    PAYMENT_REFUND = "PAYMENT_REFUND"
    DELIVERY = "DELIVERY"
    FOOD_QUALITY = "FOOD_QUALITY"
    ACCOUNT = "ACCOUNT"
    OTHER = "OTHER"


@dataclass(frozen=True, slots=True)
class TicketRule:
    """Default priority and first-response SLA for a category."""

    priority: TicketPriority
    sla_minutes: int


TICKET_RULES: MappingProxyType[TicketCategory, TicketRule] = MappingProxyType(
    {
        TicketCategory.ORDER_ISSUE: TicketRule(TicketPriority.HIGH, 30),
        TicketCategory.PAYMENT_REFUND: TicketRule(TicketPriority.HIGH, 60),
        TicketCategory.DELIVERY: TicketRule(TicketPriority.URGENT, 15),
        TicketCategory.FOOD_QUALITY: TicketRule(TicketPriority.MEDIUM, 120),
        TicketCategory.ACCOUNT: TicketRule(TicketPriority.MEDIUM, 240),
        TicketCategory.OTHER: TicketRule(TicketPriority.LOW, 1440),
    }
)
