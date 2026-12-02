"""
PURPOSE:    Spice levels shown on products and selectable as a cart-line option.
LAYER:      common / static_data
DEPENDS ON: stdlib only
USED BY:    catalog (Phase 3), cart lines (Phase 5), KOT printing (Phase 7)
"""

from __future__ import annotations

from enum import IntEnum


class SpiceLevel(IntEnum):
    """Ordered so `>=` comparisons work (e.g. filter 'at least MEDIUM')."""

    NONE = 0
    MILD = 1
    MEDIUM = 2
    HOT = 3
    EXTRA_HOT = 4
