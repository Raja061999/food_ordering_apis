"""
PURPOSE:    Idempotent sync of the permission catalogue and the system roles from static_data.
LAYER:      modules / rbac (bootstrap)
DEPENDS ON: static_data.permissions_catalogue, static_data.default_roles, modules.rbac.models
USED BY:    scripts/seed_rbac.py, scripts/seed_super_admin.py, tests (per-test reset)

Rules:
  - permissions: inserted if missing, description/module refreshed; never deleted (catalogue is append-only).
  - system roles: created if missing WITH their default permissions. Existing roles are NOT changed unless
    reset_defaults=True (admins may have customised e.g. CASHIER).
  - SUPER_ADMIN stores no permission rows: it is an implicit ALL (bypass) and is not editable via the API.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.common.static_data.default_roles import DEFAULT_ROLES
from app.common.static_data.default_roles import Role as RoleName
from app.common.static_data.permissions_catalogue import Permission as CataloguePermission
from app.common.static_data.permissions_catalogue import describe
from app.modules.rbac.cache import PermissionCacheProxy
from app.modules.rbac.models import Permission, Role, RolePermission


@dataclass(frozen=True, slots=True)
class SyncReport:
    """What the sync did."""

    permissions_total: int
    roles_created: list[str]
    roles_reset: list[str]


async def sync_rbac(session: AsyncSession, *, reset_defaults: bool = False) -> SyncReport:
    """Upsert catalogue + system roles. The caller commits."""
    # STEP 1: permissions (ON CONFLICT keeps it idempotent and race-safe).
    rows = [{"code": p.value, "module": p.module, "description": describe(p)} for p in CataloguePermission]
    stmt = insert(Permission).values(rows)
    await session.execute(
        stmt.on_conflict_do_update(
            index_elements=[Permission.code],
            set_={"module": stmt.excluded.module, "description": stmt.excluded.description},
        )
    )

    # STEP 2: system roles.
    existing = {r.name: r for r in (await session.scalars(select(Role))).all()}
    created, reset = [], []
    for name, spec in DEFAULT_ROLES.items():
        role = existing.get(name.value)
        defaults = set() if name is RoleName.SUPER_ADMIN else {p.value for p in spec.permissions}
        if role is None:
            role = Role(name=name.value, description=spec.description, is_system=True)
            session.add(role)
            await session.flush()
            created.append(name.value)
        elif reset_defaults:
            role.is_system, role.description = True, spec.description
            await session.execute(delete(RolePermission).where(RolePermission.role_id == role.id))
            reset.append(name.value)
        else:
            continue
        session.add_all([RolePermission(role_id=role.id, permission_code=code) for code in sorted(defaults)])
    await session.flush()
    return SyncReport(permissions_total=len(rows), roles_created=created, roles_reset=reset)


async def sync_and_invalidate(
    factory: async_sessionmaker[AsyncSession], proxy: PermissionCacheProxy, *, reset_defaults: bool = False
) -> SyncReport:
    """
    The deploy step after `alembic upgrade head`: sync in one transaction, COMMIT, then bump the global
    permission-cache version so running API processes drop every cached EffectivePermissions (e.g. after migration
    0013 replaced `coupon:manage` with create/read/update/delete).
    """
    async with factory() as session:
        report = await sync_rbac(session, reset_defaults=reset_defaults)
        await session.commit()
    await proxy.invalidate_all()
    return report
