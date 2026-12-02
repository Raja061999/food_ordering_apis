"""
PURPOSE:    Staff account management: create (no password ever set or returned by an admin), list, get,
            activate / deactivate (offboarding).
LAYER:      modules / admin_users (application service)
DEPENDS ON: modules.rbac.service (initial role + snapshots + last-SUPER_ADMIN guard), modules.auth (otp, sessions),
            modules.audit (@audit_log), core.security.passwords
USED BY:    modules.admin_users.router

RULE create: the account starts INVITED with NO password (login runs the dummy-hash path: constant time, always
             401) and a single-use invite link (48 h, modules/auth/invites.py) is emailed. The admin creating it never
             sees or chooses a password; the invitee sets it via POST /auth/accept-invite.
RULE create: optional initial role follows the no-escalation rule; SUPER_ADMIN is never assignable here (seed only).
RULE deactivate (9c-1): refused (409 RIDER_HOLDS_CASH) while the account's rider holds COD cash or owes a shortfall,
     unless rider_cash:override + a reason (audited separately).
RULE deactivate: status=DISABLED, token_version bump + every session revoked (all tokens die immediately: admin
             auth checks Postgres per request), permission cache invalidated; the last active SUPER_ADMIN and the
             caller themselves cannot be deactivated.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy.exc import IntegrityError

from app.common.base.service import BaseService
from app.common.static_data.auth import AccountStatus
from app.core.container import AppContainer
from app.core.exceptions import ConflictError, NotFoundError
from app.core.surfaces import Surface
from app.core.uow import UnitOfWork
from app.modules.admin_users.models import AdminUser
from app.modules.admin_users.repository import AdminUserRepository
from app.modules.audit.decorator import audit_log
from app.modules.auth.invites import InviteDispatch, InviteService
from app.modules.auth.principal import Principal
from app.modules.auth.sessions import SessionManager
from app.modules.rbac.effective import EffectivePermissions
from app.modules.rbac.service import RbacService, SelfModificationError


@dataclass(frozen=True, slots=True)
class CreatedAdmin:
    """Result of create: the account and where the invite went."""

    admin: AdminUser
    setup: InviteDispatch

    @property
    def id(self) -> uuid.UUID:
        """Entity id for @audit_log."""
        return self.admin.id


@dataclass(frozen=True, slots=True)
class AdminPage:
    """One keyset page."""

    items: list[AdminUser]
    roles: dict[uuid.UUID, list[str]]
    next_before_id: uuid.UUID | None


class AdminUserService(BaseService):
    """Staff account use cases for one actor."""

    def __init__(
        self, uow: UnitOfWork, container: AppContainer, actor: Principal, actor_permissions: EffectivePermissions
    ) -> None:
        super().__init__(uow)
        self.container = container
        self.actor = actor
        self.actor_permissions = actor_permissions
        self.rbac = RbacService(uow, container, actor, actor_permissions)
        self.invites = InviteService(uow, container)
        self.sessions = SessionManager(uow, container)

    @property
    def admins(self) -> AdminUserRepository:
        return self.uow.repo(AdminUserRepository)

    # ------------------------------------------------------------ reads
    async def list_page(
        self,
        *,
        limit: int,
        before_id: uuid.UUID | None,
        is_active: bool | None,
        role_id: uuid.UUID | None,
        query: str | None,
    ) -> AdminPage:
        """Filtered keyset page + role names for the page (2 queries total, no N+1)."""
        items = list(
            await self.admins.search_page(
                limit=limit, before_id=before_id, is_active=is_active, role_id=role_id, query=query
            )
        )
        roles = await self.admins.role_names_for([a.id for a in items])
        next_before = items[-1].id if len(items) == max(1, min(limit, 100)) else None
        return AdminPage(items=items, roles=roles, next_before_id=next_before)

    async def get(self, admin_id: uuid.UUID) -> tuple[AdminUser, list[str]]:
        """One account with its role names."""
        admin = await self.admins.get(admin_id)
        if admin is None:
            raise NotFoundError("Admin user not found")
        return admin, (await self.admins.role_names_for([admin_id]))[admin_id]

    # ------------------------------------------------------------ writes
    @audit_log("admin_user.create", entity="admin_user", entity_arg=None, snapshot="_snapshot")
    async def create(
        self,
        *,
        email: str,
        name: str,
        phone: str | None,
        role_id: uuid.UUID | None,
        outlet_id: uuid.UUID | None,
    ) -> CreatedAdmin:
        """Create a staff account and email a set-password code. See module docstring."""
        if await self.admins.get_by_email(email):
            raise ConflictError("An admin with this email already exists.")
        admin = AdminUser(
            email=email,
            name=name,
            phone=phone,
            password_hash=None,  # SAFETY: no password until the invite is accepted
            status=AccountStatus.INVITED,
            created_by=self.actor.subject_id,
        )
        self.uow.session.add(admin)
        try:
            await self.uow.session.flush()
        except IntegrityError as exc:  # uq_admin_users_email (concurrent create)
            raise ConflictError("An admin with this email already exists.") from exc
        if role_id is not None:
            await self.rbac.assign_role_unaudited(admin_id=admin.id, role_id=role_id, outlet_id=outlet_id)
        # Existing reset flow: ADMIN_RESET_PASSWORD code, delivered by email after COMMIT.
        setup = await self.invites.issue(admin, inviter=await self._actor_name(), created_by=self.actor.subject_id)
        return CreatedAdmin(admin=admin, setup=setup)

    @audit_log("admin_user.invite.resend", entity="admin_user", entity_arg="admin_id", snapshot="_snapshot")
    async def resend_invite(self, *, admin_id: uuid.UUID) -> InviteDispatch:
        """New invite link for an account that has not accepted yet; older links stop working."""
        admin = await self._get_or_404(admin_id)
        if admin.status != AccountStatus.INVITED:
            raise ConflictError("This account has already accepted its invitation.")
        return await self.invites.issue(admin, inviter=await self._actor_name(), created_by=self.actor.subject_id)

    @audit_log("admin_user.deactivate", entity="admin_user", entity_arg="admin_id", snapshot="_snapshot")
    async def deactivate(self, *, admin_id: uuid.UUID, cash_override_reason: str | None = None) -> AdminUser:
        """Offboard: disable, kill every session and token, drop cached permissions."""
        await self.rbac.lock_super_admin_changes()  # SAFETY: before the row lock below (consistent lock order)
        admin = await self._get_or_404(admin_id)
        if admin_id == self.actor.subject_id:
            raise SelfModificationError("You cannot deactivate your own account.")
        if admin.status == AccountStatus.DISABLED:
            return admin  # idempotent
        await self.rbac.ensure_not_last_super_admin(admin_id)
        await self._check_rider_cash(admin_id, cash_override_reason)
        admin.status, admin.updated_by = AccountStatus.DISABLED, self.actor.subject_id
        await self.sessions.end_all(Surface.ADMIN, admin_id)  # token_version bump + revoke all sessions
        self.uow.after_commit(lambda: self.rbac.cache.invalidate_user(admin_id))
        await self.uow.session.flush()
        return admin

    @audit_log("admin_user.activate", entity="admin_user", entity_arg="admin_id", snapshot="_snapshot")
    async def activate(self, *, admin_id: uuid.UUID) -> AdminUser:
        """Re-enable a disabled account (it logs in again; old tokens stay dead: token_version was bumped)."""
        admin = await self._get_or_404(admin_id)
        # An account that never accepted its invite goes back to INVITED (it still has no password).
        admin.status = AccountStatus.ACTIVE if admin.password_hash else AccountStatus.INVITED
        admin.updated_by = self.actor.subject_id
        self.uow.after_commit(lambda: self.rbac.cache.invalidate_user(admin_id))
        await self.uow.session.flush()
        return admin

    async def _check_rider_cash(self, admin_id: uuid.UUID, override_reason: str | None) -> None:
        """
        9c-1 (ADR 0043): a rider who still holds COD cash or owes a shortfall cannot simply disappear: 409
        RIDER_HOLDS_CASH, unless the caller holds rider_cash:override (at the rider's outlet) AND gives a reason; the
        override is its own audit row (the balances are kept: 9c-2 settles them). Lock order: the admin_user row
        (held), then the rider row. Imported here: delivery depends on admin_users, not the other way round.
        """
        from app.common.static_data.permissions_catalogue import Permission  # noqa: PLC0415
        from app.modules.audit.models import AuditLog  # noqa: PLC0415
        from app.modules.delivery.cash import staff_cash_holding  # noqa: PLC0415
        from app.modules.delivery.errors import RiderHoldsCashError  # noqa: PLC0415

        rider = await staff_cash_holding(self.uow.session, admin_id)
        if rider is None:
            return
        figures = {"cash_in_hand_paise": rider.cash_in_hand_paise, "shortfall_open_paise": rider.shortfall_open_paise}
        allowed = self.actor_permissions.allows(Permission.RIDER_CASH_OVERRIDE, str(rider.home_outlet_id))
        if not (override_reason and allowed):
            raise RiderHoldsCashError(
                "This rider still holds cash or owes a shortfall; settle it at the outlet first.", data=figures
            )
        self.uow.session.add(
            AuditLog(
                actor_id=self.actor.subject_id,
                actor_audience=self.actor.audience.value,
                action="rider_cash.override_deactivation",
                entity_type="rider",
                entity_id=str(rider.id),
                before=figures,
                after={**figures, "reason": override_reason},
            )
        )

    # ------------------------------------------------------------ helpers
    async def _actor_name(self) -> str:
        actor = await self.admins.get(self.actor.subject_id)
        return actor.name if actor else "An administrator"

    async def _get_or_404(self, admin_id: uuid.UUID) -> AdminUser:
        admin = await self.admins.get(admin_id, for_update=True)
        if admin is None:
            raise NotFoundError("Admin user not found")
        return admin

    async def _snapshot(self, admin_id: uuid.UUID) -> dict[str, Any] | None:
        return await self.rbac.snapshot_admin_user(admin_id)
