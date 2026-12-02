"""
PURPOSE:    In-process EventBus: subscribe handlers to event types, publish events to them (Observer pattern).
LAYER:      common / events
DEPENDS ON: stdlib asyncio, core.logging
USED BY:    core.container (one bus per process), modules.catalog (CatalogChanged -> cache version bump);
            later: metrics, cache invalidation of other modules

In-process vs Kafka observers (SPEC 1A #11):
  EventBus  same-process, after-commit reactions that only affect THIS process's view (cache versions, metrics).
            Fast and synchronous with the request, but NOT durable: if the process dies mid-publish the reaction is
            lost, so it must never carry business consequences.
  Kafka     cross-service reactions that must happen exactly once eventually (notifications, inventory, loyalty):
            written to the outbox in the same DB transaction, published by the outbox worker (Phase 4).
Catalog cache invalidation fits the bus: the reaction writes a version number to Redis, which every API process
reads, and a lost bump only costs freshness until the cache TTL (bounded), never correctness of an order.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Awaitable, Callable
from typing import Any

from app.core.logging import get_logger

log = get_logger()
Handler = Callable[[Any], Awaitable[None]]


class EventBus:
    """
    PATTERN: Observer. Publishers know only the event; subscribers register per event type.

    WHY: an admin price change must invalidate caches, (later) refresh search and emit metrics. Without a bus the
        catalog service would import and call each of those, coupling writes to every reader of the catalog.

    HOW TO EXTEND: define a frozen dataclass event; `bus.subscribe(MyEvent, handler)` at startup
        (modules.<x>.listeners.register); publish AFTER commit: `uow.after_commit(lambda: bus.publish(MyEvent(...)))`.

    USED BY: modules.catalog (CatalogChanged).
    """

    def __init__(self) -> None:
        self._handlers: dict[type[Any], list[Handler]] = defaultdict(list)

    def subscribe(self, event_type: type[Any], handler: Handler) -> None:
        """Register `handler` for events of exactly `event_type`."""
        self._handlers[event_type].append(handler)

    async def publish(self, event: Any) -> int:
        """
        Call every handler of the event's type, in registration order. A failing handler is logged and does not
        stop the others (observers are independent). Returns how many handlers succeeded.
        """
        ok = 0
        for handler in self._handlers.get(type(event), []):
            try:
                await handler(event)
                ok += 1
            except Exception as exc:  # noqa: BLE001 - isolate observers from each other
                log.error(
                    "events.handler_failed",
                    event_type=type(event).__name__,
                    handler=getattr(handler, "__qualname__", "?"),
                    error=type(exc).__name__,
                )
        return ok
