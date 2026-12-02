"""
PURPOSE:    The menu stock-overlay CACHE (Phase 8c-3b, ADR 0039), behind the flag `menu.stock_overlay_cache` (OUTLET
            subject, default OFF; off = the 8c-3a fresh overlay, byte for byte):
            - what is cached, per outlet: the SOLD-OUT variant ids and the products none of whose active variants can
              be made, plus the outlet's opening inputs (timezone, switch, status, hours, holidays near today) so
              `is_open_now` is computed at READ time. Ids only: no quantity ever reaches Redis;
            - versions: an overlay version per outlet (stock crossings), a global one (recipe / combo edits), and the
              catalog's own global + outlet versions (combo / override / manual switch / outlet edits already bump
              them: no second bump), all four in the key;
            - read-version-first: one Lua round trip reads the four versions and GETs the entry built from them; a
              miss computes, then stores under THE VERSIONS IT READ: a bump during the compute makes the entry
              unreachable (never served) instead of stale. Single flight on a miss (catalog.cache.SingleFlight);
            - Redis down -> the 8c-3a fresh path, never an error;
            - bumps (`request_bump` / `request_bump_all`) are only RECORDED in the session; they run AFTER COMMIT
              (core.uow session hooks): a rollback bumps nothing. A process dying between commit and bump leaves the
              entry until its TTL (STOCK_OVERLAY_CACHE_TTL_S, 30 s): the stated bound, checked by
              scripts/verify_menu_overlay.py.
LAYER:      modules / catalog (infrastructure)
DEPENDS ON: Redis (cache only; never a queue), core.uow (session hooks), catalog.cache (versions, SingleFlight),
            catalog.stock_overlay (StockState), outlets.hours
USED BY:    catalog.router_customer (reads, flag on), inventory.stock / service (bumps), catalog.service (combo edits),
            inventory.expiry_watch, core.container (the bumper in every session), scripts/verify_menu_overlay.py

KEYS ({env} = settings.ENV):
  {env}:menu:overlay:v:global            recipe / combo edits (no crossing analysis)
  {env}:menu:overlay:v:outlet:{outlet}   stock crossings at that outlet
  {env}:menu:overlay:{outlet}:v{OG}.{OO}.{CG}.{CO}   the cached state (TTL STOCK_OVERLAY_CACHE_TTL_S)
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from typing import Any

import orjson
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import Uuid, bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.static_data.catalog import OutletStatus
from app.core.config import Settings
from app.core.logging import get_logger
from app.core.metrics import OVERLAY_BUMP_FAILURES, OVERLAY_BUMPS, OVERLAY_CACHE_HITS, OVERLAY_CACHE_MISSES
from app.core.uow import session_after_commit
from app.modules.catalog.cache import SingleFlight, global_version_key, outlet_version_key
from app.modules.catalog.stock_overlay import StockState
from app.modules.outlets.hours import Window, is_open_now

log = get_logger()

BUMPER = "overlay_bumper"  # session.info key: the process's OverlayBumper (AppContainer puts it in every session)
PENDING = "overlay_bumps"  # session.info key: {outlet_id | GLOBAL: reason} recorded in this transaction
GLOBAL = "*"

# One round trip: the four versions, the key built from them, its value. NOTE: builds a key inside Lua (fine on a
# single Redis; on Redis Cluster use a hash tag per outlet), like the catalog cache.
_VERSIONED_GET = """
local og = redis.call('GET', KEYS[1]) or '0'
local oo = redis.call('GET', KEYS[2]) or '0'
local cg = redis.call('GET', KEYS[3]) or '0'
local co = redis.call('GET', KEYS[4]) or '0'
local key = ARGV[1] .. ':v' .. og .. '.' .. oo .. '.' .. cg .. '.' .. co
return {key, redis.call('GET', key)}
"""

# Every variant whose availability can depend on stock (its own recipe, or a combo resolved through its components:
# the same set recipe_per_unit resolves), the sold-out ones at this outlet, the products none of whose ACTIVE variants
# can be made, and the outlet's opening inputs (holidays from local yesterday to tomorrow: an entry lives 30 s, and is
# evaluated at read time, possibly just after midnight).
STATE = text("""
WITH tracked AS (
    SELECT DISTINCT r.variant_id AS id FROM recipe_lines r
    UNION
    SELECT pv.id FROM product_variants pv
    JOIN products p ON p.id = pv.product_id AND p.kind = 'COMBO'
    JOIN combo_items ci ON ci.combo_product_id = p.id
    WHERE EXISTS (SELECT 1 FROM recipe_lines c WHERE c.variant_id = ci.variant_id)
), sold AS MATERIALIZED (
    SELECT variant_id FROM variant_portions(:outlet, ARRAY(SELECT id FROM tracked)) WHERE portions < 1
)
SELECT o.timezone, o.is_open, o.status, o.deleted_at IS NOT NULL AS deleted,
       (SELECT coalesce(json_agg(json_build_array(t.weekday, t.opens_at, t.closes_at)), '[]'::json)
          FROM outlet_timings t WHERE t.outlet_id = o.id) AS timings,
       (SELECT coalesce(json_agg(h.day), '[]'::json) FROM outlet_holidays h
         WHERE h.outlet_id = o.id
           AND h.day BETWEEN (now() AT TIME ZONE o.timezone)::date - 1 AND (now() AT TIME ZONE o.timezone)::date + 1)
          AS holidays,
       (SELECT coalesce(json_agg(variant_id), '[]'::json) FROM sold) AS sold_variants,
       (SELECT coalesce(json_agg(x.product_id), '[]'::json) FROM (
            SELECT pv.product_id FROM product_variants pv
            WHERE pv.is_active
              AND pv.product_id IN (SELECT s.product_id FROM product_variants s
                                    WHERE s.id IN (SELECT variant_id FROM sold))
            GROUP BY pv.product_id
            HAVING bool_and(pv.id IN (SELECT variant_id FROM sold))
        ) x) AS sold_products
FROM outlets o
WHERE o.id = :outlet
""").bindparams(bindparam("outlet", type_=Uuid()))


def overlay_global_key(settings: Settings) -> str:
    return f"{settings.ENV.value}:menu:overlay:v:global"


def overlay_outlet_key(settings: Settings, outlet_id: uuid.UUID | str) -> str:
    return f"{settings.ENV.value}:menu:overlay:v:outlet:{outlet_id}"


# ---------------------------------------------------------------------------------------------- bumps (writers)
def request_bump(session: AsyncSession, outlet_id: uuid.UUID, reason: str) -> None:
    """Bump this outlet's overlay version AFTER this transaction commits (nothing on rollback). Idempotent per tx."""
    _pending(session).setdefault(str(outlet_id), reason)


def request_bump_all(session: AsyncSession, reason: str) -> None:
    """Bump the GLOBAL overlay version after commit (recipe / combo edits: every outlet, no crossing analysis)."""
    _pending(session).setdefault(GLOBAL, reason)


def _pending(session: AsyncSession) -> dict[str, str]:
    pending: dict[str, str] = session.info.setdefault(PENDING, {})

    async def run() -> None:
        bumps = session.info.pop(PENDING, {})
        bumper: OverlayBumper | None = session.info.get(BUMPER)
        if bumper is None:
            # a session not made by an AppContainer (a bare test / script factory): nothing can be bumped here
            OVERLAY_BUMP_FAILURES.labels(cause="no_bumper").inc(len(bumps))
            log.warning("menu_overlay.bump_unwired", bumps=len(bumps))
            return
        await bumper.bump(bumps)

    session_after_commit(session, "menu.overlay.bump", run)
    return pending


class OverlayBumper:
    """Applies recorded bumps after commit: INCR per outlet / global. Redis down: counted + logged (TTL bounds it)."""

    def __init__(self, redis: Redis, settings: Settings) -> None:
        self.redis = redis
        self.settings = settings
        self.before_bump: Callable[[], Awaitable[None]] | None = None  # tests: a deterministic hook point

    async def bump(self, bumps: Mapping[str, str]) -> None:
        if not bumps:
            return
        if self.before_bump is not None:
            await self.before_bump()
        try:
            async with self.redis.pipeline(transaction=False) as pipe:
                for target in sorted(bumps):
                    key = (
                        overlay_global_key(self.settings)
                        if target == GLOBAL
                        else overlay_outlet_key(self.settings, target)
                    )
                    pipe.incr(key)
                await pipe.execute()
        except RedisError as exc:
            OVERLAY_BUMP_FAILURES.labels(cause="redis").inc(len(bumps))
            log.error("menu_overlay.bump_failed", bumps=len(bumps), error=type(exc).__name__)
            return
        for target, reason in bumps.items():
            OVERLAY_BUMPS.labels(reason=reason, scope="global" if target == GLOBAL else "outlet").inc()
        log.info("menu_overlay.bumped", outlets=sorted(t for t in bumps if t != GLOBAL), all=GLOBAL in bumps)


# ---------------------------------------------------------------------------------------------- reads
@dataclass(frozen=True, slots=True)
class CachedOverlay:
    """What is stored: ids and opening inputs only."""

    timezone: str
    manual_open: bool
    active: bool
    timings: list[tuple[int, str, str]]
    holidays: list[str]
    sold_variants: list[str]
    sold_products: list[str]

    def state(self, now_utc: datetime | None = None) -> StockState:
        open_now = is_open_now(
            now_utc=now_utc or datetime.now(UTC),
            timezone=self.timezone,
            manual_open=self.manual_open,
            active=self.active,
            windows=[Window(int(d), time.fromisoformat(o), time.fromisoformat(c)) for d, o, c in self.timings],
            holidays=[date.fromisoformat(d) for d in self.holidays],
        )
        return StockState(open_now, frozenset(self.sold_variants), {p: False for p in self.sold_products})

    def dumps(self) -> bytes:
        return orjson.dumps(
            {
                "tz": self.timezone,
                "open": self.manual_open,
                "active": self.active,
                "timings": self.timings,
                "holidays": self.holidays,
                "sv": sorted(self.sold_variants),
                "sp": sorted(self.sold_products),
            }
        )

    @classmethod
    def loads(cls, raw: bytes | str) -> CachedOverlay:
        d = orjson.loads(raw)
        return cls(d["tz"], d["open"], d["active"], [tuple(t) for t in d["timings"]], d["holidays"], d["sv"], d["sp"])


async def compute(session: AsyncSession, outlet_id: uuid.UUID) -> CachedOverlay | None:
    """The overlay of EVERY stock-dependent variant at the outlet, fresh (one statement). None: no such outlet."""
    row = (await session.execute(STATE, {"outlet": outlet_id})).first()
    if row is None:
        return None
    return CachedOverlay(
        timezone=row.timezone,
        manual_open=bool(row.is_open),
        active=row.status == OutletStatus.ACTIVE and not row.deleted,
        timings=[(int(d), str(o), str(c)) for d, o, c in row.timings],
        holidays=[str(h) for h in row.holidays],
        sold_variants=[str(v) for v in row.sold_variants],
        sold_products=[str(p) for p in row.sold_products],
    )


class OverlayCache:
    """
    PATTERN:      Cache-aside with versioned keys (read-version-first) + single flight.
    WHY:          the fresh overlay costs one DB statement on every menu read (PERFORMANCE.md 8c-3b); the sold-out set
                  changes only when stock crosses a per-unit need, which writers detect and bump after commit.
    HOW TO EXTEND: anything new the cached state depends on needs a version in the key (or a bump on its write path);
                  `scripts/verify_menu_overlay.py` proves the invariant cached == fresh in production.
    USED BY:      catalog.router_customer (flag on), scripts/verify_menu_overlay.py.
    """

    def __init__(self, redis: Redis, settings: Settings) -> None:
        self.redis = redis
        self.settings = settings
        self.after_compute: Callable[[], Awaitable[None]] | None = None  # tests: a bump lands between compute and store
        self.last_result: str | None = None  # "hit" | "miss" | "discarded" | "error"

    def _keys(self, outlet_id: uuid.UUID) -> list[str]:
        s = self.settings
        return [
            overlay_global_key(s),
            overlay_outlet_key(s, outlet_id),
            global_version_key(s),
            outlet_version_key(s, outlet_id),
        ]

    async def entry_key(self, outlet_id: uuid.UUID) -> tuple[str, bytes | str | None]:
        """(the key under the CURRENT versions, its raw value or None). Raises RedisError."""
        key, raw = await self.redis.eval(
            _VERSIONED_GET, 4, *self._keys(outlet_id), f"{self.settings.ENV.value}:menu:overlay:{outlet_id}"
        )
        return (key.decode() if isinstance(key, bytes) else str(key)), raw

    async def state(self, session: AsyncSession, outlet_id: uuid.UUID) -> StockState | None:
        """The outlet's overlay state; None = Redis unavailable (the caller uses the 8c-3a fresh path)."""
        try:
            key, raw = await self.entry_key(outlet_id)  # STEP 1: the versions FIRST
            if raw is not None:
                return self._hit(raw)
            flight = SingleFlight(self.redis)
            token, raw = await flight.own_or_wait(key)
            if raw is not None:
                return self._hit(raw)
        except RedisError as exc:
            self._down(exc)
            return None
        try:
            fresh = await compute(session, outlet_id)  # STEP 2: compute (a bump may land meanwhile)
            if self.after_compute is not None:
                await self.after_compute()
        finally:
            if token is not None:
                await _quiet(flight.release(key, token))
        if fresh is None:
            return StockState(False, frozenset(), {})
        await self._store(key, outlet_id, fresh)  # STEP 3: store under the versions read in STEP 1
        return fresh.state()

    async def _store(self, key: str, outlet_id: uuid.UUID, fresh: CachedOverlay) -> None:
        try:
            # a bump since STEP 1 changed the versions: the computed state may predate the write that bumped them.
            # Storing it under the OLD key is harmless (unreachable: readers build the key from the new versions);
            # it is skipped anyway so no dead entry waits for its TTL.
            current, _ = await self.entry_key(outlet_id)
            if current != key:
                OVERLAY_CACHE_MISSES.labels(outcome="discarded").inc()
                self.last_result = "discarded"
                return
            await self.redis.set(key, fresh.dumps(), ex=self.settings.STOCK_OVERLAY_CACHE_TTL_S)
        except RedisError as exc:
            log.warning("menu_overlay.store_failed", error=type(exc).__name__)
            return
        OVERLAY_CACHE_MISSES.labels(outcome="stored").inc()
        self.last_result = "miss"

    def _hit(self, raw: bytes | str) -> StockState:
        OVERLAY_CACHE_HITS.inc()
        self.last_result = "hit"
        return CachedOverlay.loads(raw).state()

    def _down(self, exc: Exception) -> None:
        log.warning("menu_overlay.cache_unavailable", error=type(exc).__name__)
        OVERLAY_CACHE_MISSES.labels(outcome="redis_down").inc()
        self.last_result = "error"


async def _quiet(awaitable: Awaitable[Any]) -> None:
    try:
        await awaitable
    except RedisError as exc:
        log.warning("menu_overlay.release_failed", error=type(exc).__name__)
