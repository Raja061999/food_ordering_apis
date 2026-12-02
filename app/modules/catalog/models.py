"""
PURPOSE:    Category (tree), Product, ProductVariant, ComboItem, OutletVariantOverride.
LAYER:      modules / catalog (persistence)
DEPENDS ON: common.base.models, modules.outlets.models (FK)
USED BY:    modules.catalog repository / service / routers / cache, scripts/seed_bulk.py

Catalog model: ONE global catalog. A PUBLISHED product is offered at every ACTIVE outlet; an
outlet_variant_overrides row can change a variant's price or mark it unavailable at one outlet.
Money is integer paise.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import Boolean, CheckConstraint, ForeignKey, Index, Integer, SmallInteger, String, Text, text
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.common.base.models import (
    AuditMixin,
    Base,
    OptimisticLockMixin,
    SoftDeleteMixin,
    TimestampMixin,
    UUIDPrimaryKeyMixin,
)
from app.common.static_data.catalog import ProductKind, ProductStatus
from app.common.static_data.tax_slabs import ItemTaxClass

_KIND = "kind IN ('" + "', '".join(ProductKind) + "')"
_STATUS = "status IN ('" + "', '".join(ProductStatus) + "')"
_TAX = "tax_class IN ('" + "', '".join(ItemTaxClass) + "')"
_STATION = "station_code IS NULL OR station_code ~ '^[A-Z][A-Z0-9_]{1,15}$'"  # static_data.kitchen pattern


class Category(UUIDPrimaryKeyMixin, TimestampMixin, AuditMixin, Base):
    """
    A node of the category tree (adjacency list: parent_id). RULE: no cycles, depth <= CATEGORY_MAX_DEPTH
    (enforced by the service under an advisory lock; reads use recursive CTEs).
    """

    __tablename__ = "categories"

    parent_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("categories.id", ondelete="RESTRICT"), default=None)
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    slug: Mapped[str] = mapped_column(String(100), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    # 7a: the kitchen station that cooks this category's dishes (NULL: MAIN); a product may override it
    station_code: Mapped[str | None] = mapped_column(String(16), default=None)

    __table_args__ = (
        CheckConstraint("parent_id IS NULL OR parent_id <> id", name="not_own_parent"),
        CheckConstraint(_STATION, name="station_code"),
        Index("uq_categories_slug", "slug", unique=True),
        # PERF: children of a node (tree reads, recursive CTE join, "is it empty?") + FK.
        Index("ix_categories_parent_id", "parent_id", "sort_order"),
    )


class Product(UUIDPrimaryKeyMixin, TimestampMixin, SoftDeleteMixin, AuditMixin, Base):
    """A sellable item (SIMPLE) or bundle (COMBO). Customers see PUBLISHED, non-deleted products only."""

    __tablename__ = "products"

    category_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("categories.id", ondelete="RESTRICT"), nullable=False)
    kind: Mapped[str] = mapped_column(String(8), nullable=False, default=ProductKind.SIMPLE)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    slug: Mapped[str] = mapped_column(String(140), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    is_veg: Mapped[bool] = mapped_column(Boolean, nullable=False)
    spice_level: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0)
    allergens: Mapped[list[str]] = mapped_column(ARRAY(String(16)), nullable=False, default=list, server_default="{}")
    tags: Mapped[list[str]] = mapped_column(ARRAY(String(32)), nullable=False, default=list, server_default="{}")
    nutrition: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")
    hsn_code: Mapped[str] = mapped_column(String(8), nullable=False)
    tax_class: Mapped[str] = mapped_column(String(24), nullable=False)
    shelf_life_hours: Mapped[int | None] = mapped_column(Integer, default=None)
    status: Mapped[str] = mapped_column(String(12), nullable=False, default=ProductStatus.DRAFT)
    published_at: Mapped[datetime | None] = mapped_column(default=None)
    image_key: Mapped[str | None] = mapped_column(String(200), default=None)  # S3 key, set by Phase 3b uploads
    station_code: Mapped[str | None] = mapped_column(String(16), default=None)  # 7a: overrides the category's

    __table_args__ = (
        CheckConstraint(_KIND, name="kind"),
        CheckConstraint(_STATUS, name="status"),
        CheckConstraint(_TAX, name="tax_class"),
        CheckConstraint("spice_level BETWEEN 0 AND 4", name="spice_level"),
        CheckConstraint("hsn_code ~ '^[0-9]{4,8}$'", name="hsn_format"),
        CheckConstraint(_STATION, name="station_code"),
        Index("uq_products_slug", "slug", unique=True, postgresql_where=text("deleted_at IS NULL")),
        # PERF: customer list sorted by name with keyset (name, id) over the visible set.
        Index(
            "ix_products_visible_name",
            "name",
            "id",
            postgresql_where=text("status = 'PUBLISHED' AND deleted_at IS NULL"),
        ),
        # PERF: customer list "newest" with keyset (published_at DESC, id DESC).
        Index(
            "ix_products_visible_newest",
            text("published_at DESC"),
            text("id DESC"),
            postgresql_where=text("status = 'PUBLISHED' AND deleted_at IS NULL"),
        ),
        # PERF: category filter (category subtree IN (...)) over the visible set + FK.
        Index("ix_products_category_id", "category_id", postgresql_where=text("deleted_at IS NULL")),
        # PERF: trigram search (ILIKE '%q%' and `%` similarity) on visible products.
        Index(
            "ix_products_name_trgm",
            "name",
            postgresql_using="gin",
            postgresql_ops={"name": "gin_trgm_ops"},
            postgresql_where=text("status = 'PUBLISHED' AND deleted_at IS NULL"),
        ),
        # PERF: allergen / tag filters (array containment @> / overlap &&).
        Index("ix_products_allergens", "allergens", postgresql_using="gin"),
        Index("ix_products_tags", "tags", postgresql_using="gin"),
    )


class ProductVariant(UUIDPrimaryKeyMixin, TimestampMixin, AuditMixin, Base):
    """A purchasable size of a product (Biryani 200 g / 500 g / 1 kg)."""

    __tablename__ = "product_variants"

    product_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("products.id", ondelete="CASCADE"), nullable=False)
    sku: Mapped[str] = mapped_column(String(40), nullable=False)
    label: Mapped[str] = mapped_column(String(40), nullable=False)
    weight_grams: Mapped[int | None] = mapped_column(Integer, default=None)
    price_paise: Mapped[int] = mapped_column(Integer, nullable=False)
    mrp_paise: Mapped[int] = mapped_column(Integer, nullable=False)
    cost_paise: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    sort_order: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")

    __table_args__ = (
        # RULE: selling price never exceeds the printed MRP (Legal Metrology, packaged goods).
        CheckConstraint("price_paise > 0 AND price_paise <= mrp_paise", name="price_le_mrp"),
        CheckConstraint("cost_paise >= 0", name="cost_non_negative"),
        CheckConstraint("weight_grams IS NULL OR weight_grams > 0", name="weight_positive"),
        Index("uq_product_variants_sku", "sku", unique=True),
        # PERF: variants of a product (detail, list page batch, effective-price LATERAL) + FK; INCLUDE makes the
        # list's min-price computation index-only for the base price.
        Index(
            "ix_product_variants_product_id",
            "product_id",
            postgresql_include=["price_paise", "is_active"],
        ),
    )


class ComboItem(Base):
    """A component of a COMBO product: `qty` units of a variant of another product."""

    __tablename__ = "combo_items"

    combo_product_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("products.id", ondelete="CASCADE"), primary_key=True)
    variant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("product_variants.id", ondelete="RESTRICT"), primary_key=True
    )
    qty: Mapped[int] = mapped_column(SmallInteger, nullable=False)

    __table_args__ = (
        CheckConstraint("qty BETWEEN 1 AND 20", name="qty"),
        # PERF: FK index ("which combos use this variant" before deleting it).
        Index("ix_combo_items_variant_id", "variant_id"),
    )


class OutletVariantOverride(UUIDPrimaryKeyMixin, TimestampMixin, AuditMixin, OptimisticLockMixin, Base):
    """
    Per-outlet price / availability of a variant. `version` = optimistic lock (SPEC 2.7): concurrent writers retry
    via @retry_on_conflict instead of silently overwriting each other.
    """

    __tablename__ = "outlet_variant_overrides"

    outlet_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("outlets.id", ondelete="CASCADE"), nullable=False)
    variant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("product_variants.id", ondelete="CASCADE"), nullable=False)
    price_paise: Mapped[int | None] = mapped_column(Integer, default=None)
    is_available: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")

    __table_args__ = (
        CheckConstraint("price_paise IS NULL OR price_paise > 0", name="price_positive"),
        # RULE + PERF: one override per (outlet, variant); the effective-price join probes exactly this.
        Index("uq_outlet_variant_overrides_outlet_variant", "outlet_id", "variant_id", unique=True),
        # PERF: FK index for variant deletes.
        Index("ix_outlet_variant_overrides_variant_id", "variant_id"),
    )
