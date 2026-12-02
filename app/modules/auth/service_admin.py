"""
PURPOSE:    Admin (staff) authentication use cases: login (+ optional email-OTP 2FA skeleton), refresh, logout,
            forgot / reset / change password, own sessions list / revoke, force logout of a staff user or customer.
LAYER:      modules / auth (application service)
DEPENDS ON: core.uow, core.security, modules.auth (otp, lockout, sessions), modules.admin_users.repository
USED BY:    modules.auth.router_admin

RULE: self-service only (own login, password, sessions): no permission needed beyond being an authenticated admin.
      Acting on OTHER accounts lives in ForceLogoutService / AdminUserService behind RBAC permissions.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from app.common.base.service import BaseService
from app.common.static_data.auth import AccountStatus, OtpPurpose, TokenType
from app.common.static_data.notification_templates import Channel
from app.core.container import AppContainer
from app.core.exceptions import NotFoundError
from app.core.logging import LoggerName, get_logger
from app.core.security.errors import (
    AccountDisabledError,
    AccountLockedError,
    InvalidCredentialsError,
    InvitePendingError,
    OtpInvalidError,
    TokenRevokedError,
)
from app.core.security.hashing import mask_identifier
from app.core.surfaces import Surface
from app.core.uow import UnitOfWork
from app.modules.admin_users.models import AdminUser
from app.modules.admin_users.repository import AdminUserRepository
from app.modules.auth.invites import InviteService
from app.modules.auth.lockout import LoginLockout
from app.modules.auth.models import AuthSession
from app.modules.auth.otp import OtpDispatch, OtpService
from app.modules.auth.principal import Principal
from app.modules.auth.sessions import DeviceInfo, SessionManager, TokenPair

security_log = get_logger(LoggerName.SECURITY)
AUDIENCE = Surface.ADMIN


@dataclass(frozen=True, slots=True)
class AdminLoginResult:
    """Either tokens, or a 2FA challenge to complete with /auth/login/2fa."""

    tokens: TokenPair | None = None
    challenge_token: str | None = None
    challenge_expires_in: int | None = None


class AdminAuthService(BaseService):
    """Admin self-service auth. Each public method is one use case and owns its commit."""

    def __init__(self, uow: UnitOfWork, container: AppContainer) -> None:
        super().__init__(uow)
        self.container = container
        self.settings = container.settings
        self.passwords = container.passwords
        self.otp = OtpService(uow, container)
        self.lockout = LoginLockout(container.redis, container.settings)
        self.sessions = SessionManager(uow, container)

    @property
    def admins(self) -> AdminUserRepository:
        return self.uow.repo(AdminUserRepository)

    # ------------------------------------------------------------ login
    async def login(self, *, email: str, password: str, device: DeviceInfo) -> AdminLoginResult:
        """Password login; returns a 2FA challenge instead of tokens when 2FA applies."""
        await self.lockout.ensure_not_locked(AUDIENCE, email)
        admin = await self.admins.get_by_email(email)
        ok = await self.passwords.verify_or_dummy(admin.password_hash if admin else None, password)
        if admin is None or not ok:
            locked = await self.lockout.record_failure(AUDIENCE, email)
            security_log.warning(
                "security.login_failed",
                audience=AUDIENCE.value,
                identifier=mask_identifier(email),
                reason="unknown_account" if admin is None else "bad_password",
            )
            if locked:
                raise AccountLockedError(retry_after_s=self.settings.LOGIN_LOCKOUT_S)
            raise InvalidCredentialsError()
        if admin.status == AccountStatus.INVITED:
            raise InvitePendingError()
        if admin.status != AccountStatus.ACTIVE:
            raise AccountDisabledError()
        await self.lockout.reset(AUDIENCE, email)
        if admin.password_hash and self.passwords.needs_rehash(admin.password_hash):
            admin.password_hash = await self.passwords.hash(password)

        # 2FA skeleton (ADMIN_2FA_ENABLED + per-user flag): email OTP + short-lived challenge JWT (typ=2fa).
        if self.settings.ADMIN_2FA_ENABLED and admin.twofa_enabled:
            await self.otp.throttle(OtpPurpose.ADMIN_2FA, Channel.EMAIL, admin.email)
            await self.otp.issue(OtpPurpose.ADMIN_2FA, Channel.EMAIL, admin.email, admin.id)
            challenge = self.container.tokens.issue(
                audience=AUDIENCE,
                typ=TokenType.TWO_FACTOR,
                subject_id=admin.id,
                session_id=uuid.uuid4(),
                token_version=admin.token_version,
                ttl_s=self.settings.OTP_TTL_S,
            )
            await self.uow.commit()
            return AdminLoginResult(challenge_token=challenge.token, challenge_expires_in=self.settings.OTP_TTL_S)
        return AdminLoginResult(tokens=await self._start_session(admin, device))

    async def complete_two_factor(self, *, challenge_token: str, code: str, device: DeviceInfo) -> TokenPair:
        """Second step of a 2FA login."""
        claims = self.container.tokens.verify(challenge_token, audience=AUDIENCE, typ=TokenType.TWO_FACTOR)
        admin = await self.admins.get(claims.subject_id)
        if admin is None or admin.token_version != claims.ver:
            raise TokenRevokedError()
        await self.otp.verify(OtpPurpose.ADMIN_2FA, Channel.EMAIL, admin.email, code)
        if admin.status != AccountStatus.ACTIVE:
            raise AccountDisabledError()
        return await self._start_session(admin, device)

    async def refresh(self, *, refresh_token: str, device: DeviceInfo) -> TokenPair:
        """Rotate a refresh token. Admin grace window defaults to 0: any reuse revokes the family."""
        return await self.sessions.rotate(AUDIENCE, refresh_token, device)

    async def logout(self, principal: Principal) -> None:
        """Revoke this session and blacklist the presented access token."""
        await self.sessions.end(principal)

    # ------------------------------------------------------------ invites
    async def accept_invite(self, *, token: str, new_password: str) -> AdminUser:
        """First password for an INVITED account (single-use, 48 h link)."""
        return await InviteService(self.uow, self.container).accept(token=token, new_password=new_password)

    # ------------------------------------------------------------ passwords
    async def forgot_password(self, *, email: str) -> OtpDispatch:
        """Email an ADMIN_RESET_PASSWORD OTP if the account exists (same answer either way)."""
        await self.otp.throttle(OtpPurpose.ADMIN_RESET_PASSWORD, Channel.EMAIL, email)
        admin = await self.admins.get_by_email(email)
        if admin is None or admin.status != AccountStatus.ACTIVE:
            return self.otp.dispatch_info(email)
        dispatch = await self.otp.issue(OtpPurpose.ADMIN_RESET_PASSWORD, Channel.EMAIL, email, admin.id)
        await self.uow.commit()
        return dispatch

    async def reset_password(self, *, email: str, code: str, new_password: str) -> None:
        """Reset with an OTP; bumps token_version and revokes every session."""
        admin = await self.admins.get_by_email(email)
        if admin is None or admin.status != AccountStatus.ACTIVE:
            raise OtpInvalidError()
        await self.otp.verify(OtpPurpose.ADMIN_RESET_PASSWORD, Channel.EMAIL, email, code)
        admin.password_hash = await self.passwords.hash(new_password)
        await self.sessions.end_all(AUDIENCE, admin.id)
        await self.lockout.reset(AUDIENCE, email)
        await self.uow.commit()

    async def change_password(
        self, principal: Principal, *, current_password: str, new_password: str, device: DeviceInfo
    ) -> TokenPair:
        """Change password; all other sessions die, this device gets a fresh session."""
        admin = await self.admins.get_or_raise(principal.subject_id, for_update=True)
        if not await self.passwords.verify_or_dummy(admin.password_hash, current_password):
            security_log.warning("security.password_change_failed", audience=AUDIENCE.value, subject_id=str(admin.id))
            raise InvalidCredentialsError("Current password is incorrect.")
        admin.password_hash = await self.passwords.hash(new_password)
        new_version = await self.sessions.end_all(AUDIENCE, admin.id)
        pair = await self.sessions.start(AUDIENCE, admin.id, new_version, device)
        await self.uow.commit()
        return pair

    # ------------------------------------------------------------ sessions
    async def me(self, principal: Principal) -> AdminUser:
        """The caller's account."""
        admin = await self.admins.get(principal.subject_id)
        if admin is None:
            raise NotFoundError("Admin user not found")
        return admin

    async def list_sessions(self, principal: Principal) -> list[AuthSession]:
        """The caller's live sessions."""
        return await self.sessions.list_active(principal)

    async def revoke_session(self, principal: Principal, session_id: uuid.UUID) -> None:
        """Revoke one of the caller's own sessions (404 if it is not theirs: IDOR-safe)."""
        if not await self.sessions.end_one(principal, session_id):
            raise NotFoundError("Session not found")

    async def _start_session(self, admin: AdminUser, device: DeviceInfo) -> TokenPair:
        admin.last_login_at = datetime.now(UTC)
        pair = await self.sessions.start(AUDIENCE, admin.id, admin.token_version, device)
        await self.uow.commit()
        return pair
