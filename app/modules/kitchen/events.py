"""
PURPOSE:    KOT domain events for the transactional outbox: written in the SAME transaction as the ticket change,
            published to `foodapp.kot.events.v1` keyed by KOT id (per-ticket ordering).
LAYER:      modules / kitchen (events)
DEPENDS ON: messaging.outbox, kitchen.models, static_data (kafka_topics, kitchen)
USED BY:    kitchen.tickets, kitchen.commands; consumers: the KDS (7b), reports (chef performance, Phase 11)

VERSIONING: aggregate_version = kots.version AFTER the change (creation = 1), so a KDS that keeps the latest state
of a ticket declares LAST_WRITE_WINS (ADR 0015). PII: none (dish names, quantities, station, chef profile id).
"""

from __future__ import annotations

from app.common.static_data.kafka_topics import Topic
from app.common.static_data.kitchen import KotEvent
from app.messaging.outbox import OutboxMessage
from app.modules.kitchen.models import Kot, KotItem

AGGREGATE = "kot"


def kot_event(kot: Kot, event: KotEvent, items: list[KotItem] | None = None) -> OutboxMessage:
    payload: dict[str, object] = {
        "kot_id": str(kot.id),
        "outlet_id": str(kot.outlet_id),
        "order_id": str(kot.order_id),
        "station_code": kot.station_code,
        "business_date": kot.business_date.isoformat(),
        "kot_no": kot.kot_no,
        "status": kot.status,
        "priority": kot.priority,
        "chef_id": str(kot.chef_id) if kot.chef_id else None,
        "print_count": kot.print_count,
        "version": kot.version,
    }
    if items is not None:  # KotCreated carries the lines (a printer / KDS needs no extra read)
        payload["lines"] = [{"line_no": i.line_no, "name": i.name, "label": i.label, "qty": i.qty} for i in items]
    return OutboxMessage(
        topic=Topic.KOT_EVENTS.value,
        event_type=event.value,
        aggregate_type=AGGREGATE,
        aggregate_id=str(kot.id),
        aggregate_version=kot.version,
        payload=payload,
    )
