"""
PURPOSE:    Purchasing domain events for the transactional outbox (Phase 8b-1): `GoodsReceived` on
            `foodapp.inventory.events.v1`, keyed by the purchase order, written in the transaction that received the
            goods (with the batches and ledger rows).
LAYER:      modules / purchasing (events)
DEPENDS ON: messaging.outbox, purchasing.models, static_data.kafka_topics
USED BY:    purchasing.receiving; consumers: valuation / reporting read model (8c, Phase 11)
VERSIONING: aggregate_version = purchase_orders.version after the receipt (the writer holds the order's row lock).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from app.common.static_data.kafka_topics import Topic
from app.messaging.outbox import OutboxMessage
from app.modules.purchasing.models import GoodsReceipt, GoodsReceiptLine, PurchaseOrder

AGGREGATE = "purchase_order"
GOODS_RECEIVED = "GoodsReceived"


def goods_received(po: PurchaseOrder, receipt: GoodsReceipt, lines: Sequence[GoodsReceiptLine]) -> OutboxMessage:
    return OutboxMessage(
        topic=Topic.INVENTORY_EVENTS.value,
        event_type=GOODS_RECEIVED,
        aggregate_type=AGGREGATE,
        aggregate_id=str(po.id),
        aggregate_version=po.version,
        payload={
            "receipt_id": str(receipt.id),
            "purchase_order_id": str(po.id),
            "number": po.number,
            "outlet_id": str(po.outlet_id),
            "supplier_id": str(po.supplier_id),
            "status": po.status,
            "total_paise": receipt.total_paise,
            "lines": [
                {
                    "item_id": str(ln.item_id),
                    "batch_id": str(ln.batch_id),
                    "qty": ln.qty,
                    "cost_paise": ln.cost_paise,
                    "expires_on": ln.expires_on.isoformat() if ln.expires_on else None,
                }
                for ln in lines
            ],
        },
    )


# ================================================================ 8c-2 (ADR 0037)
LOW_STOCK_DIGEST = "LowStockDigest"


def low_stock_digest(
    outlet_id: str, local_date: Any, entries: list[dict[str, Any]], *, total_count: int
) -> OutboxMessage:
    """
    The morning list of one outlet's items below their reorder level (one per outlet-local day: the
    inventory_digest_runs row inserted in the same transaction is the dedupe). Key = the outlet. At most
    MAX_DIGEST_ENTRIES entries + `total_count` + `truncated`. No PII (supplier codes only, never contacts).
    """
    return OutboxMessage(
        topic=Topic.INVENTORY_EVENTS.value,
        event_type=LOW_STOCK_DIGEST,
        aggregate_type="outlet_inventory",
        aggregate_id=outlet_id,
        payload={
            "outlet_id": outlet_id,
            "local_date": local_date.isoformat(),
            "total_count": total_count,
            "truncated": total_count > len(entries),
            "entries": entries,
        },
    )
