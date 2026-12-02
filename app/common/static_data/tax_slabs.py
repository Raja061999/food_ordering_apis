"""
PURPOSE:    GST rules: slabs in basis points (1% = 100 bps), HSN/SAC examples per item class, and the intra- vs
            inter-state split rule used by TaxStrategy.
LAYER:      common / static_data
DEPENDS ON: stdlib only
USED BY:    pricing loader (a line's slab from its product's tax class), invoices (5b-6), GST report (Phase 11)

RULE: money is integer paise; rates are integer basis points; tax is computed per line and rounded half-up once.
RULE: intra-state supply (outlet state == place of supply) -> CGST + SGST, half each; inter-state -> IGST in full.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum, StrEnum
from types import MappingProxyType


class GstSlabBps(IntEnum):
    """Total GST rate in basis points."""

    EXEMPT = 0
    GST_5 = 500
    GST_12 = 1200
    GST_18 = 1800
    GST_28 = 2800


class SupplyType(StrEnum):
    """Decides which tax heads apply."""

    INTRA_STATE = "INTRA_STATE"
    INTER_STATE = "INTER_STATE"


class TaxHead(StrEnum):
    """Tax components printed on the invoice."""

    CGST = "CGST"
    SGST = "SGST"
    IGST = "IGST"


class ItemTaxClass(StrEnum):
    """Tax class assigned to a product/variant."""

    RESTAURANT_SERVICE = "RESTAURANT_SERVICE"  # food served/delivered by a restaurant
    PACKAGED_FOOD = "PACKAGED_FOOD"  # pre-packaged, labelled food
    BEVERAGE_AERATED = "BEVERAGE_AERATED"
    PACKAGING = "PACKAGING"  # packaging charge line
    DELIVERY = "DELIVERY"  # delivery fee line
    EXEMPT_FRESH = "EXEMPT_FRESH"  # unbranded fresh produce


@dataclass(frozen=True, slots=True)
class TaxRule:
    """Slab + HSN/SAC code for an item class. Codes are representative defaults; outlets may override per product."""

    slab: GstSlabBps
    hsn_sac: str
    input_tax_credit: bool


TAX_RULES: MappingProxyType[ItemTaxClass, TaxRule] = MappingProxyType(
    {
        ItemTaxClass.RESTAURANT_SERVICE: TaxRule(GstSlabBps.GST_5, "996331", input_tax_credit=False),
        ItemTaxClass.PACKAGED_FOOD: TaxRule(GstSlabBps.GST_12, "2106", input_tax_credit=True),
        ItemTaxClass.BEVERAGE_AERATED: TaxRule(GstSlabBps.GST_28, "2202", input_tax_credit=True),
        # NOT used for a restaurant order's fees (5a-2, ADR 0019): packaging and delivery charged WITH restaurant
        # service follow the order's slab, configured as PACKAGING_FEE_RATE_BPS / DELIVERY_FEE_RATE_BPS (500, SAC
        # 996331). These two rows describe goods / stand-alone delivery services (kept for products of these classes).
        ItemTaxClass.PACKAGING: TaxRule(GstSlabBps.GST_18, "3923", input_tax_credit=True),
        ItemTaxClass.DELIVERY: TaxRule(GstSlabBps.GST_18, "996813", input_tax_credit=True),
        ItemTaxClass.EXEMPT_FRESH: TaxRule(GstSlabBps.EXEMPT, "0713", input_tax_credit=False),
    }
)

BPS_DENOMINATOR = 10_000


def tax_heads(supply: SupplyType, slab: GstSlabBps) -> dict[TaxHead, int]:
    """
    Split a slab into its heads (in bps).

    Example: tax_heads(INTRA_STATE, GST_5) == {CGST: 250, SGST: 250}
    """
    if slab == GstSlabBps.EXEMPT:
        return {}
    if supply is SupplyType.INTER_STATE:
        return {TaxHead.IGST: int(slab)}
    half = int(slab) // 2
    return {TaxHead.CGST: half, TaxHead.SGST: int(slab) - half}


def tax_paise(amount_paise: int, rate_bps: int) -> int:
    """Tax on an amount, rounded half-up to the paisa, in pure integer arithmetic."""
    return (amount_paise * rate_bps + BPS_DENOMINATOR // 2) // BPS_DENOMINATOR
