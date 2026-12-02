"""
PURPOSE:    Standalone demo of the Observer pattern: an in-process event bus; publishers emit "menu changed", any
            number of subscribers react, and neither side knows the other. Run:
                uv run python examples/patterns/11_observer.py
LAYER:      examples
DEPENDS ON: stdlib only
USED BY:    docs/PATTERNS.md, tests/unit/test_pattern_demos_core.py.
            Real usage: app/common/events/bus.py (EventBus) + modules/catalog/listeners.py; across processes the
            same idea runs over the outbox + Kafka.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass


@dataclass(frozen=True)
class MenuChanged:
    outlet: str


Handler = Callable[[MenuChanged], None]


class EventBus:
    """
    PATTERN: Observer (publish / subscribe). Subjects publish events; observers subscribe by event type.
    WHY: the admin service that edits a price must not import the cache, the search index and the notifier. New
        reactions are added by subscribing, not by editing the publisher.
    HOW TO EXTEND: `bus.subscribe(EventType, handler)`. Cross-process or must-not-be-lost reactions go through the
        transactional outbox + Kafka instead (an in-process bus forgets everything on a crash).
    USED BY: this demo; real: EventBus (CatalogChanged -> CatalogCacheInvalidator), FlagService pub/sub nudge.
    """

    def __init__(self) -> None:
        self.handlers: dict[type, list[Handler]] = defaultdict(list)

    def subscribe(self, event_type: type, handler: Handler) -> None:
        self.handlers[event_type].append(handler)

    def publish(self, event: MenuChanged) -> int:
        for handler in self.handlers[type(event)]:
            handler(event)
        return len(self.handlers[type(event)])


if __name__ == "__main__":
    bus, log = EventBus(), list[str]()
    bus.subscribe(MenuChanged, lambda e: log.append(f"cache bump {e.outlet}"))
    bus.subscribe(MenuChanged, lambda e: log.append(f"reindex {e.outlet}"))
    bus.publish(MenuChanged("koramangala"))
    print(log)
