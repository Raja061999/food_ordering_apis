"""
PURPOSE:    Catalog domain events published on the in-process EventBus (Observer) after a committed admin write.
LAYER:      modules / catalog
USED BY:    outlets + catalog services (publish), modules.catalog.cache (CatalogCacheInvalidator subscribes)
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class CatalogChanged:
    """
    Something customers see in the catalog changed.

    outlet_id=None: global change (categories, products, variants, combos) -> every outlet's cache is stale.
    outlet_id=X:    only outlet X (its overrides, open/close, status, zones) -> only X's cache is stale.
    """

    outlet_id: uuid.UUID | None
    reason: str
