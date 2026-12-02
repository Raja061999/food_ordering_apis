"""
PURPOSE:    Customer catalog endpoints under /api/v1/customer/outlets/{outlet_id}: product list (search, filters,
            sort, keyset), product detail, menu tree. All served through CachedProductRepository (Proxy).
LAYER:      modules / catalog (HTTP)
DEPENDS ON: modules.catalog.cache, modules.catalog.read_repository
USED BY:    app.api.customer_app

Public (browse without login). `X-Cache: HIT|MISS|BYPASS` tells which path served the response.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path, Query, Request, Response

from app.api.docs import describe
from app.common.static_data.catalog import PRODUCT_PAGE_MAX, ProductSort
from app.common.static_data.error_codes import ErrorCode as E
from app.common.static_data.feature_flags import Audience, FlagKey
from app.core.exceptions import NotFoundError
from app.core.middleware.errors import responses_for
from app.core.responses import Envelope, ok
from app.core.uow import UnitOfWork
from app.modules.auth.dependencies import get_request_uow
from app.modules.catalog.cache import CachedProductRepository
from app.modules.catalog.overlay_cache import OverlayCache
from app.modules.catalog.read_repository import ProductQuery, ProductReadRepository
from app.modules.catalog.schemas import CustomerProductPageOut
from app.modules.catalog.stock_overlay import overlay
from app.modules.flags.dependencies import flag_service
from app.modules.flags.evaluator import FlagContext

router = APIRouter(prefix="/outlets/{outlet_id}", tags=["Customer - Catalog"])
PUBLIC = (E.VALIDATION_ERROR, E.RATE_LIMITED, E.SERVICE_UNAVAILABLE)
CACHE_NOTE = (
    "**Cache:** Redis cache-aside (Proxy) with TTL jitter, single-flight rebuild and negative caching; admin writes "
    "invalidate by version bump. `X-Cache` response header: HIT / MISS / BYPASS (Redis down).\n\n"
    "**Stock (8c-3a):** availability from stock is NOT in the cached payload: it is applied fresh on every request "
    "(+1 statement, the same for any page size). Each variant / product carries `availability: {available, reason}` "
    "with reason MANUAL | OUT_OF_STOCK | OUTLET_CLOSED | null; `is_available` = manual AND stock. No stock numbers.\n\n"
    "**Reason precedence (fixed):** when several apply, `reason` is the FIRST of OUTLET_CLOSED (outside its hours, a "
    "holiday or switched closed), then MANUAL (the kitchen's switch, an outlet override, a combo component switched "
    "off), then OUT_OF_STOCK (the outlet cannot make one now). `available` is false whenever any applies. A closed "
    "outlet also stops checkout (422 CHECKOUT_BLOCKED with OUTLET_CLOSED listed first)."
)
Uow = Annotated[UnitOfWork, Depends(get_request_uow)]


async def get_reader(request: Request, uow: Annotated[UnitOfWork, Depends(get_request_uow)]) -> CachedProductRepository:
    """Proxy around the real repository; the DB session is only used on a miss."""
    container = request.state.container
    return CachedProductRepository(
        ProductReadRepository(uow.session, container.settings.media_public_base_url),
        container.redis,
        container.settings,
    )


Reader = Annotated[CachedProductRepository, Depends(get_reader)]


async def _overlay(request: Request, uow: UnitOfWork, response: Response, outlet_id: uuid.UUID, payload: Any) -> None:
    """
    Stock availability on the (cached, shared) payload. Flag `menu.stock_overlay_cache` OFF (default): the 8c-3a fresh
    per-page overlay, byte for byte (no extra header). ON for this outlet: the outlet's cached overlay state
    (catalog.overlay_cache; Redis down -> the fresh path) and an `X-Overlay` header (HIT / MISS / FRESH).
    """
    container = request.state.container
    ctx = FlagContext(audience=Audience.ANONYMOUS, outlet_id=str(outlet_id))
    if not flag_service(container).is_on(FlagKey.STOCK_OVERLAY_CACHE, ctx):
        await overlay(uow.session, outlet_id, payload)
        return
    cache = OverlayCache(container.redis, container.settings)
    state = await cache.state(uow.session, outlet_id)
    response.headers["X-Overlay"] = {"hit": "HIT", "miss": "MISS", "discarded": "MISS"}.get(
        cache.last_result or "", "FRESH"
    )
    await overlay(uow.session, outlet_id, payload, state=state)


def _x_cache(response: Response, reader: CachedProductRepository) -> dict[str, str]:
    header = {"X-Cache": {"hit": "HIT", "miss": "MISS"}.get(reader.last_result or "", "BYPASS")}
    response.headers.update(header)
    return header


@router.get(
    "/products",
    summary="Products at this outlet",
    description=describe(
        "Published products with this outlet's prices (override or catalog) and availability.\n\n"
        "- `q`: trigram search on the name (substring + fuzzy, e.g. `biriyani` finds Biryani)\n"
        "- `category_id`: the category AND its sub-categories\n"
        "- `veg`, `min_price` / `max_price` (paise, on the lowest variant price)\n"
        f"- `sort`: relevance (with `q`) | name | price_asc | price_desc | newest\n"
        f"- keyset pagination: pass `next_cursor` back as `cursor`; `limit` <= {PRODUCT_PAGE_MAX}",
        who="Anyone",
        notes="**Query cost:** 3 queries on a miss (outlet, page, variants), 0 on a hit; + 1 stock overlay.\n\n"
        + CACHE_NOTE,
    ),
    operation_id="customer_catalog_products",
    response_model=Envelope[CustomerProductPageOut],
    responses=responses_for(*PUBLIC, E.NOT_FOUND, E.BAD_REQUEST),
)
async def list_products(
    request: Request,
    outlet_id: uuid.UUID,
    response: Response,
    reader: Reader,
    uow: Uow,
    q: Annotated[str | None, Query(min_length=2, max_length=60)] = None,
    category_id: Annotated[uuid.UUID | None, Query()] = None,
    veg: Annotated[bool | None, Query()] = None,
    min_price: Annotated[int | None, Query(ge=0)] = None,
    max_price: Annotated[int | None, Query(ge=0)] = None,
    sort: Annotated[ProductSort, Query()] = ProductSort.NAME,
    cursor: Annotated[str | None, Query(max_length=512)] = None,
    limit: Annotated[int, Query(ge=1, le=PRODUCT_PAGE_MAX)] = 20,
) -> dict[str, Any]:
    """Outlet product list."""
    query = ProductQuery(
        q=q,
        category_id=category_id,
        veg=veg,
        min_price=min_price,
        max_price=max_price,
        sort=sort,
        cursor=cursor,
        limit=limit,
    )
    page = await reader.list_products(outlet_id, query)
    header = _x_cache(response, reader)
    if page is None:
        raise NotFoundError("Outlet not found", headers=header)
    await _overlay(request, uow, response, outlet_id, page)  # stock availability (ADR 0038 / 0039)
    return ok(page, meta={"next_cursor": page["next_cursor"]})


@router.get(
    "/products/{product_ref}",
    summary="Product detail at this outlet",
    description=describe(
        "By id or slug: description, allergens, nutrition, variants with this outlet's price and availability. "
        "Combos list their components, `components_total_paise` and `saving_paise`.",
        who="Anyone",
        notes="**Query cost:** 3-4 on a miss, 0 on a hit; + 1 stock overlay. Unknown products: negatively cached.\n\n"
        + CACHE_NOTE,
    ),
    operation_id="customer_catalog_product_detail",
    response_model=Envelope[dict[str, Any]],
    responses=responses_for(*PUBLIC, E.NOT_FOUND),
)
async def product_detail(
    request: Request,
    outlet_id: uuid.UUID,
    product_ref: Annotated[str, Path(min_length=1, max_length=140, description="Product id or slug")],
    response: Response,
    reader: Reader,
    uow: Uow,
) -> dict[str, Any]:
    """Product detail."""
    detail = await reader.product_detail(outlet_id, product_ref)
    header = _x_cache(response, reader)
    if detail is None:
        raise NotFoundError("Product not found", headers=header)
    await _overlay(request, uow, response, outlet_id, detail)
    return ok(detail)


@router.get(
    "/menu",
    summary="Menu tree at this outlet",
    description=describe(
        "Category tree (recursive CTE) with per-category `from_price_paise`, `is_available` and `product_count`, "
        "rolled up through the Composite. `include_products=true` adds the product leaves (max 500: narrow with "
        "`category_id`). Empty categories are omitted.\n\n"
        "**Category flags and stock:** a category's `is_available` IGNORES stock unless `include_products=true` (the "
        "tree alone carries no product ids to check): without products it reflects the manual switches only. With "
        "products it rolls up the products' overlaid availability.",
        who="Anyone",
        notes=f"**Query cost:** 3 on a miss, 0 on a hit; + 1 stock overlay with `include_products`.\n\n{CACHE_NOTE}",
    ),
    operation_id="customer_catalog_menu",
    response_model=Envelope[dict[str, Any]],
    responses=responses_for(*PUBLIC, E.NOT_FOUND),
)
async def menu(
    request: Request,
    outlet_id: uuid.UUID,
    response: Response,
    reader: Reader,
    uow: Uow,
    category_id: Annotated[uuid.UUID | None, Query()] = None,
    include_products: Annotated[bool, Query()] = False,
) -> dict[str, Any]:
    """Menu tree."""
    tree = await reader.menu(outlet_id, category_id, include_products)
    header = _x_cache(response, reader)
    if tree is None:
        raise NotFoundError("Outlet or category not found", headers=header)
    if include_products:  # without leaves the tree has no product ids: category flags stay manual-only (ADR 0038)
        await _overlay(request, uow, response, outlet_id, tree)
    return ok(tree)
