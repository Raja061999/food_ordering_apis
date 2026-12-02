"""Catalog: categories (tree), products, product_variants, combo_items, outlet_variant_overrides.

PURPOSE:    Phase 3a. One global catalog with per-outlet price/availability overrides.
LAYER:      migrations
Revision:   0009  (down: 0008)

Indexes (new tables, plain CREATE INDEX; EXPLAIN evidence in docs/INDEXES.md):
  uq_categories_slug / ix_categories_parent_id(parent_id, sort_order)  tree reads, recursive CTE, emptiness check, FK
  uq_products_slug                       detail by slug                               WHERE deleted_at IS NULL
  ix_products_visible_name (name, id)    list sorted by name + keyset                 WHERE published AND not deleted
  ix_products_visible_newest             list "newest" + keyset                       WHERE published AND not deleted
  ix_products_category_id                category filter; FK                          WHERE deleted_at IS NULL
  ix_products_name_trgm GIN trgm         search: ILIKE '%q%' / similarity `%`        WHERE published AND not deleted
  ix_products_allergens / _tags GIN      array filters (@>, &&)
  uq_product_variants_sku                SKU lookup
  ix_product_variants_product_id INCLUDE (price_paise, is_active)  page batch + effective-price LATERAL; FK
  ix_combo_items_variant_id              FK (variant delete guard)
  uq_outlet_variant_overrides_outlet_variant  one override per (outlet, variant); effective-price join probe
  ix_outlet_variant_overrides_variant_id FK
"""

from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0009"
down_revision: str | Sequence[str] | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TS = sa.DateTime(timezone=True)
VISIBLE = sa.text("status = 'PUBLISHED' AND deleted_at IS NULL")


def _audit_columns() -> list[sa.Column[Any]]:
    return [
        sa.Column("created_at", TS, server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", TS, server_default=sa.func.now(), nullable=False),
        sa.Column("created_by", sa.Uuid(), nullable=True),
        sa.Column("updated_by", sa.Uuid(), nullable=True),
    ]


def upgrade() -> None:
    op.create_table(
        "categories",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("parent_id", sa.Uuid(), nullable=True),
        sa.Column("name", sa.String(80), nullable=False),
        sa.Column("slug", sa.String(100), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("sort_order", sa.Integer(), nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default="true", nullable=False),
        *_audit_columns(),
        sa.PrimaryKeyConstraint("id", name="pk_categories"),
        sa.ForeignKeyConstraint(
            ["parent_id"], ["categories.id"], name="fk_categories_parent_id_categories", ondelete="RESTRICT"
        ),
        sa.CheckConstraint("parent_id IS NULL OR parent_id <> id", name="not_own_parent"),
    )
    op.create_index("uq_categories_slug", "categories", ["slug"], unique=True)
    op.create_index("ix_categories_parent_id", "categories", ["parent_id", "sort_order"])

    op.create_table(
        "products",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("category_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(8), nullable=False),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("slug", sa.String(140), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("is_veg", sa.Boolean(), nullable=False),
        sa.Column("spice_level", sa.SmallInteger(), nullable=False),
        sa.Column("allergens", postgresql.ARRAY(sa.String(16)), server_default="{}", nullable=False),
        sa.Column("tags", postgresql.ARRAY(sa.String(32)), server_default="{}", nullable=False),
        sa.Column("nutrition", postgresql.JSONB(), server_default="{}", nullable=False),
        sa.Column("hsn_code", sa.String(8), nullable=False),
        sa.Column("tax_class", sa.String(24), nullable=False),
        sa.Column("shelf_life_hours", sa.Integer(), nullable=True),
        sa.Column("status", sa.String(12), nullable=False),
        sa.Column("published_at", TS, nullable=True),
        sa.Column("image_key", sa.String(200), nullable=True),
        sa.Column("deleted_at", TS, nullable=True),
        *_audit_columns(),
        sa.PrimaryKeyConstraint("id", name="pk_products"),
        sa.ForeignKeyConstraint(
            ["category_id"], ["categories.id"], name="fk_products_category_id_categories", ondelete="RESTRICT"
        ),
        sa.CheckConstraint("kind IN ('SIMPLE', 'COMBO')", name="kind"),
        sa.CheckConstraint("status IN ('DRAFT', 'PUBLISHED')", name="status"),
        sa.CheckConstraint(
            "tax_class IN ('RESTAURANT_SERVICE', 'PACKAGED_FOOD', 'BEVERAGE_AERATED', 'PACKAGING', 'DELIVERY', "
            "'EXEMPT_FRESH')",
            name="tax_class",
        ),
        sa.CheckConstraint("spice_level BETWEEN 0 AND 4", name="spice_level"),
        sa.CheckConstraint("hsn_code ~ '^[0-9]{4,8}$'", name="hsn_format"),
    )
    op.create_index(
        "uq_products_slug", "products", ["slug"], unique=True, postgresql_where=sa.text("deleted_at IS NULL")
    )
    op.create_index("ix_products_visible_name", "products", ["name", "id"], postgresql_where=VISIBLE)
    op.create_index(
        "ix_products_visible_newest",
        "products",
        [sa.text("published_at DESC"), sa.text("id DESC")],
        postgresql_where=VISIBLE,
    )
    op.create_index(
        "ix_products_category_id", "products", ["category_id"], postgresql_where=sa.text("deleted_at IS NULL")
    )
    op.create_index(
        "ix_products_name_trgm",
        "products",
        ["name"],
        postgresql_using="gin",
        postgresql_ops={"name": "gin_trgm_ops"},
        postgresql_where=VISIBLE,
    )
    op.create_index("ix_products_allergens", "products", ["allergens"], postgresql_using="gin")
    op.create_index("ix_products_tags", "products", ["tags"], postgresql_using="gin")

    op.create_table(
        "product_variants",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("product_id", sa.Uuid(), nullable=False),
        sa.Column("sku", sa.String(40), nullable=False),
        sa.Column("label", sa.String(40), nullable=False),
        sa.Column("weight_grams", sa.Integer(), nullable=True),
        sa.Column("price_paise", sa.Integer(), nullable=False),
        sa.Column("mrp_paise", sa.Integer(), nullable=False),
        sa.Column("cost_paise", sa.Integer(), nullable=False),
        sa.Column("sort_order", sa.SmallInteger(), nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default="true", nullable=False),
        *_audit_columns(),
        sa.PrimaryKeyConstraint("id", name="pk_product_variants"),
        sa.ForeignKeyConstraint(
            ["product_id"], ["products.id"], name="fk_product_variants_product_id_products", ondelete="CASCADE"
        ),
        sa.CheckConstraint("price_paise > 0 AND price_paise <= mrp_paise", name="price_le_mrp"),
        sa.CheckConstraint("cost_paise >= 0", name="cost_non_negative"),
        sa.CheckConstraint("weight_grams IS NULL OR weight_grams > 0", name="weight_positive"),
    )
    op.create_index("uq_product_variants_sku", "product_variants", ["sku"], unique=True)
    op.create_index(
        "ix_product_variants_product_id",
        "product_variants",
        ["product_id"],
        postgresql_include=["price_paise", "is_active"],
    )

    op.create_table(
        "combo_items",
        sa.Column("combo_product_id", sa.Uuid(), nullable=False),
        sa.Column("variant_id", sa.Uuid(), nullable=False),
        sa.Column("qty", sa.SmallInteger(), nullable=False),
        sa.PrimaryKeyConstraint("combo_product_id", "variant_id", name="pk_combo_items"),
        sa.ForeignKeyConstraint(
            ["combo_product_id"], ["products.id"], name="fk_combo_items_combo_product_id_products", ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["variant_id"],
            ["product_variants.id"],
            name="fk_combo_items_variant_id_product_variants",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint("qty BETWEEN 1 AND 20", name="qty"),
    )
    op.create_index("ix_combo_items_variant_id", "combo_items", ["variant_id"])

    op.create_table(
        "outlet_variant_overrides",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("outlet_id", sa.Uuid(), nullable=False),
        sa.Column("variant_id", sa.Uuid(), nullable=False),
        sa.Column("price_paise", sa.Integer(), nullable=True),
        sa.Column("is_available", sa.Boolean(), server_default="true", nullable=False),
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        *_audit_columns(),
        sa.PrimaryKeyConstraint("id", name="pk_outlet_variant_overrides"),
        sa.ForeignKeyConstraint(
            ["outlet_id"], ["outlets.id"], name="fk_outlet_variant_overrides_outlet_id_outlets", ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["variant_id"],
            ["product_variants.id"],
            name="fk_outlet_variant_overrides_variant_id_product_variants",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint("price_paise IS NULL OR price_paise > 0", name="price_positive"),
    )
    op.create_index(
        "uq_outlet_variant_overrides_outlet_variant",
        "outlet_variant_overrides",
        ["outlet_id", "variant_id"],
        unique=True,
    )
    op.create_index("ix_outlet_variant_overrides_variant_id", "outlet_variant_overrides", ["variant_id"])


def downgrade() -> None:
    op.drop_table("outlet_variant_overrides")
    op.drop_table("combo_items")
    op.drop_table("product_variants")
    op.drop_table("products")
    op.drop_table("categories")
