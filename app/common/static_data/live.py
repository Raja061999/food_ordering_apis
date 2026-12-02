"""
PURPOSE:    Live streams (7b, ADR 0030; 9b-2, ADR 0042): the WebSocket protocol (message types, close codes) and the
            streams that exist: the kitchen display per outlet (KDS), one order's status for its customer, and (9b-2)
            the outlet's riders for its dispatchers, one order's delivery (rider + ETA) for its customer, and one
            rider's offers / deliveries for that rider.
LAYER:      common / static_data
DEPENDS ON: stdlib only
USED BY:    app.live (hub, relay, session), kitchen / orders stream routes, tests

PROTOCOL (JSON text frames):
  client -> {"type": "auth", "token": "<access token>"}       FIRST message, within LIVE_AUTH_TIMEOUT_S
  server -> {"type": "snapshot", ...}                          after auth, every LIVE_RESYNC_S, and after a gap
  server -> {"type": "event", "stream": ..., "event": "KotStarted", "version": 3, "data": {...}}
  server -> {"type": "ping"} | {"type": "degraded"} | {"type": "bye", "reason": "..."}
RULES: the token is NEVER in the URL (URLs reach access logs and proxies); Redis carries the live events only
       (ephemeral, never a queue: Kafka + Postgres are the truth, the snapshot repairs any gap).
"""

from __future__ import annotations

from enum import IntEnum, StrEnum


class LiveStream(StrEnum):
    KITCHEN = "kitchen"  # channel per outlet: KOT events (kot.events)
    ORDER = "order"  # channel per order: its status events (orders.events), for its customer only
    FLEET = "fleet"  # 9b-2, channel per outlet: its on-duty riders' positions (published after the ping's commit)
    DELIVERY = "delivery"  # 9b-2, channel per order: its delivery's status + ETA (+ the rider's position after pickup)
    RIDER = "rider"  # 9b-2, channel per rider: offers made to them, deliveries given / taken away (delivery.events)


class LiveMessage(StrEnum):
    AUTH = "auth"
    SNAPSHOT = "snapshot"
    EVENT = "event"
    PING = "ping"
    DEGRADED = "degraded"
    BYE = "bye"


class LiveClose(IntEnum):
    """WebSocket close codes (4000-4999 = application). A client reconnects on 1012 / 1013 / 4001, not on 44xx."""

    TRY_AGAIN = 1013  # too many connections, or a slow client whose buffer overflowed
    RESTART = 1012  # the server is shutting down
    SESSION_ENDED = 4001  # the token expired or was revoked mid-stream: log in again, then reconnect
    BAD_REQUEST = 4400  # the first message was not an auth message
    UNAUTHORIZED = 4401
    FORBIDDEN = 4403  # missing permission at this outlet, or a foreign Origin
    NOT_FOUND = 4404  # not this customer's order / no such outlet
    AUTH_TIMEOUT = 4408


# order events a customer's status stream forwards (others, e.g. refunds, are not status changes)
ORDER_STATUS_EVENTS: frozenset[str] = frozenset(
    {"OrderConfirmed", "OrderRejected", "OrderStatusChanged", "OrderCancelled", "OrderModified"}
)


# 9b-2: delivery events the customer's delivery stream forwards (status only: never the rider's id or the code)
DELIVERY_CUSTOMER_EVENTS: frozenset[str] = frozenset(
    {
        "DeliveryAssigned",
        "DeliveryUnassigned",
        "DeliveryPickedUp",
        "DeliveryDelivered",
        "DeliveryFailed",
        "DeliveryCancelled",
    }
)
