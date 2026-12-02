"""
PURPOSE:    AccessTokenGuard: turns a bearer token into a Principal, enforcing signature/claims, audience, logout,
            revoked sessions, token_version and account status.
LAYER:      modules / auth
DEPENDS ON: core.security.jwt, modules.auth.revocation, modules.auth.repository, core.container
USED BY:    modules.auth.dependencies (get_current_customer / get_current_admin)

ADMIN (Phase 2a patch): ONE Postgres query per request: auth_sessions by PK (sid) joined to admin_users by PK
  (revoked_at, expires_at, token_version, status). No Redis dependency, so revocation is exact and immediate even
  when Redis is down or a Redis write was lost.
CUSTOMER (higher volume, lower privilege): JWT verify (CPU) -> ONE Redis MGET (jti blacklist, revoked sid, cached
  token_version/status) -> Postgres only on a principal-cache miss. Redis down -> FAIL OPEN for the blacklist /
  revoked-sid check (accepted risk: a logged-out token works until it expires, max 15 min), token_version + status
  read from Postgres, security WARN `auth.degraded_check`.
"""

from __future__ import annotations

from collections.abc import MutableMapping
from typing import Any

from app.common.static_data.auth import TokenType
from app.core.container import AppContainer
from app.core.context import get_request_context
from app.core.logging import LoggerName, get_logger
from app.core.security.errors import AuthenticationRequiredError, TokenRevokedError
from app.core.security.jwt import VERIFIED_CLAIMS_SCOPE_KEY, TokenClaims
from app.core.surfaces import Surface
from app.modules.auth.principal import Principal
from app.modules.auth.repository import AuthState, SessionRepository, SubjectRepository
from app.modules.auth.revocation import REDIS_ERRORS, RevocationStore

security_log = get_logger(LoggerName.SECURITY)


class AccessTokenGuard:
    """Authenticate one request for one audience."""

    def __init__(self, container: AppContainer) -> None:
        self.container = container
        self.revocations = RevocationStore(container.redis, container.settings)

    async def authenticate(self, token: str | None, audience: Surface, scope: MutableMapping[str, Any]) -> Principal:
        """
        Raises:
            AuthenticationRequiredError: no bearer token.
            TokenInvalidError / TokenExpiredError / WrongAudienceError: from the JWT layer.
            TokenRevokedError: blacklisted jti, revoked session, stale token_version, disabled/deleted account.
        """
        if token is None:
            raise AuthenticationRequiredError()

        # STEP 1: signature + claims (reuse the rate limiter's verification when it already did it).
        claims = self._claims_from_scope(scope, token, audience) or self.container.tokens.verify(
            token, audience=audience, typ=TokenType.ACCESS
        )
        subject_id, session_id = claims.subject_id, claims.session_id
        # STEP 2: revocation + subject state.
        if audience is Surface.ADMIN:
            state = await self._admin_state(claims)
        else:
            state = await self._customer_state(claims)

        # STEP 3: account still exists, is active, and the token is from the current token_version.
        if state is None or not state.active or state.token_version != claims.ver:
            raise TokenRevokedError()

        ctx = get_request_context()
        if ctx is not None:
            ctx.user_id = claims.sub
            ctx.audience = audience.value
        return Principal(
            subject_id=subject_id,
            audience=audience,
            session_id=session_id,
            token_id=claims.jti,
            expires_at=claims.exp,
            token_version=claims.ver,
        )

    async def _admin_state(self, claims: TokenClaims) -> AuthState | None:
        """PERF/SAFETY: one PK lookup (session JOIN admin user); a revoked or expired session is rejected here."""
        async with self.container.session_factory() as session:
            row = await SessionRepository(session).admin_session_state(claims.session_id, claims.subject_id)
        if row is None or not row.session_alive:
            raise TokenRevokedError()
        return AuthState(token_version=row.token_version, active=row.active)

    async def _customer_state(self, claims: TokenClaims) -> AuthState | None:
        subject_id, session_id = claims.subject_id, claims.session_id
        try:
            snap = await self.revocations.snapshot(Surface.CUSTOMER, claims.jti, session_id, subject_id)
        except REDIS_ERRORS as exc:
            security_log.warning(
                "auth.degraded_check", audience="customer", mode="fail_open_blacklist", error=type(exc).__name__
            )
            return await self._load_state(Surface.CUSTOMER, claims)
        if snap.jti_blacklisted or snap.session_revoked:
            raise TokenRevokedError()
        if snap.cached_state is not None:
            return snap.cached_state
        # PERF: cache miss only -> one PK read, then cache-aside fill.
        state = await self._load_state(Surface.CUSTOMER, claims)
        if state is not None:
            await self.revocations.cache_state(Surface.CUSTOMER, subject_id, state)
        return state

    async def _load_state(self, audience: Surface, claims: TokenClaims) -> AuthState | None:
        async with self.container.session_factory() as session:
            return await SubjectRepository(session).auth_state(audience, claims.subject_id)

    @staticmethod
    def _claims_from_scope(scope: MutableMapping[str, Any], token: str, audience: Surface) -> TokenClaims | None:
        cached = scope.get(VERIFIED_CLAIMS_SCOPE_KEY)
        if cached is None:
            return None
        cached_token, cached_audience, claims = cached
        if cached_token == token and cached_audience is audience:
            assert isinstance(claims, TokenClaims)  # noqa: S101 - set only by the rate limiter
            return claims
        return None
