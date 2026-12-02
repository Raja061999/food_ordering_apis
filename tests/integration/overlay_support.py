"""
Helpers for the menu stock-overlay cache tests (Phase 8c-3b, ADR 0039): the flag on for chosen outlets, the overlay
versions in Redis, the cached state vs a fresh compute, and the menu as a customer sees it.
"""

from __future__ import annotations

import uuid
from typing import Any

from app.common.static_data.feature_flags import FlagKey
from app.core.uow import UnitOfWork
from app.modules.catalog.overlay_cache import (
    CachedOverlay,
    OverlayCache,
    compute,
    overlay_global_key,
    overlay_outlet_key,
)
from tests.conftest import DbApp
from tests.integration.coupon_support import CUSTOMER

FLAGS = "/api/v1/admin/feature-flags"
KEY = FlagKey.STOCK_OVERLAY_CACHE.value


async def cache_on(app: DbApp, root: dict[str, str], *outlets: str) -> int:
    """The flag ON for exactly these outlets (enabled, 0 % rollout, an allowlist). -> the flag's version."""
    created = await app.client.post(FLAGS, headers=root, json={"key": KEY, "reason": "8c-3b canary"})
    assert created.status_code == 201, created.text
    resp = await app.client.patch(
        f"{FLAGS}/{KEY}",
        headers=root,
        json={
            "version": 1,
            "reason": "canary outlets",
            "enabled": True,
            "rules": [{"type": "allowlist", "subject_ids": list(outlets)}],
        },
    )
    assert resp.status_code == 200, resp.text
    version: int = resp.json()["data"]["version"]
    return version


async def kill(app: DbApp, root: dict[str, str]) -> None:
    resp = await app.client.post(f"{FLAGS}/{KEY}/kill", headers=root, json={"reason": "8c-3b kill switch test"})
    assert resp.status_code == 200, resp.text


def cache(app: DbApp) -> OverlayCache:
    return OverlayCache(app.container.redis, app.container.settings)


async def versions(app: DbApp, outlet: str) -> tuple[int, int]:
    """(global overlay version, this outlet's overlay version)."""
    redis, s = app.container.redis, app.container.settings
    g, o = await redis.get(overlay_global_key(s)), await redis.get(overlay_outlet_key(s, outlet))
    return int(g or 0), int(o or 0)


async def cached(app: DbApp, outlet: str) -> CachedOverlay | None:
    """The entry readers would be served NOW (under the current versions), or None."""
    _, raw = await cache(app).entry_key(uuid.UUID(outlet))
    return None if raw is None else CachedOverlay.loads(raw)


async def fresh(app: DbApp, outlet: str) -> CachedOverlay:
    async with UnitOfWork(app.container.session_factory) as uow:
        state = await compute(uow.session, uuid.UUID(outlet))
    assert state is not None
    return state


async def warm(app: DbApp, outlet: str) -> CachedOverlay:
    """Make sure an entry exists under the current versions (a reader's miss stores it). -> what is cached."""
    async with UnitOfWork(app.container.session_factory) as uow:
        await cache(app).state(uow.session, uuid.UUID(outlet))
    entry = await cached(app, outlet)
    assert entry is not None
    return entry


def same(a: CachedOverlay | None, b: CachedOverlay) -> bool:
    return a is not None and (set(a.sold_variants), set(a.sold_products)) == (
        set(b.sold_variants),
        set(b.sold_products),
    )


async def menu(app: DbApp, outlet: str) -> Any:
    resp = await app.client.get(f"{CUSTOMER}/outlets/{outlet}/products", params={"limit": 50})
    assert resp.status_code == 200, resp.text
    return resp


def reason_of(resp: Any, variant: str) -> str | None:
    for p in resp.json()["data"]["items"]:
        for v in p["variants"]:
            if v["id"] == variant:
                r: str | None = v["availability"]["reason"]
                return r
    raise AssertionError(f"variant {variant} not on the menu")
