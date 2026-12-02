"""
PURPOSE:    Redis key builders, so no module hand-writes key strings (SPEC 2.6 key convention).
LAYER:      common / static_data
DEPENDS ON: stdlib only
USED BY:    core.middleware.rate_limit (now); cache proxy, locks, OTP, blacklist, idempotency (later phases)

Convention: cache entries  -> app:{env}:{module}:{entity}:{id}:v{version}
            infrastructure -> app:{env}:{purpose}:{...parts}
"""

from __future__ import annotations

from enum import StrEnum

PREFIX = "app"


class KeyPurpose(StrEnum):
    """Non-cache Redis key families. RULE: none of these is a queue (Kafka is the only queue)."""

    RATE_LIMIT = "ratelimit"
    LOCK = "lock"
    OTP = "otp"
    JWT_BLACKLIST = "jwtbl"
    IDEMPOTENCY = "idem"
    FEATURE_FLAG = "flag"
    PERMISSIONS = "perm"
    SESSION_REVOKED = "sidrev"  # access tokens of a revoked session family (TTL = access lifetime)
    PRINCIPAL = "principal"  # cached token_version + status per (audience, subject)
    LOGIN_FAILURES = "loginfail"
    LOCKOUT = "lockout"
    OTP_COOLDOWN = "otpcd"
    OTP_HOURLY = "otphr"
    COUPON_FAILURES = "cpnfail"  # failed coupon validations per customer / per IP (counter with TTL)
    GUEST_CART_CREATES = "gcart"  # guest carts created per IP, per minute and per day (counters with TTL)
    DEV_MAILBOX = "devmail"  # dev/test only: last message per destination (NOT a queue)
    LIVE = "live"  # 7b: pub/sub channels of the live streams (fire-and-forget fan-out, NOT a queue)
    LIVE_THROTTLE = "livethr"  # 9b-2: one live location frame per rider per interval (SET NX PX)


def cache_key(env: str, module: str, entity: str, entity_id: str, version: int) -> str:
    """Versioned cache-aside key; bumping `version` invalidates every entry of an entity at once."""
    return f"{PREFIX}:{env}:{module}:{entity}:{entity_id}:v{version}"


def infra_key(env: str, purpose: KeyPurpose, *parts: str) -> str:
    """Key for infrastructure state, e.g. `infra_key("dev", KeyPurpose.RATE_LIMIT, "auth", "ip", "1.2.3.4")`."""
    return ":".join((PREFIX, env, purpose.value, *parts))
