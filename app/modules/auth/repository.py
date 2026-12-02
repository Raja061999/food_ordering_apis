"""
PURPOSE:    Data access for authentication: account auth-state (token_version/status), auth_sessions (rotation,
            revocation, listing) and otp_codes (supersede, lock-and-verify).
LAYER:      modules / auth (persistence)
DEPENDS ON: SQLAlchemy, modules.auth.models, modules.customers.models, modules.admin_users.models
USED BY:    modules.auth.sessions, otp, guard, services

RULE: repositories never commit; the UnitOfWork does.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import exists, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.static_data.auth import AccountStatus
from app.core.surfaces import Surface
from app.modules.admin_users.models import AdminUser
from app.modules.auth.models import AuthSession, OtpCode, RefreshToken
from app.modules.customers.models import Customer

SUBJECT_MODELS: dict[Surface, type[Customer] | type[AdminUser]] = {
    Surface.CUSTOMER: Customer,
    Surface.ADMIN: AdminUser,
}


@dataclass(frozen=True, slots=True)
class AuthState:
    """The two facts every authenticated request needs about its subject."""

    token_version: int
    active: bool


class SubjectRepository:
    """Audience-generic access to the AuthSubjectMixin columns of customers / admin_users."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def auth_state(self, audience: Surface, subject_id: uuid.UUID) -> AuthState | None:
        """PERF: PK lookup reading two columns only (cache-miss path of the access-token guard)."""
        model = SUBJECT_MODELS[audience]
        row = (
            await self.session.execute(
                select(model.token_version, model.status).where(model.id == subject_id, model.deleted_at.is_(None))
            )
        ).one_or_none()
        if row is None:
            return None
        return AuthState(token_version=row.token_version, active=row.status == AccountStatus.ACTIVE)

    async def bump_token_version(self, audience: Surface, subject_id: uuid.UUID) -> int:
        """
        token_version += 1, atomically (no read-modify-write race). Every access token with the old `ver` dies.

        Raises:
            LookupError: subject does not exist.
        """
        model = SUBJECT_MODELS[audience]
        new_version = await self.session.scalar(
            update(model)
            .where(model.id == subject_id)
            .values(token_version=model.token_version + 1, updated_at=func.now())
            .returning(model.token_version)
        )
        if new_version is None:
            raise LookupError(subject_id)
        return int(new_version)


@dataclass(frozen=True, slots=True)
class AdminSessionState:
    """Everything the admin guard checks, from ONE primary-key lookup."""

    session_alive: bool
    token_version: int
    active: bool


@dataclass(frozen=True, slots=True)
class ClaimedRefresh:
    """The refresh token a rotation won, with its session."""

    token: RefreshToken
    session: AuthSession


class SessionRepository:
    """auth_sessions (one row per login, PK = sid) + refresh_tokens (one row per rotation)."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def add(self, row: AuthSession | RefreshToken) -> None:
        """Insert a session or refresh-token row."""
        self.session.add(row)
        await self.session.flush()

    async def claim_for_rotation(
        self, token_hash: str, audience: Surface, replaced_by: uuid.UUID
    ) -> ClaimedRefresh | None:
        """
        Atomically mark a refresh token used (and point it at its successor); only the ONE winning caller gets a row.

        SAFETY: a single conditional UPDATE ... RETURNING on refresh_tokens. Concurrent callers block on the row lock;
        after the winner commits, Postgres re-evaluates `used_at IS NULL` for the waiters (READ COMMITTED
        EvalPlanQual), which now fails, so exactly one refresh succeeds.
        PERF: uq_refresh_tokens_token_hash, then the session by PK.
        """
        claimed = (
            await self.session.scalars(
                update(RefreshToken)
                .where(
                    RefreshToken.token_hash == token_hash,
                    RefreshToken.used_at.is_(None),
                    RefreshToken.expires_at > func.now(),
                    RefreshToken.session_id == AuthSession.id,
                    AuthSession.audience == audience.value,
                    AuthSession.revoked_at.is_(None),
                )
                .values(used_at=func.now(), replaced_by=replaced_by)
                .returning(RefreshToken)
                .execution_options(synchronize_session=False)
            )
        ).one_or_none()
        if claimed is None:
            return None
        session_row = await self.session.get(AuthSession, claimed.session_id)
        assert session_row is not None  # noqa: S101 - FK guarantees it
        return ClaimedRefresh(token=claimed, session=session_row)

    async def get_refresh_by_hash(self, token_hash: str) -> ClaimedRefresh | None:
        """Diagnose why a claim failed (unknown / used / revoked / expired)."""
        row = (
            await self.session.execute(
                select(RefreshToken, AuthSession)
                .join(AuthSession, AuthSession.id == RefreshToken.session_id)
                .where(RefreshToken.token_hash == token_hash)
            )
        ).one_or_none()
        return ClaimedRefresh(token=row[0], session=row[1]) if row else None

    async def slide_session(self, session_id: uuid.UUID, expires_at: object) -> None:
        """After a rotation: the session lives as long as its newest refresh token."""
        await self.session.execute(
            update(AuthSession)
            .where(AuthSession.id == session_id)
            .values(expires_at=expires_at, refreshed_at=func.now())
        )

    async def revoke(self, session_id: uuid.UUID, reason: str) -> int:
        """Revoke ONE session: every refresh and access token of it dies. PERF: PK."""
        result: Any = await self.session.execute(
            update(AuthSession)
            .where(AuthSession.id == session_id, AuthSession.revoked_at.is_(None))
            .values(revoked_at=func.now(), revoked_reason=reason)
        )
        return int(result.rowcount or 0)

    async def revoke_owned(self, session_id: uuid.UUID, audience: Surface, subject_id: uuid.UUID, reason: str) -> int:
        """Revoke a session only if it belongs to the caller (IDOR-safe; 0 = not found / not yours)."""
        result: Any = await self.session.execute(
            update(AuthSession)
            .where(
                AuthSession.id == session_id,
                AuthSession.audience == audience.value,
                AuthSession.subject_id == subject_id,
                AuthSession.revoked_at.is_(None),
            )
            .values(revoked_at=func.now(), revoked_reason=reason)
        )
        return int(result.rowcount or 0)

    async def revoke_all(self, audience: Surface, subject_id: uuid.UUID, reason: str) -> list[uuid.UUID]:
        """
        Revoke every live session of a subject; returns their sids.

        PERF: ix_auth_sessions_subject_active.
        """
        sids = await self.session.scalars(
            update(AuthSession)
            .where(
                AuthSession.audience == audience.value,
                AuthSession.subject_id == subject_id,
                AuthSession.revoked_at.is_(None),
            )
            .values(revoked_at=func.now(), revoked_reason=reason)
            .returning(AuthSession.id)
        )
        return sorted(sids.all())

    async def scrub_device_data(self, audience: Surface, subject_id: uuid.UUID) -> int:
        """
        Account erasure: clear ip / user agent / device name of the subject's LIVE sessions (call BEFORE revoking them).
        Already-revoked sessions keep theirs only until `retention.auth_sessions` prunes dead sessions (30 d grace).

        PERF: ix_auth_sessions_subject_active (partial on live sessions).
        """
        result = await self.session.execute(
            update(AuthSession)
            .where(
                AuthSession.audience == audience.value,
                AuthSession.subject_id == subject_id,
                AuthSession.revoked_at.is_(None),
            )
            .values(ip=None, user_agent=None, device_name=None)
            .execution_options(synchronize_session=False)
        )
        return int(result.rowcount or 0)  # type: ignore[attr-defined]

    async def session_alive(self, session_id: uuid.UUID) -> bool:
        """True while the session is neither revoked nor expired. PERF: PK."""
        stmt = select(
            exists().where(
                AuthSession.id == session_id,
                AuthSession.revoked_at.is_(None),
                AuthSession.expires_at > func.now(),
            )
        )
        return bool(await self.session.scalar(stmt))

    async def admin_session_state(self, session_id: uuid.UUID, admin_id: uuid.UUID) -> AdminSessionState | None:
        """
        The admin guard's ONE query per request: session (PK) joined to its admin (PK).

        None when the session does not exist or does not belong to this admin.
        """
        row = (
            await self.session.execute(
                select(
                    AuthSession.revoked_at.is_(None) & (AuthSession.expires_at > func.now()),
                    AdminUser.token_version,
                    AdminUser.status,
                )
                .join(AdminUser, AdminUser.id == AuthSession.subject_id)
                .where(
                    AuthSession.id == session_id,
                    AuthSession.audience == Surface.ADMIN.value,
                    AuthSession.subject_id == admin_id,
                    AdminUser.deleted_at.is_(None),
                )
            )
        ).one_or_none()
        if row is None:
            return None
        return AdminSessionState(
            session_alive=bool(row[0]), token_version=int(row[1]), active=row[2] == AccountStatus.ACTIVE
        )

    async def list_active(self, audience: Surface, subject_id: uuid.UUID) -> Sequence[AuthSession]:
        """
        Live sessions (one row per device).

        PERF: ix_auth_sessions_subject_active (partial on revoked_at IS NULL).
        """
        stmt = (
            select(AuthSession)
            .where(
                AuthSession.audience == audience.value,
                AuthSession.subject_id == subject_id,
                AuthSession.revoked_at.is_(None),
                AuthSession.expires_at > func.now(),
            )
            .order_by(AuthSession.created_at.desc())
            .limit(50)
        )
        return (await self.session.scalars(stmt)).all()


class OtpRepository:
    """otp_codes."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def add(self, row: OtpCode) -> None:
        """Insert a code."""
        self.session.add(row)
        await self.session.flush()

    async def supersede_active(self, destination_hashes: list[str], purpose: str) -> None:
        """RULE: requesting a new code invalidates older unconsumed ones. PERF: ix_otp_codes_active_lookup."""
        await self.session.execute(
            update(OtpCode)
            .where(
                OtpCode.destination_hash.in_(destination_hashes),
                OtpCode.purpose == purpose,
                OtpCode.consumed_at.is_(None),
            )
            .values(consumed_at=func.now())
        )

    async def latest_active_for_update(self, destination_hashes: list[str], purpose: str) -> OtpCode | None:
        """
        Newest unconsumed code, row-locked.

        SAFETY: FOR UPDATE serializes concurrent guesses on one code, so the attempt counter cannot be bypassed by
        firing many verifications in parallel. PERF: ix_otp_codes_active_lookup.
        """
        stmt = (
            select(OtpCode)
            .where(
                # One hash per configured pepper key (usually 1, 2 during a rotation).
                OtpCode.destination_hash.in_(destination_hashes),
                OtpCode.purpose == purpose,
                OtpCode.consumed_at.is_(None),
            )
            .order_by(OtpCode.created_at.desc())
            .limit(1)
            .with_for_update()
        )
        return (await self.session.scalars(stmt)).one_or_none()
