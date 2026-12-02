"""
PURPOSE:    The admin API surface (staff: admins, managers, cashiers, chefs, riders): a separate FastAPI app mounted
            at /api/v1/admin with its own OpenAPI schema and Swagger UI at /api/v1/admin/docs.
LAYER:      api
DEPENDS ON: core.config, core.middleware.errors, api.debug (dev only)
USED BY:    app.main.create_app (mount)
"""

from __future__ import annotations

from fastapi import FastAPI

from app.api import debug
from app.core.config import Settings
from app.core.middleware.errors import register_exception_handlers
from app.core.responses import JSONBytesResponse
from app.modules.admin_users.router import router as admin_users_router
from app.modules.auth.router_admin import router as auth_router
from app.modules.catalog.router_admin import overrides_router as catalog_overrides_router
from app.modules.catalog.router_admin import router as catalog_router
from app.modules.coupons.router_admin import router as coupons_router
from app.modules.delivery.router_admin import router as delivery_router
from app.modules.delivery.router_cash import router as rider_cash_router
from app.modules.delivery.router_pay import router as rider_pay_router
from app.modules.delivery.router_payouts import router as rider_payouts_router
from app.modules.delivery.router_rider import router as rider_router
from app.modules.flags.router_admin import router as flags_router
from app.modules.inventory.router_admin import outlet_router as inventory_outlet_router
from app.modules.inventory.router_admin import router as inventory_router
from app.modules.invoices.router_admin import router as invoices_router
from app.modules.kitchen.router_admin import router as kitchen_router
from app.modules.kitchen.router_admin import routing_router as kitchen_routing_router
from app.modules.media.router_admin import router as media_router
from app.modules.notifications.router_admin import router as notifications_router
from app.modules.orders.router_admin import router as outlet_orders_router
from app.modules.outlets.router_admin import router as outlets_router
from app.modules.payments.router_admin import router as payments_router
from app.modules.pos.router_admin import router as pos_router
from app.modules.purchasing.router_admin import outlet_router as purchasing_outlet_router
from app.modules.purchasing.router_admin import router as purchasing_router
from app.modules.rbac.router import router as rbac_router
from app.modules.wallet.router_admin import router as wallets_router

ADMIN_DESCRIPTION = """
Back-office API for outlets, catalogue, orders, POS, KOT/kitchen, inventory, delivery, payments, reports.

**Auth** (Phase 2): `Authorization: Bearer <access token>` with `aud="admin"`. Customer tokens are rejected.
Every endpoint states its required permission, e.g. ``Required permission: `order:assign_rider` ``.

**Envelope**: every response is `{ success, message, data, meta, errors }`; branch on `errors[].code`.
"""


def build_admin_app(settings: Settings) -> FastAPI:
    """Create the admin sub-app; dev-only debug routes are included only when DEBUG_ROUTES_ENABLED."""
    tags: list[dict[str, str]] = [
        {
            "name": "Admin - Auth",
            "description": "Staff login (+ optional 2FA), strict refresh rotation (any reuse revokes the family), "
            "logout, password reset/change, own sessions. RBAC arrives in Phase 2b.",
        },
        {"name": "Admin - Sessions", "description": "Force logout of staff users and customers."},
        {
            "name": "Admin - RBAC",
            "description": "Permission catalogue, roles, outlet-scoped role assignments, ALLOW/DENY overrides. "
            "No-escalation, last-SUPER_ADMIN protection, audited writes, cached checks.",
        },
        {"name": "Admin - Users", "description": "Staff accounts: create (invite by email), list, offboard."},
        {
            "name": "Admin - Outlets",
            "description": "Outlets (PostGIS location), open/close, weekly timings, holidays, delivery-zone polygons. "
            "Outlet-scoped: a manager of outlet A cannot touch outlet B.",
        },
        {
            "name": "Admin - Catalog",
            "description": "One global catalog: category tree (Composite), products, variants, combos, publish; "
            "per-outlet price/availability overrides (optimistic locking). Writes invalidate the customer cache.",
        },
        {
            "name": "Admin - Media",
            "description": "Uploads up to 200 MB: presigned S3 multipart (init, parallel part PUTs, resume, complete, "
            "abort), server-streamed fallback, media library, short-lived download URLs, ranged downloads.",
        },
        {
            "name": "Admin - Coupons",
            "description": "Coupons (percent in basis points / flat / free delivery / BOGO), scopes, customer "
            "allowlists, usage report. Outlet-scoped; global coupons need a global grant. Audited writes.",
        },
        {
            "name": "Admin - Feature flags",
            "description": "Registered flags: rollout (sha256 buckets), allow/deny/audience/outlet rules, kill switch "
            "(feature_flag:kill: ON only), unkill / revert (feature_flag:update), history, explain.",
        },
        {
            "name": "Admin - Outlet orders",
            "description": "7a: an outlet's order queue; accept / reject (auto-reject after ORDER_ACCEPT_TIMEOUT_S), "
            "hand moves PREPARING / READY / DELIVERED, staff cancel of an accepted order. State machine + audit.",
        },
        {
            "name": "Admin - POS",
            "description": "7c: cashier shifts, counter bills edited by undoable Commands (add / change / remove, "
            "discount, hold / resume, void, LIFO undo), send to the kitchen as a POS order (born CONFIRMED); 7c-2: "
            "split payment (cash with change, card, UPI, wallet with the customer's code), shift close, X / Z report.",
        },
        {
            "name": "Admin - Inventory",
            "description": "8a: ingredients (whole base units) and recipes (head office); an outlet's stock (on hand, "
            "held, available), FEFO / FIFO batches, the append-only stock ledger, reorder levels (StockLow events), "
            "manual adjustments. Orders hold ingredients when taken and consume them when cooking starts.",
        },
        {
            "name": "Admin - Purchasing",
            "description": "8b-1: suppliers and what they supply (head office); purchase orders priced per pack, "
            "requested then approved by someone else (four eyes); goods received against them (Idempotency-Key) as "
            "costed, dated batches; reorder suggestions.",
        },
        {
            "name": "Admin - Invoices",
            "description": "7c-2: GST tax invoices, gap-free numbers per outlet per financial year (April - March); "
            "issued when a counter sale is paid or an online order is delivered; never changed.",
        },
        {
            "name": "Admin - Kitchen",
            "description": "7a: KOTs per station (gap-free numbers per outlet per day), chef claim (SKIP LOCKED) "
            "/ start / done, void, reprint, priority; assign / revoke chef (undoable Commands); chefs, stations.",
        },
        {
            "name": "Admin - Notifications",
            "description": "10a-1: the notification pipeline (outbox -> Kafka -> one consumer group per channel: SMS, "
            "email, push, WhatsApp, in-app): a test message to yourself, and one delivery's log entry (state, "
            "outcome, masked destination). Codes and invite links are sent directly and never through Kafka.",
        },
    ]
    app = FastAPI(
        title="Food Ordering API - Admin",
        version=settings.APP_VERSION,
        description=ADMIN_DESCRIPTION,
        openapi_tags=tags,
        docs_url="/docs",
        redoc_url=None,
        openapi_url="/openapi.json",
        default_response_class=JSONBytesResponse,
    )
    register_exception_handlers(app)
    app.include_router(auth_router)
    app.include_router(rbac_router)
    app.include_router(admin_users_router)
    app.include_router(outlets_router)
    app.include_router(catalog_overrides_router)
    app.include_router(catalog_router)
    app.include_router(media_router)
    app.include_router(coupons_router)
    app.include_router(flags_router)
    app.include_router(payments_router)
    app.include_router(wallets_router)
    app.include_router(outlet_orders_router)  # 7a
    app.include_router(kitchen_router)
    app.include_router(kitchen_routing_router)
    app.include_router(delivery_router)
    app.include_router(rider_router)
    app.include_router(rider_cash_router)  # 9c-1
    app.include_router(rider_pay_router)  # 9c-2a
    app.include_router(rider_payouts_router)  # 9c-2b-1
    app.include_router(pos_router)  # 7c
    app.include_router(invoices_router)  # 7c-2
    app.include_router(inventory_router)  # 8a
    app.include_router(inventory_outlet_router)
    app.include_router(purchasing_router)  # 8b-1
    app.include_router(purchasing_outlet_router)
    app.include_router(notifications_router)  # 10a-1

    # RULE: Settings validation guarantees DEBUG_ROUTES_ENABLED is false in prod.
    if settings.DEBUG_ROUTES_ENABLED:
        tags.append(
            {
                "name": "Admin - Debug",
                "description": "Dev-only endpoints that exercise the DB profiler and error handling.",
            }
        )
        app.include_router(debug.router)
    return app
