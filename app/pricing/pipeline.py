"""
PURPOSE:    THE pricing order, defined here and nowhere else:
              line subtotals -> coupon -> packaging fee -> delivery fee -> tax -> totals
            Coupon before fees (free delivery needs the zone fee; the free-delivery threshold reads the discounted
            subtotal); tax after every discount and fee (GST is on the transaction value AFTER discount); totals last.
LAYER:      pricing (domain, pure)
DEPENDS ON: pricing.calculators
USED BY:    pricing.engine, tests (order test, Decorator demo)
"""

from __future__ import annotations

from app.pricing.calculators import (
    BasePriceCalculator,
    CouponStep,
    DeliveryFeeStep,
    LineSubtotalsStep,
    PackagingFeeStep,
    PriceStep,
    StartCalculator,
    TaxStep,
    TotalsStep,
)

PIPELINE: tuple[type[PriceStep], ...] = (
    LineSubtotalsStep,
    CouponStep,
    PackagingFeeStep,
    DeliveryFeeStep,
    TaxStep,
    TotalsStep,
)


def build_pipeline(steps: tuple[type[PriceStep], ...] = PIPELINE) -> BasePriceCalculator:
    """Wrap the steps innermost-first: the LAST step is the outermost decorator, so it runs last."""
    calculator: BasePriceCalculator = StartCalculator()
    for step in steps:
        calculator = step(calculator)
    return calculator
