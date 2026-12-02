"""
PURPOSE:    Allergen catalogue (FSSAI-aligned common allergens) used for product tags and filters.
LAYER:      common / static_data
DEPENDS ON: stdlib only
USED BY:    catalog (Phase 3; GIN-indexed array column), search filters (Phase 11)
"""

from __future__ import annotations

from enum import StrEnum


class Allergen(StrEnum):
    """Allergen codes stored on products."""

    GLUTEN = "GLUTEN"
    CRUSTACEANS = "CRUSTACEANS"
    EGG = "EGG"
    FISH = "FISH"
    PEANUT = "PEANUT"
    SOY = "SOY"
    MILK = "MILK"
    TREE_NUTS = "TREE_NUTS"
    SESAME = "SESAME"
    MUSTARD = "MUSTARD"
    SULPHITES = "SULPHITES"
