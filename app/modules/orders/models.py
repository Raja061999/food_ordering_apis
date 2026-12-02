"""
PURPOSE:    orders (a FROZEN snapshot of what was sold, to whom, where, at which price and tax), order_items (one row
            per line with its own HSN, taxable value and GST heads), order_status_log (every status change) and
            order_revisions (5c: the state BEFORE each modification, Memento).
LAYER:      modules / orders (persistence)
DEPENDS ON: common.base.models, static_data (order_status, payment_methods, pricing)
USED BY:    modules.orders (builder, repository, service, router, changes), modules.checkout (placement), migrations
            0019 / 0022

RULES:
  - SNAPSHOT, never references to mutable data: customer name, address text + point + state, outlet GSTIN / state,
    product names / labels / HSN, every amount and the full breakdown (ADR 0020 section 3: orders are financial
    records, separate from identity; they still render after the customer is deleted).
  - Money is integer paise; one order per cart (UNIQUE cart_id) and per saga (UNIQUE checkout_saga_id).
  - Status changes: row lock (Phase 7 state machine) + a status-log row in the same transaction.
PII: customer_name, address and delivery_location (orders) and address / delivery_location (order_revisions) are
     personal data: never logged (logging redacts these keys); listed in app.common.pii.ERASURE_ALLOWLIST.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from geoalchemy2 import Geography
from sqlalchemy import CheckConstraint, ForeignKey, Index, Integer, SmallInteger, String, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.common.base.models import Base, OptimisticLockMixin, TimestampMixin, UUIDPrimaryKeyMixin
from app.common.static_data.order_status import OPEN_STATUSES, OrderStatus
from app.common.static_data.payment_methods import PaymentMethod, PaymentStatus, SalesChannel
from app.common.static_data.pos import Fulfilment
from app.modules.cart.models import (
    Cart,  # noqa: F401 - FK targets (orders.cart_id / coupon_id) in every process's metadata
)
from app.modules.coupons.models import Coupon  # noqa: F401

_STATUS = "status IN ('" + "', '".join(OrderStatus) + "')"
_METHOD = "payment_method IN ('" + "', '".join(PaymentMethod) + "')"
_PAY_STATUS = "payment_status IN ('" + "', '".join(PaymentStatus) + "')"
_CHANNEL = "channel IN ('" + "', '".join(SalesChannel) + "')"
_OPEN = "status IN ('" + "', '".join(sorted(OPEN_STATUSES)) + "')"
_FULFILMENT = "fulfilment IN ('" + "', '".join(Fulfilment) + "')"


class Order(UUIDPrimaryKeyMixin, TimestampMixin, OptimisticLockMixin, Base):
    """
    A placed order. Online: PENDING at placement, the outlet accepts / rejects it (7a). POS (7c): born CONFIRMED from a
    bill sent to the kitchen, maybe without a customer or an address (walk-in), paid at the counter (7c-2).
    """

    __tablename__ = "orders"

    # NULL only for a POS walk-in (7c; CHECK online_fields): an online order always has its customer
    customer_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("customers.id"), nullable=True)
    outlet_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("outlets.id"), nullable=False)
    cart_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("carts.id", ondelete="SET NULL"), nullable=True)
    checkout_saga_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)  # online only (CHECK online_fields)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default=OrderStatus.PENDING)
    channel: Mapped[str] = mapped_column(String(8), nullable=False, default=SalesChannel.ONLINE)
    # online: decided at checkout; POS: NULL until the bill is paid (7c-2)
    payment_method: Mapped[str | None] = mapped_column(String(8), nullable=True)
    payment_status: Mapped[str] = mapped_column(String(20), nullable=False)
    # ---- snapshot: who / where
    customer_name: Mapped[str] = mapped_column(String(120), nullable=False, info={"pii": True})
    # label, line1, line2, landmark, city, ...
    address: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True, info={"pii": True})  # POS: NULL
    delivery_location: Mapped[Any] = mapped_column(
        Geography(geometry_type="POINT", srid=4326, spatial_index=False), nullable=True, info={"pii": True}
    )
    outlet_gstin: Mapped[str] = mapped_column(String(15), nullable=False)
    outlet_state: Mapped[str] = mapped_column(String(2), nullable=False)
    place_of_supply_state: Mapped[str] = mapped_column(String(2), nullable=False)
    supply_kind: Mapped[str] = mapped_column(String(12), nullable=False)
    tax_mode: Mapped[str] = mapped_column(String(10), nullable=False)
    # ---- snapshot: money (integer paise)
    items_subtotal_paise: Mapped[int] = mapped_column(Integer, nullable=False)
    item_discount_paise: Mapped[int] = mapped_column(Integer, nullable=False)
    packaging_fee_paise: Mapped[int] = mapped_column(Integer, nullable=False)  # net of discount
    delivery_fee_paise: Mapped[int] = mapped_column(Integer, nullable=False)  # net of discount / waiver
    delivery_discount_paise: Mapped[int] = mapped_column(Integer, nullable=False)
    taxable_paise: Mapped[int] = mapped_column(Integer, nullable=False)
    cgst_paise: Mapped[int] = mapped_column(Integer, nullable=False)
    sgst_paise: Mapped[int] = mapped_column(Integer, nullable=False)
    igst_paise: Mapped[int] = mapped_column(Integer, nullable=False)
    grand_total_paise: Mapped[int] = mapped_column(Integer, nullable=False)
    wallet_applied_paise: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    payable_paise: Mapped[int] = mapped_column(Integer, nullable=False)
    # ---- coupon (ids for 5c / refunds; the code as shown)
    coupon_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("coupons.id"), default=None)
    coupon_code: Mapped[str | None] = mapped_column(String(32), default=None)
    coupon_redemption_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    rounding_strategy: Mapped[str] = mapped_column(String(16), nullable=False)
    pricing_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    breakdown: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)  # the full PricingOut, as shown
    placed_at: Mapped[datetime] = mapped_column(server_default=text("now()"), nullable=False)
    event_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)  # outbox aggregate_version
    # ---- 5c: modify / cancel while PENDING (ADR 0024)
    # RULE: the modify window runs from HERE (entering PENDING: COD at placement, ONLINE after the capture), never
    # from placed_at: a slow payment must not eat the window. Compared with the DB clock under the row lock.
    pending_at: Mapped[datetime] = mapped_column(server_default=text("now()"), nullable=False)
    captured_paise: Mapped[int] = mapped_column(Integer, nullable=False, default=0)  # ONLINE: the captured amount
    refunds_issued_paise: Mapped[int] = mapped_column(Integer, nullable=False, default=0)  # written by Phase 6
    # DERIVED, never accumulated: max(captured - payable, 0) - refunds issued (cancel: captured - refunds issued),
    # recomputed under the row lock on every modify / cancel (orders.money.refund_due)
    refund_due_paise: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    modification_count: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0)
    cancelled_at: Mapped[datetime | None] = mapped_column(default=None)
    cancel_reason: Mapped[str | None] = mapped_column(String(32), default=None)
    # 7a: the outlet said no (staff, or the auto-reject job after ORDER_ACCEPT_TIMEOUT_S)
    rejected_at: Mapped[datetime | None] = mapped_column(default=None)
    reject_reason: Mapped[str | None] = mapped_column(String(32), default=None)
    # 6b: refunds of this order go to the wallet (the customer asked at cancel time), not back to the gateway
    refund_to_wallet: Mapped[bool] = mapped_column(nullable=False, default=False, server_default="false")
    # the zone that priced the delivery fee: a modify keeps the fee while the destination stays in this zone
    delivery_zone_id: Mapped[uuid.UUID | None] = mapped_column(default=None)  # NULL: placed before 5c
    zone_fee_paise: Mapped[int | None] = mapped_column(Integer, default=None)
    zone_min_order_paise: Mapped[int | None] = mapped_column(Integer, default=None)
    # ---- 7c: counter sales (POS)
    fulfilment: Mapped[str] = mapped_column(
        String(10), nullable=False, default=Fulfilment.DELIVERY, server_default=Fulfilment.DELIVERY.value
    )
    table_no: Mapped[str | None] = mapped_column(String(10), default=None)  # DINE_IN
    pos_bill_id: Mapped[uuid.UUID | None] = mapped_column(default=None)  # the bill it came from (UNIQUE, no FK)

    __table_args__ = (
        CheckConstraint(_STATUS, name="status"),
        CheckConstraint(_METHOD, name="payment_method"),
        CheckConstraint(_PAY_STATUS, name="payment_status"),
        CheckConstraint(_CHANNEL, name="channel"),
        CheckConstraint(
            "items_subtotal_paise >= 0 AND item_discount_paise >= 0 AND packaging_fee_paise >= 0"
            " AND delivery_fee_paise >= 0 AND delivery_discount_paise >= 0 AND taxable_paise >= 0"
            " AND cgst_paise >= 0 AND sgst_paise >= 0 AND igst_paise >= 0 AND wallet_applied_paise >= 0"
            " AND payable_paise = grand_total_paise - wallet_applied_paise AND payable_paise >= 0",
            name="money",
        ),
        CheckConstraint(
            "captured_paise >= 0 AND refunds_issued_paise >= 0 AND refund_due_paise >= 0"
            " AND refund_due_paise + refunds_issued_paise <= captured_paise",
            name="refund_bounds",
        ),
        CheckConstraint("modification_count >= 0", name="modification_count"),
        CheckConstraint("(rejected_at IS NULL) = (reject_reason IS NULL)", name="reject_data"),
        CheckConstraint(_FULFILMENT, name="fulfilment"),
        # 7c: an online order has a customer, an address, a saga, a payment method and is delivered; a POS order has
        # its bill and is taken away / eaten in (customer, address, payment optional)
        CheckConstraint(
            "channel <> 'ONLINE' OR (customer_id IS NOT NULL AND address IS NOT NULL AND delivery_location IS NOT NULL"
            " AND checkout_saga_id IS NOT NULL AND payment_method IS NOT NULL AND fulfilment = 'DELIVERY')",
            name="online_fields",
        ),
        CheckConstraint(
            "channel <> 'POS' OR (pos_bill_id IS NOT NULL AND fulfilment IN ('TAKEAWAY', 'DINE_IN'))",
            name="pos_fields",
        ),
        # RULE: one order per checkout saga (the saga's ORDER_PLACED step is the ONLY writer) and per cart.
        Index("uq_orders_checkout_saga", "checkout_saga_id", unique=True),
        Index("uq_orders_cart", "cart_id", unique=True, postgresql_where=text("cart_id IS NOT NULL")),
        # RULE (7c, migration 0031 CONCURRENTLY): one order per POS bill (sending a bill twice is a no-op).
        Index("uq_orders_pos_bill", "pos_bill_id", unique=True, postgresql_where=text("pos_bill_id IS NOT NULL")),
        # PERF: "my orders" newest first (keyset on (placed_at, id)).
        Index("ix_orders_customer_placed", "customer_id", text("placed_at DESC"), text("id DESC")),
        # PERF: OrderPort.has_open_orders (account deletion) and Phase 7 queues: open orders only (small, partial).
        Index("ix_orders_customer_open", "customer_id", postgresql_where=text(_OPEN)),
        # PERF: Phase 6's refund queue (oldest first): only orders that owe money back are in it (partial, tiny).
        Index("ix_orders_refund_due", "updated_at", "id", postgresql_where=text("refund_due_paise > 0")),
        # PERF (7a, migration 0028): an outlet's live queue (status filter, oldest first): open orders only.
        Index("ix_orders_outlet_open", "outlet_id", "status", "placed_at", postgresql_where=text(_OPEN)),
        # PERF (7a, migration 0028): the auto-reject job (PENDING since before the cutoff): PENDING only.
        Index("ix_orders_pending_since", "pending_at", postgresql_where=text("status = 'PENDING'")),
    )


class OrderItem(Base):
    """One sold line: its own snapshot (name, HSN, price) and its own GST (taxable value + heads)."""

    __tablename__ = "order_items"

    order_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orders.id", ondelete="CASCADE"), primary_key=True)
    line_no: Mapped[int] = mapped_column(SmallInteger, primary_key=True)
    variant_id: Mapped[uuid.UUID] = mapped_column(nullable=False)  # no FK: a snapshot must outlive the catalog row
    product_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    label: Mapped[str] = mapped_column(String(80), nullable=False)
    hsn: Mapped[str] = mapped_column(String(8), nullable=False)
    qty: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    unit_price_paise: Mapped[int] = mapped_column(Integer, nullable=False)
    gross_paise: Mapped[int] = mapped_column(Integer, nullable=False)
    discount_paise: Mapped[int] = mapped_column(Integer, nullable=False)
    net_paise: Mapped[int] = mapped_column(Integer, nullable=False)
    tax_rate_bps: Mapped[int] = mapped_column(Integer, nullable=False)
    taxable_paise: Mapped[int] = mapped_column(Integer, nullable=False)
    cgst_paise: Mapped[int] = mapped_column(Integer, nullable=False)
    sgst_paise: Mapped[int] = mapped_column(Integer, nullable=False)
    igst_paise: Mapped[int] = mapped_column(Integer, nullable=False)
    total_paise: Mapped[int] = mapped_column(Integer, nullable=False)

    __table_args__ = (
        CheckConstraint("qty > 0", name="qty_positive"),
        CheckConstraint(
            "gross_paise = unit_price_paise * qty AND net_paise = gross_paise - discount_paise AND discount_paise >= 0",
            name="line_math",
        ),
    )


class OrderStatusLog(UUIDPrimaryKeyMixin, Base):
    """Every status change, written in the transaction that changes the status (the placement writes the first)."""

    __tablename__ = "order_status_log"

    order_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orders.id", ondelete="CASCADE"), nullable=False)
    from_status: Mapped[str | None] = mapped_column(String(20), default=None)  # NULL = placement
    to_status: Mapped[str] = mapped_column(String(20), nullable=False)
    actor_type: Mapped[str] = mapped_column(String(12), nullable=False)  # CUSTOMER | ADMIN | SYSTEM
    actor_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    reason: Mapped[str | None] = mapped_column(String(200), default=None)
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"), nullable=False)

    __table_args__ = (
        # PERF: an order's timeline (FK index too).
        Index("ix_order_status_log_order", "order_id", "created_at"),
    )


class OrderRevision(UUIDPrimaryKeyMixin, Base):
    """
    The order as it was BEFORE modification `revision_no` (Memento, ADR 0025): lines, totals, the pricing
    breakdown, the address snapshot and the coupon amount, plus who changed it and why. Written in the transaction of
    the modification; never updated. The order row is the live state; revisions are its history.
    """

    __tablename__ = "order_revisions"

    order_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orders.id", ondelete="CASCADE"), nullable=False)
    revision_no: Mapped[int] = mapped_column(SmallInteger, nullable=False)  # 1 = the state before the 1st modify
    order_version: Mapped[int] = mapped_column(Integer, nullable=False)  # orders.version of the captured state
    actor_type: Mapped[str] = mapped_column(String(12), nullable=False)  # CUSTOMER | ADMIN | SYSTEM
    actor_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    reason: Mapped[str] = mapped_column(String(32), nullable=False)
    items: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)
    totals: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    breakdown: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    pricing_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    # PII (erasure allowlist): the delivery address text and point as they were
    address: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, info={"pii": True})
    delivery_location: Mapped[Any] = mapped_column(
        Geography(geometry_type="POINT", srid=4326, spatial_index=False), nullable=False, info={"pii": True}
    )
    place_of_supply_state: Mapped[str] = mapped_column(String(2), nullable=False)
    coupon_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    coupon_code: Mapped[str | None] = mapped_column(String(32), default=None)
    coupon_item_discount_paise: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    coupon_delivery_discount_paise: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    payable_paise: Mapped[int] = mapped_column(Integer, nullable=False)
    refund_due_paise: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"), nullable=False)

    __table_args__ = (
        CheckConstraint("revision_no > 0", name="revision_no_positive"),
        # RULE + PERF: one row per (order, revision); GET /orders/{id}/revisions[/n] is an index range / probe.
        Index("uq_order_revisions_order_no", "order_id", "revision_no", unique=True),
    )
