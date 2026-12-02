"""
PURPOSE:    Base class for application services (use cases). Holds the Unit of Work and a logger.
LAYER:      common / base (application)
DEPENDS ON: core.uow, core.logging
USED BY:    modules/*/service.py (from Phase 2); facades compose several services

RULE: services contain business rules and orchestrate repositories; they never import FastAPI, never build HTTP
      responses, and raise AppError subclasses. The caller (router/facade/consumer) owns `uow.commit()`.
"""

from __future__ import annotations

from app.core.logging import get_logger
from app.core.uow import UnitOfWork


class BaseService:
    """
    Shared plumbing for services.

    Params:
        uow: the request's (or message's) Unit of Work; repositories come from `self.uow.repo(RepoClass)`.
    """

    def __init__(self, uow: UnitOfWork) -> None:
        self.uow = uow
        self.log = get_logger(f"app.{type(self).__module__}")
