"""
PURPOSE:    Kitchen reference data (Phase 7a, ADR 0029): KOT statuses and their transition table (source of truth for
            the KOT State pattern), priorities, the fallback station, chef auto-assign strategies, command kinds and
            the kot.events event types.
LAYER:      common / static_data
DEPENDS ON: stdlib only
USED BY:    modules.kitchen (models, states, routing, assignment, commands, consumer, router), migration 0027

RULES:
  - a KOT is DONE or VOID for good (terminal); VOID is allowed from QUEUED and IN_PROGRESS only (a cooked ticket
    is never voided: the order is cancelled instead, which voids what is still open).
  - CommandKind lives in static_data.commands since 7c (shared by kitchen and POS).
  - routing: product.station_code, else its category's station_code, else MAIN; a code the outlet has no ACTIVE
    station for falls back to MAIN (the ticket is never lost).
"""

from __future__ import annotations

from enum import IntEnum, StrEnum
from types import MappingProxyType

DEFAULT_STATION = "MAIN"
STATION_CODE_PATTERN = r"^[A-Z][A-Z0-9_]{1,15}$"


class KotStatus(StrEnum):
    """Lifecycle of a kitchen order ticket."""

    QUEUED = "QUEUED"
    IN_PROGRESS = "IN_PROGRESS"
    DONE = "DONE"
    VOID = "VOID"


K = KotStatus
KOT_TRANSITIONS: MappingProxyType[KotStatus, frozenset[KotStatus]] = MappingProxyType(
    {
        K.QUEUED: frozenset({K.IN_PROGRESS, K.VOID}),
        K.IN_PROGRESS: frozenset({K.DONE, K.VOID}),
        K.DONE: frozenset(),
        K.VOID: frozenset(),
    }
)
OPEN_KOT_STATUSES: frozenset[KotStatus] = frozenset({K.QUEUED, K.IN_PROGRESS})


class KotPriority(IntEnum):
    """Higher is cooked first (the queue sorts priority DESC, then age)."""

    NORMAL = 0
    HIGH = 1
    RUSH = 2


class AssignStrategy(StrEnum):
    """KITCHEN_ASSIGN_STRATEGY: how a new KOT picks a chef (modules.kitchen.assignment)."""

    LEAST_LOAD = "least_load"  # the on-shift chef with the fewest open KOTs
    SKILL_MATCH = "skill_match"  # the least-loaded on-shift chef whose skills include the KOT's station


class RejectReason(StrEnum):
    """Why the outlet did not accept a PENDING order (stored in orders.reject_reason)."""

    OUTLET_BUSY = "OUTLET_BUSY"
    ITEM_OUT_OF_STOCK = "ITEM_OUT_OF_STOCK"
    OUTLET_CLOSED = "OUTLET_CLOSED"
    ADDRESS_NOT_SERVICEABLE = "ADDRESS_NOT_SERVICEABLE"
    SUSPECTED_FRAUD = "SUSPECTED_FRAUD"
    ACCEPT_TIMEOUT = "ACCEPT_TIMEOUT"  # the auto-reject job: nobody accepted within ORDER_ACCEPT_TIMEOUT_S
    OTHER = "OTHER"


STAFF_REJECT_REASONS: frozenset[RejectReason] = frozenset(RejectReason) - {RejectReason.ACCEPT_TIMEOUT}


class KotEvent(StrEnum):
    """Event types on foodapp.kot.events.v1 (key = KOT id, aggregate_version = kots.version)."""

    CREATED = "KotCreated"
    ASSIGNED = "KotAssigned"
    STARTED = "KotStarted"
    DONE = "KotDone"
    VOIDED = "KotVoided"
    REPRINTED = "KotReprinted"
    PRIORITY_CHANGED = "KotPriorityChanged"
