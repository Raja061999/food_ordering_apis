"""
PURPOSE:    Customer diet preference (profile) used to filter / badge menus.
LAYER:      common / static_data
DEPENDS ON: stdlib only
USED BY:    modules.customers (profile), catalog filters (later)
"""

from __future__ import annotations

from enum import StrEnum


class DietPreference(StrEnum):
    """What the customer eats. NULL in the DB = not stated."""

    VEG = "VEG"
    EGGETARIAN = "EGGETARIAN"
    NON_VEG = "NON_VEG"
