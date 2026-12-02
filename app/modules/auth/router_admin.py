"""
PURPOSE:    Admin authentication and session endpoints under /api/v1/admin: /auth/* (login, 2FA, refresh, logout,
            passwords, me, own sessions) and force logout of staff users / customers.
LAYER:      modules / auth (HTTP)
DEPENDS ON: modules.auth.dependencies, schemas, AdminAuthService
USED BY:    app.api.admin_app

RULE: self-service routes (login, refresh, logout, passwords, me, MY sessions) need only an authenticated admin;
routes acting on OTHER accounts (force logout) are permission-protected via @require_permissions.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request, status

from app.common.static_data.error_codes import ErrorCode as E
from app.core.middleware.errors import responses_for
from app.core.responses import Envelope, ok
from app.core.uow import UnitOfWork
from app.modules.auth.dependencies import AdminAuth, CurrentAdmin, device_info, get_request_uow, self_service
from app.modules.auth.schemas import (
    AcceptInviteRequest,
    AdminForgotPasswordRequest,
    AdminLoginOut,
    AdminLoginRequest,
    AdminMeOut,
    AdminResetPasswordRequest,
    AdminTwoFactorRequest,
    ChangePasswordRequest,
    ForceLogoutOut,
    OtpDispatchOut,
    RefreshRequest,
    SessionOut,
    TokenPairOut,
)
from app.modules.auth.service_force_logout import ForceLogoutService
from app.modules.rbac.dependencies import AdminAccess, require_permissions

router = APIRouter(tags=["Admin - Auth"])

TOKEN_ERRORS = (E.UNAUTHORIZED, E.TOKEN_INVALID, E.TOKEN_EXPIRED, E.TOKEN_REVOKED, E.WRONG_AUDIENCE)
OTP_ERRORS = (E.OTP_INVALID, E.OTP_EXPIRED, E.OTP_ATTEMPTS_EXCEEDED)
COMMON = (E.VALIDATION_ERROR, E.RATE_LIMITED, E.SERVICE_UNAVAILABLE)
Uow = Annotated[UnitOfWork, Depends(get_request_uow)]


@router.post(
    "/auth/login",
    summary="Admin login",
    description=(
        "Email + password login for staff. Returns tokens, or `two_factor_required` with a challenge when 2FA is "
        "enabled (`ADMIN_2FA_ENABLED` and the user's `twofa_enabled`).\n\n"
        "**Who can call:** anyone. **Required permission:** none.\n\n"
        "**Rules:** generic 401 INVALID_CREDENTIALS (constant time), lockout after 5 failures in 15 min (423), "
        "disabled accounts 403. Admin refresh tokens live 7 days and have NO reuse grace window.\n\n"
        "**Side effects:** session row; `security.login_failed` / `security.account_locked` events."
    ),
    operation_id="admin_auth_login",
    response_model=Envelope[AdminLoginOut],
    responses=responses_for(E.INVALID_CREDENTIALS, E.ACCOUNT_DISABLED, E.INVITE_PENDING, E.ACCOUNT_LOCKED, *COMMON),
)
async def login(body: AdminLoginRequest, request: Request, service: AdminAuth) -> dict[str, Any]:
    """Admin password login."""
    result = await service.login(
        email=body.email, password=body.password, device=device_info(request, body.device_name)
    )
    out = AdminLoginOut(
        two_factor_required=result.tokens is None,
        tokens=TokenPairOut(**TokenPairOut.dump(result.tokens)) if result.tokens else None,
        challenge_token=result.challenge_token,
        challenge_expires_in=result.challenge_expires_in,
    )
    return ok(out.model_dump(mode="json"), message="Logged in" if result.tokens else "Two-factor code sent")


@router.post(
    "/auth/login/2fa",
    summary="Complete a 2FA login",
    description=(
        "Second step when 2FA is on: the `challenge_token` from `/auth/login` plus the emailed code.\n\n"
        "**Who can call:** holder of a valid challenge (typ=2fa, 5 min). **Required permission:** none.\n\n"
        "**Status:** skeleton (email OTP). TOTP authenticator apps are a later addition."
    ),
    operation_id="admin_auth_login_2fa",
    response_model=Envelope[TokenPairOut],
    responses=responses_for(
        E.TOKEN_INVALID, E.TOKEN_EXPIRED, E.TOKEN_REVOKED, *OTP_ERRORS, E.ACCOUNT_DISABLED, *COMMON
    ),
)
async def login_two_factor(body: AdminTwoFactorRequest, request: Request, service: AdminAuth) -> dict[str, Any]:
    """Finish 2FA."""
    pair = await service.complete_two_factor(
        challenge_token=body.challenge_token, code=body.code, device=device_info(request, body.device_name)
    )
    return ok(TokenPairOut.dump(pair), message="Logged in")


@router.post(
    "/auth/accept-invite",
    summary="Accept an admin invite (set the first password)",
    description=(
        "Consumes the single-use invite token from the email link and sets the account's first password; the "
        "account becomes ACTIVE and can log in.\n\n**Who can call:** anyone holding a valid invite token. "
        "**Required permission:** none (public: the token is the credential).\n\n**Rules:** tokens are hashed at "
        "rest, valid `ADMIN_INVITE_TTL_S` (48 h), single use (atomic claim), invalidated by a resend "
        "(400 INVITE_INVALID).\n\n**Side effects:** audit `admin_user.invite.accept`."
    ),
    operation_id="admin_auth_accept_invite",
    response_model=Envelope[None],
    responses=responses_for(E.INVITE_INVALID, *COMMON),
)
async def accept_invite(body: AcceptInviteRequest, service: AdminAuth) -> dict[str, Any]:
    """Accept invite."""
    await service.accept_invite(token=body.token, new_password=body.new_password)
    return ok(message="Invitation accepted. You can now log in.")


@router.post(
    "/auth/refresh",
    summary="Rotate the admin refresh token",
    description=(
        "Consumes the refresh token and returns a new pair.\n\n"
        "**Who can call:** holder of an admin refresh token. **Required permission:** none.\n\n"
        "**Rules:** strict reuse detection: presenting a used admin refresh token ALWAYS revokes the whole "
        "session family (no grace window for admins). Atomic claim: one concurrent caller wins."
    ),
    operation_id="admin_auth_refresh",
    response_model=Envelope[TokenPairOut],
    responses=responses_for(
        E.TOKEN_INVALID, E.TOKEN_EXPIRED, E.TOKEN_REVOKED, E.REFRESH_TOKEN_REUSED, E.WRONG_AUDIENCE, *COMMON
    ),
)
async def refresh(body: RefreshRequest, request: Request, service: AdminAuth) -> dict[str, Any]:
    """Rotate tokens."""
    pair = await service.refresh(refresh_token=body.refresh_token, device=device_info(request))
    return ok(TokenPairOut.dump(pair), message="Token refreshed")


@router.post(
    "/auth/logout",
    summary="Log out this admin session",
    description=(
        "Revokes the current session family (Postgres) and blacklists the access token (Redis).\n\n"
        "**Who can call:** an authenticated admin. **Required permission:** none (own session).\n\n"
        "**Revocation:** admin sessions are checked in Postgres (PK lookup) on every request, so a revoked session is "
        "rejected immediately, with or without Redis."
    ),
    operation_id="admin_auth_logout",
    response_model=Envelope[None],
    responses=responses_for(*TOKEN_ERRORS, E.RATE_LIMITED),
)
@self_service
async def logout(principal: CurrentAdmin, service: AdminAuth) -> dict[str, Any]:
    """End this session."""
    await service.logout(principal)
    return ok(message="Logged out")


@router.post(
    "/auth/forgot-password",
    status_code=status.HTTP_202_ACCEPTED,
    summary="Request an admin password-reset code",
    description=(
        "Emails an ADMIN_RESET_PASSWORD code.\n\n**Who can call:** anyone. **Required permission:** none.\n\n"
        "**Rules:** identical response whether or not the account exists; throttled per email."
    ),
    operation_id="admin_auth_forgot_password",
    response_model=Envelope[OtpDispatchOut],
    responses=responses_for(*COMMON),
)
async def forgot_password(body: AdminForgotPasswordRequest, service: AdminAuth) -> dict[str, Any]:
    """Send a reset code."""
    dispatch = await service.forgot_password(email=body.email)
    return ok(OtpDispatchOut.dump(dispatch), message="If the account exists, a code has been sent")


@router.post(
    "/auth/reset-password",
    summary="Reset an admin password with a code",
    description=(
        "Sets a new password with the emailed code.\n\n**Who can call:** anyone holding the code. "
        "**Required permission:** none.\n\n**Side effects:** token_version bump + every session revoked."
    ),
    operation_id="admin_auth_reset_password",
    response_model=Envelope[None],
    responses=responses_for(*OTP_ERRORS, *COMMON),
)
async def reset_password(body: AdminResetPasswordRequest, service: AdminAuth) -> dict[str, Any]:
    """Reset password."""
    await service.reset_password(email=body.email, code=body.code, new_password=body.new_password)
    return ok(message="Password updated. Please log in again.")


@router.post(
    "/auth/change-password",
    summary="Change admin password",
    description=(
        "Changes the password after checking the current one.\n\n**Who can call:** an authenticated admin. "
        "**Required permission:** none.\n\n**Side effects:** token_version bump, all sessions revoked, fresh pair "
        "returned for this device."
    ),
    operation_id="admin_auth_change_password",
    response_model=Envelope[TokenPairOut],
    responses=responses_for(*TOKEN_ERRORS, E.INVALID_CREDENTIALS, *COMMON),
)
@self_service
async def change_password(
    body: ChangePasswordRequest, request: Request, principal: CurrentAdmin, service: AdminAuth
) -> dict[str, Any]:
    """Change password."""
    pair = await service.change_password(
        principal,
        current_password=body.current_password,
        new_password=body.new_password,
        device=device_info(request, body.device_name),
    )
    return ok(TokenPairOut.dump(pair), message="Password changed")


@router.get(
    "/auth/me",
    summary="Current admin",
    description=(
        "The authenticated staff account.\n\n**Who can call:** an authenticated admin (aud=admin). Customer tokens "
        "are rejected with 401 WRONG_AUDIENCE. **Required permission:** none."
    ),
    operation_id="admin_auth_me",
    response_model=Envelope[AdminMeOut],
    responses=responses_for(*TOKEN_ERRORS, E.NOT_FOUND, E.RATE_LIMITED),
)
@self_service
async def me(principal: CurrentAdmin, service: AdminAuth) -> dict[str, Any]:
    """Who am I."""
    admin = await service.me(principal)
    return ok(AdminMeOut.model_validate(admin).model_dump(mode="json"))


@router.get(
    "/auth/sessions",
    summary="List my sessions",
    description=(
        "Live sessions (one per device) of the calling admin; `current` marks this one.\n\n"
        "**Who can call:** an authenticated admin. **Required permission:** none (own sessions only).\n\n"
        "**Index:** `ix_auth_sessions_subject_active` (partial, revoked_at IS NULL); one row per login."
    ),
    operation_id="admin_auth_sessions_list",
    response_model=Envelope[list[SessionOut]],
    responses=responses_for(*TOKEN_ERRORS, E.RATE_LIMITED),
)
@self_service
async def list_sessions(principal: CurrentAdmin, service: AdminAuth) -> dict[str, Any]:
    """My sessions."""
    rows = await service.list_sessions(principal)
    return ok(
        [
            SessionOut(
                session_id=row.id,
                device_name=row.device_name,
                ip=row.ip,
                user_agent=row.user_agent,
                created_at=row.created_at,
                last_refreshed_at=row.refreshed_at or row.created_at,
                expires_at=row.expires_at,
                current=row.id == principal.session_id,
            ).model_dump(mode="json")
            for row in rows
        ]
    )


@router.delete(
    "/auth/sessions/{session_id}",
    summary="Revoke one of my sessions",
    description=(
        "Logs one of the caller's other devices out.\n\n**Who can call:** an authenticated admin. "
        "**Required permission:** none (own sessions only; another user's session id returns 404, never 403, so "
        "ids cannot be probed)."
    ),
    operation_id="admin_auth_sessions_revoke",
    response_model=Envelope[None],
    responses=responses_for(*TOKEN_ERRORS, E.NOT_FOUND, E.RATE_LIMITED),
)
@self_service
async def revoke_session(session_id: uuid.UUID, principal: CurrentAdmin, service: AdminAuth) -> dict[str, Any]:
    """Revoke a session."""
    await service.revoke_session(principal, session_id)
    return ok(message="Session revoked")


@router.post(
    "/users/{admin_id}/force-logout",
    tags=["Admin - Sessions"],
    summary="Force logout a staff user everywhere",
    description=(
        "Bumps the user's token_version and revokes all of their sessions: every access and refresh token they "
        "hold stops working immediately.\n\n**Required permission:** `user:force_logout`.\n\n"
        "**Side effects:** Postgres first (the admin guard reads it on every request); audit "
        "`admin_user.force_logout` with before/after."
    ),
    operation_id="admin_users_force_logout",
    response_model=Envelope[ForceLogoutOut],
    responses=responses_for(*TOKEN_ERRORS, E.PERMISSION_DENIED, E.NOT_FOUND, E.RATE_LIMITED),
)
@require_permissions("user:force_logout")
async def force_logout_admin(admin_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """Force logout a staff user."""
    service = ForceLogoutService(uow, request.state.container, access.principal)
    version = await service.force_logout_admin(admin_id=admin_id)
    return ok(ForceLogoutOut(subject_id=admin_id, token_version=version).model_dump(mode="json"), message="Logged out")


@router.post(
    "/customers/{customer_id}/force-logout",
    tags=["Admin - Sessions"],
    summary="Force logout a customer everywhere",
    description=(
        "Same as the staff variant, for a customer account (e.g. suspected account takeover).\n\n"
        "**Required permission:** `user:force_logout`.\n\n**Side effects:** Postgres first, then the customer "
        "Redis mirror (3 retries); audit `customer.force_logout`."
    ),
    operation_id="admin_customers_force_logout",
    response_model=Envelope[ForceLogoutOut],
    responses=responses_for(*TOKEN_ERRORS, E.PERMISSION_DENIED, E.NOT_FOUND, E.RATE_LIMITED),
)
@require_permissions("user:force_logout")
async def force_logout_customer(
    customer_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Force logout a customer."""
    service = ForceLogoutService(uow, request.state.container, access.principal)
    version = await service.force_logout_customer(customer_id=customer_id)
    return ok(
        ForceLogoutOut(subject_id=customer_id, token_version=version).model_dump(mode="json"), message="Logged out"
    )
