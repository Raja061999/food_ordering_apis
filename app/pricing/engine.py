"""
PURPOSE:    PricingEngine.price(PricingSnapshot) -> PriceBreakdown: the one entry point. Pure and deterministic.
LAYER:      pricing (domain, pure)
DEPENDS ON: pricing.builder (PriceDirector), pricing.pipeline
USED BY:    modules.cart (priced GET /cart), 5b checkout
"""

from __future__ import annotations

from app.pricing.breakdown import PriceBreakdown
from app.pricing.builder import PriceDirector
from app.pricing.calculators import BasePriceCalculator
from app.pricing.pipeline import build_pipeline
from app.pricing.snapshot import PricingSnapshot


class PricingEngine:
    """Stateless; safe to share. Pass a pipeline only in tests (e.g. to prove build() rejects a missing step)."""

    def __init__(self, pipeline: BasePriceCalculator | None = None) -> None:
        self.director = PriceDirector(pipeline or build_pipeline())

    def price(self, snapshot: PricingSnapshot) -> PriceBreakdown:
        return self.director.construct(snapshot)
