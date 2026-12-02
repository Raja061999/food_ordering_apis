"""
PURPOSE:    The menu overlay drift check (Phase 8c-3b, ADR 0039): for every outlet with a cached overlay entry under the
            CURRENT versions, compare it with a fresh compute. A difference means a write changed "can make one"
            without bumping (a missed crossing, a lost bump after commit, a writer outside the choke point). Read-only:
            nothing is fixed (the entry expires within STOCK_OVERLAY_CACHE_TTL_S anyway); the gauge `overlay_drift`
            and the alert MenuOverlayDrift make it visible.
            Races: a write between reading the entry and the compute would look like drift. The versions are read
            again after the compute and an outlet whose versions moved is skipped (it was just bumped: not drift).
LAYER:      modules / catalog (ops)
DEPENDS ON: catalog.overlay_cache, outlets
USED BY:    scheduler job `menu.overlay_verify` (registry), scripts/verify_menu_overlay.py (run_manually: the same
            per-job advisory lock as the scheduler)
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field

from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.common.static_data.catalog import OutletStatus
from app.core.config import Settings
from app.core.logging import get_logger
from app.core.metrics import OVERLAY_DRIFT
from app.modules.catalog.overlay_cache import CachedOverlay, OverlayCache, compute
from app.modules.outlets.models import Outlet

log = get_logger()


@dataclass(slots=True)
class OverlayCheck:
    outlets: int = 0
    cached: int = 0
    skipped_moving: int = 0
    drift: list[str] = field(default_factory=list)  # outlet ids (never stock numbers)
    redis_down: bool = False


def _differs(a: CachedOverlay, b: CachedOverlay) -> bool:
    return (set(a.sold_variants), set(a.sold_products)) != (set(b.sold_variants), set(b.sold_products))


async def verify_overlays(factory: async_sessionmaker[AsyncSession], redis: Redis, settings: Settings) -> OverlayCheck:
    run = OverlayCheck()
    cache = OverlayCache(redis, settings)
    async with factory() as session:
        outlets = (
            await session.scalars(
                select(Outlet.id).where(Outlet.status == OutletStatus.ACTIVE, Outlet.deleted_at.is_(None))
            )
        ).all()
        run.outlets = len(outlets)
        for outlet_id in outlets:
            try:
                key, raw = await cache.entry_key(uuid.UUID(str(outlet_id)))
            except RedisError as exc:
                run.redis_down = True
                log.warning("menu_overlay.verify_redis_down", error=type(exc).__name__)
                break
            if raw is None:
                continue
            run.cached += 1
            now = await compute(session, outlet_id)
            await session.rollback()  # one short read transaction per outlet (a new snapshot each)
            again, _ = await cache.entry_key(outlet_id)
            if again != key:
                run.skipped_moving += 1
                continue
            if now is not None and _differs(CachedOverlay.loads(raw), now):
                run.drift.append(str(outlet_id))
    if not run.redis_down:
        OVERLAY_DRIFT.set(len(run.drift))
    if run.drift:
        log.error("menu_overlay.drift", outlets=run.drift[:20], count=len(run.drift))
    log.info("menu_overlay.verified", outlets=run.outlets, cached=run.cached, drift=len(run.drift))
    return run
