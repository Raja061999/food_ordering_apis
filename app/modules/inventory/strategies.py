"""
PURPOSE:    Which batches a deduction takes (Phase 8a, SPEC "StockDeductionStrategy (FEFO / FIFO)"): pure functions
            over the open batches of one item at one outlet.
LAYER:      modules / inventory (domain, pure)
DEPENDS ON: static_data.inventory
USED BY:    inventory.stock (consume, adjust down)
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Sequence
from datetime import date, datetime
from typing import Any, ClassVar, Protocol

from app.common.static_data.inventory import DeductionRule


class BatchLike(Protocol):
    id: Any
    qty_remaining: int
    expires_on: date | None
    received_at: datetime


class InsufficientBatchesError(RuntimeError):
    """The batches hold less than asked: on_hand drifted from the batches (a bug; the DB CHECKs make it loud)."""


class DeductionStrategy(ABC):
    """
    PATTERN:      Strategy.
    WHY:          Perishables (milk, chicken) must go out by expiry; dry goods (rice, oil) by arrival. The rule is the
                  ITEM's, and the stock code (lock, ledger, batch updates) must not care which one applies: it asks the
                  strategy for an order of batches and takes from them in turn.
    HOW TO EXTEND: a new rule (LIFO for display stock, "nearest expiry but keep one sealed") = a subclass with `rule`
                  + `order()`, registered in STRATEGIES (+ the CHECK on inventory_items.deduction_rule).
    USED BY:      inventory.stock.InventoryStockPort.consume / InventoryService.adjust (via STRATEGIES).
    """

    rule: ClassVar[DeductionRule]

    @abstractmethod
    def order[B: BatchLike](self, batches: Sequence[B]) -> list[B]:
        """The batches in the order to take from."""

    def plan[B: BatchLike](self, batches: Sequence[B], qty: int, *, last: Sequence[B] = ()) -> list[tuple[B, int]]:
        """
        (batch, how much from it) until `qty` is covered; never more than a batch holds. `last`: batches taken only
        after every one of `batches` (8c-2: expired ones, for a hold that outlived the usable stock), in rule order.
        """
        left, takes = qty, []
        ordered = self.order([b for b in batches if b.qty_remaining > 0]) + self.order(
            [b for b in last if b.qty_remaining > 0]
        )
        for batch in ordered:
            if left == 0:
                break
            take = min(batch.qty_remaining, left)
            takes.append((batch, take))
            left -= take
        if left:
            raise InsufficientBatchesError(f"{left} units short across the batches")
        return takes


class FefoStrategy(DeductionStrategy):
    """First expiring first; a batch without an expiry date goes last; ties: the oldest receipt, then id."""

    rule = DeductionRule.FEFO

    def order[B: BatchLike](self, batches: Sequence[B]) -> list[B]:
        return sorted(batches, key=lambda b: (b.expires_on is None, b.expires_on or date.max, b.received_at, str(b.id)))


class FifoStrategy(DeductionStrategy):
    rule = DeductionRule.FIFO

    def order[B: BatchLike](self, batches: Sequence[B]) -> list[B]:
        return sorted(batches, key=lambda b: (b.received_at, str(b.id)))


STRATEGIES: dict[DeductionRule, DeductionStrategy] = {s.rule: s for s in (FefoStrategy(), FifoStrategy())}
