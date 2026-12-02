"""
PURPOSE:    Session lifecycle for both audiences (one code path): start a session (auth_sessions row, sid = PK) with its
            first refresh token, rotate refresh tokens with REUSE DETECTION and a concurrent-refresh grace window,
            revoke one session (logout) or all of a subject's sessions (password change / reset, force logout,
            deactivation) together with a token_version bump.
LAYER:      modules / auth
DEPENDS ON: core.security.jwt, modules.auth.repository, modules.auth.revocation, core.uow
USED BY:    modules.auth.service_customer, modules.auth.service_admin

Rotation (refresh):
  1. verify the refresh JWT (signature, claims, typ=refresh, audience key ring)
  2. atomic `UPDATE refresh_tokens SET used_at=now(), replaced_by=:next WHERE token_hash=:h AND used_at IS NULL
     AND <session live> ... RETURNING` -> exactly one winner
  3. winner: insert the successor refresh token of the SAME session (sid unchanged), slide auth_sessions.expires_at
  4. loser / replay, decided from the token + session state:
       session revoked              -> 401 TOKEN_REVOKED
       used, within grace window    -> 409 REFRESH_TOKEN_ROTATED (no new tokens, session untouched)
       used, outside grace window   -> REUSE: ONE update revokes the session (= the whole family), 401 REUSED
Mirroring: customer revocations are mirrored to Redis (the customer guard reads Redis); admin revocations are NOT
needed in Redis because the admin guard checks the auth_sessions row in Postgres on every request.
Grace: REFRESH_REUSE_GRACE_S_CUSTOMER=5 (two tabs refreshing at once are not attackers), ADMIN=0 (strict).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import func, select

from app.common.ids import uuid7
from app.common.static_data.auth import SessionRevokeReason, TokenType
from app.core.container import AppContainer
from app.core.logging import LoggerName, get_logger
from app.core.security.errors import (
    RefreshTokenReusedError,
    RefreshTokenRotatedError,
    TokenExpiredError,
    TokenInvalidError,
    TokenRevokedError,
)
from app.core.security.hashing import sha256_hex
from app.core.surfaces import Surface
from app.core.uow import UnitOfWork
from app.modules.auth.models import AuthSession, RefreshToken
from app.modules.auth.principal import Principal
from app.modules.auth.repository import SessionRepository, SubjectRepository
from app.modules.auth.revocation import RevocationStore

log = get_logger()
security_log = get_logger(LoggerName.SECURITY)


@dataclass(frozen=True, slots=True)
class DeviceInfo:
    """Where a session was created / refreshed from (shown in the sessions list)."""

    name: str | None
    ip: str | None
    user_agent: str | None


@dataclass(frozen=True, slots=True)
class TokenPair:
    """What a successful login / refresh returns."""

    access_token: str
    refresh_token: str
    expires_in: int
    refresh_expires_in: int
    session_id: uuid.UUID


class SessionManager:
    """Create, rotate and revoke sessions inside the caller's Unit of Work."""

    def __init__(self, uow: UnitOfWork, container: AppContainer) -> None:
        self.uow = uow
        self.container = container
        self.settings = container.settings
        self.tokens = container.tokens
        self.revocations = RevocationStore(container.redis, container.settings)

    # ------------------------------------------------------------ issue
    async def start(
        self, audience: Surface, subject_id: uuid.UUID, token_version: int, device: DeviceInfo
    ) -> TokenPair:
        """New login: a new session (sid) and its first refresh token. The caller commits."""
        sid = uuid7()
        refresh_ttl = self.settings.refresh_ttl_s(audience.value)
        await self.uow.repo(SessionRepository).add(
            AuthSession(
                id=sid,
                audience=audience.value,
                subject_id=subject_id,
                device_name=device.name,
                ip=device.ip,
                user_agent=(device.user_agent or "")[:400] or None,
                expires_at=datetime.fromtimestamp(datetime.now(UTC).timestamp() + refresh_ttl, UTC),
            )
        )
        return await self._issue(audience, subject_id, token_version, sid, uuid7())

    async def _issue(
        self, audience: Surface, subject_id: uuid.UUID, token_version: int, sid: uuid.UUID, refresh_id: uuid.UUID
    ) -> TokenPair:
        refresh = self.tokens.issue(
            audience=audience,
            typ=TokenType.REFRESH,
            subject_id=subject_id,
            session_id=sid,
            token_version=token_version,
            ttl_s=self.settings.refresh_ttl_s(audience.value),
            jti=refresh_id,
        )
        access = self.tokens.issue(
            audience=audience,
            typ=TokenType.ACCESS,
            subject_id=subject_id,
            session_id=sid,
            token_version=token_version,
            ttl_s=self.settings.ACCESS_TOKEN_TTL_S,
        )
        await self.uow.repo(SessionRepository).add(
            RefreshToken(
                id=refresh_id,
                session_id=sid,
                family_id=sid,
                token_hash=sha256_hex(refresh.token),
                expires_at=datetime.fromtimestamp(refresh.claims.exp, UTC),
            )
        )
        return TokenPair(
            access_token=access.token,
            refresh_token=refresh.token,
            expires_in=self.settings.ACCESS_TOKEN_TTL_S,
            refresh_expires_in=self.settings.refresh_ttl_s(audience.value),
            session_id=sid,
        )

    # ------------------------------------------------------------ rotate
    async def rotate(self, audience: Surface, refresh_token: str, device: DeviceInfo) -> TokenPair:
        """Exchange a refresh token for a new pair (commits). See the module docstring for the decision table."""
        # STEP 1: cryptographic + claim checks against THIS audience's key ring.
        claims = self.tokens.verify(refresh_token, audience=audience, typ=TokenType.REFRESH)
        token_hash = sha256_hex(refresh_token)
        repo = self.uow.repo(SessionRepository)

        # STEP 2: SAFETY: atomic claim; exactly one concurrent caller gets the row.
        successor_id = uuid7()
        claimed = await repo.claim_for_rotation(token_hash, audience, successor_id)
        if claimed is None:
            await self._reject_unclaimable(audience, token_hash, device)
        assert claimed is not None  # noqa: S101 - _reject_unclaimable always raises

        # STEP 3: the subject must still be active and on the same token_version as the session.
        state = await self.uow.repo(SubjectRepository).auth_state(audience, claimed.session.subject_id)
        if state is None or not state.active or state.token_version != claims.ver:
            raise TokenRevokedError()

        # STEP 4: successor token in the SAME session; the session's lifetime slides with it.
        pair = await self._issue(
            audience, claimed.session.subject_id, state.token_version, claimed.session.id, successor_id
        )
        await repo.slide_session(
            claimed.session.id,
            datetime.fromtimestamp(datetime.now(UTC).timestamp() + self.settings.refresh_ttl_s(audience.value), UTC),
        )
        await self.uow.commit()
        return pair

    async def _reject_unclaimable(self, audience: Surface, token_hash: str, device: DeviceInfo) -> None:
        repo = self.uow.repo(SessionRepository)
        found = await repo.get_refresh_by_hash(token_hash)
        if found is None or found.session.audience != audience.value:
            raise TokenInvalidError()
        token, session_row = found.token, found.session
        if session_row.revoked_at is not None:
            raise TokenRevokedError()
        if token.used_at is None:
            raise TokenExpiredError()  # unused and unclaimable => past expires_at

        # The token was already rotated. Concurrent race (grace) or replay (reuse)?
        now = await self.uow.session.scalar(select(func.now()))
        assert now is not None  # noqa: S101
        grace = self.settings.refresh_reuse_grace_s(audience.value)
        if grace > 0 and (now - token.used_at).total_seconds() <= grace:
            log.info("auth.refresh_race", audience=audience.value, session_id=str(session_row.id))
            raise RefreshTokenRotatedError()

        # REUSE: someone holds an old refresh token. ONE update kills the session (thief's AND victim's tokens).
        await repo.revoke(session_row.id, SessionRevokeReason.REFRESH_REUSE)
        self._mirror_revoked(audience, [session_row.id])
        await self.uow.commit()
        security_log.warning(
            "security.refresh_token_reused",
            audience=audience.value,
            subject_id=str(session_row.subject_id),
            session_id=str(session_row.id),
            client_ip=device.ip,
        )
        raise RefreshTokenReusedError()

    # ------------------------------------------------------------ revoke
    async def end(self, principal: Principal) -> None:
        """
        Logout (commits): revoke this session in Postgres; for customers also blacklist this access token's jti and
        mark the session revoked in Redis until the token would have expired.
        """
        await self.uow.repo(SessionRepository).revoke(principal.session_id, SessionRevokeReason.LOGOUT)
        if principal.audience is Surface.CUSTOMER:
            ttl = max(0, principal.expires_at - int(datetime.now(UTC).timestamp())) + self.settings.JWT_LEEWAY_S

            async def mirror() -> None:
                await self.revocations.blacklist_jti(principal.audience, principal.token_id, ttl)
                await self.revocations.revoke_sessions(principal.audience, [principal.session_id])

            self.uow.after_commit(mirror)
        await self.uow.commit()

    async def end_one(self, principal: Principal, session_id: uuid.UUID) -> bool:
        """Revoke one of the caller's OWN sessions (commits). False = not found / not theirs (-> 404)."""
        revoked = await self.uow.repo(SessionRepository).revoke_owned(
            session_id, principal.audience, principal.subject_id, SessionRevokeReason.REVOKED_BY_USER
        )
        if not revoked:
            return False
        self._mirror_revoked(principal.audience, [session_id])
        await self.uow.commit()
        return True

    async def end_all(self, audience: Surface, subject_id: uuid.UUID) -> int:
        """
        Bump token_version and revoke every session of a subject. The CALLER commits (so it can, e.g., also change
        the password and start a fresh session atomically). Returns the new token_version.

        RULE: password change / reset, force logout and deactivation all go through here.
        """
        new_version = await self.uow.repo(SubjectRepository).bump_token_version(audience, subject_id)
        sids = await self.uow.repo(SessionRepository).revoke_all(audience, subject_id, SessionRevokeReason.ALL_SESSIONS)
        if audience is Surface.CUSTOMER:

            async def mirror() -> None:
                await self.revocations.invalidate_state(audience, subject_id)
                await self.revocations.revoke_sessions(audience, sids)

            self.uow.after_commit(mirror)
        return new_version

    async def list_active(self, principal: Principal) -> list[AuthSession]:
        """The caller's live sessions."""
        return list(await self.uow.repo(SessionRepository).list_active(principal.audience, principal.subject_id))

    def _mirror_revoked(self, audience: Surface, sids: list[uuid.UUID]) -> None:
        # Only customers read revocations from Redis; admins check Postgres on every request.
        if audience is Surface.CUSTOMER:
            self.uow.after_commit(lambda: self.revocations.revoke_sessions(audience, sids))
