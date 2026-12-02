"""
PURPOSE:    Catalog admin endpoints under /api/v1/admin/catalog: categories, products, variants, combo items,
            publish / unpublish, and per-outlet overrides under /api/v1/admin/outlets/{outlet_id}/overrides.
LAYER:      modules / catalog (HTTP)
DEPENDS ON: modules.catalog.service, modules.rbac.dependencies
USED BY:    app.api.admin_app

RULE: the catalog is global (catalog:manage / catalog:publish are global grants); overrides are outlet-scoped
      (catalog:price_manage with outlet_param) so a manager of outlet A cannot change outlet B's prices.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request, status

from app.api.docs import describe
from app.common.static_data.catalog import ProductStatus
from app.common.static_data.error_codes import ErrorCode as E
from app.common.static_data.permissions_catalogue import Permission as Perm
from app.core.middleware.errors import responses_for
from app.core.responses import Envelope, ok
from app.core.uow import UnitOfWork
from app.modules.auth.dependencies import get_request_uow
from app.modules.catalog.schemas import (
    CategoryCreateRequest,
    CategoryOut,
    CategoryUpdateRequest,
    ComboItemIn,
    ComboItemsRequest,
    OverrideOut,
    OverrideRequest,
    ProductCreateRequest,
    ProductImageRequest,
    ProductOut,
    ProductPageOut,
    ProductUpdateRequest,
    VariantIn,
    VariantOut,
    VariantUpdateRequest,
)
from app.modules.catalog.service import CatalogService, ProductView
from app.modules.rbac.dependencies import AdminAccess, require_permissions

router = APIRouter(prefix="/catalog", tags=["Admin - Catalog"])
overrides_router = APIRouter(prefix="/outlets/{outlet_id}/overrides", tags=["Admin - Catalog"])

AUTH = (E.UNAUTHORIZED, E.TOKEN_INVALID, E.TOKEN_EXPIRED, E.TOKEN_REVOKED, E.WRONG_AUDIENCE)
READ = (*AUTH, E.PERMISSION_DENIED, E.RATE_LIMITED)
WRITE = (*READ, E.VALIDATION_ERROR, E.NOT_FOUND, E.SERVICE_UNAVAILABLE)
CATALOG_STAFF = "Catalog / head-office staff"
CACHE = "the customer catalog cache version is bumped after commit (global)."
Uow = Annotated[UnitOfWork, Depends(get_request_uow)]


def _service(request: Request, uow: UnitOfWork, access: AdminAccess) -> CatalogService:
    return CatalogService(uow, request.state.container, access.principal)


def _product_out(view: ProductView) -> dict[str, Any]:
    p = view.product
    return ProductOut(
        id=p.id,
        category_id=p.category_id,
        kind=p.kind,
        name=p.name,
        slug=p.slug,
        description=p.description,
        is_veg=p.is_veg,
        spice_level=p.spice_level,
        allergens=list(p.allergens),
        tags=list(p.tags),
        nutrition=p.nutrition,
        hsn_code=p.hsn_code,
        tax_class=p.tax_class,
        shelf_life_hours=p.shelf_life_hours,
        status=p.status,
        published_at=p.published_at,
        image_key=p.image_key,
        variants=[VariantOut.model_validate(v) for v in view.variants],
        combo_items=[ComboItemIn(variant_id=v, qty=q) for v, q in view.combo_items],
    ).model_dump(mode="json")


# ================================================================ categories
@router.get(
    "/categories",
    summary="Category tree",
    description=describe(
        "The whole tree (recursive CTE), inactive included.", who=CATALOG_STAFF, permission=Perm.CATALOG_READ
    ),
    operation_id="admin_catalog_categories_tree",
    response_model=Envelope[list[CategoryOut]],
    responses=responses_for(*READ),
)
@require_permissions(Perm.CATALOG_READ)
async def category_tree(request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """Category tree."""
    return ok(_json(await _service(request, uow, access).category_tree()))


def _json(tree: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [CategoryOut.model_validate(n).model_dump(mode="json") for n in tree]


@router.post(
    "/categories",
    status_code=status.HTTP_201_CREATED,
    summary="Create a category",
    description=describe(
        "Root category when `parent_id` is null.",
        who=CATALOG_STAFF,
        permission=Perm.CATALOG_MANAGE,
        rules="Depth <= 4 (422 CATEGORY_TOO_DEEP); slug unique (409); inherits the parent's active state.",
        side_effects=f"audit `category.create`; {CACHE}",
    ),
    operation_id="admin_catalog_categories_create",
    response_model=Envelope[list[CategoryOut]],
    responses=responses_for(*WRITE, E.CONFLICT, E.CATEGORY_TOO_DEEP),
)
@require_permissions(Perm.CATALOG_MANAGE)
async def create_category(
    body: CategoryCreateRequest, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Create category; returns the updated tree."""
    service = _service(request, uow, access)
    await service.create_category(**body.model_dump())
    return ok(_json(await service.category_tree()), message="Category created")


@router.patch(
    "/categories/{category_id}",
    summary="Update / move / (de)activate a category",
    description=describe(
        "Rename, reorder, move (`parent_id` or `move_to_root`) or (de)activate.",
        who=CATALOG_STAFF,
        permission=Perm.CATALOG_MANAGE,
        rules="Moving under itself or a descendant: 409 CATEGORY_CYCLE. Resulting depth > 4: 422 "
        "CATEGORY_TOO_DEEP. Deactivating cascades to the subtree; activating needs an active parent. Moves are "
        "serialized by an advisory lock.",
        side_effects=f"audit `category.update`; {CACHE}",
    ),
    operation_id="admin_catalog_categories_update",
    response_model=Envelope[list[CategoryOut]],
    responses=responses_for(*WRITE, E.CONFLICT, E.CATEGORY_CYCLE, E.CATEGORY_TOO_DEEP),
)
@require_permissions(Perm.CATALOG_MANAGE)
async def update_category(
    category_id: uuid.UUID, body: CategoryUpdateRequest, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Update category."""
    service = _service(request, uow, access)
    await service.update_category(category_id=category_id, changes=body.model_dump(exclude_unset=True))
    return ok(_json(await service.category_tree()), message="Category updated")


@router.delete(
    "/categories/{category_id}",
    summary="Delete an empty category",
    description=describe(
        "Hard delete.",
        who=CATALOG_STAFF,
        permission=Perm.CATALOG_MANAGE,
        rules="Only without sub-categories and products (409 CATEGORY_NOT_EMPTY).",
        side_effects=f"audit `category.delete`; {CACHE}",
    ),
    operation_id="admin_catalog_categories_delete",
    response_model=Envelope[None],
    responses=responses_for(*WRITE, E.CATEGORY_NOT_EMPTY),
)
@require_permissions(Perm.CATALOG_MANAGE)
async def delete_category(category_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """Delete category."""
    await _service(request, uow, access).delete_category(category_id=category_id)
    return ok(None, message="Category deleted")


# ================================================================ products
@router.get(
    "/products",
    summary="List products",
    description=describe(
        "Newest first, keyset (`before_id`), drafts included. **Query cost:** 2 queries.",
        who=CATALOG_STAFF,
        permission=Perm.CATALOG_READ,
    ),
    operation_id="admin_catalog_products_list",
    response_model=Envelope[ProductPageOut],
    responses=responses_for(*READ, E.VALIDATION_ERROR),
)
@require_permissions(Perm.CATALOG_READ)
async def list_products(
    request: Request,
    uow: Uow,
    access: AdminAccess,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    before_id: Annotated[uuid.UUID | None, Query()] = None,
    status_: Annotated[ProductStatus | None, Query(alias="status")] = None,
    category_id: Annotated[uuid.UUID | None, Query()] = None,
    q: Annotated[str | None, Query(min_length=2, max_length=60)] = None,
) -> dict[str, Any]:
    """List products."""
    views, next_id = await _service(request, uow, access).product_page(
        limit=limit, before_id=before_id, status=status_, category_id=category_id, q=q
    )
    return ok({"items": [_product_out(v) for v in views], "next_before_id": str(next_id) if next_id else None})


@router.post(
    "/products",
    status_code=status.HTTP_201_CREATED,
    summary="Create a product (DRAFT)",
    description=describe(
        "Creates a DRAFT product, optionally with variants. Publish it with `POST /catalog/products/{id}/publish`.",
        who=CATALOG_STAFF,
        permission=Perm.CATALOG_MANAGE,
        rules="Slug and SKUs unique (409); price <= MRP per variant; a COMBO has exactly one variant.",
        side_effects=f"audit `product.create`; {CACHE}",
    ),
    operation_id="admin_catalog_products_create",
    response_model=Envelope[ProductOut],
    responses=responses_for(*WRITE, E.CONFLICT),
)
@require_permissions(Perm.CATALOG_MANAGE)
async def create_product(body: ProductCreateRequest, request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """Create product."""
    service = _service(request, uow, access)
    product = await service.create_product(
        data=body.model_dump(exclude={"variants"}), variants=[v.model_dump() for v in body.variants]
    )
    return ok(_product_out(await service.product_view(product.id)), message="Product created")


@router.get(
    "/products/{product_id}",
    summary="Get a product",
    description=describe("Product with variants and combo items.", who=CATALOG_STAFF, permission=Perm.CATALOG_READ),
    operation_id="admin_catalog_products_get",
    response_model=Envelope[ProductOut],
    responses=responses_for(*READ, E.NOT_FOUND),
)
@require_permissions(Perm.CATALOG_READ)
async def get_product(product_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """Get product."""
    return ok(_product_out(await _service(request, uow, access).product_view(product_id)))


@router.patch(
    "/products/{product_id}",
    summary="Update a product",
    description=describe(
        "Partial update; `kind` and `slug` are fixed.",
        who=CATALOG_STAFF,
        permission=Perm.CATALOG_MANAGE,
        side_effects=f"audit `product.update`; {CACHE}",
    ),
    operation_id="admin_catalog_products_update",
    response_model=Envelope[ProductOut],
    responses=responses_for(*WRITE),
)
@require_permissions(Perm.CATALOG_MANAGE)
async def update_product(
    product_id: uuid.UUID, body: ProductUpdateRequest, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Update product."""
    service = _service(request, uow, access)
    await service.update_product(product_id=product_id, changes=body.model_dump(exclude_unset=True))
    return ok(_product_out(await service.product_view(product_id)), message="Product updated")


@router.delete(
    "/products/{product_id}",
    summary="Delete a product (soft)",
    description=describe(
        "Soft delete (also unpublishes).",
        who=CATALOG_STAFF,
        permission=Perm.CATALOG_MANAGE,
        side_effects=f"audit `product.delete`; {CACHE}",
    ),
    operation_id="admin_catalog_products_delete",
    response_model=Envelope[None],
    responses=responses_for(*WRITE),
)
@require_permissions(Perm.CATALOG_MANAGE)
async def delete_product(product_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """Delete product."""
    await _service(request, uow, access).delete_product(product_id=product_id)
    return ok(None, message="Product deleted")


@router.post(
    "/products/{product_id}/publish",
    summary="Publish a product",
    description=describe(
        "Makes the product visible at every ACTIVE outlet (unless an outlet override hides a variant).",
        who=CATALOG_STAFF,
        permission=Perm.CATALOG_PUBLISH,
        rules="Needs an active category and >= 1 active variant; a combo needs exactly one variant and >= 1 "
        "component of a published product (422 PRODUCT_NOT_PUBLISHABLE lists every problem). Idempotent.",
        side_effects=f"audit `product.publish`; {CACHE}",
    ),
    operation_id="admin_catalog_products_publish",
    response_model=Envelope[ProductOut],
    responses=responses_for(*WRITE, E.PRODUCT_NOT_PUBLISHABLE),
)
@require_permissions(Perm.CATALOG_PUBLISH)
async def publish_product(product_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """Publish."""
    service = _service(request, uow, access)
    await service.publish(product_id=product_id)
    return ok(_product_out(await service.product_view(product_id)), message="Product published")


@router.post(
    "/products/{product_id}/unpublish",
    summary="Unpublish a product",
    description=describe(
        "Back to DRAFT: hidden from customers immediately (cache version bump).",
        who=CATALOG_STAFF,
        permission=Perm.CATALOG_PUBLISH,
        side_effects=f"audit `product.unpublish`; {CACHE}",
    ),
    operation_id="admin_catalog_products_unpublish",
    response_model=Envelope[ProductOut],
    responses=responses_for(*WRITE),
)
@require_permissions(Perm.CATALOG_PUBLISH)
async def unpublish_product(product_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """Unpublish."""
    service = _service(request, uow, access)
    await service.unpublish(product_id=product_id)
    return ok(_product_out(await service.product_view(product_id)), message="Product unpublished")


# ================================================================ image
@router.put(
    "/products/{product_id}/image",
    summary="Set the product image",
    description=describe(
        "Uses a processed `product_image` upload (see `POST /uploads`) as the product's image. Its sanitized "
        "derivatives (main WebP + 800/200 px thumbnails, EXIF/GPS stripped) are copied server-side into the public "
        "(CDN) bucket under an immutable prefix; customers get `image_url` and `thumbnails`. The original upload is "
        "never published.",
        who=CATALOG_STAFF,
        permission=Perm.CATALOG_MANAGE,
        rules="Upload must be category product_image and READY (scanned + derivatives built): 409 UPLOAD_NOT_READY "
        "while UPLOADED/PROCESSING or after REJECTED/FAILED. Every public copy of the previous image (main + "
        "thumbnails) is deleted after commit.",
        side_effects=f"audit `product.image.set`; {CACHE}",
    ),
    operation_id="admin_catalog_products_image_set",
    response_model=Envelope[ProductOut],
    responses=responses_for(*WRITE, E.UPLOAD_NOT_READY, E.STORAGE_UNAVAILABLE),
)
@require_permissions(Perm.CATALOG_MANAGE)
async def set_product_image(
    product_id: uuid.UUID, body: ProductImageRequest, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Set image."""
    service = _service(request, uow, access)
    await service.set_image(product_id=product_id, upload_id=body.upload_id)
    return ok(_product_out(await service.product_view(product_id)), message="Image set")


@router.delete(
    "/products/{product_id}/image",
    summary="Remove the product image",
    description=describe(
        "Clears the image; the public object is deleted after commit.",
        who=CATALOG_STAFF,
        permission=Perm.CATALOG_MANAGE,
        side_effects=f"audit `product.image.remove`; {CACHE}",
    ),
    operation_id="admin_catalog_products_image_remove",
    response_model=Envelope[ProductOut],
    responses=responses_for(*WRITE),
)
@require_permissions(Perm.CATALOG_MANAGE)
async def remove_product_image(
    product_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Remove image."""
    service = _service(request, uow, access)
    await service.remove_image(product_id=product_id)
    return ok(_product_out(await service.product_view(product_id)), message="Image removed")


# ================================================================ variants & combos
@router.post(
    "/products/{product_id}/variants",
    status_code=status.HTTP_201_CREATED,
    summary="Add a variant",
    description=describe(
        "Adds a size/pack.",
        who=CATALOG_STAFF,
        permission=Perm.CATALOG_MANAGE,
        rules="SKU unique (409); price <= MRP; a combo keeps exactly one variant.",
        side_effects=f"audit `variant.create`; {CACHE}",
    ),
    operation_id="admin_catalog_variants_create",
    response_model=Envelope[ProductOut],
    responses=responses_for(*WRITE, E.CONFLICT),
)
@require_permissions(Perm.CATALOG_MANAGE)
async def add_variant(
    product_id: uuid.UUID, body: VariantIn, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Add variant."""
    service = _service(request, uow, access)
    await service.add_variant(product_id=product_id, data=body.model_dump())
    return ok(_product_out(await service.product_view(product_id)), message="Variant added")


@router.patch(
    "/products/{product_id}/variants/{variant_id}",
    summary="Update a variant",
    description=describe(
        "Partial update (deactivate with `is_active=false`; variants are never hard-deleted so order history "
        "keeps its SKU).",
        who=CATALOG_STAFF,
        permission=Perm.CATALOG_MANAGE,
        rules="Merged price must stay <= MRP.",
        side_effects=f"audit `variant.update`; {CACHE}",
    ),
    operation_id="admin_catalog_variants_update",
    response_model=Envelope[ProductOut],
    responses=responses_for(*WRITE),
)
@require_permissions(Perm.CATALOG_MANAGE)
async def update_variant(
    product_id: uuid.UUID,
    variant_id: uuid.UUID,
    body: VariantUpdateRequest,
    request: Request,
    uow: Uow,
    access: AdminAccess,
) -> dict[str, Any]:
    """Update variant."""
    service = _service(request, uow, access)
    await service.update_variant(
        product_id=product_id, variant_id=variant_id, changes=body.model_dump(exclude_unset=True)
    )
    return ok(_product_out(await service.product_view(product_id)), message="Variant updated")


@router.put(
    "/products/{product_id}/combo-items",
    summary="Set a combo's components",
    description=describe(
        "Replaces the component list. The combo keeps its own price; the components' total is shown to "
        "customers only as the saving.",
        who=CATALOG_STAFF,
        permission=Perm.CATALOG_MANAGE,
        rules="Only for COMBO products; components are variants of SIMPLE products, each once (use `qty`).",
        side_effects=f"audit `combo.items.replace`; {CACHE}",
    ),
    operation_id="admin_catalog_combo_items_set",
    response_model=Envelope[ProductOut],
    responses=responses_for(*WRITE),
)
@require_permissions(Perm.CATALOG_MANAGE)
async def set_combo_items(
    product_id: uuid.UUID, body: ComboItemsRequest, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Set combo items."""
    service = _service(request, uow, access)
    await service.set_combo_items(product_id=product_id, items=[(i.variant_id, i.qty) for i in body.items])
    return ok(_product_out(await service.product_view(product_id)), message="Combo updated")


# ================================================================ outlet overrides
SCOPED = "Outlet managers (catalog:price_manage for this outlet) and head office"


@overrides_router.get(
    "",
    summary="List an outlet's overrides",
    description=describe(
        "Price / availability overrides at this outlet.",
        who=SCOPED,
        permission=Perm.CATALOG_PRICE_MANAGE,
        scope="outlet",
    ),
    operation_id="admin_outlet_overrides_list",
    response_model=Envelope[list[OverrideOut]],
    responses=responses_for(*READ, E.NOT_FOUND),
)
@require_permissions(Perm.CATALOG_PRICE_MANAGE, outlet_param="outlet_id")
async def list_overrides(outlet_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """List overrides."""
    rows = await _service(request, uow, access).list_overrides(outlet_id)
    return ok(
        [
            OverrideOut(
                variant_id=v.id,
                sku=v.sku,
                product_name=p.name,
                label=v.label,
                catalog_price_paise=v.price_paise,
                price_paise=o.price_paise,
                effective_price_paise=o.price_paise or v.price_paise,
                is_available=o.is_available,
                version=o.version,
            ).model_dump(mode="json")
            for o, v, p in rows
        ]
    )


@overrides_router.put(
    "/{variant_id}",
    summary="Set a variant's price / availability at this outlet",
    description=describe(
        "Upsert. `price_paise=null` uses the catalog price; `is_available=false` marks it sold out here.",
        who=SCOPED,
        permission=Perm.CATALOG_PRICE_MANAGE,
        scope="outlet",
        rules="Price <= the variant's MRP. Optimistic locking on `version`: send the version you read for strict "
        "checking (409 STALE_VERSION if it changed); omit it for last-write-wins with automatic retry.",
        side_effects="audit `outlet_override.set`; this outlet's catalog cache version is bumped after commit.",
    ),
    operation_id="admin_outlet_overrides_set",
    response_model=Envelope[OverrideOut],
    responses=responses_for(*WRITE, E.STALE_VERSION),
)
@require_permissions(Perm.CATALOG_PRICE_MANAGE, outlet_param="outlet_id")
async def set_override(
    outlet_id: uuid.UUID,
    variant_id: uuid.UUID,
    body: OverrideRequest,
    request: Request,
    uow: Uow,
    access: AdminAccess,
) -> dict[str, Any]:
    """Set override."""
    service = _service(request, uow, access)
    await service.set_override(
        outlet_id=outlet_id,
        variant_id=variant_id,
        price_paise=body.price_paise,
        is_available=body.is_available,
        expected_version=body.version,
    )
    rows = await service.list_overrides(outlet_id)
    o, v, p = next(r for r in rows if r[1].id == variant_id)
    return ok(
        OverrideOut(
            variant_id=v.id,
            sku=v.sku,
            product_name=p.name,
            label=v.label,
            catalog_price_paise=v.price_paise,
            price_paise=o.price_paise,
            effective_price_paise=o.price_paise or v.price_paise,
            is_available=o.is_available,
            version=o.version,
        ).model_dump(mode="json"),
        message="Override saved",
    )


@overrides_router.delete(
    "/{variant_id}",
    summary="Remove an override",
    description=describe(
        "Back to the catalog price and available.",
        who=SCOPED,
        permission=Perm.CATALOG_PRICE_MANAGE,
        scope="outlet",
        side_effects="audit `outlet_override.delete`; outlet catalog cache version bump.",
    ),
    operation_id="admin_outlet_overrides_delete",
    response_model=Envelope[None],
    responses=responses_for(*WRITE),
)
@require_permissions(Perm.CATALOG_PRICE_MANAGE, outlet_param="outlet_id")
async def delete_override(
    outlet_id: uuid.UUID, variant_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Delete override."""
    await _service(request, uow, access).delete_override(outlet_id=outlet_id, variant_id=variant_id)
    return ok(None, message="Override removed")
