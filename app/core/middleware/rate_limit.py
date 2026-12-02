"""
PURPOSE:    Distributed rate limiting in Redis: sliding-window log per route group AND per client IP AND (when a
            valid access token is presented) per authenticated user; stricter limits on auth routes
            (login/OTP/forgot-password) and on order modify-previews (5c), 429 + Retry-After, X-RateLimit-* headers.
LAYER:      core / middleware (pure ASGI)
DEPENDS ON: Redis (via AppContainer in lifespan state), static_data.cache_keys, core.config
USED BY:    app.core.middleware.install_middleware

Algorithm: sliding-window LOG in a sorted set, executed atomically in one Lua script (server clock via TIME, so
all API workers agree on "now"). Exact, unlike a fixed window that allows 2x bursts at window edges; memory is
O(limit) per key, which is fine for per-IP limits in the hundreds.
Dimensions (Phase 2a): every request counts against its IP key; an authenticated request ALSO counts against a
user key (audience + subject). Both are checked and recorded in ONE Lua call, so a request is admitted only if
every dimension has budget. The user is identified from a FULLY VERIFIED access token (signature + claims for the
path's surface); an unverified `sub` would let anyone burn a victim's budget. The verified claims are left in the
scope for the auth guard (verify once per request). The from-scratch limiters land in app/algorithms later.

Failure policy when Redis is unreachable (docs/FAILURE_MODES.md):
    fail OPEN (allow) for normal groups, availability over strictness;
    fail CLOSED (503) for groups in RATE_LIMIT_FAIL_CLOSED_GROUPS (default: auth), since brute-force
    protection matters more than login availability.
"""

from __future__ import annotations

import math
import uuid
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from redis.asyncio import Redis
from redis.exceptions import RedisError
from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.common.static_data.auth import TokenType
from app.common.static_data.cache_keys import KeyPurpose, infra_key
from app.common.static_data.error_codes import ErrorCode
from app.core.config import Settings
from app.core.context import get_request_context
from app.core.exceptions import AppError
from app.core.logging import LoggerName, get_logger
from app.core.responses import error_response
from app.core.security.jwt import VERIFIED_CLAIMS_SCOPE_KEY
from app.core.surfaces import Surface, is_docs_path, is_probe_path, surface_for_path

log = get_logger()
security_log = get_logger(LoggerName.SECURITY)


class RouteGroup(StrEnum):
    """Rate-limit buckets. A request belongs to exactly one."""

    AUTH = "auth"
    ADMIN = "admin"
    PREVIEW = "preview"  # 5c: order modify-preview (re-prices on every call, writes nothing)
    WEBHOOK = "webhook"  # 6a: provider webhooks (bursty from few IPs; signed, cheap to refuse)
    DEFAULT = "default"


# RULE: any path segment in this set is an authentication endpoint and gets the strict limit.
AUTH_SEGMENTS = frozenset(
    {"login", "otp", "verify-otp", "forgot-password", "reset-password", "refresh", "register", "2fa", "accept-invite"}
)

# RULE (5c): price previews that re-read the catalog on every call get their own, smaller budget.
PREVIEW_SEGMENTS = frozenset({"modify-preview"})

# KEYS = one key per dimension (IP, user); ARGV[1]=window_ms, ARGV[2]=unique member, ARGV[3..]=limit per key.
# All-or-nothing: the request is recorded in every key only if every key has budget.
# Returns {allowed(0/1), remaining (min over keys), retry_after_ms (max over full keys)}.
SLIDING_WINDOW_LUA = """
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local window = tonumber(ARGV[1])
local retry = -1
local remaining = nil
for i, key in ipairs(KEYS) do
  local limit = tonumber(ARGV[i + 2])
  redis.call('ZREMRANGEBYSCORE', key, 0, now - window)
  local count = redis.call('ZCARD', key)
  if count >= limit then
    local oldest = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')
    local wait = window
    if oldest[2] then wait = tonumber(oldest[2]) + window - now end
    if wait > retry then retry = wait end
  else
    local left = limit - count - 1
    if remaining == nil or left < remaining then remaining = left end
  end
end
if retry >= 0 then return {0, 0, retry} end
for _, key in ipairs(KEYS) do
  redis.call('ZADD', key, now, ARGV[2])
  redis.call('PEXPIRE', key, window)
end
return {1, remaining, 0}
"""


@dataclass(frozen=True, slots=True)
class Decision:
    """Outcome of one rate-limit check."""

    allowed: bool
    limit: int
    remaining: int
    retry_after_s: int


def resolve_group(path: str) -> RouteGroup | None:
    """Map a raw path to its route group; None means exempt (health probes, Swagger docs)."""
    if is_probe_path(path) or is_docs_path(path):
        return None
    if path.startswith("/webhooks/"):
        return RouteGroup.WEBHOOK
    if AUTH_SEGMENTS.intersection(path.strip("/").split("/")):
        return RouteGroup.AUTH
    if surface_for_path(path) is Surface.ADMIN:
        return RouteGroup.ADMIN
    if PREVIEW_SEGMENTS.intersection(path.strip("/").split("/")):
        return RouteGroup.PREVIEW
    return RouteGroup.DEFAULT


class RateLimitMiddleware:
    """Enforce per-IP and per-user limits per route group, using the shared Redis client from the AppContainer."""

    def __init__(self, app: ASGIApp, settings: Settings) -> None:
        self.app = app
        self.enabled = settings.RATE_LIMIT_ENABLED
        self.env = settings.ENV.value
        self.window_ms = settings.RATE_LIMIT_WINDOW_S * 1000
        self.limits: dict[RouteGroup, int] = {
            RouteGroup.AUTH: settings.RATE_LIMIT_AUTH,
            RouteGroup.ADMIN: settings.RATE_LIMIT_ADMIN,
            RouteGroup.PREVIEW: settings.RATE_LIMIT_PREVIEW,
            RouteGroup.WEBHOOK: settings.RATE_LIMIT_WEBHOOK,
            RouteGroup.DEFAULT: settings.RATE_LIMIT_DEFAULT,
        }
        self.fail_closed = frozenset(settings.RATE_LIMIT_FAIL_CLOSED_GROUPS)
        self.user_limit = settings.RATE_LIMIT_USER

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        group = resolve_group(scope["path"]) if scope["type"] == "http" and self.enabled else None
        redis = _redis_from_scope(scope)
        if group is None or redis is None:
            await self.app(scope, receive, send)
            return

        client = scope.get("client")
        ip = client[0] if client else "unknown"
        request_id = ctx.request_id if (ctx := get_request_context()) else None
        dimensions = [(infra_key(self.env, KeyPurpose.RATE_LIMIT, group.value, "ip", ip), self.limits[group])]
        user = self._verified_user(scope)
        if user is not None:
            # Auth and preview routes keep their strict limit per user too; everything else gets RATE_LIMIT_USER.
            strict = group in (RouteGroup.AUTH, RouteGroup.PREVIEW)
            user_limit = self.limits[group] if strict else self.user_limit
            dimensions.append((infra_key(self.env, KeyPurpose.RATE_LIMIT, group.value, "user", user), user_limit))
        limit = min(limit for _, limit in dimensions)

        # STEP 1: atomic check-and-record of every dimension in Redis.
        try:
            decision = await self._check(redis, dimensions)
        except (RedisError, OSError, TimeoutError) as exc:
            # STEP 1b: Redis down -> fail open or closed per group.
            if group.value in self.fail_closed:
                log.error(
                    "rate_limit.redis_unavailable",
                    group=group.value,
                    policy="fail_closed",
                    error=type(exc).__name__,
                )
                resp = error_response(
                    ErrorCode.SERVICE_UNAVAILABLE, request_id=request_id, headers={"Retry-After": "5"}
                )
                await resp(scope, receive, send)
                return
            log.warning(
                "rate_limit.redis_unavailable",
                group=group.value,
                policy="fail_open",
                error=type(exc).__name__,
            )
            await self.app(scope, receive, send)
            return

        rl_headers = {"X-RateLimit-Limit": str(limit), "X-RateLimit-Remaining": str(decision.remaining)}

        # STEP 2: over the limit -> 429 with Retry-After.
        if not decision.allowed:
            security_log.warning("security.rate_limited", group=group.value, client_ip=ip, user=user, limit=limit)
            resp = error_response(
                ErrorCode.RATE_LIMITED,
                request_id=request_id,
                headers={**rl_headers, "Retry-After": str(decision.retry_after_s)},
            )
            await resp(scope, receive, send)
            return

        # STEP 3: allowed -> pass through, advertising remaining budget.
        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in rl_headers.items():
                    headers.setdefault(name, value)
            await send(message)

        await self.app(scope, receive, send_with_headers)

    async def _check(self, redis: Redis, dimensions: list[tuple[str, int]]) -> Decision:
        keys = [key for key, _ in dimensions]
        limits = [limit for _, limit in dimensions]
        # SAFETY: unique member per request so two requests in the same millisecond both count.
        raw: Any = await redis.eval(SLIDING_WINDOW_LUA, len(keys), *keys, self.window_ms, uuid.uuid4().hex, *limits)
        allowed, remaining, retry_ms = (int(x) for x in raw)
        return Decision(
            allowed=bool(allowed),
            limit=min(limits),
            remaining=max(remaining, 0),
            retry_after_s=max(1, math.ceil(retry_ms / 1000)) if not allowed else 0,
        )

    def _verified_user(self, scope: Scope) -> str | None:
        """`<audience>:<sub>` from a VERIFIED access token for this path's surface, else None (IP-only)."""
        surface = surface_for_path(scope["path"])
        container = (scope.get("state") or {}).get("container")
        if surface is None or container is None:
            return None
        header = Headers(scope=scope).get("authorization", "")
        scheme, _, token = header.partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            return None
        token = token.strip()
        try:
            claims = container.tokens.verify(token, audience=surface, typ=TokenType.ACCESS)
        except AppError:
            return None  # invalid/expired/foreign token: the auth dependency answers 401; we fall back to IP only
        scope[VERIFIED_CLAIMS_SCOPE_KEY] = (token, surface, claims)
        return f"{surface.value}:{claims.sub}"


def _redis_from_scope(scope: Scope) -> Redis | None:
    """The container lives in lifespan state; absent only if the app runs without a lifespan."""
    state: dict[str, Any] = scope.get("state") or {}
    container = state.get("container")
    return container.redis if container is not None else None
