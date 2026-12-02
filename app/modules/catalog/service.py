"""
PURPOSE:    Catalog admin use cases: category tree (create / move / activate / delete), products, variants, combo
            items, publish / unpublish, per-outlet overrides. Every write is audited and invalidates the customer
            catalog cache after commit.
LAYER:      modules / catalog (application service)
DEPENDS ON: modules.catalog.repository, modules.audit (@audit_log), common.retry (@retry_on_conflict),
            core.locks (advisory lock), common.events (EventBus)
USED BY:    modules.catalog.router_admin

RULES:
  - Tree: no cycles, depth <= CATEGORY_MAX_DEPTH. Checked with recursive CTEs while holding a transaction-scoped
    advisory lock, so two concurrent moves (A under B, B under A) cannot both pass their check.
  - Tree: an active category always has an active parent. Deactivating cascades to the subtree; activating
    requires an active parent.
  - Publish: >= 1 active variant, active category; a COMBO needs exactly one active variant (its own price,
    decision 5) and >= 1 component, all variants of SIMPLE products.
  - Overrides: override price <= the variant's MRP. Concurrent writers are serialized by the `version` column
    (optimistic lock): without a client version, @retry_on_conflict re-reads and re-applies; with one, a mismatch
    is 409 STALE_VERSION (the client's view is stale, so no silent retry).
"""

from __future__ import annotations

import re
import unicodedata
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.common.base.service import BaseService
from app.common.retry import retry_on_conflict
from app.common.static_data.catalog import CATEGORY_MAX_DEPTH, ProductKind, ProductStatus
from app.common.static_data.error_codes import ErrorCode
from app.common.static_data.upload_rules import (
    PUBLIC_IMAGE_FILES,
    UploadCategory,
    public_image_prefix,
    public_prefix_of,
)
from app.core.container import AppContainer
from app.core.exceptions import AppError, ConflictError, InvalidInputError, NotFoundError, StaleVersionError
from app.core.locks import AdvisoryNamespace, advisory_xact_lock
from app.core.surfaces import Surface
from app.core.uow import UnitOfWork
from app.modules.audit.decorator import audit_log
from app.modules.auth.principal import Principal
from app.modules.catalog.events import CatalogChanged
from app.modules.catalog.models import Category, ComboItem, OutletVariantOverride, Product, ProductVariant
from app.modules.catalog.repository import CategoryRepository, OverrideRepository, ProductRepository
from app.modules.media.repository import FileUploadRepository
from app.modules.media.states import UploadNotReadyError, state_of
from app.modules.outlets.repository import OutletRepository


class CategoryCycleError(ConflictError):
    code = ErrorCode.CATEGORY_CYCLE


class CategoryTooDeepError(AppError):
    code = ErrorCode.CATEGORY_TOO_DEEP


class CategoryNotEmptyError(ConflictError):
    code = ErrorCode.CATEGORY_NOT_EMPTY


class ProductNotPublishableError(AppError):
    code = ErrorCode.PRODUCT_NOT_PUBLISHABLE


def slugify(text: str) -> str:
    """'Chicken Dum Biryani (Large)' -> 'chicken-dum-biryani-large'."""
    ascii_text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", ascii_text.lower()).strip("-")[:100] or "item"


@dataclass(frozen=True, slots=True)
class ProductView:
    """A product with its variants and combo items (admin)."""

    product: Product
    variants: list[ProductVariant]
    combo_items: list[tuple[uuid.UUID, int]]


_PRODUCT_FIELDS = (
    "category_id",
    "name",
    "description",
    "is_veg",
    "spice_level",
    "allergens",
    "tags",
    "nutrition",
    "hsn_code",
    "tax_class",
    "shelf_life_hours",
)
_VARIANT_FIELDS = ("label", "weight_grams", "price_paise", "mrp_paise", "cost_paise", "sort_order", "is_active")


class CatalogService(BaseService):
    """Catalog admin use cases for one actor."""

    def __init__(self, uow: UnitOfWork, container: AppContainer, actor: Principal) -> None:
        super().__init__(uow)
        self.container = container
        self.actor = actor

    @property
    def categories(self) -> CategoryRepository:
        return self.uow.repo(CategoryRepository)

    @property
    def products(self) -> ProductRepository:
        return self.uow.repo(ProductRepository)

    @property
    def overrides(self) -> OverrideRepository:
        return self.uow.repo(OverrideRepository)

    # ============================================================ categories
    async def category_tree(self) -> list[dict[str, Any]]:
        """Nested tree (recursive CTE), inactive included."""
        nodes: dict[uuid.UUID, dict[str, Any]] = {}
        roots: list[dict[str, Any]] = []
        for r in await self.categories.tree():
            node = {
                "id": r.id,
                "parent_id": r.parent_id,
                "name": r.name,
                "slug": r.slug,
                "description": r.description,
                "sort_order": r.sort_order,
                "is_active": r.is_active,
                "depth": r.depth,
                "children": [],
            }
            nodes[r.id] = node
            (nodes[r.parent_id]["children"] if r.parent_id in nodes else roots).append(node)
        return roots

    @audit_log("category.create", entity="category", entity_arg=None, snapshot="_snapshot_category")
    async def create_category(
        self, *, name: str, slug: str | None, parent_id: uuid.UUID | None, description: str, sort_order: int
    ) -> Category:
        await self._lock_tree()
        if parent_id is not None:
            parent = await self.categories.get(parent_id)
            if parent is None:
                raise NotFoundError("Parent category not found")
            if await self.categories.depth(parent_id) + 1 > CATEGORY_MAX_DEPTH:
                raise CategoryTooDeepError(f"Maximum category depth is {CATEGORY_MAX_DEPTH}.")
            is_active = parent.is_active
        else:
            is_active = True
        category = Category(
            name=name,
            slug=slug or slugify(name),
            parent_id=parent_id,
            description=description,
            sort_order=sort_order,
            is_active=is_active,
            created_by=self.actor.subject_id,
        )
        await self._flush_unique(category, "A category with this slug already exists.")
        self._changed(None, "category.create")
        return category

    @audit_log("category.update", entity="category", entity_arg="category_id", snapshot="_snapshot_category")
    async def update_category(self, *, category_id: uuid.UUID, changes: dict[str, Any]) -> Category:
        """Rename / reorder / move (cycle + depth checked) / activate (cascade)."""
        await self._lock_tree()
        category = await self.categories.get(category_id, for_update=True)
        if category is None:
            raise NotFoundError("Category not found")
        move_to_root = changes.pop("move_to_root", False)
        new_parent = changes.pop("parent_id", None)
        if move_to_root or (new_parent is not None and new_parent != category.parent_id):
            await self._move(category, None if move_to_root else new_parent)
        for key in ("name", "description", "sort_order"):
            if changes.get(key) is not None:
                setattr(category, key, changes[key])
        if changes.get("is_active") is not None and changes["is_active"] != category.is_active:
            await self._set_active(category, bool(changes["is_active"]))
        category.updated_by = self.actor.subject_id
        await self.uow.session.flush()
        self._changed(None, "category.update")
        return category

    async def _move(self, category: Category, new_parent_id: uuid.UUID | None) -> None:
        subtree = await self.categories.subtree(category.id)
        height = max(d for _, d in subtree)
        if new_parent_id is None:
            parent_depth = 0
        else:
            if new_parent_id in {cid for cid, _ in subtree}:
                raise CategoryCycleError()
            parent = await self.categories.get(new_parent_id)
            if parent is None:
                raise NotFoundError("Parent category not found")
            if category.is_active and not parent.is_active:
                raise ConflictError("Cannot move an active category under an inactive one.")
            parent_depth = await self.categories.depth(new_parent_id)
        if parent_depth + height > CATEGORY_MAX_DEPTH:
            raise CategoryTooDeepError(
                f"Moving here makes the tree {parent_depth + height} levels deep (max {CATEGORY_MAX_DEPTH})."
            )
        category.parent_id = new_parent_id

    async def _set_active(self, category: Category, active: bool) -> None:
        if active and category.parent_id is not None:
            parent = await self.categories.get(category.parent_id)
            if parent is not None and not parent.is_active:
                raise ConflictError("Activate the parent category first.")
        ids = [category.id] if active else [cid for cid, _ in await self.categories.subtree(category.id)]
        await self.categories.set_active(ids, active)

    @audit_log("category.delete", entity="category", entity_arg="category_id", snapshot="_snapshot_category")
    async def delete_category(self, *, category_id: uuid.UUID) -> None:
        await self._lock_tree()
        category = await self.categories.get(category_id, for_update=True)
        if category is None:
            raise NotFoundError("Category not found")
        if await self.categories.has_children(category_id) or await self.categories.has_products(category_id):
            raise CategoryNotEmptyError()
        await self.uow.session.delete(category)
        await self.uow.session.flush()
        self._changed(None, "category.delete")

    async def _lock_tree(self) -> None:
        """SAFETY: serialize tree mutations (cycle/depth checks read the tree, then write it)."""
        await advisory_xact_lock(self.uow.session, AdvisoryNamespace.CATALOG_CATEGORY_TREE, "categories")

    # ============================================================ products
    async def product_view(self, product_id: uuid.UUID) -> ProductView:
        product = await self.products.get(product_id)
        if product is None:
            raise NotFoundError("Product not found")
        items = [(i.variant_id, i.qty) for i in await self.products.combo_items(product_id)]
        return ProductView(product, list(await self.products.variants(product_id)), items)

    async def product_page(self, **filters: Any) -> tuple[list[ProductView], uuid.UUID | None]:
        """Admin list: 2 queries (products, their variants)."""
        limit = max(1, min(int(filters["limit"]), 100))
        products = list(await self.products.admin_page(**filters))
        variants = await self.products.variants_for([p.id for p in products])
        views = [ProductView(p, variants[p.id], []) for p in products]
        return views, (products[-1].id if len(products) == limit else None)

    @audit_log("product.create", entity="product", entity_arg=None, snapshot="_snapshot_product")
    async def create_product(self, *, data: dict[str, Any], variants: list[dict[str, Any]]) -> Product:
        await self._category_or_404(data["category_id"])
        if data["kind"] == ProductKind.COMBO and len(variants) > 1:
            raise InvalidInputError("A combo has exactly one variant (its own price).")
        product = Product(
            **{k: data[k] for k in _PRODUCT_FIELDS},
            kind=data["kind"],
            slug=data.get("slug") or slugify(data["name"]),
            status=ProductStatus.DRAFT,
            created_by=self.actor.subject_id,
        )
        await self._flush_unique(product, "A product with this slug already exists.")
        for v in variants:
            await self._new_variant(product.id, v)
        self._changed(None, "product.create")
        return product

    @audit_log("product.update", entity="product", entity_arg="product_id", snapshot="_snapshot_product")
    async def update_product(self, *, product_id: uuid.UUID, changes: dict[str, Any]) -> Product:
        product = await self._product_for_update(product_id)
        if changes.get("category_id"):
            await self._category_or_404(changes["category_id"])
        for key, value in changes.items():
            if key in _PRODUCT_FIELDS:
                setattr(product, key, value)
        product.updated_by = self.actor.subject_id
        await self.uow.session.flush()
        self._changed(None, "product.update")
        return product

    @audit_log("product.delete", entity="product", entity_arg="product_id", snapshot="_snapshot_product")
    async def delete_product(self, *, product_id: uuid.UUID) -> None:
        product = await self._product_for_update(product_id)
        product.status = ProductStatus.DRAFT
        await self.products.soft_delete(product, actor_id=self.actor.subject_id)
        self._changed(None, "product.delete")

    @audit_log("product.publish", entity="product", entity_arg="product_id", snapshot="_snapshot_product")
    async def publish(self, *, product_id: uuid.UUID) -> Product:
        product = await self._product_for_update(product_id)
        problems = await self._publish_problems(product)
        if problems:
            raise ProductNotPublishableError("Cannot publish: " + "; ".join(problems))
        if product.status != ProductStatus.PUBLISHED:
            product.status = ProductStatus.PUBLISHED
            product.published_at = datetime.now(UTC)
        product.updated_by = self.actor.subject_id
        await self.uow.session.flush()
        self._changed(None, "product.publish")
        return product

    @audit_log("product.unpublish", entity="product", entity_arg="product_id", snapshot="_snapshot_product")
    async def unpublish(self, *, product_id: uuid.UUID) -> Product:
        product = await self._product_for_update(product_id)
        product.status = ProductStatus.DRAFT
        product.updated_by = self.actor.subject_id
        await self.uow.session.flush()
        self._changed(None, "product.unpublish")
        return product

    async def _publish_problems(self, product: Product) -> list[str]:
        problems: list[str] = []
        category = await self.categories.get(product.category_id)
        if category is None or not category.is_active:
            problems.append("its category is inactive")
        active = [v for v in await self.products.variants(product.id) if v.is_active]
        if not active:
            problems.append("it has no active variant")
        if product.kind == ProductKind.COMBO:
            if len(active) != 1:
                problems.append("a combo needs exactly one active variant (its price)")
            items = await self.products.combo_items(product.id)
            if not items:
                problems.append("a combo needs at least one component")
            else:
                pairs = await self.products.variants_with_products([i.variant_id for i in items])
                if any(p.status != ProductStatus.PUBLISHED or p.deleted_at or not v.is_active for v, p in pairs):
                    problems.append("every component must be an active variant of a published product")
        return problems

    # ============================================================ image
    @audit_log("product.image.set", entity="product", entity_arg="product_id", snapshot="_snapshot_product")
    async def set_image(self, *, product_id: uuid.UUID, upload_id: uuid.UUID) -> Product:
        """
        Publish an uploaded image as the product image: server-side COPY from the private bucket into the public
        (CDN) bucket under an immutable key, so the private bucket never needs public access.
        """
        product = await self._product_for_update(product_id)
        upload = await self.uow.repo(FileUploadRepository).get(upload_id)
        if upload is None or upload.owner_audience != Surface.ADMIN.value:
            raise NotFoundError("Upload not found")
        if upload.category != UploadCategory.PRODUCT_IMAGE:
            raise InvalidInputError("Only product_image uploads can be used as product images.")
        state_of(upload).require_usable()  # 409 UPLOAD_NOT_READY until scanned + derivatives built (READY)
        if not all(name in upload.derivatives for name in PUBLIC_IMAGE_FILES):
            raise UploadNotReadyError("The image has no derivatives yet; it is usable once processing finished.")
        settings = self.container.settings
        prefix = public_image_prefix(product.id, upload.id)
        # Publish the SANITIZED derivatives (EXIF/GPS stripped, re-encoded WebP), never the original upload.
        for name in PUBLIC_IMAGE_FILES:
            await self.container.storage.copy(
                upload.bucket,
                upload.derivatives[name],
                settings.S3_PUBLIC_BUCKET,
                f"{prefix}{name}.webp",
                "image/webp",
            )
        key = f"{prefix}main.webp"
        self._drop_public_image_after_commit(product.image_key, keep=key)
        product.image_key = key
        product.updated_by = self.actor.subject_id
        await self.uow.session.flush()
        self._changed(None, "product.image.set")
        return product

    @audit_log("product.image.remove", entity="product", entity_arg="product_id", snapshot="_snapshot_product")
    async def remove_image(self, *, product_id: uuid.UUID) -> Product:
        product = await self._product_for_update(product_id)
        self._drop_public_image_after_commit(product.image_key, keep=None)
        product.image_key = None
        product.updated_by = self.actor.subject_id
        await self.uow.session.flush()
        self._changed(None, "product.image.remove")
        return product

    def _drop_public_image_after_commit(self, old_key: str | None, *, keep: str | None) -> None:
        """
        After the new reference is committed, delete EVERY public copy of the previous image (main + thumbnails:
        the whole per-image prefix). Best effort: a failure leaves an unreferenced object, never a broken reference.
        """
        if not old_key or old_key == keep:
            return
        if keep is not None and public_prefix_of(keep) == public_prefix_of(old_key) is not None:
            return  # same image re-attached: its prefix is still in use
        storage, bucket = self.container.storage, self.container.settings.S3_PUBLIC_BUCKET
        prefix = public_prefix_of(old_key)

        async def drop() -> None:
            if prefix:
                await storage.delete_prefix(bucket, prefix)
            else:
                await storage.delete(bucket, old_key)  # legacy flat key (3b-1)

        self.uow.after_commit(drop)

    # ============================================================ variants
    @audit_log("variant.create", entity="product", entity_arg="product_id", snapshot="_snapshot_product")
    async def add_variant(self, *, product_id: uuid.UUID, data: dict[str, Any]) -> ProductVariant:
        product = await self._product_for_update(product_id)
        if product.kind == ProductKind.COMBO and await self.products.variants(product_id):
            raise InvalidInputError("A combo has exactly one variant (its own price).")
        variant = await self._new_variant(product_id, data)
        self._changed(None, "variant.create")
        return variant

    @audit_log("variant.update", entity="product", entity_arg="product_id", snapshot="_snapshot_product")
    async def update_variant(
        self, *, product_id: uuid.UUID, variant_id: uuid.UUID, changes: dict[str, Any]
    ) -> ProductVariant:
        await self._product_for_update(product_id)
        variant = await self.products.variant(variant_id)
        if variant is None or variant.product_id != product_id:  # IDOR-safe: variant of another product -> 404
            raise NotFoundError("Variant not found")
        for key, value in changes.items():
            if key in _VARIANT_FIELDS and value is not None:
                setattr(variant, key, value)
        if variant.price_paise > variant.mrp_paise:
            raise InvalidInputError("price_paise must be <= mrp_paise")
        variant.updated_by = self.actor.subject_id
        await self.uow.session.flush()
        self._changed(None, "variant.update")
        return variant

    async def _new_variant(self, product_id: uuid.UUID, data: dict[str, Any]) -> ProductVariant:
        if await self.products.sku_taken(data["sku"]):
            raise ConflictError(f"SKU {data['sku']} already exists.")
        variant = ProductVariant(product_id=product_id, created_by=self.actor.subject_id, **data)
        await self._flush_unique(variant, f"SKU {data['sku']} already exists.")
        return variant

    # ============================================================ combos
    @audit_log("combo.items.replace", entity="product", entity_arg="product_id", snapshot="_snapshot_product")
    async def set_combo_items(self, *, product_id: uuid.UUID, items: list[tuple[uuid.UUID, int]]) -> None:
        product = await self._product_for_update(product_id)
        if product.kind != ProductKind.COMBO:
            raise InvalidInputError("Only COMBO products have components.")
        ids = [v for v, _ in items]
        if len(set(ids)) != len(ids):
            raise InvalidInputError("Each component variant may appear once (use qty).")
        pairs = await self.products.variants_with_products(ids)
        if len(pairs) != len(ids):
            raise NotFoundError("Component variant not found")
        if any(p.kind != ProductKind.SIMPLE or p.deleted_at for _, p in pairs):
            raise InvalidInputError("Components must be variants of SIMPLE products (no combos inside combos).")
        # 8c-3b: the combo's needs change: lock its old + new components' ingredients everywhere (see
        # lock_menu_inputs); the catalog version bump below is part of the overlay key (no second bump)
        from app.modules.inventory.stock import lock_menu_inputs  # noqa: PLC0415 - inventory imports catalog

        old = (
            await self.uow.session.scalars(select(ComboItem.variant_id).where(ComboItem.combo_product_id == product_id))
        ).all()
        await lock_menu_inputs(self.uow.session, variant_ids=[*old, *ids])
        await self.products.replace_combo_items(product_id, items)
        self._changed(None, "combo.items.replace")

    # ============================================================ overrides
    async def list_overrides(self, outlet_id: uuid.UUID) -> list[tuple[OutletVariantOverride, ProductVariant, Product]]:
        await self._outlet_or_404(outlet_id)
        return await self.overrides.for_outlet(outlet_id)

    # Sized for a burst of ~10 writers on ONE override row (e.g. several POS terminals toggling sold-out):
    # 5 attempts with jittered exponential backoff (30, 60, 120, 240 ms bases) before 409 STALE_VERSION.
    @retry_on_conflict(attempts=5, base_delay_s=0.03)
    @audit_log(
        "outlet_override.set",
        entity="outlet_variant_override",
        entity_arg="variant_id",
        snapshot="_snapshot_override",
        snapshot_kwargs=True,
    )
    async def set_override(
        self,
        *,
        outlet_id: uuid.UUID,
        variant_id: uuid.UUID,
        price_paise: int | None,
        is_available: bool,
        expected_version: int | None,
    ) -> OutletVariantOverride:
        """Upsert one override. See module RULES for the two concurrency modes."""
        await self._outlet_or_404(outlet_id)
        variant = await self.products.variant(variant_id)
        if variant is None:
            raise NotFoundError("Variant not found")
        if price_paise is not None and price_paise > variant.mrp_paise:
            raise InvalidInputError(f"Override price must be <= MRP ({variant.mrp_paise} paise).")
        override = await self.overrides.find(outlet_id, variant_id)
        if expected_version is not None and (override.version if override else None) != expected_version:
            raise StaleVersionError()
        if override is None:
            override = OutletVariantOverride(
                outlet_id=outlet_id,
                variant_id=variant_id,
                price_paise=price_paise,
                is_available=is_available,
                created_by=self.actor.subject_id,
            )
            self.uow.session.add(override)
        else:
            override.price_paise = price_paise
            override.is_available = is_available
            override.updated_by = self.actor.subject_id
        await self.uow.session.flush()  # UPDATE ... WHERE version = :seen  -> StaleDataError if someone won
        self._changed(outlet_id, "outlet_override.set")
        return override

    @audit_log(
        "outlet_override.delete",
        entity="outlet_variant_override",
        entity_arg="variant_id",
        snapshot="_snapshot_override",
        snapshot_kwargs=True,
    )
    async def delete_override(self, *, outlet_id: uuid.UUID, variant_id: uuid.UUID) -> None:
        override = await self.overrides.find(outlet_id, variant_id)
        if override is None:
            raise NotFoundError("Override not found")
        await self.uow.session.delete(override)
        await self.uow.session.flush()
        self._changed(outlet_id, "outlet_override.delete")

    # ============================================================ helpers
    async def _category_or_404(self, category_id: uuid.UUID) -> Category:
        category = await self.categories.get(category_id)
        if category is None:
            raise NotFoundError("Category not found")
        return category

    async def _product_for_update(self, product_id: uuid.UUID) -> Product:
        product = await self.products.get(product_id, for_update=True)
        if product is None:
            raise NotFoundError("Product not found")
        return product

    async def _outlet_or_404(self, outlet_id: uuid.UUID) -> None:
        if not await self.uow.repo(OutletRepository).exists(outlet_id):
            raise NotFoundError("Outlet not found")

    async def _flush_unique(self, entity: Any, message: str) -> None:
        """Insert; a unique violation (concurrent duplicate) becomes 409 instead of 500."""
        self.uow.session.add(entity)
        try:
            async with self.uow.session.begin_nested():
                await self.uow.session.flush()
        except IntegrityError as exc:
            if "unique" in str(exc.orig).lower():
                raise ConflictError(message) from exc
            raise

    def _changed(self, outlet_id: uuid.UUID | None, reason: str) -> None:
        bus = self.container.events

        async def publish() -> None:
            await bus.publish(CatalogChanged(outlet_id=outlet_id, reason=reason))

        self.uow.after_commit(publish)

    # ============================================================ audit snapshots
    async def _snapshot_category(self, category_id: uuid.UUID) -> dict[str, Any] | None:
        c = await self.uow.session.get(Category, category_id, populate_existing=True)
        if c is None:
            return None
        return {
            "name": c.name,
            "slug": c.slug,
            "parent_id": c.parent_id,
            "sort_order": c.sort_order,
            "is_active": c.is_active,
        }

    async def _snapshot_product(self, product_id: uuid.UUID) -> dict[str, Any] | None:
        p = await self.uow.session.get(Product, product_id, populate_existing=True)
        if p is None:
            return None
        variants = await self.products.variants(product_id)
        return {
            "name": p.name,
            "slug": p.slug,
            "kind": p.kind,
            "status": p.status,
            "category_id": p.category_id,
            "image_key": p.image_key,
            "deleted": p.deleted_at is not None,
            "variants": [
                {"sku": v.sku, "price_paise": v.price_paise, "mrp_paise": v.mrp_paise, "is_active": v.is_active}
                for v in variants
            ],
            "combo_items": [[str(i.variant_id), i.qty] for i in await self.products.combo_items(product_id)],
        }

    async def _snapshot_override(
        self, *, outlet_id: uuid.UUID, variant_id: uuid.UUID, **_: Any
    ) -> dict[str, Any] | None:
        o = await self.overrides.find(outlet_id, variant_id)
        if o is None:
            return None
        return {
            "outlet_id": outlet_id,
            "variant_id": variant_id,
            "price_paise": o.price_paise,
            "is_available": o.is_available,
            "version": o.version,
        }
