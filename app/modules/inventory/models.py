"""
PURPOSE:    Inventory persistence (Phase 8a, ADR 0033):
            - inventory_items: the ingredient catalogue (head office), in whole base units, with its deduction rule;
            - recipe_lines: what one unit of a variant uses (the BOM);
            - inventory_stock: an outlet's stock of one item (on_hand, reserved, reorder level), the row every
              quantity change locks;
            - inventory_batches: what is physically there, per receipt (remaining, expiry), taken FEFO / FIFO;
            - stock_holds + stock_hold_lines: what an order being taken has reserved;
            - stock_ledger: every movement (append-only, a DB trigger);
            - 8b-2: wastage_entries (append-only, valued at batch cost), stock_transfers + lines + portions (the
              source batches each line came from, carried on to the destination);
            - 8c-1: stock_counts + stock_count_lines (a blind physical count, its variances, four eyes on posting).
LAYER:      modules / inventory (persistence)
DEPENDS ON: common.base.models, static_data.inventory
USED BY:    modules.inventory (recipes, stock, service, consumer, router), modules.purchasing (receiving: GRN
            batches, 8b-1), migrations 0034-0037

RULES (enforced by the DATABASE):
  - on_hand >= reserved >= 0 (CHECK stock_bounds); a batch's remaining is 0..received (CHECK)
  - one stock row per (outlet, item) (uq_inventory_stock_outlet_item); one hold per key (uq_stock_holds_key)
  - recipe and hold quantities are positive; one recipe line per (variant, item) (PK)
  - the ledger is append-only for every role (trigger stock_ledger_append_only)
PII: none.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.common.base.models import AuditMixin, Base, OptimisticLockMixin, TimestampMixin, UUIDPrimaryKeyMixin
from app.common.static_data.inventory import (
    MAX_EXPIRY_WARN_DAYS,
    BatchSource,
    CountStatus,
    DeductionRule,
    DigestKind,
    ExpiryStage,
    HoldStatus,
    LedgerKind,
    TransferStatus,
    Unit,
    WasteReason,
)

_UNIT = "unit IN ('" + "', '".join(Unit) + "')"
_RULE = "deduction_rule IN ('" + "', '".join(DeductionRule) + "')"
_HOLD = "status IN ('" + "', '".join(HoldStatus) + "')"
_KIND = "kind IN ('" + "', '".join(LedgerKind) + "')"
_SOURCE = "source IN ('" + "', '".join(BatchSource) + "')"
_DIGEST = "kind IN ('" + "', '".join(DigestKind) + "')"
_STAGE = "expiry_alert_stage IN ('" + "', '".join(ExpiryStage) + "')"


class InventoryItem(UUIDPrimaryKeyMixin, TimestampMixin, AuditMixin, OptimisticLockMixin, Base):
    """An ingredient (head-office catalogue, shared by every outlet)."""

    __tablename__ = "inventory_items"

    code: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    unit: Mapped[str] = mapped_column(String(4), nullable=False)
    deduction_rule: Mapped[str] = mapped_column(String(4), nullable=False, default=DeductionRule.FEFO)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    # 8c-2: days before its use-by date a batch is "expiring soon" (NULL: INVENTORY_EXPIRY_WARN_DAYS). Rice != curry.
    expiry_warn_days: Mapped[int | None] = mapped_column(SmallInteger, default=None)

    __table_args__ = (
        CheckConstraint(_UNIT, name="unit"),
        CheckConstraint(
            f"expiry_warn_days IS NULL OR expiry_warn_days BETWEEN 0 AND {MAX_EXPIRY_WARN_DAYS}",
            name="expiry_warn_days",
        ),
        CheckConstraint(_RULE, name="deduction_rule"),
        CheckConstraint("code ~ '^[A-Z0-9][A-Z0-9_-]{1,31}$'", name="code_format"),
        # RULE + PERF: an item by its code (admin lookup, recipe import).
        Index("uq_inventory_items_code", "code", unique=True),
    )


class RecipeLine(Base):
    """One ingredient of one unit of a variant (the variant's BOM)."""

    __tablename__ = "recipe_lines"

    variant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("product_variants.id", ondelete="CASCADE"), primary_key=True
    )
    item_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("inventory_items.id"), primary_key=True)
    qty: Mapped[int] = mapped_column(Integer, nullable=False)  # base units per ONE unit of the variant

    __table_args__ = (
        CheckConstraint("qty > 0", name="qty_positive"),
        # FK index (an item's recipes: "where is rice used?", deactivation checks).
        Index("ix_recipe_lines_item", "item_id"),
    )


class InventoryStock(UUIDPrimaryKeyMixin, TimestampMixin, OptimisticLockMixin, Base):
    """
    An outlet's stock of one item. Every quantity change (hold, release, consume, adjust) locks this row FOR UPDATE
    first, rows of one change in item-id order (no deadlock); settings changes (reorder level) use the version.
    """

    __tablename__ = "inventory_stock"

    outlet_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("outlets.id"), nullable=False)
    item_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("inventory_items.id"), nullable=False)
    on_hand: Mapped[int] = mapped_column(Integer, nullable=False, default=0)  # = sum of the batches' remaining
    reserved: Mapped[int] = mapped_column(Integer, nullable=False, default=0)  # = sum of HELD hold lines
    reorder_level: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # 8c-2: what a reorder tops the item up to (NULL: the 8b-1 heuristic, SUGGESTION_TARGET_FACTOR x reorder level)
    par_level: Mapped[int | None] = mapped_column(Integer, default=None)
    low_alerted: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")

    __table_args__ = (
        CheckConstraint("reserved >= 0 AND on_hand >= reserved", name="stock_bounds"),
        CheckConstraint("reorder_level >= 0", name="reorder_level"),
        # RULE (8c-2): a par below the reorder level would suggest nothing exactly when the item is low
        CheckConstraint("par_level IS NULL OR par_level >= reorder_level", name="par_level"),
        # RULE + PERF: one row per (outlet, item); the lock target of every quantity change.
        Index("uq_inventory_stock_outlet_item", "outlet_id", "item_id", unique=True),
        # FK index (an item's stock across outlets).
        Index("ix_inventory_stock_item", "item_id"),
    )


class InventoryBatch(UUIDPrimaryKeyMixin, TimestampMixin, OptimisticLockMixin, Base):
    """What is physically on the shelf from one receipt. Taken by the item's rule (FEFO / FIFO) until empty."""

    __tablename__ = "inventory_batches"

    outlet_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("outlets.id"), nullable=False)
    item_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("inventory_items.id"), nullable=False)
    source: Mapped[str] = mapped_column(String(12), nullable=False)
    qty_received: Mapped[int] = mapped_column(Integer, nullable=False)
    qty_remaining: Mapped[int] = mapped_column(Integer, nullable=False)
    expires_on: Mapped[date | None] = mapped_column(Date, default=None)
    received_at: Mapped[datetime] = mapped_column(server_default=text("now()"), nullable=False)
    # 8b-1: what the WHOLE batch cost (a GRN line: packs x price per pack); NULL = unknown (opening / adjustment).
    # Never per gram (Rs 45 / kg is 4.5 paise a gram): what is left is worth remaining x cost / received, rounded once.
    cost_paise: Mapped[int | None] = mapped_column(BigInteger, default=None)
    # 8c-2: the last expiry alert sent, monotonic NONE -> SOON -> EXPIRED (trigger: only forward; a change of
    # expires_on resets it to NONE). Not part of the ORM version: the job's write never fails a deduction's CAS.
    expiry_alert_stage: Mapped[str] = mapped_column(
        String(8), nullable=False, default=ExpiryStage.NONE, server_default=ExpiryStage.NONE.value
    )

    __table_args__ = (
        CheckConstraint(_SOURCE, name="source"),
        CheckConstraint(_STAGE, name="expiry_alert_stage"),
        CheckConstraint("qty_received > 0 AND qty_remaining BETWEEN 0 AND qty_received", name="qty_bounds"),
        CheckConstraint("cost_paise IS NULL OR cost_paise >= 0", name="cost_not_negative"),
        # PERF: the batches a deduction can take from (FEFO: expiry, then receipt), non-empty only: partial, small.
        Index(
            "ix_inventory_batches_open",
            "outlet_id",
            "item_id",
            "expires_on",
            "received_at",
            postgresql_where=text("qty_remaining > 0"),
        ),
        # PERF (8c-2): the expiry job's scan: batches with stock left, a use-by date and an alert still to send,
        # by use-by date (the job's range bound). Partial: alerted-EXPIRED and empty batches drop out.
        Index(
            "ix_inventory_batches_expiry_watch",
            "expires_on",
            "id",
            postgresql_where=text("qty_remaining > 0 AND expires_on IS NOT NULL AND expiry_alert_stage <> 'EXPIRED'"),
        ),
    )


class StockHold(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """What one order being taken has reserved at one outlet (key: the checkout saga's / the bill's)."""

    __tablename__ = "stock_holds"

    key: Mapped[str] = mapped_column(String(80), nullable=False)
    outlet_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("outlets.id"), nullable=False)
    status: Mapped[str] = mapped_column(String(10), nullable=False, default=HoldStatus.HELD)
    order_id: Mapped[uuid.UUID | None] = mapped_column(default=None)  # set when consumed (the order it fed)

    __table_args__ = (
        CheckConstraint(_HOLD, name="status"),
        # RULE: the same key again = the same hold (a retried saga step reserves once).
        Index("uq_stock_holds_key", "key", unique=True),
    )


class StockHoldLine(Base):
    __tablename__ = "stock_hold_lines"

    hold_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("stock_holds.id", ondelete="CASCADE"), primary_key=True)
    item_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("inventory_items.id"), primary_key=True)
    qty: Mapped[int] = mapped_column(Integer, nullable=False)

    __table_args__ = (CheckConstraint("qty > 0", name="qty_positive"),)


class StockLedgerEntry(UUIDPrimaryKeyMixin, Base):
    """One movement (append-only). on_hand_after / reserved_after = the stock row right after it (replayable)."""

    __tablename__ = "stock_ledger"

    outlet_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("outlets.id"), nullable=False)
    item_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("inventory_items.id"), nullable=False)
    batch_id: Mapped[uuid.UUID | None] = mapped_column(default=None)  # CONSUME / ADJUST_* / GRN: the batch touched
    kind: Mapped[str] = mapped_column(String(12), nullable=False)
    on_hand_delta: Mapped[int] = mapped_column(Integer, nullable=False)
    reserved_delta: Mapped[int] = mapped_column(Integer, nullable=False)
    on_hand_after: Mapped[int] = mapped_column(Integer, nullable=False)
    reserved_after: Mapped[int] = mapped_column(Integer, nullable=False)
    # stock_hold | adjustment | goods_receipt | wastage | stock_transfer
    reference_type: Mapped[str] = mapped_column(String(16), nullable=False)
    reference_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    actor_type: Mapped[str] = mapped_column(String(12), nullable=False)
    actor_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    reason: Mapped[str | None] = mapped_column(String(200), default=None)
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"), nullable=False)

    __table_args__ = (
        CheckConstraint(_KIND, name="kind"),
        CheckConstraint("on_hand_after >= 0 AND reserved_after >= 0", name="after_bounds"),
        CheckConstraint("on_hand_delta <> 0 OR reserved_delta <> 0", name="moves_something"),
        # PERF: an item's movements at an outlet, newest first (keyset on id: UUIDv7 = creation order).
        Index("ix_stock_ledger_outlet_item", "outlet_id", "item_id", text("id DESC")),
    )


# ================================================================ 8b-2: wastage, transfers (ADR 0035)
_WASTE = "reason IN ('" + "', '".join(WasteReason) + "')"
_TRANSFER = "status IN ('" + "', '".join(TransferStatus) + "')"


class WastageEntry(UUIDPrimaryKeyMixin, Base):
    """
    Stock thrown away at an outlet (append-only), valued at batch cost. A hand-recorded entry has WASTAGE ledger rows
    (one per batch touched); a TRANSIT_LOSS entry (a short transfer receipt) has none: those goods already left the
    source and never reached the destination's stock.
    """

    __tablename__ = "wastage_entries"

    outlet_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("outlets.id"), nullable=False)
    item_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("inventory_items.id"), nullable=False)
    qty: Mapped[int] = mapped_column(Integer, nullable=False)
    reason: Mapped[str] = mapped_column(String(12), nullable=False)
    note: Mapped[str | None] = mapped_column(String(200), default=None)
    value_paise: Mapped[int] = mapped_column(BigInteger, nullable=False)  # at batch cost (known costs only)
    unvalued_qty: Mapped[int] = mapped_column(Integer, nullable=False, default=0)  # from batches without a cost
    batch_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("inventory_batches.id"), default=None)  # named
    transfer_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("stock_transfers.id"), default=None)
    actor_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"), nullable=False)

    __table_args__ = (
        CheckConstraint(_WASTE, name="reason"),
        CheckConstraint("qty > 0 AND value_paise >= 0 AND unvalued_qty BETWEEN 0 AND qty", name="amounts"),
        CheckConstraint("(reason = 'TRANSIT_LOSS') = (transfer_id IS NOT NULL)", name="transit_loss_has_transfer"),
        # PERF: an outlet's wastage, newest first (keyset on id: UUIDv7 = creation order); the totals per reason.
        Index("ix_wastage_entries_outlet", "outlet_id", text("id DESC")),
        # FK indexes (partial: most entries name no batch / transfer).
        Index("ix_wastage_entries_batch", "batch_id", postgresql_where=text("batch_id IS NOT NULL")),
        Index("ix_wastage_entries_transfer", "transfer_id", postgresql_where=text("transfer_id IS NOT NULL")),
        Index("ix_wastage_entries_item", "item_id"),
    )


class StockTransfer(UUIDPrimaryKeyMixin, TimestampMixin, OptimisticLockMixin, Base):
    """
    Goods moving from one outlet to another. Dispatch (the source's stock leaves, by each item's rule) ->
    IN_TRANSIT -> RECEIVED at the destination (new batches with the same use-by dates and cost shares; a shortfall
    is TRANSIT_LOSS) or CANCELLED (back into the source's original batches). Every step locks this row FOR UPDATE
    first, then ONE outlet's stock rows in item-id order: no cross-outlet lock.
    """

    __tablename__ = "stock_transfers"

    from_outlet_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("outlets.id"), nullable=False)
    to_outlet_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("outlets.id"), nullable=False)
    status: Mapped[str] = mapped_column(String(12), nullable=False, default=TransferStatus.IN_TRANSIT)
    idempotency_key: Mapped[str] = mapped_column(String(80), nullable=False)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    note: Mapped[str | None] = mapped_column(String(200), default=None)
    value_paise: Mapped[int] = mapped_column(BigInteger, nullable=False)  # what left the source, at cost
    received_value_paise: Mapped[int | None] = mapped_column(BigInteger, default=None)  # arrived (RECEIVED)
    dispatched_by: Mapped[uuid.UUID] = mapped_column(nullable=False)
    received_by: Mapped[uuid.UUID | None] = mapped_column(default=None)
    received_at: Mapped[datetime | None] = mapped_column(default=None)
    cancelled_by: Mapped[uuid.UUID | None] = mapped_column(default=None)
    cancel_reason: Mapped[str | None] = mapped_column(String(200), default=None)

    __table_args__ = (
        CheckConstraint(_TRANSFER, name="status"),
        CheckConstraint("from_outlet_id <> to_outlet_id", name="two_outlets"),
        CheckConstraint("(status = 'RECEIVED') = (received_by IS NOT NULL)", name="received_has_receiver"),
        CheckConstraint("(status = 'CANCELLED') = (cancelled_by IS NOT NULL)", name="cancelled_has_canceller"),
        CheckConstraint(
            "value_paise >= 0 AND (received_value_paise IS NULL OR received_value_paise BETWEEN 0 AND value_paise)",
            name="value_bounds",
        ),
        # RULE + PERF: one transfer per (source, Idempotency-Key); a source's transfers (the prefix).
        Index("uq_stock_transfers_from_key", "from_outlet_id", "idempotency_key", unique=True),
        # PERF: an outlet's outgoing / incoming transfers, newest first.
        Index("ix_stock_transfers_from", "from_outlet_id", text("id DESC")),
        Index("ix_stock_transfers_to", "to_outlet_id", text("id DESC")),
    )


class StockTransferLine(UUIDPrimaryKeyMixin, Base):
    """One ingredient on a transfer: sent, and (once RECEIVED) what arrived."""

    __tablename__ = "stock_transfer_lines"

    transfer_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("stock_transfers.id", ondelete="CASCADE"), nullable=False)
    item_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("inventory_items.id"), nullable=False)
    qty_sent: Mapped[int] = mapped_column(Integer, nullable=False)
    qty_received: Mapped[int | None] = mapped_column(Integer, default=None)

    __table_args__ = (
        CheckConstraint("qty_sent > 0 AND (qty_received IS NULL OR qty_received BETWEEN 0 AND qty_sent)", name="qty"),
        # RULE + PERF: an item once per transfer; a transfer's lines (the prefix).
        Index("uq_stock_transfer_lines_transfer_item", "transfer_id", "item_id", unique=True),
        Index("ix_stock_transfer_lines_item", "item_id"),  # FK
    )


class StockTransferPortion(UUIDPrimaryKeyMixin, Base):
    """
    The part of one SOURCE batch that went into a line: its qty, use-by date, original receipt time and cost share,
    so the destination's batch (or the source's, on cancel) carries them on.
    """

    __tablename__ = "stock_transfer_portions"

    line_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("stock_transfer_lines.id", ondelete="CASCADE"), nullable=False
    )
    source_batch_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("inventory_batches.id"), nullable=False)
    qty: Mapped[int] = mapped_column(Integer, nullable=False)
    expires_on: Mapped[date | None] = mapped_column(Date, default=None)
    batch_received_at: Mapped[datetime] = mapped_column(nullable=False)  # the source batch's: FIFO order carries on
    cost_paise: Mapped[int | None] = mapped_column(BigInteger, default=None)  # NULL: the source batch had no cost
    qty_received: Mapped[int | None] = mapped_column(Integer, default=None)
    dest_batch_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("inventory_batches.id"), default=None)

    __table_args__ = (
        CheckConstraint("qty > 0 AND (qty_received IS NULL OR qty_received BETWEEN 0 AND qty)", name="qty"),
        CheckConstraint("cost_paise IS NULL OR cost_paise >= 0", name="cost_not_negative"),
        Index("ix_stock_transfer_portions_line", "line_id"),  # a line's portions (FK)
        Index("ix_stock_transfer_portions_source", "source_batch_id"),  # FK
        Index(
            "ix_stock_transfer_portions_dest", "dest_batch_id", postgresql_where=text("dest_batch_id IS NOT NULL")
        ),  # FK
    )


# ================================================================ 8c-1: stock counts (ADR 0036)
_COUNT = "status IN ('" + "', '".join(CountStatus) + "')"
_LIVE = "status IN ('OPEN', 'SUBMITTED')"


class StockCount(UUIDPrimaryKeyMixin, TimestampMixin, OptimisticLockMixin, Base):
    """
    A physical count of (some of) an outlet's ingredients. OPEN (lines counted blind; each line keeps the system
    quantity at the moment it was counted) -> SUBMITTED (variances shown) -> POSTED (counted - system applied to
    TODAY's stock, so movements while counting are kept) or CANCELLED. One live (OPEN / SUBMITTED) count per outlet.
    """

    __tablename__ = "stock_counts"

    outlet_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("outlets.id"), nullable=False)
    status: Mapped[str] = mapped_column(String(10), nullable=False, default=CountStatus.OPEN)
    full: Mapped[bool] = mapped_column(Boolean, nullable=False)  # every stocked item (True) or chosen ones (cycle)
    note: Mapped[str | None] = mapped_column(String(200), default=None)
    opened_by: Mapped[uuid.UUID] = mapped_column(nullable=False)
    submitted_by: Mapped[uuid.UUID | None] = mapped_column(default=None)
    submitted_at: Mapped[datetime | None] = mapped_column(default=None)
    posted_by: Mapped[uuid.UUID | None] = mapped_column(default=None)
    posted_at: Mapped[datetime | None] = mapped_column(default=None)
    cancelled_by: Mapped[uuid.UUID | None] = mapped_column(default=None)
    cancel_reason: Mapped[str | None] = mapped_column(String(200), default=None)
    # set when POSTED: at cost (gains at the item's latest known cost here); review = four eyes was required
    loss_value_paise: Mapped[int | None] = mapped_column(BigInteger, default=None)
    gain_value_paise: Mapped[int | None] = mapped_column(BigInteger, default=None)
    needs_review: Mapped[bool | None] = mapped_column(Boolean, default=None)

    __table_args__ = (
        CheckConstraint(_COUNT, name="status"),
        CheckConstraint(
            "CASE status WHEN 'OPEN' THEN submitted_by IS NULL WHEN 'CANCELLED' THEN true "
            "ELSE submitted_by IS NOT NULL END",
            name="submitted_has_by",
        ),
        CheckConstraint(
            "(status = 'POSTED') = (posted_by IS NOT NULL AND loss_value_paise IS NOT NULL "
            "AND gain_value_paise IS NOT NULL AND needs_review IS NOT NULL)",
            name="posted_complete",
        ),
        CheckConstraint("(status = 'CANCELLED') = (cancelled_by IS NOT NULL)", name="cancelled_has_canceller"),
        CheckConstraint("loss_value_paise >= 0 AND gain_value_paise >= 0", name="values"),
        # RULE: four eyes on a large count: the poster opened / submitted neither (the counters: checked by the API)
        CheckConstraint(
            "needs_review IS NOT TRUE OR (posted_by <> opened_by AND posted_by <> submitted_by)", name="four_eyes"
        ),
        # RULE: one live count per outlet (two counts of the same item would apply its difference twice)
        Index("uq_stock_counts_live_outlet", "outlet_id", unique=True, postgresql_where=text(_LIVE)),
        # PERF: an outlet's counts, newest first (keyset on id).
        Index("ix_stock_counts_outlet", "outlet_id", text("id DESC")),
    )


class StockCountLine(UUIDPrimaryKeyMixin, Base):
    """
    One item on a count: what was counted, the system quantity when it was counted, and once POSTED the difference
    applied and its value.
    """

    __tablename__ = "stock_count_lines"

    count_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("stock_counts.id", ondelete="CASCADE"), nullable=False)
    item_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("inventory_items.id"), nullable=False)
    counted_qty: Mapped[int | None] = mapped_column(Integer, default=None)
    system_qty: Mapped[int | None] = mapped_column(Integer, default=None)  # on_hand at the moment it was counted
    counted_by: Mapped[uuid.UUID | None] = mapped_column(default=None)
    counted_at: Mapped[datetime | None] = mapped_column(default=None)
    applied_qty: Mapped[int | None] = mapped_column(Integer, default=None)  # POSTED: counted - system (signed)
    value_paise: Mapped[int | None] = mapped_column(BigInteger, default=None)  # POSTED: |difference| at cost
    unvalued_qty: Mapped[int | None] = mapped_column(Integer, default=None)  # POSTED: part with no known cost

    __table_args__ = (
        CheckConstraint(
            "(counted_qty IS NULL) = (system_qty IS NULL) AND (counted_qty IS NULL) = (counted_by IS NULL)",
            name="counted_together",
        ),
        CheckConstraint("counted_qty >= 0 AND system_qty >= 0", name="qty_not_negative"),
        CheckConstraint(
            "applied_qty IS NULL OR (applied_qty = counted_qty - system_qty AND value_paise >= 0 "
            "AND unvalued_qty BETWEEN 0 AND abs(applied_qty))",
            name="applied",
        ),
        # RULE + PERF: an item once per count; a count's lines (the prefix).
        Index("uq_stock_count_lines_count_item", "count_id", "item_id", unique=True),
        Index("ix_stock_count_lines_item", "item_id"),  # FK
    )


# ================================================================ 8c-2: low-stock digests (ADR 0037)
class InventoryDigestRun(UUIDPrimaryKeyMixin, Base):
    """
    One digest sent (or found empty) for an outlet's LOCAL day: the dedupe key of the hourly digest job, inserted
    ON CONFLICT DO NOTHING in the same transaction as its outbox row (no row inserted = someone already did it).
    Pruned by retention after INVENTORY_DIGEST_RUN_RETENTION_DAYS.
    """

    __tablename__ = "inventory_digest_runs"

    outlet_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("outlets.id", ondelete="CASCADE"), nullable=False)
    local_date: Mapped[date] = mapped_column(Date, nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    items: Mapped[int] = mapped_column(Integer, nullable=False)  # how many were listed (0: nothing low, no event)
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"), nullable=False)

    __table_args__ = (
        CheckConstraint(_DIGEST, name="kind"),
        CheckConstraint("items >= 0", name="items"),
        # RULE: one digest per (outlet, local day, kind)
        Index("uq_inventory_digest_runs_outlet_day", "outlet_id", "local_date", "kind", unique=True),
    )
