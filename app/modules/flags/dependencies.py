"""
PURPOSE:    Typed access to the process's FlagService (from the AppContainer) for routers, services and workers.
LAYER:      modules / flags
DEPENDS ON: core.container, modules.flags.service
USED BY:    flags routers, coupons validation router, workers
"""

from __future__ import annotations

from fastapi import Request

from app.core.container import AppContainer
from app.modules.flags.service import FlagService


def flag_service(container: AppContainer) -> FlagService:
    """The started FlagService. RuntimeError if the lifespan / runner did not attach one (a wiring bug)."""
    service = container.flags
    if not isinstance(service, FlagService):
        raise RuntimeError("FlagService not attached to the container (lifespan / worker runner wiring)")
    return service


def get_flags(request: Request) -> FlagService:
    """FastAPI dependency."""
    return flag_service(request.state.container)
