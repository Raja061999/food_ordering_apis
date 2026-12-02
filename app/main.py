"""
PURPOSE:    Composition root: builds Settings once, configures logging, defines the lifespan that creates and
            disposes the AppContainer singletons, mounts the customer and admin surfaces, installs middleware.
LAYER:      app entrypoint
DEPENDS ON: core.*, api.*
USED BY:    uvicorn / gunicorn:  `uvicorn app.main:create_app --factory`

Why a factory (`--factory`) instead of a module-level `app = FastAPI()`: importing app.main has no side effects
(no env reads, no logging setup), and tests build isolated apps with their own Settings.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI

from app.api.admin_app import build_admin_app
from app.api.customer_app import build_customer_app
from app.api.dev_tools import register_dev_tools
from app.api.health import router as health_router
from app.api.metrics import register_metrics
from app.core.config import Settings
from app.core.container import AppContainer, RedisFactory
from app.core.logging import configure_logging, get_logger
from app.core.middleware import install_middleware
from app.core.middleware.errors import register_exception_handlers
from app.core.responses import JSONBytesResponse
from app.core.surfaces import Surface
from app.core.tracing import fastapi_telemetry, setup_tracing, shutdown_tracing
from app.live.hub import LiveHub
from app.modules.catalog.listeners import register_listeners
from app.modules.coupons.listeners import register_listeners as register_coupon_listeners
from app.modules.flags.service import FlagService
from app.modules.payments.webhooks import router as payment_webhooks_router
from app.modules.rbac.fingerprint import heal_on_startup

log = get_logger()


def create_app(settings: Settings | None = None, *, redis_factory: RedisFactory | None = None) -> FastAPI:
    """
    Build the root ASGI app.

    Params:
        settings:      pre-built Settings (tests); defaults to reading env/.env, and fails fast if invalid.
        redis_factory: override the Redis client (tests use fakeredis).
    Returns:
        Root FastAPI app with /health/* and the two mounted surfaces.
    """
    settings = settings or Settings()  # RULE: the ONE place Settings is constructed in the process.
    configure_logging(settings)
    tracer_provider = setup_tracing(settings)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[dict[str, Any]]:
        # PATTERN: Singleton (lifespan-scoped). Built once per worker, shared via lifespan state, which
        # Starlette shallow-copies into every request's scope["state"] (including mounted sub-apps).
        container = AppContainer.create(settings, redis_factory=redis_factory, tracer_provider=tracer_provider)
        register_listeners(container)  # Observer subscriptions (in-process EventBus)
        register_coupon_listeners(container)
        # Backstop for a migration run without scripts/seed_rbac.py: bump the permission cache if the catalogue or
        # schema revision changed (Redis-locked, bounded, never fails startup).
        await heal_on_startup(container.redis, settings, container.session_factory)
        # Feature flags: first snapshot load (bounded) + pub/sub / poll refresh in the background.
        container.flags = FlagService(settings, container.session_factory, container.redis)
        await container.flags.start()
        # 7b: live streams: ONE Redis pub/sub subscription per API process feeding its WebSockets (ADR 0030)
        if settings.LIVE_ENABLED:
            container.live = LiveHub(settings, container.redis)
            await container.live.start()
        log.info("app.startup", env=settings.ENV.value, version=settings.APP_VERSION)
        try:
            yield {"container": container}
        finally:
            # Graceful shutdown: uvicorn stops accepting, drains in-flight requests, then runs this.
            if container.live is not None:
                await container.live.stop()
            await container.flags.stop()
            await container.close()
            shutdown_tracing()  # flush buffered spans before the process exits
            log.info("app.shutdown")

    root = FastAPI(
        title="Food Ordering API",
        version=settings.APP_VERSION,
        lifespan=lifespan,
        # Root has no Swagger of its own; each surface publishes its own (/api/v1/{customer,admin}/docs).
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        default_response_class=JSONBytesResponse,
        # The root opens ONE server span per request (outside our middleware); mounted surfaces reuse it.
        telemetry=fastapi_telemetry(tracer_provider),
    )
    register_exception_handlers(root)
    root.include_router(health_router)
    register_metrics(root, settings)  # GET /metrics: hidden from Swagger, token/IP-protected (required in prod)
    register_dev_tools(root, settings)  # /debug/* only in dev/test with the mock notification provider
    root.include_router(payment_webhooks_router)  # 6a: /webhooks/payments/* (signed; 404 unless configured)
    root.mount(Surface.CUSTOMER.prefix, build_customer_app(settings))
    root.mount(Surface.ADMIN.prefix, build_admin_app(settings))
    install_middleware(root, settings)
    return root
