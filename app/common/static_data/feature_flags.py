"""
PURPOSE:    The feature-flag REGISTRY (one definition per flag, in code) and the flag enums / limits (Phase 3c-2).
LAYER:      common / static_data
DEPENDS ON: stdlib only
USED BY:    modules.flags (evaluator, service, admin + customer routers), modules.coupons.validation, tests

RULES:
  - A flag exists only if it is defined here. The admin API can create / update rows ONLY for registered keys; a DB row
    without a registry entry is ignored (WARN) and evaluates to nothing.
  - `default` is the SAFE value: served when the flag is killed, disabled, unknown to the snapshot, or no snapshot ever
    loaded. Choose it so that "everything off" is always a correct (if conservative) system.
  - `public_name` is the ONLY name customers ever see (client_visible flags). It is a separate, hand-chosen field,
    never derived from `key`; it is an API CONTRACT: renaming it is a breaking change for app clients.
  - Bucketing ALWAYS uses `key` (internal), never `public_name`, so renaming an alias can never reshuffle users.
  - `key` itself is also part of persisted state (rows, flag_changes, buckets): never rename a key; add a new flag.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType

BPS_DENOMINATOR = 10_000  # rollout_bps 0..10000 (1 bps = 0.01 %)
MAX_RULE_IDS = 1000  # ids per allow / deny / outlet rule
MAX_RULES = 20


class FlagKey(StrEnum):
    COUPON_ROUNDING_V2 = "coupon.rounding_v2"
    CHECKOUT_PROMO_STRIP = "checkout.promo_strip"
    STOCK_OVERLAY_CACHE = "menu.stock_overlay_cache"


class SubjectKind(StrEnum):
    """What a flag buckets on."""

    CUSTOMER = "customer"  # customer id (logged in) or the client's stable device id (anonymous)
    OUTLET = "outlet"  # outlet id: every customer of an outlet sees the same value


class Audience(StrEnum):
    CUSTOMER = "customer"
    ANONYMOUS = "anonymous"
    ADMIN = "admin"
    SYSTEM = "system"  # consumers, workers, scripts


class FlagReason(StrEnum):
    """Why an evaluation returned its value (every result carries one; customers never see it)."""

    NO_SNAPSHOT = "NO_SNAPSHOT"  # nothing ever loaded (cold start + Postgres down): coded default
    NOT_CONFIGURED = "NOT_CONFIGURED"  # registered, but no row yet: coded default
    UNREGISTERED = "UNREGISTERED"  # key not in the registry: default False, never configured
    KILL_SWITCH = "KILL_SWITCH"
    DISABLED = "DISABLED"
    NO_SUBJECT = "NO_SUBJECT"  # nothing stable to bucket on: default (never a random per-request value)
    DENYLIST = "DENYLIST"
    ALLOWLIST = "ALLOWLIST"
    TARGETING_MISS = "TARGETING_MISS"  # audience / outlet rule did not match
    ROLLOUT_IN = "ROLLOUT_IN"
    ROLLOUT_OUT = "ROLLOUT_OUT"
    ERROR = "ERROR"  # evaluation itself failed: default (never raises into the caller)


@dataclass(frozen=True, slots=True)
class FlagDefinition:
    key: FlagKey
    default: bool  # the SAFE value
    description: str
    owner: str  # team / person to page about this flag
    subject: SubjectKind = SubjectKind.CUSTOMER
    client_visible: bool = False
    public_name: str | None = None  # required iff client_visible; hand-chosen, never derived from `key`


REGISTRY: MappingProxyType[FlagKey, FlagDefinition] = MappingProxyType(
    {
        FlagKey.COUPON_ROUNDING_V2: FlagDefinition(
            key=FlagKey.COUPON_ROUNDING_V2,
            default=False,
            description="Coupon discounts round half-to-even (banker's rounding) instead of half-up. Evaluated ONCE "
            "per cart at validate; the chosen strategy is recorded and reused by reserve (never re-evaluated).",
            owner="payments",
        ),
        FlagKey.CHECKOUT_PROMO_STRIP: FlagDefinition(
            key=FlagKey.CHECKOUT_PROMO_STRIP,
            default=False,
            description="Show the coupon promo strip on the checkout screen (app UI).",
            owner="growth",
            client_visible=True,
            public_name="show_offers_banner",
        ),
        FlagKey.STOCK_OVERLAY_CACHE: FlagDefinition(
            key=FlagKey.STOCK_OVERLAY_CACHE,
            default=False,
            description="8c-3b: serve the menu's stock overlay (sold-out ids per outlet) from Redis, invalidated by "
            "threshold-crossing bumps after commit (TTL STOCK_OVERLAY_CACHE_TTL_S as the backstop). OFF = the 8c-3a "
            "fresh overlay, byte for byte. Canary by outlet (allowlist / percentage); the kill switch turns it off "
            "within the flag propagation bound (pub/sub at once, FLAG_POLL_INTERVAL_S poll, FLAG_RESYNC_S resync).",
            owner="catalog",
            subject=SubjectKind.OUTLET,
        ),
    }
)


def definition(key: str) -> FlagDefinition | None:
    """Registry lookup by raw key (None for unregistered keys)."""
    try:
        return REGISTRY.get(FlagKey(key))
    except ValueError:
        return None
