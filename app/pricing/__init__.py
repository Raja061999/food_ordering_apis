"""
PURPOSE:    The pricing engine (Phase 5a-2, ADR 0018 / 0019): a PURE function PricingSnapshot -> PriceBreakdown, built
            as a decorated pipeline (line subtotals -> coupon -> packaging fee -> delivery fee -> tax -> totals) and
            assembled by a Builder + Director. The same code prices GET /cart now and checkout in 5b.
LAYER:      pricing (domain, pure)
DEPENDS ON: stdlib, static_data, modules.coupons.engine + masking (pure)
USED BY:    modules.cart (priced cart), 5b checkout

RULES (enforced by tests/unit/pricing/test_architecture.py):
  - NO I/O: never imports sqlalchemy, redis, httpx or aiokafka (the loader does the I/O and hands over a snapshot).
  - Integer money only: paise and basis points; no float literals, no float(), no `/` division anywhere.
"""
