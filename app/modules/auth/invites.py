"""
PURPOSE:    Admin invitations: a single-use, hashed, long-lived (ADMIN_INVITE_TTL_S, 48 h default) link token emailed
            to a new staff account, and its acceptance (set the first password, INVITED -> ACTIVE).
LAYER:      modules / auth (application service)
DEPENDS ON: modules.auth.models.ActionToken, modules.notifications.senders (Factory Method), core.security
USED BY:    modules.admin_users.service (create, resend), modules.auth.router_admin (POST /auth/accept-invite)

SAFETY:
  - token = 32 random bytes (URL-safe); only SHA-256(token) is stored; the plaintext exists in the email only.
  - single use: acceptance is ONE conditional `UPDATE ... SET used_at=now() WHERE token_hash=:h AND used_at IS NULL
    AND expires_at > now() RETURNING subject_id`, so two concurrent accepts cannot both succeed.
  - purpose-bound: a token is accepted only for purpose `admin_invite`.
  - resend consumes every pending invite of that admin, so only the newest link works.
  - the access log records paths only (never query strings), so `?token=` never reaches the logs.
Login/reset OTPs are unaffected (5 minutes).
"""

from __future__ import annotations

import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, update

from app.common.static_data.auth import AccountStatus, ActionTokenPurpose
from app.common.static_data.error_codes import ErrorCode
from app.common.static_data.notification_templates import TEMPLATES, Channel, NotificationEvent
from app.common.static_data.notifications import RecipientKind
from app.core.container import AppContainer
from app.core.context import get_request_context
from app.core.exceptions import AppError
from app.core.logging import LoggerName, get_logger
from app.core.security.hashing import mask_email, sha256_hex
from app.core.surfaces import Surface
from app.core.uow import UnitOfWork
from app.modules.admin_users.models import AdminUser
from app.modules.admin_users.repository import AdminUserRepository
from app.modules.audit.models import AuditLog
from app.modules.auth.models import ActionToken
from app.modules.notifications.senders import creator_for

security_log = get_logger(LoggerName.SECURITY)


class InviteInvalidError(AppError):
    """Unknown, used, expired or wrong-purpose invite token (one generic answer)."""

    code = ErrorCode.INVITE_INVALID


@dataclass(frozen=True, slots=True)
class InviteDispatch:
    """Where the invite went (never the token)."""

    sent_to: str
    expires_in_s: int


class InviteService:
    """Issue and accept admin invites inside the caller's Unit of Work."""

    def __init__(self, uow: UnitOfWork, container: AppContainer) -> None:
        self.uow = uow
        self.container = container
        self.settings = container.settings

    async def issue(self, admin: AdminUser, *, inviter: str, created_by: uuid.UUID | None) -> InviteDispatch:
        """Create a fresh invite (consuming older pending ones); the email is sent after COMMIT."""
        await self.uow.session.execute(
            update(ActionToken)
            .where(
                ActionToken.purpose == ActionTokenPurpose.ADMIN_INVITE,
                ActionToken.subject_id == admin.id,
                ActionToken.used_at.is_(None),
            )
            .values(used_at=func.now())
        )
        token = secrets.token_urlsafe(32)
        ttl = self.settings.ADMIN_INVITE_TTL_S
        self.uow.session.add(
            ActionToken(
                purpose=ActionTokenPurpose.ADMIN_INVITE,
                subject_id=admin.id,
                token_hash=sha256_hex(token),
                created_by=created_by,
                expires_at=datetime.now(UTC) + timedelta(seconds=ttl),
            )
        )
        await self.uow.session.flush()
        body = TEMPLATES[(NotificationEvent.ADMIN_INVITE, Channel.EMAIL)].format(
            inviter=inviter, ttl_hours=ttl // 3600, link=f"{self.settings.ADMIN_INVITE_URL}?token={token}"
        )
        # SAFETY: the link carries a single-use token: a SECRET-BEARING message, sent directly after COMMIT and never
        # through the outbox / Kafka (ADR 0048); its log row has no params and a masked address
        creator = creator_for(Channel.EMAIL, self.container)
        email, recipient = admin.email, (RecipientKind.ADMIN, admin.id)

        async def deliver() -> None:
            await creator.notify(email, body, event=NotificationEvent.ADMIN_INVITE, recipient=recipient)

        self.uow.after_commit(deliver)
        return InviteDispatch(sent_to=mask_email(admin.email), expires_in_s=ttl)

    async def accept(self, *, token: str, new_password: str) -> AdminUser:
        """Claim the token (atomically), set the first password, INVITED -> ACTIVE (commits)."""
        subject_id = await self.uow.session.scalar(
            update(ActionToken)
            .where(
                ActionToken.token_hash == sha256_hex(token),
                ActionToken.purpose == ActionTokenPurpose.ADMIN_INVITE,
                ActionToken.used_at.is_(None),
                ActionToken.expires_at > func.now(),
            )
            .values(used_at=func.now())
            .returning(ActionToken.subject_id)
        )
        if subject_id is None:
            security_log.warning("security.invite_rejected")
            raise InviteInvalidError()
        admin = await self.uow.repo(AdminUserRepository).get(subject_id, for_update=True)
        if admin is None or admin.status != AccountStatus.INVITED:
            raise InviteInvalidError()
        before = {"status": admin.status, "password_set": admin.password_hash is not None}
        admin.password_hash = await self.container.passwords.hash(new_password)
        admin.status = AccountStatus.ACTIVE
        ctx = get_request_context()
        # The invitee is the actor here (no admin principal yet), so the audit row is written directly.
        self.uow.session.add(
            AuditLog(
                actor_id=admin.id,
                actor_audience=Surface.ADMIN.value,
                action="admin_user.invite.accept",
                entity_type="admin_user",
                entity_id=str(admin.id),
                before=before,
                after={"status": admin.status, "password_set": True},
                request_id=ctx.request_id if ctx else None,
                trace_id=ctx.trace_id if ctx else None,
            )
        )
        await self.uow.commit()
        return admin
