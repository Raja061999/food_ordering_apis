"""
PURPOSE:    Cart lifecycle states and line availability reasons.
LAYER:      common / static_data
DEPENDS ON: stdlib only
USED BY:    modules.cart (models, service, schemas), retention (cart prune), 5b checkout
"""

from __future__ import annotations

from enum import StrEnum


class CartStatus(StrEnum):
    """ACTIVE: in use. MERGED: a guest cart folded into a customer cart (token dead). CHECKED_OUT: became an order."""

    ACTIVE = "ACTIVE"
    MERGED = "MERGED"
    CHECKED_OUT = "CHECKED_OUT"


class LineUnavailableReason(StrEnum):
    """Why a cart line cannot be ordered right now (the line stays in the cart; checkout refuses it)."""

    NOT_PUBLISHED = "NOT_PUBLISHED"  # product unpublished / deleted, or its category is inactive
    VARIANT_INACTIVE = "VARIANT_INACTIVE"
    UNAVAILABLE_AT_OUTLET = "UNAVAILABLE_AT_OUTLET"  # the outlet's override marks it unavailable
    COMBO_COMPONENT_UNAVAILABLE = "COMBO_COMPONENT_UNAVAILABLE"  # a combo's component is sold out / unpublished here
    OUT_OF_STOCK = "OUT_OF_STOCK"  # 8c-3a: the outlet cannot make this quantity now (the shared stock rule)
