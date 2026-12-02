"""
PURPOSE:    The customer API surface: a separate FastAPI app mounted at /api/v1/customer with its own OpenAPI
            schema and Swagger UI at /api/v1/customer/docs.
LAYER:      api
DEPENDS ON: core.config, core.middleware.errors
USED BY:    app.main.create_app (mount)

Separate apps (not just routers with prefixes) give each surface its own Swagger, its own exception handlers
and, from Phase 2, its own JWT audience ("customer") and signing key, so a customer token cannot be replayed
on admin routes.
"""

from __future__ import annotations

from fastapi import FastAPI

from app.core.config import Settings
from app.core.middleware.cache_control import NoStoreMiddleware
from app.core.middleware.errors import register_exception_handlers
from app.core.responses import JSONBytesResponse
from app.modules.auth.router_customer import router as auth_router
from app.modules.cart.router import router as cart_router
from app.modules.catalog.router_customer import router as catalog_router
from app.modules.checkout.router import router as checkout_router
from app.modules.coupons.router_customer import router as coupons_router
from app.modules.customers.router import router as customers_router
from app.modules.flags.router_customer import router as flags_router
from app.modules.invoices.router_customer import router as invoices_router
from app.modules.media.router_customer import router as media_router
from app.modules.orders.router import router as orders_router
from app.modules.outlets.router_customer import router as outlets_router
from app.modules.payments.router_customer import router as payments_router
from app.modules.wallet.router_customer import router as wallet_router

CUSTOMER_DESCRIPTION = """
Customer-facing API: registration/login, catalogue, cart, checkout, orders, wallet, tickets.

**Auth** (Phase 2): `Authorization: Bearer <access token>` with `aud="customer"`. Admin tokens are rejected.

**Envelope**: every response is `{ success, message, data, meta, errors }`; branch on `errors[].code`.

**Headers**: send `X-Request-ID` to correlate; `Idempotency-Key` on checkout/payment (Phase 5).
"""

# Tags are added by each module as it lands (e.g. "Customer - Cart").
CUSTOMER_TAGS: list[dict[str, str]] = [
    {
        "name": "Customer - Auth",
        "description": "Registration (phone OTP), password and OTP login, refresh-token rotation with reuse "
        "detection, logout, password reset/change. Access tokens: 15 min; refresh: 30 days, single use.",
    },
    {"name": "Customer - Outlets", "description": "Nearby outlets and delivery serviceability (PostGIS)."},
    {
        "name": "Customer - Catalog",
        "description": "Outlet menu, product list (search, filters, keyset) and detail. Cached (Redis) with "
        "version-bump invalidation.",
    },
    {"name": "Customer - Uploads", "description": "Ticket attachments: presigned multipart or streamed upload."},
    {
        "name": "Customer - Coupons",
        "description": "Available coupons and code validation on a server-priced cart (uniform answers, throttled).",
    },
    {
        "name": "Customer - Feature flags",
        "description": "Client-visible flags by public alias (booleans only; login optional, X-Device-Id otherwise).",
    },
]


def build_customer_app(settings: Settings) -> FastAPI:
    """Create the customer sub-app. Its lifespan never runs (Starlette ignores mounted lifespans)."""
    app = FastAPI(
        title="Food Ordering API - Customer",
        version=settings.APP_VERSION,
        description=CUSTOMER_DESCRIPTION,
        openapi_tags=CUSTOMER_TAGS,
        docs_url="/docs",
        redoc_url=None,
        openapi_url="/openapi.json",
        default_response_class=JSONBytesResponse,
    )
    register_exception_handlers(app)
    app.include_router(auth_router)
    app.include_router(outlets_router)
    app.include_router(catalog_router)
    app.include_router(media_router)
    app.include_router(coupons_router)
    app.include_router(flags_router)
    app.include_router(customers_router)
    app.include_router(cart_router)
    app.include_router(checkout_router)
    app.include_router(orders_router)
    app.include_router(invoices_router)  # 7c-2
    app.include_router(payments_router)
    app.include_router(wallet_router)
    # personal data: never stored by a browser / proxy / CDN, error responses included
    app.add_middleware(
        NoStoreMiddleware, prefixes=("/cart", "/guest-cart", "/profile", "/addresses", "/checkout", "/orders")
    )
    return app
