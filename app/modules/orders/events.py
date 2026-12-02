"""
PURPOSE:    Order domain events for the transactional outbox (ADR 0009): written in the SAME transaction as the order
            change, published to `foodapp.orders.events.v1` keyed by order id (per-order ordering, ADR 0015).
LAYER:      modules / orders (events)
DEPENDS ON: messaging.outbox, orders.models, static_data.kafka_topics
USED BY:    checkout.states (PlaceOrder), orders.changes (OrderModified / OrderCancelled, 5c), orders.closing +
            orders.outlet + kitchen.tickets (7a: OrderConfirmed / OrderRejected / OrderStatusChanged); consumers: KOT
            generation (7a: OrderConfirmed), notifications (Phase 10), reports (Phase 11)

VERSIONING (5c): aggregate_version = orders.version AFTER the change (placement = 1, each modify / cancel / status
change bumps it once), so a consumer that keeps the latest state of an order declares LAST_WRITE_WINS on it
(ADR 0015: older or equal versions are skipped); `revision` / `refund_due_paise` let a refund consumer act exactly
once per (order_id, revision) (Phase 6). The base consumer refuses a consumer class without an ordering policy.
PII: payloads carry ids, amounts and lines, NEVER the customer's name, phone or address (consumers that need them
read the order by id). A unit test pins the payload keys.
"""

from __future__ import annotations

from collections.abc import Sequence

from app.common.static_data.kafka_topics import Topic
from app.messaging.outbox import OutboxMessage
from app.modules.orders.models import Order, OrderItem

AGGREGATE = "order"
ORDER_PLACED = "OrderPlaced"
ORDER_MODIFIED = "OrderModified"
ORDER_CANCELLED = "OrderCancelled"
ORDER_CONFIRMED = "OrderConfirmed"  # 7a: the outlet accepted (the KOT consumer reacts)
ORDER_REJECTED = "OrderRejected"  # 7a: the outlet (or the auto-reject job) said no
ORDER_STATUS_CHANGED = "OrderStatusChanged"  # 7a: PREPARING / READY / DELIVERED (kitchen + handover)
REFUND_EVENTS = ("RefundRequested", "RefundSucceeded", "RefundFailed")  # 6a


def order_placed(order: Order, items: Sequence[OrderItem]) -> OutboxMessage:
    """aggregate_version = the new order's version (1): set by the builder BEFORE the INSERT (no extra UPDATE)."""
    return OutboxMessage(
        topic=Topic.ORDERS_EVENTS.value,
        event_type=ORDER_PLACED,
        aggregate_type=AGGREGATE,
        aggregate_id=str(order.id),
        aggregate_version=order.event_version,
        payload={
            "order_id": str(order.id),
            "customer_id": str(order.customer_id),
            "outlet_id": str(order.outlet_id),
            "status": order.status,
            "payment_method": order.payment_method,
            "payable_paise": order.payable_paise,
            "coupon_id": str(order.coupon_id) if order.coupon_id else None,
            "lines": [{"variant_id": str(i.variant_id), "qty": i.qty} for i in items],
        },
    )


def _lines(items: Sequence[OrderItem]) -> list[dict[str, object]]:
    return [{"variant_id": str(i.variant_id), "qty": i.qty} for i in items]


def order_modified(order: Order, items: Sequence[OrderItem], revision_no: int) -> OutboxMessage:
    """Written in the modify's transaction; aggregate_version = the order's NEW version (see VERSIONING)."""
    return OutboxMessage(
        topic=Topic.ORDERS_EVENTS.value,
        event_type=ORDER_MODIFIED,
        aggregate_type=AGGREGATE,
        aggregate_id=str(order.id),
        aggregate_version=order.version,
        payload={
            "order_id": str(order.id),
            "outlet_id": str(order.outlet_id),
            "version": order.version,
            "revision": revision_no,
            "status": order.status,
            "payment_method": order.payment_method,
            "payable_paise": order.payable_paise,
            "refund_due_paise": order.refund_due_paise,
            "coupon_id": str(order.coupon_id) if order.coupon_id else None,
            "lines": _lines(items),
        },
    )


def order_cancelled(order: Order, reason: str) -> OutboxMessage:
    """Written in the cancel's transaction (after the status compare-and-set). Customer (5c) or staff (7a)."""
    return OutboxMessage(
        topic=Topic.ORDERS_EVENTS.value,
        event_type=ORDER_CANCELLED,
        aggregate_type=AGGREGATE,
        aggregate_id=str(order.id),
        aggregate_version=order.version,
        payload={
            "order_id": str(order.id),
            "outlet_id": str(order.outlet_id),
            "version": order.version,
            "status": order.status,
            "reason": reason,
            "payment_method": order.payment_method,
            "refund_due_paise": order.refund_due_paise,
            "coupon_id": str(order.coupon_id) if order.coupon_id else None,
        },
    )


def order_refund(order: Order, event_type: str, amount_paise: int) -> OutboxMessage:
    """6a: a refund of this order was requested / succeeded / failed (aggregate_version = the order's new version)."""
    assert event_type in REFUND_EVENTS  # noqa: S101 - a programming error, never input
    return OutboxMessage(
        topic=Topic.ORDERS_EVENTS.value,
        event_type=event_type,
        aggregate_type=AGGREGATE,
        aggregate_id=str(order.id),
        aggregate_version=order.version,
        payload={
            "order_id": str(order.id),
            "version": order.version,
            "status": order.status,
            "payment_status": order.payment_status,
            "amount_paise": amount_paise,
            "refunds_issued_paise": order.refunds_issued_paise,
            "refund_due_paise": order.refund_due_paise,
        },
    )


def order_confirmed(order: Order, items: Sequence[OrderItem]) -> OutboxMessage:
    """7a: written in the accept's transaction. The KOT consumer reads the lines from the order (source of truth)."""
    return OutboxMessage(
        topic=Topic.ORDERS_EVENTS.value,
        event_type=ORDER_CONFIRMED,
        aggregate_type=AGGREGATE,
        aggregate_id=str(order.id),
        aggregate_version=order.version,
        payload={
            "order_id": str(order.id),
            "outlet_id": str(order.outlet_id),
            "version": order.version,
            "status": order.status,
            "channel": order.channel,  # 7c: POS orders are born CONFIRMED (version 1); the KDS shows the fulfilment
            "fulfilment": order.fulfilment,
            "table_no": order.table_no,
            "lines": _lines(items),
        },
    )


def order_rejected(order: Order) -> OutboxMessage:
    """7a: written in the reject's transaction (staff or the auto-reject job); refund_due_paise = all captured."""
    return OutboxMessage(
        topic=Topic.ORDERS_EVENTS.value,
        event_type=ORDER_REJECTED,
        aggregate_type=AGGREGATE,
        aggregate_id=str(order.id),
        aggregate_version=order.version,
        payload={
            "order_id": str(order.id),
            "outlet_id": str(order.outlet_id),
            "version": order.version,
            "status": order.status,
            "reason": order.reject_reason,
            "payment_method": order.payment_method,
            "refund_due_paise": order.refund_due_paise,
            "coupon_id": str(order.coupon_id) if order.coupon_id else None,
        },
    )


def order_status_changed(order: Order, from_status: str) -> OutboxMessage:
    """7a: CONFIRMED -> PREPARING -> READY -> DELIVERED (kitchen auto-advance or staff): trackers, notifications."""
    return OutboxMessage(
        topic=Topic.ORDERS_EVENTS.value,
        event_type=ORDER_STATUS_CHANGED,
        aggregate_type=AGGREGATE,
        aggregate_id=str(order.id),
        aggregate_version=order.version,
        payload={
            "order_id": str(order.id),
            "outlet_id": str(order.outlet_id),
            "version": order.version,
            "from_status": from_status,
            "status": order.status,
        },
    )
