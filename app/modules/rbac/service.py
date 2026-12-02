"""
PURPOSE:    RBAC use cases: role CRUD, role permissions, user role assignments (optionally outlet-scoped), per-user
            ALLOW/DENY overrides, "my permissions"; every write audited and followed by cache invalidation.
LAYER:      modules / rbac (application service)
DEPENDS ON: modules.rbac (repository, cache, effective), modules.audit (@audit_log), core.locks, core.uow
USED BY:    modules.rbac.router, modules.admin_users.service (initial role on create)

Safety rules (SPEC B.2 + Phase 2b brief):
  RULE no escalation:  you can grant (to a role, to a user via a role, or as an ALLOW override) only permissions you
                       hold yourself, at that scope (global grant needs a global grant; outlet grant: global or that
                       outlet). Revoking and DENY overrides are never escalation.
  RULE SUPER_ADMIN:    not editable via API (name, permissions, delete); never ASSIGNED via API (seed only); overrides
                       do not apply to super admins (bypass), so setting one is refused.
  RULE last SUPER_ADMIN: the last ACTIVE global SUPER_ADMIN cannot lose the role or be deactivated (409). SAFETY:
                       checked under the RBAC_SUPER_ADMINS advisory lock so two concurrent removals serialize.
  RULE system roles:   cannot be deleted or renamed (seed upserts by name); their permissions are editable
                       (except SUPER_ADMIN).
  RULE no self-modification: an admin cannot assign/revoke their own roles, set/delete their own overrides, or edit
                       / delete / change permissions of a role they hold (403 SELF_MODIFICATION). Changes to your
                       own access always need a second admin.
  ASYNC: cache invalidation runs after COMMIT (UoW.after_commit): role definition -> global version bump;
         assignment / override -> that user's version bump.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy.exc import IntegrityError

from app.common.base.service import BaseService
from app.common.static_data.error_codes import ErrorCode
from app.core.container import AppContainer
from app.core.exceptions import (
    ConflictError,
    ForbiddenError,
    InvalidInputError,
    NotFoundError,
    StaleVersionError,
)
from app.core.locks import AdvisoryNamespace, advisory_xact_lock
from app.core.uow import UnitOfWork
from app.modules.admin_users.models import AdminUser
from app.modules.admin_users.repository import AdminUserRepository
from app.modules.audit.decorator import audit_log
from app.modules.auth.principal import Principal
from app.modules.outlets.repository import OutletRepository
from app.modules.rbac.cache import PermissionCacheProxy
from app.modules.rbac.effective import EffectivePermissions
from app.modules.rbac.models import Role, UserPermissionOverride, UserRole
from app.modules.rbac.repository import SUPER_ADMIN, RbacRepository


class PrivilegeEscalationError(ForbiddenError):
    """Tried to grant a permission the actor does not hold at that scope."""

    code = ErrorCode.PRIVILEGE_ESCALATION


class LastSuperAdminError(ConflictError):
    """Would leave the system without an active global SUPER_ADMIN."""

    code = ErrorCode.LAST_SUPER_ADMIN


class RoleNotEditableError(ConflictError):
    """SUPER_ADMIN changes, system-role deletion/rename, SUPER_ADMIN assignment via API."""

    code = ErrorCode.ROLE_NOT_EDITABLE


class SelfModificationError(ForbiddenError):
    """An admin tried to change their own roles, overrides, or a role they hold."""

    code = ErrorCode.SELF_MODIFICATION


class RoleInUseError(ConflictError):
    """Deleting a role that is still assigned."""

    code = ErrorCode.ROLE_IN_USE


class RbacService(BaseService):
    """RBAC use cases for one actor (an authenticated admin) inside one Unit of Work."""

    def __init__(
        self, uow: UnitOfWork, container: AppContainer, actor: Principal, actor_permissions: EffectivePermissions
    ) -> None:
        super().__init__(uow)
        self.actor = actor
        self.actor_permissions = actor_permissions
        self.cache = PermissionCacheProxy(container.redis, container.settings, container.session_factory)

    @property
    def repo(self) -> RbacRepository:
        return self.uow.repo(RbacRepository)

    # ------------------------------------------------------------ reads
    async def list_permissions(self) -> list[Any]:
        """The catalogue."""
        return list(await self.repo.list_permissions())

    async def list_roles(self) -> list[tuple[Role, int, int]]:
        """Roles with permission / holder counts."""
        return await self.repo.list_roles()

    async def get_role(self, role_id: uuid.UUID) -> tuple[Role, list[str]]:
        """A role and its permissions."""
        role = await self._role_or_404(role_id)
        return role, await self.repo.role_permission_codes(role.id)

    async def user_roles(self, admin_id: uuid.UUID) -> list[tuple[UserRole, Role]]:
        """A user's assignments."""
        await self._admin_or_404(admin_id)
        return await self.repo.user_assignments(admin_id)

    async def user_overrides(self, admin_id: uuid.UUID) -> list[UserPermissionOverride]:
        """A user's overrides."""
        await self._admin_or_404(admin_id)
        return list(await self.repo.user_overrides(admin_id))

    # ------------------------------------------------------------ role writes
    @audit_log("role.create", entity="role", entity_arg=None, snapshot="_snapshot_role")
    async def create_role(self, *, name: str, description: str, permission_codes: set[str]) -> Role:
        """Create a custom role (optionally with permissions, subject to no-escalation)."""
        await self._validate_codes(permission_codes)
        self._ensure_can_grant(permission_codes, outlet_id=None)
        if await self.repo.get_role_by_name(name):
            raise ConflictError(f"A role named {name} already exists.")
        role = Role(name=name, description=description, is_system=False, created_by=self.actor.subject_id)
        self.uow.session.add(role)
        try:
            await self.uow.session.flush()
        except IntegrityError as exc:
            raise ConflictError(f"A role named {name} already exists.") from exc
        await self.repo.add_role_permissions(role.id, permission_codes, self.actor.subject_id)
        return role

    @audit_log("role.update", entity="role", entity_arg="role_id", snapshot="_snapshot_role")
    async def update_role(
        self, *, role_id: uuid.UUID, name: str | None, description: str | None, expected_version: int
    ) -> Role:
        """Rename / re-describe a role (optimistic lock on `version`)."""
        role = await self._editable_role(role_id)
        if role.version != expected_version:
            raise StaleVersionError()
        if name is not None and name != role.name:
            if role.is_system:
                raise RoleNotEditableError("System roles cannot be renamed.")
            if await self.repo.get_role_by_name(name):
                raise ConflictError(f"A role named {name} already exists.")
            role.name = name
        if description is not None:
            role.description = description
        role.updated_by = self.actor.subject_id
        await self.uow.session.flush()
        self.uow.after_commit(self.cache.invalidate_all)
        return role

    @audit_log("role.delete", entity="role", entity_arg="role_id", snapshot="_snapshot_role")
    async def delete_role(self, *, role_id: uuid.UUID) -> None:
        """Delete a custom, unassigned role."""
        role = await self._editable_role(role_id)
        if role.is_system:
            raise RoleNotEditableError("System roles cannot be deleted.")
        if await self.repo.role_holder_count(role.id):
            raise RoleInUseError()
        await self.uow.session.delete(role)
        await self.uow.session.flush()
        self.uow.after_commit(self.cache.invalidate_all)

    @audit_log("role.permissions.add", entity="role", entity_arg="role_id", snapshot="_snapshot_role")
    async def add_role_permissions(self, *, role_id: uuid.UUID, permission_codes: set[str]) -> int:
        """Grant permissions to a role (no-escalation: global scope, since the role may be assigned globally)."""
        await self._editable_role(role_id)
        await self._validate_codes(permission_codes)
        self._ensure_can_grant(permission_codes, outlet_id=None)
        added = await self.repo.add_role_permissions(role_id, permission_codes, self.actor.subject_id)
        self.uow.after_commit(self.cache.invalidate_all)
        return added

    @audit_log("role.permissions.remove", entity="role", entity_arg="role_id", snapshot="_snapshot_role")
    async def remove_role_permission(self, *, role_id: uuid.UUID, permission_code: str) -> None:
        """Remove one permission from a role (never escalation)."""
        await self._editable_role(role_id)
        if not await self.repo.remove_role_permission(role_id, permission_code):
            raise NotFoundError("The role does not have this permission.")
        self.uow.after_commit(self.cache.invalidate_all)

    # ------------------------------------------------------------ assignments
    @audit_log("admin_user.role.assign", entity="admin_user", entity_arg="admin_id", snapshot="snapshot_admin_user")
    async def assign_role(self, *, admin_id: uuid.UUID, role_id: uuid.UUID, outlet_id: uuid.UUID | None) -> UserRole:
        """Assign a role to an admin, globally or for one outlet."""
        self._ensure_not_self(admin_id)
        return await self.assign_role_unaudited(admin_id=admin_id, role_id=role_id, outlet_id=outlet_id)

    async def assign_role_unaudited(
        self, *, admin_id: uuid.UUID, role_id: uuid.UUID, outlet_id: uuid.UUID | None
    ) -> UserRole:
        """Assignment logic shared with admin-user creation (whose own audit entry covers it)."""
        await self._admin_or_404(admin_id)
        role = await self._role_or_404(role_id)
        if role.name == SUPER_ADMIN:
            raise RoleNotEditableError("SUPER_ADMIN is assigned by the seed process only.")
        self._ensure_can_grant(set(await self.repo.role_permission_codes(role.id)), outlet_id=outlet_id)
        await self._ensure_outlet(outlet_id)
        assignment = UserRole(
            admin_user_id=admin_id, role_id=role.id, outlet_id=outlet_id, created_by=self.actor.subject_id
        )
        self.uow.session.add(assignment)
        try:
            await self.uow.session.flush()
        except IntegrityError as exc:  # uq_user_roles_user_role_outlet
            raise ConflictError("The user already has this role at this scope.") from exc
        self.uow.after_commit(lambda: self.cache.invalidate_user(admin_id))
        return assignment

    @audit_log("admin_user.role.revoke", entity="admin_user", entity_arg="admin_id", snapshot="snapshot_admin_user")
    async def revoke_role(self, *, admin_id: uuid.UUID, assignment_id: uuid.UUID) -> None:
        """Remove one assignment. The last active global SUPER_ADMIN is protected."""
        self._ensure_not_self(admin_id)
        await self.lock_super_admin_changes()  # before any row lock (lock order)
        found = await self.repo.get_assignment(assignment_id, admin_id)
        if found is None:
            raise NotFoundError("Assignment not found")
        assignment, role = found
        if role.name == SUPER_ADMIN and assignment.outlet_id is None:
            await self.ensure_not_last_super_admin(admin_id)
        await self.uow.session.delete(assignment)
        await self.uow.session.flush()
        self.uow.after_commit(lambda: self.cache.invalidate_user(admin_id))

    async def lock_super_admin_changes(self) -> None:
        """
        SAFETY (lock ORDER): take the RBAC_SUPER_ADMINS advisory lock BEFORE any row lock in a use case that may
        remove a super admin. Otherwise two crossed deactivations (A deactivates B while B deactivates A) each hold
        one admin row FOR UPDATE and wait on each other: Postgres aborts one with a deadlock (seen as a 500 under
        load). Re-entrant within the transaction, so ensure_not_last_super_admin taking it again is harmless.
        """
        await advisory_xact_lock(self.uow.session, AdvisoryNamespace.RBAC_SUPER_ADMINS, "super-admins")

    async def ensure_not_last_super_admin(self, admin_id: uuid.UUID) -> None:
        """
        Refuse if `admin_id` is the only ACTIVE global SUPER_ADMIN.

        SAFETY (two layers, held until COMMIT/ROLLBACK):
          1. pg_advisory_xact_lock(RBAC_SUPER_ADMINS) serializes every super-admin removal/deactivation, including
             paths that do not touch user_roles (deactivation only changes admin_users.status);
          2. SELECT ... FOR UPDATE on the SUPER_ADMIN assignment rows and their admin rows, so the count below sees
             committed state and no concurrent writer can change those rows until we finish.
        """
        await self.lock_super_admin_changes()
        await self.repo.lock_super_admin_rows()
        holders = await self.repo.active_super_admin_ids()
        if admin_id in holders and len(holders) <= 1:
            raise LastSuperAdminError()

    # ------------------------------------------------------------ overrides
    @audit_log("admin_user.override.set", entity="admin_user", entity_arg="admin_id", snapshot="snapshot_admin_user")
    async def set_override(
        self, *, admin_id: uuid.UUID, permission_code: str, effect: str, outlet_id: uuid.UUID | None, reason: str | None
    ) -> UserPermissionOverride:
        """Create or replace the ALLOW/DENY override for (user, permission, scope)."""
        self._ensure_not_self(admin_id)
        await self._admin_or_404(admin_id)
        await self._validate_codes({permission_code})
        if await self._is_super_admin(admin_id):
            raise RoleNotEditableError("Overrides do not apply to a SUPER_ADMIN (bypass); refusing to set one.")
        if effect == "ALLOW":
            self._ensure_can_grant({permission_code}, outlet_id=outlet_id)
        await self._ensure_outlet(outlet_id)
        override = await self.repo.find_override(admin_id, permission_code, outlet_id)
        if override is None:
            override = UserPermissionOverride(
                admin_user_id=admin_id,
                permission_code=permission_code,
                outlet_id=outlet_id,
                effect=effect,
                reason=reason,
                created_by=self.actor.subject_id,
            )
            self.uow.session.add(override)
        else:
            override.effect, override.reason, override.created_by = effect, reason, self.actor.subject_id
        await self.uow.session.flush()
        self.uow.after_commit(lambda: self.cache.invalidate_user(admin_id))
        return override

    @audit_log("admin_user.override.delete", entity="admin_user", entity_arg="admin_id", snapshot="snapshot_admin_user")
    async def delete_override(self, *, admin_id: uuid.UUID, override_id: uuid.UUID) -> None:
        """Remove an override (IDOR-safe: must belong to admin_id)."""
        self._ensure_not_self(admin_id)
        overrides = {o.id: o for o in await self.repo.user_overrides(admin_id)}
        if override_id not in overrides:
            raise NotFoundError("Override not found")
        await self.uow.session.delete(overrides[override_id])
        await self.uow.session.flush()
        self.uow.after_commit(lambda: self.cache.invalidate_user(admin_id))

    # ------------------------------------------------------------ snapshots (audit before/after; no secrets)
    async def _snapshot_role(self, role_id: uuid.UUID) -> dict[str, Any] | None:
        role = await self.repo.get_role(role_id)
        if role is None:
            return None
        return {
            "id": role.id,
            "name": role.name,
            "description": role.description,
            "is_system": role.is_system,
            "version": role.version,
            "permissions": await self.repo.role_permission_codes(role.id),
        }

    async def snapshot_admin_user(self, admin_id: uuid.UUID) -> dict[str, Any] | None:
        """Admin user incl. roles and overrides (shared with AdminUserService audits)."""
        admin = await self.uow.repo(AdminUserRepository).get(admin_id, include_deleted=True)
        if admin is None:
            return None
        return {
            "id": admin.id,
            "email": admin.email,
            "name": admin.name,
            "status": admin.status,
            "token_version": admin.token_version,
            "roles": [
                {"role": r.name, "outlet_id": a.outlet_id} for a, r in await self.repo.user_assignments(admin_id)
            ],
            "overrides": [
                {"permission": o.permission_code, "effect": o.effect, "outlet_id": o.outlet_id}
                for o in await self.repo.user_overrides(admin_id)
            ],
        }

    # ------------------------------------------------------------ helpers
    async def _ensure_outlet(self, outlet_id: uuid.UUID | None) -> None:
        """422 for an unknown/deleted outlet (instead of a raw FK violation from user_roles/overrides.outlet_id)."""
        if outlet_id is not None and not await self.uow.repo(OutletRepository).exists(outlet_id):
            raise InvalidInputError("Unknown outlet_id")

    def _ensure_can_grant(self, codes: set[str], *, outlet_id: uuid.UUID | None) -> None:
        """RULE no escalation (see module docstring)."""
        scope = str(outlet_id) if outlet_id else None
        missing = sorted(code for code in codes if not self.actor_permissions.allows(code, scope))
        if missing:
            self.log.warning(
                "security.privilege_escalation_blocked",
                actor_id=str(self.actor.subject_id),
                missing=missing,
                outlet_id=scope,
            )
            raise PrivilegeEscalationError(f"You do not hold: {', '.join(missing)}")

    async def _validate_codes(self, codes: set[str]) -> None:
        unknown = codes - await self.repo.existing_codes(codes)
        if unknown:
            raise InvalidInputError(f"Unknown permission(s): {', '.join(sorted(unknown))}")

    async def _role_or_404(self, role_id: uuid.UUID) -> Role:
        role = await self.repo.get_role(role_id)
        if role is None:
            raise NotFoundError("Role not found")
        return role

    async def _editable_role(self, role_id: uuid.UUID) -> Role:
        role = await self._role_or_404(role_id)
        if role.name == SUPER_ADMIN:
            raise RoleNotEditableError("SUPER_ADMIN is not editable via the API.")
        if any(r.id == role.id for _, r in await self.repo.user_assignments(self.actor.subject_id)):
            raise SelfModificationError("You hold this role; another admin must change it.")
        return role

    def _ensure_not_self(self, admin_id: uuid.UUID) -> None:
        if admin_id == self.actor.subject_id:
            raise SelfModificationError()

    async def _admin_or_404(self, admin_id: uuid.UUID) -> AdminUser:
        admin = await self.uow.repo(AdminUserRepository).get(admin_id)
        if admin is None:
            raise NotFoundError("Admin user not found")
        return admin

    async def _is_super_admin(self, admin_id: uuid.UUID) -> bool:
        return any(r.name == SUPER_ADMIN and a.outlet_id is None for a, r in await self.repo.user_assignments(admin_id))
