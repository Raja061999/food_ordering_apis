"""
PURPOSE:    GST arithmetic in integer paise and basis points (ADR 0019):
              inclusive  tax = amount * rate / (100% + rate)   (the price already contains the tax)
              exclusive  tax = amount * rate / 100%            (tax is added on top)
            rounded HALF-UP to the paisa ONCE per line (each fee is its own line); the tax AMOUNT is then split:
            intra-state CGST = tax // 2, SGST = tax - CGST (the odd paisa goes to SGST); inter-state IGST = tax.
            No grand-total round-off.
LAYER:      pricing (domain, pure)
DEPENDS ON: static_data.pricing
USED BY:    pricing.calculators (TaxStep), tests (golden carts, Hypothesis)
"""

from __future__ import annotations

from app.common.static_data.pricing import PlaceOfSupplyRule, SupplyKind, TaxMode
from app.pricing.breakdown import TaxAmounts

BPS = 10_000  # 100 % in basis points


def half_up(numerator: int, denominator: int) -> int:
    """Non-negative integer division rounded half up: 2.5 -> 3, 2.49 -> 2."""
    return (2 * numerator + denominator) // (2 * denominator)


def tax_on(amount_paise: int, rate_bps: int, mode: TaxMode) -> int:
    """The GST contained in (inclusive) or added to (exclusive) an amount."""
    if mode is TaxMode.INCLUSIVE:
        return half_up(amount_paise * rate_bps, BPS + rate_bps)
    return half_up(amount_paise * rate_bps, BPS)


def line_tax(amount_paise: int, rate_bps: int, mode: TaxMode, supply: SupplyKind) -> TaxAmounts:
    """Tax one line (after discount) and split the AMOUNT into heads (never the rate: the paisa must add up)."""
    tax = tax_on(amount_paise, rate_bps, mode)
    taxable = amount_paise - tax if mode is TaxMode.INCLUSIVE else amount_paise
    if supply is SupplyKind.INTER_STATE:
        return TaxAmounts(rate_bps=rate_bps, taxable_paise=taxable, igst_paise=tax)
    cgst = tax // 2
    return TaxAmounts(rate_bps=rate_bps, taxable_paise=taxable, cgst_paise=cgst, sgst_paise=tax - cgst)


def place_of_supply(
    rule: PlaceOfSupplyRule, outlet_state: str, destination_state: str | None
) -> tuple[str, SupplyKind, bool]:
    """
    (place-of-supply state, supply kind, assumed). DESTINATION uses the delivery address state; without an address
    the outlet's state is ASSUMED (flagged, so the UI can say "tax may change once you pick an address").
    """
    if rule is PlaceOfSupplyRule.OUTLET:
        return outlet_state, SupplyKind.INTRA_STATE, False
    if destination_state is None:
        return outlet_state, SupplyKind.INTRA_STATE, True
    kind = SupplyKind.INTRA_STATE if destination_state == outlet_state else SupplyKind.INTER_STATE
    return destination_state, kind, False
