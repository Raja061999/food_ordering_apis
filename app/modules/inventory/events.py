"""
PURPOSE:    Inventory domain events for the transactional outbox, all on `foodapp.inventory.events.v1`:
            - 8a `StockLow`, keyed by the stock row (one outlet x one item), written in the transaction that made
              available stock drop below the reorder level (once per crossing);
            - 8b-2 `WastageRecorded` (key: the entry), `TransferDispatched` / `TransferReceived` /
              `TransferCancelled` (key: the transfer), each in the transaction of the movement;
            - 8c-1 `StockCounted` (key: the count), when a count is POSTED.
LAYER:      modules / inventory (events)
DEPENDS ON: messaging.outbox, inventory.models, static_data.kafka_topics
USED BY:    inventory.stock (Movements.watch_levels); consumers: notifications (Phase 10). Reorder suggestions
            (8b-1) are a read, not a consumer (ADR 0034 section 8)
VERSIONING: aggregate_version = inventory_stock.version after the change (the row is locked by the writer).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Protocol

from app.common.static_data.kafka_topics import Topic
from app.messaging.outbox import OutboxMessage
from app.modules.inventory.models import InventoryStock, StockCount, StockTransfer, WastageEntry

AGGREGATE = "inventory_stock"
STOCK_LOW = "StockLow"


def stock_low(stock: InventoryStock) -> OutboxMessage:
    return OutboxMessage(
        topic=Topic.INVENTORY_EVENTS.value,
        event_type=STOCK_LOW,
        aggregate_type=AGGREGATE,
        aggregate_id=str(stock.id),
        aggregate_version=stock.version,
        payload={
            "outlet_id": str(stock.outlet_id),
            "item_id": str(stock.item_id),
            "on_hand": stock.on_hand,
            "reserved": stock.reserved,
            "available": stock.on_hand - stock.reserved,
            "reorder_level": stock.reorder_level,
        },
    )


# ================================================================ 8b-2 (ADR 0035)
WASTAGE_RECORDED = "WastageRecorded"
TRANSFER_EVENTS = {"dispatch": "TransferDispatched", "receive": "TransferReceived", "cancel": "TransferCancelled"}


def wastage_recorded(entry: WastageEntry) -> OutboxMessage:
    """Key = the entry (append-only, so version 1); valuation / the wastage report (8c, Phase 11) consume it."""
    return OutboxMessage(
        topic=Topic.INVENTORY_EVENTS.value,
        event_type=WASTAGE_RECORDED,
        aggregate_type="wastage_entry",
        aggregate_id=str(entry.id),
        aggregate_version=1,
        payload={
            "outlet_id": str(entry.outlet_id),
            "item_id": str(entry.item_id),
            "qty": entry.qty,
            "reason": entry.reason,
            "value_paise": entry.value_paise,
            "unvalued_qty": entry.unvalued_qty,
            "transfer_id": str(entry.transfer_id) if entry.transfer_id else None,
        },
    )


def transfer_event(step: str, transfer: StockTransfer, lines: Mapping[str, tuple[int, int | None]]) -> OutboxMessage:
    """Key = the transfer; aggregate_version = its version after the step (the writer holds its row lock)."""
    return OutboxMessage(
        topic=Topic.INVENTORY_EVENTS.value,
        event_type=TRANSFER_EVENTS[step],
        aggregate_type="stock_transfer",
        aggregate_id=str(transfer.id),
        aggregate_version=transfer.version,
        payload={
            "from_outlet_id": str(transfer.from_outlet_id),
            "to_outlet_id": str(transfer.to_outlet_id),
            "status": transfer.status,
            "value_paise": transfer.value_paise,
            "received_value_paise": transfer.received_value_paise,
            "lines": [{"item_id": i, "qty_sent": s, "qty_received": r} for i, (s, r) in sorted(lines.items())],
        },
    )


# ================================================================ 8c-1 (ADR 0036)
STOCK_COUNTED = "StockCounted"


class _Moved(Protocol):
    @property
    def qty(self) -> int: ...
    @property
    def value_paise(self) -> int: ...
    @property
    def unvalued_qty(self) -> int: ...


def stock_counted(count: StockCount, applied: Mapping[Any, _Moved]) -> OutboxMessage:
    """Key = the count; aggregate_version = its version once POSTED (the writer holds its row lock); moved lines."""
    return OutboxMessage(
        topic=Topic.INVENTORY_EVENTS.value,
        event_type=STOCK_COUNTED,
        aggregate_type="stock_count",
        aggregate_id=str(count.id),
        aggregate_version=count.version,
        payload={
            "outlet_id": str(count.outlet_id),
            "full": count.full,
            "loss_value_paise": count.loss_value_paise,
            "gain_value_paise": count.gain_value_paise,
            "needs_review": count.needs_review,
            "lines": [
                {"item_id": str(i), "qty": a.qty, "value_paise": a.value_paise, "unvalued_qty": a.unvalued_qty}
                for i, a in sorted(applied.items(), key=lambda x: str(x[0]))
            ],
        },
    )


# ================================================================ 8c-2 (ADR 0037)
BATCHES_EXPIRING = "BatchesExpiring"


def batches_expiring(
    outlet_id: str, stage: str, local_date: Any, entries: list[dict[str, Any]], *, total_count: int
) -> OutboxMessage:
    """
    One outlet's batches that just reached `stage` (SOON / EXPIRED) in one job transaction. Key = the outlet (an
    outlet's alerts stay in order on one partition); no versioned aggregate (the stage column is the dedupe: each
    batch reaches each stage once). At most MAX_EXPIRY_ENTRIES entries: `total_count` + `truncated` say how many
    there were, so the record never nears the broker's size limit. No PII; an unknown cost is `value_paise: null`.
    """
    return OutboxMessage(
        topic=Topic.INVENTORY_EVENTS.value,
        event_type=BATCHES_EXPIRING,
        aggregate_type="outlet_inventory",
        aggregate_id=outlet_id,
        payload={
            "outlet_id": outlet_id,
            "stage": stage,
            "local_date": local_date.isoformat(),
            "total_count": total_count,
            "truncated": total_count > len(entries),
            "entries": entries,
        },
    )
