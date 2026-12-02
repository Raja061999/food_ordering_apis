"""
PURPOSE:    Inventory reference data (Phase 8a, ADR 0033; GRN: 8b-1, ADR 0034; wastage, transfers: 8b-2, ADR
            0035; stock counts: 8c-1, ADR 0036): units, deduction rules, hold statuses, ledger kinds, batch sources,
            waste reasons, transfer statuses, count statuses.
LAYER:      common / static_data
DEPENDS ON: stdlib only
USED BY:    modules.inventory (models, strategies, stock, service, wastage, transfers, router), modules.purchasing,
            migrations 0034-0037

RULES:
  - quantities are WHOLE base units (grams, millilitres, pieces): never floats.
  - available = on_hand - reserved; on_hand >= reserved >= 0 always (CHECK).
  - a variant without a recipe is NOT tracked (always available); a combo uses its components' recipes.
  - stock is held when the order is taken (checkout's reserve step, a counter "send") and CONSUMED when cooking starts
    (the order reaches PREPARING; READY / DELIVERED too if it skipped it). Cancelled before: the hold is released;
    after: nothing comes back (the food was cooked).
"""

from __future__ import annotations

from enum import StrEnum
from types import MappingProxyType


class Unit(StrEnum):
    GRAM = "g"
    MILLILITRE = "ml"
    PIECE = "pcs"


class DeductionRule(StrEnum):
    """Which batch a deduction takes first (the item's own rule: perishables FEFO, dry goods FIFO)."""

    FEFO = "FEFO"  # first expiring, first out (no expiry date = last), then oldest received
    FIFO = "FIFO"  # first received, first out


class ExpiredBatches(StrEnum):
    """How a deduction treats batches past their use-by date (8c-2 Part 0, ADR 0037)."""

    BY_RULE = "BY_RULE"  # in the item's rule like any other (wastage, count losses, adjust down: what is binned)
    EXCLUDE = "EXCLUDE"  # never (a transfer: expired food is not sent to another kitchen)
    LAST_RESORT = "LAST_RESORT"  # cooking: only usable batches, unless a hold placed before midnight outlived them


class ExpiryStage(StrEnum):
    """The last expiry alert a batch got (8c-2): only ever moves forward, NONE -> SOON -> EXPIRED."""

    NONE = "NONE"
    SOON = "SOON"  # its use-by date is within the warning window (the item's, else INVENTORY_EXPIRY_WARN_DAYS)
    EXPIRED = "EXPIRED"  # past its use-by date (expired from the local midnight after it)

    @property
    def rank(self) -> int:
        return _STAGE_RANK[self]


_STAGE_RANK = {ExpiryStage.NONE: 0, ExpiryStage.SOON: 1, ExpiryStage.EXPIRED: 2}
MAX_EXPIRY_WARN_DAYS = 365
MAX_DIGEST_ENTRIES = 200  # per event: an outlet with more lists the first 200 + total_count + truncated
MAX_EXPIRY_ENTRIES = 200


class DigestKind(StrEnum):
    LOW_STOCK = "LOW_STOCK"  # 8c-2: the morning list of items below their reorder level


class TargetSource(StrEnum):
    """Where a reorder suggestion's target came from (8c-2)."""

    PAR = "PAR"  # the outlet's par level for the item
    HEURISTIC = "HEURISTIC"  # no par set: SUGGESTION_TARGET_FACTOR x the reorder level (8b-1)


class HoldStatus(StrEnum):
    HELD = "HELD"  # reserved for an order being taken / taken but not cooked yet
    RELEASED = "RELEASED"  # given back (checkout compensated, order cancelled / rejected before cooking)
    CONSUMED = "CONSUMED"  # cooking started: deducted from batches


class LedgerKind(StrEnum):
    """Every movement of an outlet's stock of one item (append-only rows; they replay to on_hand and reserved)."""

    OPENING = "OPENING"  # first stock of an item at an outlet (a positive adjustment with no prior stock)
    ADJUST_IN = "ADJUST_IN"  # a manual adjustment up (a new batch)
    ADJUST_OUT = "ADJUST_OUT"  # a manual adjustment down (taken FEFO / FIFO)
    HOLD = "HOLD"  # reserved += qty
    RELEASE = "RELEASE"  # reserved -= qty
    CONSUME = "CONSUME"  # on_hand -= qty and reserved -= qty (cooking started), per batch
    GRN = "GRN"  # goods received against a purchase order (8b-1): a new costed batch
    WASTAGE = "WASTAGE"  # thrown away (8b-2), per batch; never below what orders hold
    TRANSFER_OUT = "TRANSFER_OUT"  # dispatched to another outlet (8b-2), per batch
    TRANSFER_IN = "TRANSFER_IN"  # received from another outlet, or a cancelled transfer back at its source (8b-2)
    COUNT_IN = "COUNT_IN"  # a posted stock count found MORE than the system had (8c-1): a new batch
    COUNT_OUT = "COUNT_OUT"  # a posted stock count found LESS (8c-1), per batch, by the item's rule


class BatchSource(StrEnum):
    OPENING = "OPENING"
    ADJUSTMENT = "ADJUSTMENT"
    GRN = "GRN"  # goods received against a purchase order (8b-1; carries its cost)
    TRANSFER_IN = "TRANSFER_IN"  # received from another outlet (8b-2; the source batch's use-by date and cost share)
    COUNT = "COUNT"  # found by a stock count (8c-1), costed at the item's latest known cost here (None: none known)


class WasteReason(StrEnum):
    """Why stock was thrown away (8b-2). TRANSIT_LOSS is recorded by a short transfer receipt, never by hand."""

    EXPIRED = "EXPIRED"
    SPOILED = "SPOILED"
    DAMAGED = "DAMAGED"
    OVERCOOKED = "OVERCOOKED"
    OTHER = "OTHER"
    TRANSIT_LOSS = "TRANSIT_LOSS"


MANUAL_WASTE_REASONS: frozenset[WasteReason] = frozenset(WasteReason) - {WasteReason.TRANSIT_LOSS}


class TransferStatus(StrEnum):
    """A stock transfer between two outlets (8b-2): dispatched (stock left the source), then received or cancelled."""

    IN_TRANSIT = "IN_TRANSIT"
    RECEIVED = "RECEIVED"
    CANCELLED = "CANCELLED"  # back at the source, in its original batches


TRANSFER_TRANSITIONS: MappingProxyType[TransferStatus, frozenset[TransferStatus]] = MappingProxyType(
    {
        TransferStatus.IN_TRANSIT: frozenset({TransferStatus.RECEIVED, TransferStatus.CANCELLED}),
        TransferStatus.RECEIVED: frozenset(),
        TransferStatus.CANCELLED: frozenset(),
    }
)
MAX_TRANSFER_LINES = 50


class CountStatus(StrEnum):
    """A stock count (8c-1): counted (OPEN), sent for review (SUBMITTED), applied (POSTED) or dropped."""

    OPEN = "OPEN"  # lines are being counted (blind: the system quantity is not shown)
    SUBMITTED = "SUBMITTED"  # every line counted; the variances are shown to the reviewer
    POSTED = "POSTED"  # the differences were applied to stock (COUNT_IN / COUNT_OUT)
    CANCELLED = "CANCELLED"


COUNT_TRANSITIONS: MappingProxyType[CountStatus, frozenset[CountStatus]] = MappingProxyType(
    {
        CountStatus.OPEN: frozenset({CountStatus.SUBMITTED, CountStatus.CANCELLED}),
        CountStatus.SUBMITTED: frozenset({CountStatus.POSTED, CountStatus.CANCELLED}),
        CountStatus.POSTED: frozenset(),
        CountStatus.CANCELLED: frozenset(),
    }
)
LIVE_COUNT_STATUSES: frozenset[CountStatus] = frozenset({CountStatus.OPEN, CountStatus.SUBMITTED})  # one per outlet
MAX_COUNT_LINES = 500

HOLD_KEY_CHECKOUT = "checkout:{saga_id}"  # the saga's own idempotency key (checkout.states: ctx.key)
HOLD_KEY_POS = "pos:{bill_id}"  # a counter bill, held at "send"
