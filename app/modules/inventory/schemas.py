"""
PURPOSE:    Request / response models of the inventory admin API (Phase 8a; wastage, transfers: 8b-2; stock counts:
            8c-1).
LAYER:      modules / inventory (HTTP schemas)
DEPENDS ON: pydantic, inventory (models, valuation), static_data.inventory
USED BY:    inventory.router_admin
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import date, datetime
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.common.static_data.inventory import (
    MAX_COUNT_LINES,
    MAX_EXPIRY_WARN_DAYS,
    MAX_TRANSFER_LINES,
    CountStatus,
    DeductionRule,
    Unit,
    WasteReason,
)
from app.modules.inventory.models import (
    InventoryBatch,
    InventoryItem,
    InventoryStock,
    StockCount,
    StockCountLine,
    StockLedgerEntry,
    StockTransfer,
    StockTransferLine,
    StockTransferPortion,
    WastageEntry,
)
from app.modules.inventory.valuation import batch_value

MAX_QTY = 100_000_000  # 100 t / 100 kl / 100 M pieces: a typo guard, not a business limit


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ItemIn(_In):
    code: Annotated[
        str, StringConstraints(strip_whitespace=True, to_upper=True, pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{1,31}$")
    ] = Field(examples=["RICE-BASMATI"])
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=120)] = Field(
        examples=["Basmati rice"]
    )
    unit: Unit = Field(examples=["g"], description="Base unit; every quantity of the item is a whole number of it")
    deduction_rule: DeductionRule = Field(default=DeductionRule.FEFO, examples=["FIFO"])


class ItemPatchIn(_In):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=120)] | None = None
    deduction_rule: DeductionRule | None = None
    is_active: bool | None = None
    expiry_warn_days: int | None = Field(
        default=None,
        ge=0,
        le=MAX_EXPIRY_WARN_DAYS,
        examples=[1],
        description="8c-2: days before use-by that a batch is 'expiring soon'; null = the global default",
    )
    expected_version: int | None = Field(default=None, description="The version you saw (409 if it changed)")


class ItemOut(BaseModel):
    id: uuid.UUID
    code: str
    name: str
    unit: str
    deduction_rule: str
    is_active: bool
    expiry_warn_days: int | None = Field(description="8c-2: null = INVENTORY_EXPIRY_WARN_DAYS")
    version: int

    @classmethod
    def of(cls, item: InventoryItem) -> ItemOut:
        return cls.model_validate(item, from_attributes=True)


class RecipeLineIn(_In):
    item_id: uuid.UUID
    qty: int = Field(gt=0, le=MAX_QTY, examples=[300], description="Base units of the item per ONE unit sold")


class RecipeIn(_In):
    lines: list[RecipeLineIn] = Field(max_length=50, description="Empty = the variant is not tracked")


class RecipeLineOut(BaseModel):
    item_id: uuid.UUID
    code: str
    name: str
    unit: str
    qty: int


class RecipeOut(BaseModel):
    variant_id: uuid.UUID
    tracked: bool = Field(description="false: no recipe (a combo may still be tracked through its components)")
    lines: list[RecipeLineOut]


class StockOut(BaseModel):
    item_id: uuid.UUID
    code: str
    name: str
    unit: str
    on_hand: int
    reserved: int = Field(description="Held by orders being taken / not cooked yet")
    available: int = Field(description="on_hand - reserved: what a new order can still get")
    reorder_level: int
    par_level: int | None = Field(description="8c-2: what a reorder tops up to; null = 2 x the reorder level")
    low: bool = Field(description="available < reorder_level")
    version: int

    @classmethod
    def of(cls, stock: InventoryStock, item: InventoryItem) -> StockOut:
        available = stock.on_hand - stock.reserved
        return cls(
            item_id=item.id,
            code=item.code,
            name=item.name,
            unit=item.unit,
            on_hand=stock.on_hand,
            reserved=stock.reserved,
            available=available,
            reorder_level=stock.reorder_level,
            par_level=stock.par_level,
            low=available < stock.reorder_level,
            version=stock.version,
        )


class BatchOut(BaseModel):
    id: uuid.UUID
    source: str = Field(examples=["GRN"])
    qty_received: int
    qty_remaining: int
    expires_on: date | None
    received_at: datetime
    cost_paise: int | None = Field(
        description="What the whole batch cost (GRN); null for opening / adjustments, or without "
        "inventory:valuation_read (8c-2)"
    )
    value_paise: int | None = Field(
        description="What is left is worth: remaining x cost / received, rounded once (null as cost_paise)"
    )

    @classmethod
    def of(cls, batch: InventoryBatch, *, costs: bool = True) -> BatchOut:
        return cls(
            id=batch.id,
            source=batch.source,
            qty_received=batch.qty_received,
            qty_remaining=batch.qty_remaining,
            expires_on=batch.expires_on,
            received_at=batch.received_at,
            cost_paise=batch.cost_paise if costs else None,
            value_paise=batch_value(batch.qty_remaining, batch.qty_received, batch.cost_paise) if costs else None,
        )


class StockDetailOut(StockOut):
    deduction_rule: str
    batches: list[BatchOut] = Field(description="Open batches in FEFO order (expiry, then receipt)")


class ReorderIn(_In):
    reorder_level: int = Field(ge=0, le=MAX_QTY, examples=[5000])
    par_level: int | None = Field(
        default=None,
        ge=0,
        le=MAX_QTY,
        examples=[12000],
        description="8c-2: what a reorder tops up to (>= reorder_level); omitted = unchanged, null = cleared",
    )
    expected_version: int | None = Field(default=None, description="The stock row version you saw (409 if it changed)")


class AdjustIn(_In):
    delta: int = Field(ge=-MAX_QTY, le=MAX_QTY, examples=[25000], description="+ in (a new batch) / - out")
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=200)] = Field(
        examples=["Opening stock"]
    )
    expires_on: date | None = Field(default=None, description="For delta > 0 (a perishable's use-by date)")

    @model_validator(mode="after")
    def _check(self) -> AdjustIn:
        if self.delta == 0:
            raise ValueError("delta must not be 0")
        if self.delta < 0 and self.expires_on is not None:
            raise ValueError("expires_on is for stock coming in")
        return self


class LedgerOut(BaseModel):
    id: uuid.UUID
    kind: str = Field(examples=["CONSUME"])
    batch_id: uuid.UUID | None
    on_hand_delta: int
    reserved_delta: int
    on_hand_after: int
    reserved_after: int
    reference_type: str
    reference_id: uuid.UUID
    actor_type: str
    actor_id: uuid.UUID | None
    reason: str | None
    created_at: datetime

    @classmethod
    def of(cls, row: StockLedgerEntry) -> LedgerOut:
        return cls.model_validate(row, from_attributes=True)


# ================================================================ 8b-2: wastage, transfers
class WastageIn(_In):
    qty: int = Field(gt=0, le=MAX_QTY, examples=[500], description="Base units thrown away")
    reason: WasteReason = Field(examples=["EXPIRED"], description="Not TRANSIT_LOSS (a short transfer records that)")
    note: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)] | None = None
    batch_id: uuid.UUID | None = Field(default=None, description="Throw away from THIS batch (e.g. the expired one)")


class WastageOut(BaseModel):
    id: uuid.UUID
    item_id: uuid.UUID
    code: str
    name: str
    unit: str
    qty: int
    reason: str
    note: str | None
    value_paise: int = Field(description="At batch cost")
    unvalued_qty: int = Field(description="Of qty, from batches with no known cost (opening / adjustments)")
    batch_id: uuid.UUID | None
    transfer_id: uuid.UUID | None = Field(description="TRANSIT_LOSS: the short transfer")
    actor_id: uuid.UUID | None
    created_at: datetime

    @classmethod
    def of(cls, e: WastageEntry, item: InventoryItem) -> WastageOut:
        return cls(
            id=e.id,
            item_id=item.id,
            code=item.code,
            name=item.name,
            unit=item.unit,
            qty=e.qty,
            reason=e.reason,
            note=e.note,
            value_paise=e.value_paise,
            unvalued_qty=e.unvalued_qty,
            batch_id=e.batch_id,
            transfer_id=e.transfer_id,
            actor_id=e.actor_id,
            created_at=e.created_at,
        )


class WastageTotalOut(BaseModel):
    reason: str
    value_paise: int
    entries: int


class WastageListOut(BaseModel):
    totals: list[WastageTotalOut] = Field(description="Per reason, over the same filter (not only this page)")
    entries: list[WastageOut]


class TransferLineIn(_In):
    item_id: uuid.UUID
    qty: int = Field(gt=0, le=MAX_QTY, examples=[2000], description="Base units to send")


class TransferIn(_In):
    to_outlet_id: uuid.UUID
    lines: list[TransferLineIn] = Field(min_length=1, max_length=MAX_TRANSFER_LINES)
    note: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)] | None = None


class ReceiveLineIn(_In):
    item_id: uuid.UUID
    qty_received: int = Field(ge=0, le=MAX_QTY, description="What arrived (0 up to what was sent)")


class TransferReceiveIn(_In):
    version: int = Field(description="The version you saw (409 STALE_VERSION if it changed)")
    lines: list[ReceiveLineIn] = Field(
        default_factory=list,
        max_length=MAX_TRANSFER_LINES,
        description="Only items that arrived SHORT; others: in full",
    )


class TransferCancelIn(_In):
    version: int
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=200)]


class TransferOut(BaseModel):
    id: uuid.UUID
    from_outlet_id: uuid.UUID
    to_outlet_id: uuid.UUID
    status: str = Field(examples=["IN_TRANSIT"])
    note: str | None
    value_paise: int = Field(description="What left the source, at cost")
    received_value_paise: int | None = Field(description="What reached the destination, at cost (RECEIVED)")
    dispatched_by: uuid.UUID
    created_at: datetime
    received_by: uuid.UUID | None
    received_at: datetime | None
    cancelled_by: uuid.UUID | None
    cancel_reason: str | None
    version: int
    replayed: bool = Field(default=False, description="true: the same Idempotency-Key was seen; nothing was sent")

    @classmethod
    def of(cls, t: StockTransfer, *, replayed: bool = False) -> TransferOut:
        return cls(
            id=t.id,
            from_outlet_id=t.from_outlet_id,
            to_outlet_id=t.to_outlet_id,
            status=t.status,
            note=t.note,
            value_paise=t.value_paise,
            received_value_paise=t.received_value_paise,
            dispatched_by=t.dispatched_by,
            created_at=t.created_at,
            received_by=t.received_by,
            received_at=t.received_at,
            cancelled_by=t.cancelled_by,
            cancel_reason=t.cancel_reason,
            version=t.version,
            replayed=replayed,
        )


class PortionOut(BaseModel):
    source_batch_id: uuid.UUID
    qty: int
    expires_on: date | None
    cost_paise: int | None
    qty_received: int | None
    dest_batch_id: uuid.UUID | None

    @classmethod
    def of(cls, p: StockTransferPortion) -> PortionOut:
        return cls.model_validate(p, from_attributes=True)


class TransferLineOut(BaseModel):
    item_id: uuid.UUID
    code: str
    name: str
    unit: str
    qty_sent: int
    qty_received: int | None
    portions: list[PortionOut] = Field(description="The source batches it came from (use-by date, cost share)")


class TransferDetailOut(TransferOut):
    lines: list[TransferLineOut]

    @classmethod
    def build(
        cls,
        t: StockTransfer,
        lines: Sequence[tuple[StockTransferLine, InventoryItem]],
        portions: Sequence[StockTransferPortion],
        *,
        replayed: bool = False,
    ) -> TransferDetailOut:
        of_line: dict[uuid.UUID, list[PortionOut]] = {}
        for p in portions:
            of_line.setdefault(p.line_id, []).append(PortionOut.of(p))
        return cls(
            **TransferOut.of(t, replayed=replayed).model_dump(),
            lines=[
                TransferLineOut(
                    item_id=i.id,
                    code=i.code,
                    name=i.name,
                    unit=i.unit,
                    qty_sent=ln.qty_sent,
                    qty_received=ln.qty_received,
                    portions=of_line.get(ln.id, []),
                )
                for ln, i in lines
            ],
        )


# ================================================================ 8c-1: stock counts
class CountOpenIn(_In):
    item_ids: list[uuid.UUID] | None = Field(
        default=None,
        min_length=1,
        max_length=MAX_COUNT_LINES,
        description="Omit for a FULL count (every active item this outlet holds stock of); a list for a cycle count",
    )
    note: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)] | None = None


class CountLineIn(_In):
    item_id: uuid.UUID
    counted_qty: int = Field(ge=0, le=MAX_QTY, examples=[4200], description="What is physically there, base units")


class CountRecordIn(_In):
    lines: list[CountLineIn] = Field(min_length=1, max_length=MAX_COUNT_LINES)

    @model_validator(mode="after")
    def _once(self) -> CountRecordIn:
        if len({ln.item_id for ln in self.lines}) != len(self.lines):
            raise ValueError("each item once")
        return self


class CountVersionIn(_In):
    version: int = Field(description="The version you saw (409 STALE_VERSION if it changed)")


class CountCancelIn(CountVersionIn):
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=200)]


class CountOut(BaseModel):
    id: uuid.UUID
    outlet_id: uuid.UUID
    status: str = Field(examples=["SUBMITTED"])
    full: bool = Field(description="true: every stocked item; false: a cycle count of chosen items")
    note: str | None
    opened_by: uuid.UUID
    created_at: datetime
    submitted_by: uuid.UUID | None
    submitted_at: datetime | None
    posted_by: uuid.UUID | None
    posted_at: datetime | None
    cancelled_by: uuid.UUID | None
    cancel_reason: str | None
    loss_value_paise: int | None = Field(description="POSTED: what the missing stock was worth, at batch cost")
    gain_value_paise: int | None = Field(description="POSTED: what the found stock is costed at")
    needs_review: bool | None = Field(description="POSTED: it needed a second person (four eyes)")
    version: int

    @classmethod
    def of(cls, c: StockCount) -> CountOut:
        return cls.model_validate(c, from_attributes=True)


class CountLineOut(BaseModel):
    item_id: uuid.UUID
    code: str
    name: str
    unit: str
    counted_qty: int | None
    counted_at: datetime | None
    system_qty: int | None = Field(description="Hidden (null) while the count is OPEN: the count is blind")
    variance_qty: int | None = Field(description="counted - system; hidden while OPEN")
    applied_qty: int | None = Field(description="POSTED: what was applied to stock (= variance)")
    value_paise: int | None = Field(description="POSTED: the difference at cost")
    unvalued_qty: int | None = Field(description="POSTED: part of the difference with no known cost")


class CountDetailOut(CountOut):
    lines: list[CountLineOut]
    counted_lines: int

    @classmethod
    def build(cls, c: StockCount, lines: Sequence[tuple[StockCountLine, InventoryItem]]) -> CountDetailOut:
        blind = c.status == CountStatus.OPEN

        def line(ln: StockCountLine, i: InventoryItem) -> CountLineOut:
            seen = not blind and ln.counted_qty is not None and ln.system_qty is not None
            return CountLineOut(
                item_id=i.id,
                code=i.code,
                name=i.name,
                unit=i.unit,
                counted_qty=ln.counted_qty,
                counted_at=ln.counted_at,
                system_qty=ln.system_qty if seen else None,
                variance_qty=(ln.counted_qty or 0) - (ln.system_qty or 0) if seen else None,
                applied_qty=ln.applied_qty,
                value_paise=ln.value_paise,
                unvalued_qty=ln.unvalued_qty,
            )

        return cls(
            **CountOut.of(c).model_dump(),
            lines=[line(ln, i) for ln, i in lines],
            counted_lines=sum(1 for ln, _ in lines if ln.counted_qty is not None),
        )


# ================================================================ 8c-2: valuation (ADR 0037)
class ValuationItemOut(BaseModel):
    item_id: uuid.UUID
    code: str
    name: str
    unit: str
    on_hand_qty: int = Field(description="Everything on the shelf (usable + expired)")
    usable_costed_qty: int = Field(description="Unexpired, in batches whose cost is known")
    usable_value_paise: int = Field(description="Their value: per batch remaining x cost / received, half up once")
    uncosted_qty: int = Field(description="Unexpired, cost unknown (opening stock, adjustments): not valued")
    expired_qty: int = Field(description="Past its use-by date: NOT a usable asset, reported separately")
    expired_value_paise: int = Field(description="What the expired, costed part cost (the write-off to expect)")
    expired_uncosted_qty: int
    unbatched_qty: int = Field(description="on_hand - sum of the batches' remaining: expected 0 (verify_inventory)")
    costing_method: str = Field(examples=["BATCH_COST"])


class ValuationTotalsOut(BaseModel):
    items: int
    usable_value_paise: int
    expired_value_paise: int
    items_with_uncosted: int
    items_with_expired: int
    items_unbatched: int


class OutletValuationOut(BaseModel):
    outlet_id: uuid.UUID
    costing_method: str = Field(examples=["BATCH_COST"])
    totals: ValuationTotalsOut = Field(description="Over EVERY item of the outlet (not just this page)")
    items: list[ValuationItemOut]
    next_after: str | None = Field(description="Pass as `after` for the next page (item code); null = last page")


class OutletValuationSummaryOut(BaseModel):
    outlet_id: uuid.UUID
    code: str
    name: str
    usable_value_paise: int
    expired_value_paise: int
    items_with_uncosted: int
    items_with_expired: int
    items_with_batches: int
    costing_method: str
