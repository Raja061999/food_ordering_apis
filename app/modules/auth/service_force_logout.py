"""
PURPOSE:    Force logout of a staff user or a customer (token_version bump + every session revoked), audited.
LAYER:      modules / auth (application service)
DEPENDS ON: modules.auth.sessions, modules.audit (@audit_log), customers / admin_users repositories
USED BY:    modules.auth.router_admin (POST /users/{id}/force-logout, /customers/{id}/force-logout)

Required permission (enforced at the route): `user:force_logout`.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import func, select

from app.common.base.service import BaseService
from app.core.container import AppContainer
from app.core.exceptions import NotFoundError
from app.core.surfaces import Surface
from app.core.uow import UnitOfWork
from app.modules.admin_users.repository import AdminUserRepository
from app.modules.audit.decorator import audit_log
from app.modules.auth.models import AuthSession
from app.modules.auth.principal import Principal
from app.modules.auth.sessions import SessionManager
from app.modules.customers.repository import CustomerRepository
from app.modules.rbac.cache import PermissionCacheProxy


class ForceLogoutService(BaseService):
    """Kill every session of another account."""

    def __init__(self, uow: UnitOfWork, container: AppContainer, actor: Principal) -> None:
        super().__init__(uow)
        self.actor = actor
        self.sessions = SessionManager(uow, container)
        self.permissions = PermissionCacheProxy(container.redis, container.settings, container.session_factory)

    @audit_log("admin_user.force_logout", entity="admin_user", entity_arg="admin_id", snapshot="_snapshot_admin")
    async def force_logout_admin(self, *, admin_id: uuid.UUID) -> int:
        """Returns the new token_version."""
        if not await self.uow.repo(AdminUserRepository).exists(admin_id):
            raise NotFoundError("Admin user not found")
        return await self.sessions.end_all(Surface.ADMIN, admin_id)

    @audit_log("customer.force_logout", entity="customer", entity_arg="customer_id", snapshot="_snapshot_customer")
    async def force_logout_customer(self, *, customer_id: uuid.UUID) -> int:
        """Returns the new token_version."""
        if not await self.uow.repo(CustomerRepository).exists(customer_id):
            raise NotFoundError("Customer not found")
        return await self.sessions.end_all(Surface.CUSTOMER, customer_id)

    async def _snapshot_admin(self, admin_id: uuid.UUID) -> dict[str, Any] | None:
        admin = await self.uow.repo(AdminUserRepository).get(admin_id)
        return (
            None if admin is None else await self._snapshot(Surface.ADMIN, admin_id, admin.token_version, admin.status)
        )

    async def _snapshot_customer(self, customer_id: uuid.UUID) -> dict[str, Any] | None:
        customer = await self.uow.repo(CustomerRepository).get(customer_id)
        if customer is None:
            return None
        return await self._snapshot(Surface.CUSTOMER, customer_id, customer.token_version, customer.status)

    async def _snapshot(self, audience: Surface, subject_id: uuid.UUID, version: int, status: str) -> dict[str, Any]:
        live = await self.uow.session.scalar(
            select(func.count()).where(
                AuthSession.audience == audience.value,
                AuthSession.subject_id == subject_id,
                AuthSession.revoked_at.is_(None),
            )
        )
        return {"id": subject_id, "token_version": version, "status": status, "active_sessions": int(live or 0)}
