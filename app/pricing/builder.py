"""
PURPOSE:    Builder for PriceBreakdown: the pipeline steps write their part into the builder; build() assembles the
            immutable breakdown and REFUSES an incomplete one. PriceDirector runs the pipeline in the fixed order and
            finishes the build with the pricing hash.
LAYER:      pricing (domain, pure)
DEPENDS ON: pricing.breakdown, pricing.snapshot, pricing.hashing
USED BY:    pricing.calculators (steps write into it), pricing.engine (PriceDirector)
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from app.common.static_data.pricing import BLOCKING_PRIORITY, BlockingIssue, SupplyKind, TaxMode
from app.pricing.breakdown import (
    CouponResult,
    FeeLine,
    Issue,
    LineResult,
    PriceBreakdown,
    TaxAmounts,
    TaxTotals,
)
from app.pricing.hashing import pricing_hash
from app.pricing.snapshot import LineInput, PricingSnapshot

if TYPE_CHECKING:
    from app.pricing.calculators import BasePriceCalculator


class Step(StrEnum):
    """The parts a breakdown needs. build() names every missing one."""

    LINES = "LINES"
    COUPON = "COUPON"
    PACKAGING = "PACKAGING"
    DELIVERY = "DELIVERY"
    TAX = "TAX"
    TOTALS = "TOTALS"


class IncompleteBreakdownError(RuntimeError):
    """build() called before every step ran (or a step ran before the step it depends on): a pipeline bug."""


@dataclass(slots=True)
class LineDraft:
    input: LineInput
    gross_paise: int
    discount_paise: int = 0
    tax: TaxAmounts | None = None

    @property
    def net_paise(self) -> int:
        return self.gross_paise - self.discount_paise


@dataclass(slots=True)
class FeeDraft:
    kind: str
    sac: str | None
    rate_bps: int | None
    gross_paise: int
    discount_paise: int = 0
    waived_reason: str | None = None
    tax: TaxAmounts | None = None

    @property
    def net_paise(self) -> int:
        return self.gross_paise - self.discount_paise


@dataclass(slots=True)
class _Totals:
    tax: TaxTotals
    grand_total_paise: int


class PriceBreakdownBuilder:
    """
    PATTERN:      Builder (with PriceDirector as its Director).
    WHY:          A breakdown has ~20 fields filled by six different steps. Building it piecewise into one mutable
                  draft, then freezing it once, keeps every step small and makes "a step was forgotten" a loud error
                  in build() instead of a silently zero field on an invoice.
    HOW TO EXTEND: A new part = a new Step member, a setter that calls _done(step), and its field in build().
                  build() then refuses breakdowns that lack it, everywhere, at once.
    USED BY:      pricing.calculators (each decorator step), PriceDirector.construct
    """

    def __init__(self, snapshot: PricingSnapshot) -> None:
        self.snapshot = snapshot
        self.lines: list[LineDraft] = []
        self.coupon: CouponResult | None = None
        self.fees: dict[str, FeeDraft] = {}
        self.supply_kind: SupplyKind | None = None
        self.place_state: str | None = None
        self.place_assumed = False
        self.free_delivery_shortfall_paise = 0
        self._issues: dict[BlockingIssue, Mapping[str, Any]] = {}
        self._totals: _Totals | None = None
        self._done_steps: set[Step] = set()

    # ------------------------------------------------------------ step bookkeeping
    def _done(self, step: Step) -> None:
        self._done_steps.add(step)

    def require(self, *steps: Step) -> None:
        """A step calls this for the steps it reads from: running the pipeline in the wrong order fails loudly."""
        missing = [s for s in steps if s not in self._done_steps]
        if missing:
            raise IncompleteBreakdownError(f"step needs {', '.join(missing)} first")

    # ------------------------------------------------------------ parts
    def set_lines(self, lines: list[LineDraft]) -> None:
        self.lines = lines
        self._done(Step.LINES)

    def set_coupon(self, coupon: CouponResult | None, allocations: Mapping[int, int]) -> None:
        self.require(Step.LINES)
        for draft in self.lines:
            draft.discount_paise = allocations.get(draft.input.line_no, 0)
        self.coupon = coupon
        self._done(Step.COUPON)

    def set_fee(self, step: Step, fee: FeeDraft) -> None:
        self.fees[fee.kind] = fee
        self._done(step)

    def set_place_of_supply(self, state: str | None, kind: SupplyKind | None, assumed: bool) -> None:
        self.place_state, self.supply_kind, self.place_assumed = state, kind, assumed

    def tax_done(self) -> None:
        self._done(Step.TAX)

    def set_totals(self, tax: TaxTotals, grand_total_paise: int) -> None:
        self._totals = _Totals(tax, grand_total_paise)
        self._done(Step.TOTALS)

    def add_issue(self, code: BlockingIssue, **detail: Any) -> None:
        self._issues[code] = detail

    def has_issue(self, code: BlockingIssue) -> bool:
        return code in self._issues

    @property
    def available_lines(self) -> list[LineDraft]:
        return [d for d in self.lines if d.input.available]

    @property
    def items_subtotal_paise(self) -> int:
        return sum(d.gross_paise for d in self.available_lines)

    @property
    def item_discount_paise(self) -> int:
        return sum(d.discount_paise for d in self.available_lines)

    # ------------------------------------------------------------ build
    def build(self, pricing_hash_value: str) -> PriceBreakdown:
        """Freeze the breakdown. Raises IncompleteBreakdownError naming every step that never ran."""
        missing = [s for s in Step if s not in self._done_steps]
        if missing or self._totals is None:
            raise IncompleteBreakdownError(f"incomplete price breakdown, missing: {', '.join(missing)}")
        snap = self.snapshot
        delivery = self.fees.get("DELIVERY")
        issues = tuple(Issue(code, dict(self._issues[code])) for code in BLOCKING_PRIORITY if code in self._issues)
        totals_complete = not (
            self.has_issue(BlockingIssue.NO_ADDRESS)
            or self.has_issue(BlockingIssue.NOT_SERVICEABLE)
            or self.has_issue(BlockingIssue.TAX_CONFIG_MISSING)
        )
        wallet = 0  # Phase 6
        return PriceBreakdown(
            lines=tuple(self._line_result(d) for d in self.lines),
            fees=tuple(self._fee_line(f) for f in self.fees.values()),
            items_subtotal_paise=self.items_subtotal_paise,
            item_discount_paise=self.item_discount_paise,
            delivery_discount_paise=delivery.discount_paise if delivery else 0,
            tax=self._totals.tax,
            grand_total_paise=self._totals.grand_total_paise,
            wallet_applied_paise=wallet,
            payable_paise=self._totals.grand_total_paise - wallet,
            tax_mode=snap.tax_mode,
            supply_kind=self.supply_kind,
            place_of_supply_state=self.place_state,
            place_of_supply_assumed=self.place_assumed,
            rounding_strategy=snap.rounding,
            coupon=self.coupon,
            free_delivery_shortfall_paise=self.free_delivery_shortfall_paise,
            blocking_issues=issues,
            totals_complete=totals_complete,
            checkout_ready=not issues,
            pricing_hash=pricing_hash_value,
        )

    def line_total(self, draft: LineDraft) -> int:
        return _with_tax(draft.net_paise, draft.tax, self.snapshot)

    def fee_total(self, fee: FeeDraft) -> int:
        return _with_tax(fee.net_paise, fee.tax, self.snapshot)

    def _line_result(self, d: LineDraft) -> LineResult:
        i = d.input
        return LineResult(
            line_no=i.line_no,
            variant_id=i.variant_id,
            product_id=i.product_id,
            name=i.name,
            label=i.label,
            qty=i.qty,
            unit_price_paise=i.unit_price_paise,
            gross_paise=d.gross_paise,
            discount_paise=d.discount_paise,
            net_paise=d.net_paise,
            available=i.available,
            unavailable_reason=i.unavailable_reason,
            hsn=i.hsn,
            tax=d.tax,
            total_paise=self.line_total(d) if i.available else 0,
        )

    def _fee_line(self, f: FeeDraft) -> FeeLine:
        return FeeLine(
            kind=f.kind,
            sac=f.sac,
            gross_paise=f.gross_paise,
            discount_paise=f.discount_paise,
            net_paise=f.net_paise,
            tax=f.tax,
            total_paise=self.fee_total(f),
            waived_reason=f.waived_reason,
        )


def _with_tax(net_paise: int, tax: TaxAmounts | None, snapshot: PricingSnapshot) -> int:
    """Inclusive: the price already holds the tax. Exclusive: tax is added on top."""
    if tax is None or snapshot.tax_mode is TaxMode.INCLUSIVE:
        return net_paise
    return net_paise + tax.tax_paise


class PriceDirector:
    """
    PATTERN:      Director (of the Builder pattern).
    WHY:          The one place that knows how a breakdown is constructed: run the decorated pipeline (which fills the
                  builder in the order fixed by pricing/pipeline.py), hash the inputs, build. Callers never touch a
                  half-built breakdown.
    HOW TO EXTEND: A different construction (e.g. a 5b re-price with a wallet) = another construct_* method reusing
                  the same pipeline and builder.
    USED BY:      pricing.engine.PricingEngine
    """

    def __init__(self, pipeline: BasePriceCalculator) -> None:
        self.pipeline = pipeline

    def construct(self, snapshot: PricingSnapshot) -> PriceBreakdown:
        builder = self.pipeline.calculate(snapshot)
        return builder.build(pricing_hash(snapshot, builder.coupon))
