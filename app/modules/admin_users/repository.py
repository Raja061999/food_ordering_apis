"""
PURPOSE:    Admin user data access (lookups used by authentication and the seed script).
LAYER:      modules / admin_users (persistence)
DEPENDS ON: common.base.repository, modules.admin_users.models
USED BY:    modules.auth.service_admin, scripts/seed_super_admin.py
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence

from sqlalchemy import exists, or_, select

from app.common.base.repository import MAX_PAGE_SIZE, BaseRepository
from app.common.static_data.auth import AccountStatus
from app.modules.admin_users.models import AdminUser
from app.modules.rbac.models import Role, UserRole


class AdminUserRepository(BaseRepository[AdminUser]):
    """Staff accounts (soft-deleted rows hidden)."""

    model = AdminUser

    async def get_by_email(self, email: str) -> AdminUser | None:
        """PERF: uq_admin_users_email (partial). Emails are stored lower-cased."""
        return (await self.session.scalars(self._select().where(AdminUser.email == email.lower()))).one_or_none()

    async def search_page(
        self,
        *,
        limit: int,
        before_id: uuid.UUID | None,
        is_active: bool | None,
        role_id: uuid.UUID | None,
        query: str | None,
    ) -> Sequence[AdminUser]:
        """
        Newest-first keyset page with filters.

        PERF: keyset on the UUIDv7 PK (constant cost per page). The role filter is an EXISTS on
        uq_user_roles_user_role_outlet. `query` is a case-insensitive substring match on name/email: fine for staff
        tables (thousands of rows); a pg_trgm GIN index arrives with search in Phase 11 if it ever matters.
        RULE: limit capped at MAX_PAGE_SIZE.
        """
        stmt = self._select().order_by(AdminUser.id.desc()).limit(max(1, min(limit, MAX_PAGE_SIZE)))
        if before_id is not None:
            stmt = stmt.where(AdminUser.id < before_id)
        if is_active is not None:
            stmt = stmt.where(
                AdminUser.status == AccountStatus.ACTIVE if is_active else AdminUser.status != AccountStatus.ACTIVE
            )
        if role_id is not None:
            stmt = stmt.where(exists().where(UserRole.admin_user_id == AdminUser.id, UserRole.role_id == role_id))
        if query:
            pattern = "%" + query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            stmt = stmt.where(
                or_(AdminUser.name.ilike(pattern, escape="\\"), AdminUser.email.ilike(pattern, escape="\\"))
            )
        return (await self.session.scalars(stmt)).all()

    async def role_names_for(self, admin_ids: list[uuid.UUID]) -> dict[uuid.UUID, list[str]]:
        """Role names (with outlet suffix) for a page of users in ONE query (no N+1)."""
        if not admin_ids:
            return {}
        rows = await self.session.execute(
            select(UserRole.admin_user_id, Role.name, UserRole.outlet_id)
            .join(Role, Role.id == UserRole.role_id)
            .where(UserRole.admin_user_id.in_(admin_ids))
            .order_by(Role.name)
        )
        out: dict[uuid.UUID, list[str]] = {admin_id: [] for admin_id in admin_ids}
        for admin_id, name, outlet_id in rows.all():
            out[admin_id].append(name if outlet_id is None else f"{name}@{outlet_id}")
        return out
