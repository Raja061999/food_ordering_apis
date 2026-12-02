"""
PURPOSE:    Outlet and catalog enums and limits.
LAYER:      common / static_data
DEPENDS ON: stdlib only
USED BY:    modules/outlets, modules/catalog, scripts/seed_bulk.py
"""

from __future__ import annotations

from enum import StrEnum

CATEGORY_MAX_DEPTH = 4  # RULE: root = depth 1; deeper trees hurt navigation and recursive CTE cost
PRODUCT_PAGE_MAX = 50  # RULE: customer product list page cap
NEARBY_MAX_RADIUS_KM = 25
NEARBY_MAX_RESULTS = 20


class OutletStatus(StrEnum):
    """Outlet lifecycle. Only ACTIVE outlets are visible to customers."""

    DRAFT = "DRAFT"
    ACTIVE = "ACTIVE"
    SUSPENDED = "SUSPENDED"


class StockReason(StrEnum):
    """Why the menu shows something unavailable right now (8c-3a overlay; never a stock number)."""

    MANUAL = "MANUAL"  # the kitchen's switch / an outlet override / a combo component switched off
    OUT_OF_STOCK = "OUT_OF_STOCK"  # the outlet cannot make ONE now (the shared stock rule)
    OUTLET_CLOSED = "OUTLET_CLOSED"  # outside its hours, a holiday, or switched closed


class ProductStatus(StrEnum):
    """Only PUBLISHED products are visible to customers."""

    DRAFT = "DRAFT"
    PUBLISHED = "PUBLISHED"


class ProductKind(StrEnum):
    """SIMPLE = sold by variant; COMBO = a bundle of other variants with its own price (Composite)."""

    SIMPLE = "SIMPLE"
    COMBO = "COMBO"


class ProductSort(StrEnum):
    """Customer product list ordering."""

    RELEVANCE = "relevance"  # only meaningful with `q`; falls back to name
    NAME = "name"
    PRICE_ASC = "price_asc"
    PRICE_DESC = "price_desc"
    NEWEST = "newest"
