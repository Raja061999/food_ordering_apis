"""
PURPOSE:    RBAC endpoints under /api/v1/admin/rbac: permission catalogue, roles, role permissions, user role
            assignments, user overrides, my permissions.
LAYER:      modules / rbac (HTTP)
DEPENDS ON: modules.rbac (service, dependencies, schemas), modules.auth.dependencies
USED BY:    app.api.admin_app

Every write is audited (@audit_log in RbacService) and invalidates the permission cache after commit.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request, status

from app.common.static_data.error_codes import ErrorCode as E
from app.core.middleware.errors import responses_for
from app.core.responses import Envelope, ok
from app.core.uow import UnitOfWork
from app.modules.auth.dependencies import CurrentAdmin, get_request_uow, self_service
from app.modules.rbac.dependencies import AdminAccess, CurrentPermissions, require_permissions
from app.modules.rbac.models import Role, UserRole
from app.modules.rbac.schemas import (
    AssignmentOut,
    AssignRoleRequest,
    MyPermissionsOut,
    OverrideOut,
    OverrideRequest,
    PermissionOut,
    RoleCreateRequest,
    RoleOut,
    RolePermissionsRequest,
    RoleSummaryOut,
    RoleUpdateRequest,
)
from app.modules.rbac.service import RbacService

router = APIRouter(prefix="/rbac", tags=["Admin - RBAC"])

AUTH = (E.UNAUTHORIZED, E.TOKEN_INVALID, E.TOKEN_EXPIRED, E.TOKEN_REVOKED, E.WRONG_AUDIENCE)
READ = (*AUTH, E.PERMISSION_DENIED, E.RATE_LIMITED)
CREATE = (*READ, E.VALIDATION_ERROR, E.SERVICE_UNAVAILABLE)
WRITE = (*CREATE, E.SELF_MODIFICATION)  # every write that targets a user or an existing role
Uow = Annotated[UnitOfWork, Depends(get_request_uow)]


def _service(request: Request, uow: UnitOfWork, access: AdminAccess) -> RbacService:
    return RbacService(uow, request.state.container, access.principal, access.permissions)


def _role_out(role: Role, permissions: list[str]) -> dict[str, Any]:
    return RoleOut(
        id=role.id,
        name=role.name,
        description=role.description,
        is_system=role.is_system,
        version=role.version,
        permissions=permissions,
    ).model_dump(mode="json")


def _assignment_out(assignment: UserRole, role: Role) -> dict[str, Any]:
    return AssignmentOut(
        id=assignment.id,
        role_id=role.id,
        role_name=role.name,
        outlet_id=assignment.outlet_id,
        created_at=assignment.created_at,
    ).model_dump(mode="json")


# ---------------------------------------------------------------- me
@router.get(
    "/me/permissions",
    summary="My effective permissions",
    description=(
        "What the caller may do, after roles, outlet scopes and overrides are combined.\n\n"
        "**Who can call:** any authenticated admin. **Required permission:** none (own permissions only).\n\n"
        "**Cache:** served by the PermissionCacheProxy: one Redis call, zero DB queries on a hit."
    ),
    operation_id="admin_rbac_my_permissions",
    response_model=Envelope[MyPermissionsOut],
    responses=responses_for(*AUTH, E.RATE_LIMITED, E.SERVICE_UNAVAILABLE),
)
@self_service
async def my_permissions(principal: CurrentAdmin, effective: CurrentPermissions) -> dict[str, Any]:
    """Who may I be."""
    return ok(
        MyPermissionsOut(
            admin_id=principal.subject_id,
            is_super_admin=effective.is_super_admin,
            permissions={k: sorted(v) for k, v in sorted(effective.grants.items())},
            denied={k: sorted(v) for k, v in sorted(effective.denies.items())},
        ).model_dump(mode="json")
    )


# ---------------------------------------------------------------- catalogue + roles
@router.get(
    "/permissions",
    summary="Permission catalogue",
    description="All `module:action` permissions.\n\n**Required permission:** `role:read`.",
    operation_id="admin_rbac_permissions_list",
    response_model=Envelope[list[PermissionOut]],
    responses=responses_for(*READ),
)
@require_permissions("role:read")
async def list_permissions(request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """Catalogue."""
    rows = await _service(request, uow, access).list_permissions()
    return ok([PermissionOut.model_validate(r).model_dump() for r in rows])


@router.get(
    "/roles",
    summary="List roles",
    description="Roles with permission and holder counts.\n\n**Required permission:** `role:read`.",
    operation_id="admin_rbac_roles_list",
    response_model=Envelope[list[RoleSummaryOut]],
    responses=responses_for(*READ),
)
@require_permissions("role:read")
async def list_roles(request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """Roles."""
    rows = await _service(request, uow, access).list_roles()
    return ok(
        [
            RoleSummaryOut(
                id=r.id,
                name=r.name,
                description=r.description,
                is_system=r.is_system,
                version=r.version,
                permission_count=perms,
                holder_count=holders,
            ).model_dump(mode="json")
            for r, perms, holders in rows
        ]
    )


@router.post(
    "/roles",
    status_code=status.HTTP_201_CREATED,
    summary="Create a custom role",
    description=(
        "Creates a role, optionally with permissions.\n\n**Required permission:** `role:manage`.\n\n"
        "**Rules:** you can only include permissions you hold globally (403 PRIVILEGE_ESCALATION); names are unique "
        "UPPER_SNAKE_CASE (409).\n\n**Side effects:** `audit_logs` row `role.create`."
    ),
    operation_id="admin_rbac_roles_create",
    response_model=Envelope[RoleOut],
    responses=responses_for(*CREATE, E.PRIVILEGE_ESCALATION, E.CONFLICT),
)
@require_permissions("role:manage")
async def create_role(body: RoleCreateRequest, request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """Create role."""
    service = _service(request, uow, access)
    role = await service.create_role(
        name=body.name, description=body.description, permission_codes=set(body.permissions)
    )
    _, permissions = await service.get_role(role.id)
    return ok(_role_out(role, permissions), message="Role created")


@router.get(
    "/roles/{role_id}",
    summary="Get a role",
    description="A role and its permissions.\n\n**Required permission:** `role:read`.",
    operation_id="admin_rbac_roles_get",
    response_model=Envelope[RoleOut],
    responses=responses_for(*READ, E.NOT_FOUND),
)
@require_permissions("role:read")
async def get_role(role_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """Role detail."""
    role, permissions = await _service(request, uow, access).get_role(role_id)
    return ok(_role_out(role, permissions))


@router.patch(
    "/roles/{role_id}",
    summary="Rename / describe a role",
    description=(
        "Updates name and/or description with optimistic locking (`version`).\n\n**Required permission:** "
        "`role:manage`.\n\n**Rules:** SUPER_ADMIN is not editable; system roles cannot be renamed (409 "
        "ROLE_NOT_EDITABLE); stale `version` -> 409 STALE_VERSION.\n\n**Side effects:** audit `role.update`; "
        "global permission-cache version bump."
    ),
    operation_id="admin_rbac_roles_update",
    response_model=Envelope[RoleOut],
    responses=responses_for(*WRITE, E.NOT_FOUND, E.ROLE_NOT_EDITABLE, E.STALE_VERSION, E.CONFLICT),
)
@require_permissions("role:manage")
async def update_role(
    role_id: uuid.UUID, body: RoleUpdateRequest, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Update role."""
    service = _service(request, uow, access)
    await service.update_role(
        role_id=role_id, name=body.name, description=body.description, expected_version=body.version
    )
    role, permissions = await service.get_role(role_id)
    return ok(_role_out(role, permissions), message="Role updated")


@router.delete(
    "/roles/{role_id}",
    summary="Delete a custom role",
    description=(
        "Deletes a custom role that nobody holds.\n\n**Required permission:** `role:manage`.\n\n**Rules:** system "
        "roles cannot be deleted (409 ROLE_NOT_EDITABLE); assigned roles -> 409 ROLE_IN_USE.\n\n"
        "**Side effects:** audit `role.delete`."
    ),
    operation_id="admin_rbac_roles_delete",
    response_model=Envelope[None],
    responses=responses_for(*WRITE, E.NOT_FOUND, E.ROLE_NOT_EDITABLE, E.ROLE_IN_USE),
)
@require_permissions("role:manage")
async def delete_role(role_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """Delete role."""
    await _service(request, uow, access).delete_role(role_id=role_id)
    return ok(message="Role deleted")


@router.post(
    "/roles/{role_id}/permissions",
    summary="Add permissions to a role",
    description=(
        "Grants permissions to a role (already-present ones are ignored).\n\n**Required permission:** "
        "`role:manage`.\n\n**Rules:** only permissions you hold globally (403 PRIVILEGE_ESCALATION); SUPER_ADMIN "
        "is not editable.\n\n**Side effects:** audit `role.permissions.add`; global cache version bump, so every "
        "holder sees the change on their next request."
    ),
    operation_id="admin_rbac_role_permissions_add",
    response_model=Envelope[RoleOut],
    responses=responses_for(*WRITE, E.NOT_FOUND, E.PRIVILEGE_ESCALATION, E.ROLE_NOT_EDITABLE),
)
@require_permissions("role:manage")
async def add_role_permissions(
    role_id: uuid.UUID, body: RolePermissionsRequest, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Grant to role."""
    service = _service(request, uow, access)
    await service.add_role_permissions(role_id=role_id, permission_codes=set(body.permissions))
    role, permissions = await service.get_role(role_id)
    return ok(_role_out(role, permissions), message="Permissions added")


@router.delete(
    "/roles/{role_id}/permissions/{permission_code}",
    summary="Remove a permission from a role",
    description=(
        "**Required permission:** `role:manage`.\n\n**Rules:** SUPER_ADMIN is not editable.\n\n"
        "**Side effects:** audit `role.permissions.remove`; global cache version bump (immediate for all holders)."
    ),
    operation_id="admin_rbac_role_permissions_remove",
    response_model=Envelope[None],
    responses=responses_for(*WRITE, E.NOT_FOUND, E.ROLE_NOT_EDITABLE),
)
@require_permissions("role:manage")
async def remove_role_permission(
    role_id: uuid.UUID, permission_code: str, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Revoke from role."""
    await _service(request, uow, access).remove_role_permission(role_id=role_id, permission_code=permission_code)
    return ok(message="Permission removed")


# ---------------------------------------------------------------- user assignments
@router.get(
    "/users/{admin_id}/roles",
    summary="A user's role assignments",
    description="**Required permission:** `role:read`.",
    operation_id="admin_rbac_user_roles_list",
    response_model=Envelope[list[AssignmentOut]],
    responses=responses_for(*READ, E.NOT_FOUND),
)
@require_permissions("role:read")
async def list_user_roles(admin_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """User's roles."""
    rows = await _service(request, uow, access).user_roles(admin_id)
    return ok([_assignment_out(a, r) for a, r in rows])


@router.post(
    "/users/{admin_id}/roles",
    status_code=status.HTTP_201_CREATED,
    summary="Assign a role to a user",
    description=(
        "Assigns a role globally, or for one outlet (`outlet_id`).\n\n**Required permission:** `role:assign`.\n\n"
        "**Rules:** not on yourself (403 SELF_MODIFICATION); you must hold every permission of the role "
        "at that scope (403 PRIVILEGE_ESCALATION); SUPER_ADMIN "
        "is seed-only (409 ROLE_NOT_EDITABLE); duplicates -> 409.\n\n**Side effects:** audit "
        "`admin_user.role.assign`; the user's permission-cache version is bumped (effective on their next request)."
    ),
    operation_id="admin_rbac_user_roles_assign",
    response_model=Envelope[AssignmentOut],
    responses=responses_for(*WRITE, E.NOT_FOUND, E.PRIVILEGE_ESCALATION, E.ROLE_NOT_EDITABLE, E.CONFLICT),
)
@require_permissions("role:assign")
async def assign_role(
    admin_id: uuid.UUID, body: AssignRoleRequest, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Assign role."""
    service = _service(request, uow, access)
    assignment = await service.assign_role(admin_id=admin_id, role_id=body.role_id, outlet_id=body.outlet_id)
    role, _ = await service.get_role(body.role_id)
    return ok(_assignment_out(assignment, role), message="Role assigned")


@router.delete(
    "/users/{admin_id}/roles/{assignment_id}",
    summary="Revoke a role assignment",
    description=(
        "**Required permission:** `role:assign`.\n\n**Rules:** not on yourself (403 SELF_MODIFICATION); "
        "the last ACTIVE global SUPER_ADMIN cannot lose the "
        "role (409 LAST_SUPER_ADMIN; serialized with an advisory lock).\n\n**Side effects:** audit "
        "`admin_user.role.revoke`; cache invalidated: the revoked permissions stop working on the next request."
    ),
    operation_id="admin_rbac_user_roles_revoke",
    response_model=Envelope[None],
    responses=responses_for(*WRITE, E.NOT_FOUND, E.LAST_SUPER_ADMIN),
)
@require_permissions("role:assign")
async def revoke_role(
    admin_id: uuid.UUID, assignment_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Revoke role."""
    await _service(request, uow, access).revoke_role(admin_id=admin_id, assignment_id=assignment_id)
    return ok(message="Role revoked")


# ---------------------------------------------------------------- overrides
@router.get(
    "/users/{admin_id}/overrides",
    summary="A user's permission overrides",
    description="**Required permission:** `role:read`.",
    operation_id="admin_rbac_user_overrides_list",
    response_model=Envelope[list[OverrideOut]],
    responses=responses_for(*READ, E.NOT_FOUND),
)
@require_permissions("role:read")
async def list_overrides(admin_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """User's overrides."""
    rows = await _service(request, uow, access).user_overrides(admin_id)
    return ok([OverrideOut.model_validate(o).model_dump(mode="json") for o in rows])


@router.put(
    "/users/{admin_id}/overrides",
    summary="Set an ALLOW / DENY override",
    description=(
        "Creates or replaces the override for (user, permission, scope).\n\n**Required permission:** "
        "`role:assign`.\n\n**Rules:** DENY always wins over role grants. ALLOW is a grant, so no-escalation applies "
        "(403). Overrides cannot be set on a SUPER_ADMIN (409 ROLE_NOT_EDITABLE: they would be ignored).\n\n"
        "**Side effects:** audit `admin_user.override.set`; user's cache invalidated."
    ),
    operation_id="admin_rbac_user_overrides_set",
    response_model=Envelope[OverrideOut],
    responses=responses_for(*WRITE, E.NOT_FOUND, E.PRIVILEGE_ESCALATION, E.ROLE_NOT_EDITABLE),
)
@require_permissions("role:assign")
async def set_override(
    admin_id: uuid.UUID, body: OverrideRequest, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Upsert override."""
    override = await _service(request, uow, access).set_override(
        admin_id=admin_id,
        permission_code=body.permission,
        effect=body.effect,
        outlet_id=body.outlet_id,
        reason=body.reason,
    )
    return ok(OverrideOut.model_validate(override).model_dump(mode="json"), message="Override saved")


@router.delete(
    "/users/{admin_id}/overrides/{override_id}",
    summary="Remove an override",
    description=(
        "**Required permission:** `role:assign`.\n\n**Side effects:** audit `admin_user.override.delete`; "
        "user's cache invalidated."
    ),
    operation_id="admin_rbac_user_overrides_delete",
    response_model=Envelope[None],
    responses=responses_for(*WRITE, E.NOT_FOUND),
)
@require_permissions("role:assign")
async def delete_override(
    admin_id: uuid.UUID, override_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Delete override."""
    await _service(request, uow, access).delete_override(admin_id=admin_id, override_id=override_id)
    return ok(message="Override removed")
