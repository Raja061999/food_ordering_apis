"""
PURPOSE:    Build the shared async Redis client (one connection pool per process).
LAYER:      core / infrastructure
DEPENDS ON: redis-py asyncio, core.config
USED BY:    core.container (built once in lifespan), rate_limit middleware, health checks;
            later: cache proxy, locks, OTP, JWT blacklist, idempotency, feature flags.

RULE: Redis is NOT a queue in this system. Kafka is the only queue (see CLAUDE.md).
"""

from __future__ import annotations

from redis.asyncio import Redis

from app.core.config import Settings


def build_redis(settings: Settings) -> Redis:
    """
    Create the client. No I/O happens here; connections are opened lazily on first command.

    SAFETY: socket timeouts are short (REDIS_SOCKET_TIMEOUT_S) so a Redis outage makes callers fail fast
    and take their degraded path (e.g. rate limiter fail-open) instead of stalling the event loop's requests.
    """
    return Redis.from_url(
        settings.REDIS_URL.get_secret_value(),
        max_connections=settings.REDIS_MAX_CONNECTIONS,
        socket_timeout=settings.REDIS_SOCKET_TIMEOUT_S,
        socket_connect_timeout=settings.REDIS_SOCKET_TIMEOUT_S,
        health_check_interval=30,
        decode_responses=False,
    )
