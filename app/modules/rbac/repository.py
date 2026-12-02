"""
PURPOSE:    RBAC data access: the ONE-query effective-permission loader, roles, role permissions, assignments,
            overrides, super-admin counting.
LAYER:      modules / rbac (persistence)
DEPENDS ON: SQLAlchemy, modules.rbac.models, modules.admin_users.models
USED BY:    modules.rbac.cache (loader), service, seed, admin_users service

RULE: repositories never commit; the UnitOfWork (and @audit_log) does.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import Any

from sqlalchemy import delete, func, literal, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.static_data.auth import AccountStatus
from app.modules.admin_users.models import AdminUser
from app.modules.rbac.models import Permission, Role, RolePermission, UserPermissionOverride, UserRole

SUPER_ADMIN = "SUPER_ADMIN"


class RbacRepository:
    """All RBAC tables."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    # ------------------------------------------------------------ effective permissions (hot path on cache miss)
    async def effective_rows(self, admin_id: uuid.UUID) -> list[tuple[str, str | None, str | None, str | None]]:
        """
        Everything that decides a user's permissions, in ONE round-trip:
          role grants  (kind='grant', code, outlet_id, role name)  -- LEFT JOIN so a perm-less SUPER_ADMIN still shows
          overrides    (kind='allow'|'deny', code, outlet_id, NULL)
        PERF: uq_user_roles_user_role_outlet and uq_user_permission_overrides_user_perm_outlet (leading admin_user_id),
              role_permissions PK (leading role_id).
        """
        grants = (
            select(
                literal("grant").label("kind"),
                RolePermission.permission_code.label("code"),
                UserRole.outlet_id.label("outlet_id"),
                Role.name.label("role_name"),
            )
            .select_from(UserRole)
            .join(Role, Role.id == UserRole.role_id)
            .outerjoin(RolePermission, RolePermission.role_id == Role.id)
            .where(UserRole.admin_user_id == admin_id)
        )
        overrides = select(
            func.lower(UserPermissionOverride.effect).label("kind"),
            UserPermissionOverride.permission_code.label("code"),
            UserPermissionOverride.outlet_id.label("outlet_id"),
            literal(None).label("role_name"),
        ).where(UserPermissionOverride.admin_user_id == admin_id)
        rows = (await self.session.execute(union_all(grants, overrides))).all()
        return [(str(r.kind), r.code, str(r.outlet_id) if r.outlet_id else None, r.role_name) for r in rows]

    # ------------------------------------------------------------ permissions
    async def list_permissions(self) -> Sequence[Permission]:
        """Catalogue, ordered by code. PERF: PK scan of a ~80-row table."""
        return (await self.session.scalars(select(Permission).order_by(Permission.code))).all()

    async def existing_codes(self, codes: set[str]) -> set[str]:
        """Which of `codes` exist in the catalogue."""
        if not codes:
            return set()
        found = await self.session.scalars(select(Permission.code).where(Permission.code.in_(codes)))
        return set(found.all())

    # ------------------------------------------------------------ roles
    async def list_roles(self) -> list[tuple[Role, int, int]]:
        """Roles with permission and holder counts (two correlated counts, one query)."""
        perm_count = select(func.count()).where(RolePermission.role_id == Role.id).correlate(Role).scalar_subquery()
        holders = select(func.count()).where(UserRole.role_id == Role.id).correlate(Role).scalar_subquery()
        rows = (await self.session.execute(select(Role, perm_count, holders).order_by(Role.name))).all()
        return [(r[0], int(r[1]), int(r[2])) for r in rows]

    async def get_role(self, role_id: uuid.UUID, *, for_update: bool = False) -> Role | None:
        """Role by PK."""
        stmt = select(Role).where(Role.id == role_id)
        if for_update:
            stmt = stmt.with_for_update()
        return (await self.session.scalars(stmt)).one_or_none()

    async def get_role_by_name(self, name: str) -> Role | None:
        """Role by name. PERF: uq_roles_name."""
        return (await self.session.scalars(select(Role).where(Role.name == name))).one_or_none()

    async def role_permission_codes(self, role_id: uuid.UUID) -> list[str]:
        """A role's permissions. PERF: role_permissions PK (leading role_id)."""
        codes = await self.session.scalars(
            select(RolePermission.permission_code)
            .where(RolePermission.role_id == role_id)
            .order_by(RolePermission.permission_code)
        )
        return list(codes.all())

    async def add_role_permissions(self, role_id: uuid.UUID, codes: set[str], actor: uuid.UUID | None) -> int:
        """Grant codes to a role (already-present ones are skipped). Returns how many were added."""
        present = set(await self.role_permission_codes(role_id))
        new = sorted(codes - present)
        self.session.add_all([RolePermission(role_id=role_id, permission_code=code, created_by=actor) for code in new])
        await self.session.flush()
        return len(new)

    async def remove_role_permission(self, role_id: uuid.UUID, code: str) -> int:
        """Remove one permission from a role."""
        result: Any = await self.session.execute(
            delete(RolePermission).where(RolePermission.role_id == role_id, RolePermission.permission_code == code)
        )
        return int(result.rowcount or 0)

    async def role_holder_count(self, role_id: uuid.UUID) -> int:
        """How many assignments use the role. PERF: ix_user_roles_role_id."""
        return int(await self.session.scalar(select(func.count()).where(UserRole.role_id == role_id)) or 0)

    # ------------------------------------------------------------ assignments
    async def user_assignments(self, admin_id: uuid.UUID) -> list[tuple[UserRole, Role]]:
        """A user's role assignments. PERF: uq_user_roles_user_role_outlet (leading admin_user_id)."""
        rows = await self.session.execute(
            select(UserRole, Role)
            .join(Role, Role.id == UserRole.role_id)
            .where(UserRole.admin_user_id == admin_id)
            .order_by(Role.name, UserRole.outlet_id.nulls_first())
        )
        return [(r[0], r[1]) for r in rows.all()]

    async def get_assignment(self, assignment_id: uuid.UUID, admin_id: uuid.UUID) -> tuple[UserRole, Role] | None:
        """One assignment of one user (IDOR-safe: must belong to admin_id)."""
        row = (
            await self.session.execute(
                select(UserRole, Role)
                .join(Role, Role.id == UserRole.role_id)
                .where(UserRole.id == assignment_id, UserRole.admin_user_id == admin_id)
            )
        ).one_or_none()
        return (row[0], row[1]) if row else None

    async def lock_super_admin_rows(self) -> None:
        """SELECT ... FOR UPDATE the global SUPER_ADMIN assignments and their admin rows (see the service)."""
        await self.session.execute(
            select(UserRole.id, AdminUser.id)
            .join(Role, Role.id == UserRole.role_id)
            .join(AdminUser, AdminUser.id == UserRole.admin_user_id)
            .where(Role.name == SUPER_ADMIN, UserRole.outlet_id.is_(None))
            .with_for_update(of=[UserRole, AdminUser])
        )

    async def active_super_admin_ids(self) -> set[uuid.UUID]:
        """
        ACTIVE admins holding SUPER_ADMIN globally.

        SAFETY: call only while holding the RBAC_SUPER_ADMINS advisory lock, so two concurrent removals cannot both
        see "there is another one left". PERF: uq_roles_name -> ix_user_roles_role_id -> admin_users PK.
        """
        ids = await self.session.scalars(
            select(UserRole.admin_user_id)
            .join(Role, Role.id == UserRole.role_id)
            .join(AdminUser, AdminUser.id == UserRole.admin_user_id)
            .where(
                Role.name == SUPER_ADMIN,
                UserRole.outlet_id.is_(None),
                AdminUser.status == AccountStatus.ACTIVE,
                AdminUser.deleted_at.is_(None),
            )
        )
        return set(ids.all())

    # ------------------------------------------------------------ overrides
    async def user_overrides(self, admin_id: uuid.UUID) -> Sequence[UserPermissionOverride]:
        """A user's overrides. PERF: uq_user_permission_overrides_user_perm_outlet (leading admin_user_id)."""
        return (
            await self.session.scalars(
                select(UserPermissionOverride)
                .where(UserPermissionOverride.admin_user_id == admin_id)
                .order_by(UserPermissionOverride.permission_code)
            )
        ).all()

    async def find_override(
        self, admin_id: uuid.UUID, code: str, outlet_id: uuid.UUID | None
    ) -> UserPermissionOverride | None:
        """The override for exactly this (user, permission, scope)."""
        outlet_match = (
            UserPermissionOverride.outlet_id.is_(None)
            if outlet_id is None
            else UserPermissionOverride.outlet_id == outlet_id
        )
        return (
            await self.session.scalars(
                select(UserPermissionOverride).where(
                    UserPermissionOverride.admin_user_id == admin_id,
                    UserPermissionOverride.permission_code == code,
                    outlet_match,
                )
            )
        ).one_or_none()
