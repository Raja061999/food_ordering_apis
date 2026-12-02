"""
PURPOSE:    The pricing steps as decorators over BasePriceCalculator. Each step runs the calculator it wraps, then
            writes ONE part of the breakdown into the builder. The order lives ONLY in pricing/pipeline.py.
LAYER:      pricing (domain, pure)
DEPENDS ON: pricing.builder, pricing.tax, coupons.engine + masking (pure)
USED BY:    pricing.pipeline
"""

from __future__ import annotations

from abc import ABC, abstractmethod

from app.common.static_data.pricing import CAUSED_BY_STOCK, STOCK_LINE_REASON, BlockingIssue, ThresholdBase
from app.modules.coupons.engine import CartLine, CartSnapshot, CouponEngine, rounding_named
from app.modules.coupons.masking import public_rejection
from app.pricing.breakdown import CouponResult, TaxAmounts, TaxTotals
from app.pricing.builder import FeeDraft, LineDraft, PriceBreakdownBuilder, Step
from app.pricing.snapshot import PricingSnapshot
from app.pricing.tax import line_tax, place_of_supply

FREE_DELIVERY_THRESHOLD = "FREE_DELIVERY_THRESHOLD"


class BasePriceCalculator(ABC):
    """
    PATTERN:      Decorator (component interface).
    WHY:          Pricing is a sequence of independent adjustments (discount, fees, tax). As decorators, each one is a
                  small class tested alone, and the sequence is data (pipeline.py), not an if-ladder in one function.
    HOW TO EXTEND: A new adjustment (e.g. a Phase 6 wallet step) = a PriceStep subclass + one entry in
                  pipeline.PIPELINE. Steps call builder.require() for what they read, so a wrong order fails loudly.
    USED BY:      pricing.pipeline, PriceDirector
    """

    @abstractmethod
    def calculate(self, snapshot: PricingSnapshot) -> PriceBreakdownBuilder: ...


class StartCalculator(BasePriceCalculator):
    """The innermost component: an empty builder for the snapshot."""

    def calculate(self, snapshot: PricingSnapshot) -> PriceBreakdownBuilder:
        return PriceBreakdownBuilder(snapshot)


class PriceStep(BasePriceCalculator):
    """
    PATTERN:      Decorator (base decorator).
    WHY:          Holds the wrapped calculator and fixes the protocol: inner first, then this step's part.
    HOW TO EXTEND: Subclass and implement apply(); never override calculate().
    USED BY:      every concrete step below
    """

    def __init__(self, inner: BasePriceCalculator) -> None:
        self.inner = inner

    def calculate(self, snapshot: PricingSnapshot) -> PriceBreakdownBuilder:
        builder = self.inner.calculate(snapshot)
        self.apply(snapshot, builder)
        return builder

    @abstractmethod
    def apply(self, snapshot: PricingSnapshot, builder: PriceBreakdownBuilder) -> None: ...


class LineSubtotalsStep(PriceStep):
    """unit x qty per line; flags empty cart, unavailable lines (excluded from totals) and a closed outlet."""

    def apply(self, snapshot: PricingSnapshot, builder: PriceBreakdownBuilder) -> None:
        drafts = [LineDraft(line, line.unit_price_paise * line.qty) for line in snapshot.lines]
        builder.set_lines(drafts)
        if not snapshot.lines:
            builder.add_issue(BlockingIssue.CART_EMPTY)
        off = [d.input for d in drafts if not d.input.available]
        stock = [i for i in off if i.unavailable_reason == STOCK_LINE_REASON]
        for code, lines in (
            (BlockingIssue.UNAVAILABLE_ITEM, [i for i in off if i not in stock]),
            (BlockingIssue.OUT_OF_STOCK, stock),
        ):
            if lines:
                builder.add_issue(
                    code, line_nos=[i.line_no for i in lines], variant_ids=[str(i.variant_id) for i in lines]
                )
        if not snapshot.outlet_open:
            builder.add_issue(BlockingIssue.OUTLET_CLOSED)


class CouponStep(PriceStep):
    """
    Re-evaluates the attached coupon with the SAME CouponEngine as validate, on the available lines and the gross
    zone fee (validate's inputs). Not applicable -> it stays attached with applicable=false and the masked reason.
    """

    def apply(self, snapshot: PricingSnapshot, builder: PriceBreakdownBuilder) -> None:
        builder.require(Step.LINES)
        attached = snapshot.coupon
        if attached is None:
            builder.set_coupon(None, {})
            return
        cart = CartSnapshot(
            outlet_id=snapshot.outlet_id,
            lines=tuple(
                CartLine(
                    d.input.line_no,
                    d.input.variant_id,
                    d.input.product_id,
                    d.input.category_ids,
                    d.input.qty,
                    d.input.unit_price_paise,
                )
                for d in builder.available_lines
            ),
            delivery_fee_paise=_zone_fee(snapshot),
            now=snapshot.now,
        )
        engine = CouponEngine(rounding_named(snapshot.rounding), max_coupons=attached.max_coupons, mode=attached.mode)
        result = engine.evaluate_stack(cart, [attached.rule], attached.customer)
        if result.applied:
            applied = result.applied[0]
            coupon = CouponResult(
                attached.rule.code, True, None, {}, applied.item_discount_paise, applied.delivery_discount_paise
            )
            builder.set_coupon(coupon, applied.line_allocations)
            return
        public = public_rejection(result.rejected[0])
        builder.set_coupon(CouponResult(attached.rule.code, False, public["reason"], public["detail"], 0, 0), {})


class PackagingFeeStep(PriceStep):
    """A flat packaging fee per order with at least one available line; its own GST line (fee slab, SAC)."""

    def apply(self, snapshot: PricingSnapshot, builder: PriceBreakdownBuilder) -> None:
        builder.require(Step.LINES)
        gross = snapshot.packaging_fee_paise if builder.available_lines else 0
        builder.set_fee(
            Step.PACKAGING, FeeDraft("PACKAGING", snapshot.packaging.sac, snapshot.packaging.rate_bps, gross)
        )


class DeliveryFeeStep(PriceStep):
    """
    Zone fee, minus the coupon's free delivery, waived in full at the free-delivery threshold. No address -> 0 and
    NO_ADDRESS; outside every zone -> 0 and NOT_SERVICEABLE; below the zone minimum -> MIN_ORDER with the shortfall.
    """

    def apply(self, snapshot: PricingSnapshot, builder: PriceBreakdownBuilder) -> None:
        builder.require(Step.LINES, Step.COUPON)
        delivery = snapshot.delivery
        cfg = snapshot.delivery_fee
        if not delivery.has_address:
            builder.add_issue(BlockingIssue.NO_ADDRESS)
        elif not delivery.serviceable:
            builder.add_issue(BlockingIssue.NOT_SERVICEABLE)
        gross = _zone_fee(snapshot) if builder.available_lines else 0  # nothing to deliver: no fee
        fee = FeeDraft("DELIVERY", cfg.sac, cfg.rate_bps, gross)
        coupon = builder.coupon
        fee.discount_paise = min(gross, coupon.delivery_discount_paise if coupon and coupon.applicable else 0)

        pre = builder.items_subtotal_paise
        post = pre - builder.item_discount_paise
        min_base = pre if snapshot.min_order_base is ThresholdBase.PRE_DISCOUNT else post
        if delivery.has_address and delivery.serviceable and min_base < delivery.zone_min_order_paise:
            shortfall = delivery.zone_min_order_paise - min_base
            # 8c-3b: lines excluded for STOCK would have covered the shortfall -> the minimum is a consequence of the
            # stock problem (clients must not say "add more"); their gross value, before any discount on them
            excluded = sum(
                d.input.unit_price_paise * d.input.qty
                for d in builder.lines
                if not d.input.available and d.input.unavailable_reason == STOCK_LINE_REASON
            )
            extra = {"caused_by": CAUSED_BY_STOCK} if excluded and excluded >= shortfall else {}
            builder.add_issue(
                BlockingIssue.MIN_ORDER,
                min_order_paise=delivery.zone_min_order_paise,
                shortfall_paise=shortfall,
                **extra,
            )

        threshold = snapshot.free_delivery_threshold_paise
        free_base = pre if snapshot.free_delivery_base is ThresholdBase.PRE_DISCOUNT else post
        if threshold > 0 and fee.net_paise > 0:
            if free_base >= threshold:
                fee.discount_paise = gross
                fee.waived_reason = FREE_DELIVERY_THRESHOLD
            else:
                builder.free_delivery_shortfall_paise = threshold - free_base
        builder.set_fee(Step.DELIVERY, fee)


class TaxStep(PriceStep):
    """
    GST per available line (after discount) and per fee line, each rounded half-up on its own. Missing config
    (outlet state, a line's or a charged fee's slab) is TAX_CONFIG_MISSING; it is never defaulted to 0 %.
    """

    def apply(self, snapshot: PricingSnapshot, builder: PriceBreakdownBuilder) -> None:
        builder.require(Step.COUPON, Step.PACKAGING, Step.DELIVERY)
        outlet_missing = [
            name
            for name, v in (("OUTLET_STATE", snapshot.outlet_state), ("OUTLET_GSTIN", snapshot.outlet_gstin))
            if not v
        ]
        if snapshot.outlet_state is None or outlet_missing:
            builder.set_place_of_supply(None, None, False)
            builder.add_issue(BlockingIssue.TAX_CONFIG_MISSING, missing=outlet_missing)
            builder.tax_done()
            return
        destination = snapshot.delivery.destination_state if snapshot.delivery.has_address else None
        state, kind, assumed = place_of_supply(snapshot.place_rule, snapshot.outlet_state, destination)
        builder.set_place_of_supply(state, kind, assumed)
        missing: list[str] = []
        for draft in builder.available_lines:
            if draft.input.tax_rate_bps is None:
                missing.append(f"LINE:{draft.input.line_no}")
                continue
            draft.tax = line_tax(draft.net_paise, draft.input.tax_rate_bps, snapshot.tax_mode, kind)
        for fee in builder.fees.values():
            if fee.rate_bps is None:
                if fee.net_paise > 0:
                    missing.append(f"FEE:{fee.kind}")
                continue
            fee.tax = line_tax(fee.net_paise, fee.rate_bps, snapshot.tax_mode, kind)
        if missing:
            builder.add_issue(BlockingIssue.TAX_CONFIG_MISSING, missing=missing)
        builder.tax_done()


class TotalsStep(PriceStep):
    """Sums the available lines and the fee lines. No grand-total round-off."""

    def apply(self, snapshot: PricingSnapshot, builder: PriceBreakdownBuilder) -> None:
        builder.require(Step.TAX)
        taxes: list[TaxAmounts] = [d.tax for d in builder.available_lines if d.tax is not None]
        taxes += [f.tax for f in builder.fees.values() if f.tax is not None]
        totals = TaxTotals(
            taxable_paise=sum(t.taxable_paise for t in taxes),
            cgst_paise=sum(t.cgst_paise for t in taxes),
            sgst_paise=sum(t.sgst_paise for t in taxes),
            igst_paise=sum(t.igst_paise for t in taxes),
        )
        grand = sum(builder.line_total(d) for d in builder.available_lines)
        grand += sum(builder.fee_total(f) for f in builder.fees.values())
        builder.set_totals(totals, grand)


def _zone_fee(snapshot: PricingSnapshot) -> int:
    d = snapshot.delivery
    return d.zone_fee_paise if d.has_address and d.serviceable else 0
