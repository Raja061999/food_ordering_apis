"""
PURPOSE:    AppContainer: the process-wide singletons (settings, DB engine + session factory, DB profiler,
            Redis client), created ONCE in the FastAPI lifespan and disposed on shutdown.
LAYER:      core / composition root
DEPENDS ON: core.config, core.db, core.db_profiler, core.redis
USED BY:    app.main lifespan (create/close), middleware via scope["state"]["container"],
            routers/dependencies via request.state.container
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from opentelemetry.sdk.trace import TracerProvider
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.common.events.bus import EventBus
from app.core.config import Settings
from app.core.db import build_engine, build_session_factory
from app.core.db_profiler import DbProfiler
from app.core.logging import get_logger
from app.core.redis import build_redis
from app.core.security.jwt import TokenService
from app.core.security.passwords import PasswordService
from app.core.storage import S3StorageProvider, StorageProvider
from app.core.tracing import instrument_engine

log = get_logger()

RedisFactory = Callable[[Settings], Redis]


@dataclass(slots=True)
class AppContainer:
    """
    PATTERN: Singleton (lifespan-scoped). Exactly one instance per process, built by `AppContainer.create()`
        inside the FastAPI lifespan, exposed through lifespan state (`request.state.container`).

    WHY: Engines and Redis pools are expensive, own sockets, and must be closed cleanly. Building them once
        gives one pool per process. We deliberately do NOT use a module-level global (`engine = create_engine(...)`
        at import time) or a metaclass singleton here because:
          1. Import-time side effects: importing a module would open connections/read env, which breaks
             tooling (alembic, mypy plugins, CLI scripts) and makes import order matter.
          2. Lifecycle: a global has no "shutdown". The lifespan gives a clear create -> use -> dispose.
          3. Testability: each test builds its own container (SQLite + fakeredis) with no monkeypatching
             and no state leaking between tests. A metaclass singleton would survive across tests.
          4. Multi-worker correctness: under Gunicorn each forked worker runs its own lifespan, so pools are
             never shared across fork (sharing asyncpg/redis sockets across fork corrupts them).
        The classic thread-safe metaclass Singleton is shown in examples/patterns/01_singleton.py.

    HOW TO EXTEND: add a field + build it in `create()` + release it in `close()` (reverse order).
        Phase 2a added the JWT TokenService (key rings) and the Argon2id PasswordService.
        Phase 3a added the in-process EventBus (Observer); module listeners subscribe in the lifespan.
        Phase 3b added the object-storage Adapter (S3StorageProvider; its client opens lazily on first use).
        Phase 3c-2 added `flags` (FlagService: in-process flag snapshot + background refresh).

    USED BY: app.main.lifespan, core.middleware.rate_limit, api.health, core.db.get_session.
    """

    settings: Settings
    engine: AsyncEngine
    session_factory: async_sessionmaker[AsyncSession]
    redis: Redis
    db_profiler: DbProfiler
    tokens: TokenService
    passwords: PasswordService
    events: EventBus
    storage: StorageProvider
    # Feature flags (modules.flags.FlagService): attached by the API lifespan / worker runner after `create()`
    # because it starts background tasks; typed loosely so core does not import a feature module.
    # Read it through modules.flags.dependencies.flag_service().
    flags: Any = None
    # PaymentGateway (modules.payments, 5b-2): ONE guarded gateway per process, built lazily on first use by
    # modules.payments.dependencies.payment_gateway() (same "core never imports a feature module" rule as flags).
    payment_gateway: Any = None
    # PayoutBank (modules.delivery.bank, 9c-2b-2): ONE guarded bank per process, built lazily by
    # modules.delivery.bank.payout_bank() (same rule).
    payout_bank: Any = None
    # Notification providers (modules.notifications.providers, 10a-1): ONE guarded provider per channel per process
    # (bulkhead + breaker), built lazily by notification_providers() (same rule).
    notification_providers: Any = None
    # Live streams (app.live.LiveHub, 7b): this API process's Redis pub/sub subscription + its sockets; attached by
    # the API lifespan (workers have none). Same "core never imports a feature module" rule.
    live: Any = None

    @classmethod
    def create(
        cls,
        settings: Settings,
        *,
        redis_factory: RedisFactory | None = None,
        tracer_provider: TracerProvider | None = None,
    ) -> AppContainer:
        """
        Build every singleton. Pure construction: no network I/O, so startup does not fail when a
        dependency is briefly down (readiness reports that instead of crash-looping the pod).

        Params:
            settings:      the already-validated Settings instance.
            redis_factory: override for tests (e.g. fakeredis); defaults to core.redis.build_redis.
            tracer_provider: when tracing is on, every SQL statement on the engine becomes a child span.
        """
        engine = build_engine(settings)
        profiler = DbProfiler(settings)
        # RULE: listeners are registered ONCE, on the engine, here; never per request or per session.
        profiler.attach(engine.sync_engine)
        instrument_engine(engine, tracer_provider)
        redis = (redis_factory or build_redis)(settings)
        # SAFETY: loads both JWT key rings; a missing/invalid active key aborts startup (fail fast).
        tokens = TokenService(settings)
        log.info("container.created", db_dialect=engine.dialect.name)
        return cls(
            settings=settings,
            engine=engine,
            # 8c-3b: every session of this process carries the menu-overlay bumper, so stock writers holding only a
            # session can bump after commit (core.uow session hooks; catalog.overlay_cache)
            session_factory=build_session_factory(engine, info={OVERLAY_BUMPER: _overlay_bumper(redis, settings)}),
            redis=redis,
            db_profiler=profiler,
            tokens=tokens,
            passwords=PasswordService(settings),
            events=EventBus(),
            storage=S3StorageProvider(settings),
        )

    async def close(self) -> None:
        """Release resources in reverse creation order. Safe to call once at shutdown."""
        gateway_close = getattr(self.payment_gateway, "aclose", None)  # lazily built (modules.payments)
        if gateway_close is not None:
            await gateway_close()
        bank_close = getattr(self.payout_bank, "aclose", None)  # lazily built (modules.delivery.bank)
        if bank_close is not None:
            await bank_close()
        notify_close = getattr(self.notification_providers, "aclose", None)  # lazily built (modules.notifications)
        if notify_close is not None:
            await notify_close()
        await self.storage.close()
        await self.redis.aclose()
        self.db_profiler.detach(self.engine.sync_engine)
        await self.engine.dispose()
        log.info("container.closed")


OVERLAY_BUMPER = "overlay_bumper"  # = catalog.overlay_cache.BUMPER (core must not import modules at load time)


def _overlay_bumper(redis: Redis, settings: Settings) -> Any:
    from app.modules.catalog.overlay_cache import OverlayBumper  # noqa: PLC0415 - layering: core imports modules lazily

    return OverlayBumper(redis, settings)
