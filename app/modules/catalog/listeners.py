"""
PURPOSE:    Subscribes catalog observers to the process EventBus (called once from the lifespan).
LAYER:      modules / catalog (wiring)
DEPENDS ON: core.container, modules.catalog.cache
USED BY:    app.main.lifespan
"""

from __future__ import annotations

from app.core.container import AppContainer
from app.modules.catalog.cache import CatalogCacheInvalidator
from app.modules.catalog.events import CatalogChanged


def register_listeners(container: AppContainer) -> None:
    """CatalogChanged -> bump the catalog cache version."""
    container.events.subscribe(CatalogChanged, CatalogCacheInvalidator(container.redis, container.settings))
