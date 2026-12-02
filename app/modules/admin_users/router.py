"""
PURPOSE:    Staff account endpoints under /api/v1/admin/users: create, list, get, activate, deactivate.
LAYER:      modules / admin_users (HTTP)
DEPENDS ON: modules.admin_users.service, modules.rbac.dependencies
USED BY:    app.api.admin_app

RULE: every route is permission-protected from day one (admin_user:create / read / update). Every write is audited.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request, status
from pydantic import BaseModel, ConfigDict, Field

from app.common.static_data.auth import AccountStatus
from app.common.static_data.error_codes import ErrorCode as E
from app.core.middleware.errors import responses_for
from app.core.responses import Envelope, ok
from app.core.uow import UnitOfWork
from app.modules.admin_users.models import AdminUser
from app.modules.admin_users.service import AdminUserService
from app.modules.auth.dependencies import get_request_uow
from app.modules.rbac.dependencies import AdminAccess, require_permissions
from app.modules.rbac.schemas import (
    AdminUserCreatedOut,
    AdminUserCreateRequest,
    AdminUserOut,
    AdminUserPageOut,
    InviteOut,
)

router = APIRouter(prefix="/users", tags=["Admin - Users"])

AUTH = (E.UNAUTHORIZED, E.TOKEN_INVALID, E.TOKEN_EXPIRED, E.TOKEN_REVOKED, E.WRONG_AUDIENCE)
READ = (*AUTH, E.PERMISSION_DENIED, E.RATE_LIMITED)
WRITE = (*READ, E.VALIDATION_ERROR, E.SERVICE_UNAVAILABLE)
Uow = Annotated[UnitOfWork, Depends(get_request_uow)]


class DeactivateIn(BaseModel):
    """Optional body (9c-1): the reason for deactivating a rider who still holds cash (needs rider_cash:override)."""

    model_config = ConfigDict(extra="forbid")
    cash_override_reason: str | None = Field(default=None, min_length=5, max_length=300)


def _service(request: Request, uow: UnitOfWork, access: AdminAccess) -> AdminUserService:
    return AdminUserService(uow, request.state.container, access.principal, access.permissions)


def _out(admin: AdminUser, roles: list[str]) -> dict[str, Any]:
    return AdminUserOut(
        id=admin.id,
        email=admin.email,
        name=admin.name,
        phone=admin.phone,
        is_active=admin.status == AccountStatus.ACTIVE,
        status=admin.status,
        roles=roles,
        last_login_at=admin.last_login_at,
        created_at=admin.created_at,
    ).model_dump(mode="json")


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    summary="Create a staff account",
    description=(
        "Creates an INVITED admin account and emails a single-use invite link (valid 48 h, `ADMIN_INVITE_TTL_S`); "
        "the invitee sets their password with `POST /auth/accept-invite`.\n\n**Required permission:** "
        "`admin_user:create`.\n\n**Rules:** no password is accepted or returned (the account has none until the "
        "invite is accepted). Optional "
        "initial role: no-escalation applies (403 PRIVILEGE_ESCALATION); SUPER_ADMIN is seed-only (409 "
        "ROLE_NOT_EDITABLE); duplicate email -> 409.\n\n**Side effects:** audit `admin_user.create`; invite email "
        "after commit."
    ),
    operation_id="admin_users_create",
    response_model=Envelope[AdminUserCreatedOut],
    responses=responses_for(*WRITE, E.CONFLICT, E.PRIVILEGE_ESCALATION, E.ROLE_NOT_EDITABLE, E.NOT_FOUND),
)
@require_permissions("admin_user:create")
async def create_admin(body: AdminUserCreateRequest, request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """Create staff account."""
    service = _service(request, uow, access)
    created = await service.create(
        email=body.email, name=body.name, phone=body.phone, role_id=body.role_id, outlet_id=body.outlet_id
    )
    admin, roles = await service.get(created.admin.id)
    return ok(
        AdminUserCreatedOut(
            user=AdminUserOut(**_out(admin, roles)),
            invite_sent_to=created.setup.sent_to,
            invite_expires_in_s=created.setup.expires_in_s,
        ).model_dump(mode="json"),
        message="Admin invited",
    )


@router.get(
    "",
    summary="List staff accounts",
    description=(
        "Newest first, keyset-paginated (`before_id`), page size capped at 100. Filters: `is_active`, `role_id`, "
        "`q` (substring of name or email).\n\n**Required permission:** `admin_user:read`.\n\n"
        "**Query cost:** 2 queries per page (users + their roles in one IN query: no N+1)."
    ),
    operation_id="admin_users_list",
    response_model=Envelope[AdminUserPageOut],
    responses=responses_for(*READ, E.VALIDATION_ERROR),
)
@require_permissions("admin_user:read")
async def list_admins(
    request: Request,
    uow: Uow,
    access: AdminAccess,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    before_id: Annotated[uuid.UUID | None, Query(description="Last id of the previous page")] = None,
    is_active: Annotated[bool | None, Query()] = None,
    role_id: Annotated[uuid.UUID | None, Query()] = None,
    q: Annotated[str | None, Query(min_length=1, max_length=100)] = None,
) -> dict[str, Any]:
    """List staff."""
    page = await _service(request, uow, access).list_page(
        limit=limit, before_id=before_id, is_active=is_active, role_id=role_id, query=q
    )
    return ok(
        AdminUserPageOut(
            items=[AdminUserOut(**_out(a, page.roles.get(a.id, []))) for a in page.items],
            next_before_id=page.next_before_id,
        ).model_dump(mode="json")
    )


@router.get(
    "/{admin_id}",
    summary="Get a staff account",
    description="**Required permission:** `admin_user:read`.",
    operation_id="admin_users_get",
    response_model=Envelope[AdminUserOut],
    responses=responses_for(*READ, E.NOT_FOUND),
)
@require_permissions("admin_user:read")
async def get_admin(admin_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """Staff detail."""
    admin, roles = await _service(request, uow, access).get(admin_id)
    return ok(_out(admin, roles))


@router.post(
    "/{admin_id}/deactivate",
    summary="Deactivate (offboard) a staff account",
    description=(
        "Disables the account, revokes every session, bumps `token_version` and drops cached permissions: all of "
        "the user's tokens are rejected on their very next request.\n\n**Required permission:** "
        "`admin_user:update`.\n\n**Rules:** the last active SUPER_ADMIN cannot be deactivated (409 "
        "LAST_SUPER_ADMIN); you cannot deactivate yourself (403 SELF_MODIFICATION). Idempotent. 9c-1: a rider "
        "who still holds cash-on-delivery or owes a shortfall -> 409 RIDER_HOLDS_CASH (with the figures), unless you "
        "hold `rider_cash:override` at their outlet and send `cash_override_reason` (the balances stay to be "
        "settled).\n\n"
        "**Side effects:** audit "
        "`admin_user.deactivate` (+ `rider_cash.override_deactivation` when overridden)."
    ),
    operation_id="admin_users_deactivate",
    response_model=Envelope[AdminUserOut],
    responses=responses_for(*WRITE, E.NOT_FOUND, E.LAST_SUPER_ADMIN, E.SELF_MODIFICATION, E.RIDER_HOLDS_CASH),
)
@require_permissions("admin_user:update")
async def deactivate_admin(
    admin_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess, body: DeactivateIn | None = None
) -> dict[str, Any]:
    """Deactivate."""
    service = _service(request, uow, access)
    await service.deactivate(admin_id=admin_id, cash_override_reason=body.cash_override_reason if body else None)
    admin, roles = await service.get(admin_id)
    return ok(_out(admin, roles), message="Admin deactivated")


@router.post(
    "/{admin_id}/activate",
    summary="Re-activate a staff account",
    description=(
        "Re-enables login. Tokens issued before deactivation stay invalid.\n\n**Required permission:** "
        "`admin_user:update`.\n\n**Side effects:** audit `admin_user.activate`."
    ),
    operation_id="admin_users_activate",
    response_model=Envelope[AdminUserOut],
    responses=responses_for(*WRITE, E.NOT_FOUND),
)
@require_permissions("admin_user:update")
async def activate_admin(admin_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """Activate."""
    service = _service(request, uow, access)
    await service.activate(admin_id=admin_id)
    admin, roles = await service.get(admin_id)
    return ok(_out(admin, roles), message="Admin activated")


@router.post(
    "/{admin_id}/resend-invite",
    summary="Resend the invite email",
    description=(
        "Issues a NEW invite link for an account that has not accepted yet; every earlier link stops working.\n\n"
        "**Required permission:** `admin_user:create`.\n\n**Rules:** only for INVITED accounts (409 otherwise).\n\n"
        "**Side effects:** audit `admin_user.invite.resend`; email after commit."
    ),
    operation_id="admin_users_resend_invite",
    response_model=Envelope[InviteOut],
    responses=responses_for(*WRITE, E.NOT_FOUND, E.CONFLICT),
)
@require_permissions("admin_user:create")
async def resend_invite(admin_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """Resend invite."""
    dispatch = await _service(request, uow, access).resend_invite(admin_id=admin_id)
    return ok(
        InviteOut(invite_sent_to=dispatch.sent_to, invite_expires_in_s=dispatch.expires_in_s).model_dump(),
        message="Invite sent",
    )
