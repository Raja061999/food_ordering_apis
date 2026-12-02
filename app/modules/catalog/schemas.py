"""
PURPOSE:    Request/response schemas for catalog admin (categories, products, variants, combos, overrides) and the
            customer catalog (list / detail / menu).
LAYER:      modules / catalog (API contract)
DEPENDS ON: pydantic, common.static_data
USED BY:    modules.catalog.router_admin, router_customer
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.common.static_data.catalog import ProductKind, StockReason
from app.common.static_data.tax_slabs import ItemTaxClass

Slug = Annotated[
    str, StringConstraints(strip_whitespace=True, to_lower=True, pattern=r"^[a-z0-9]+(-[a-z0-9]+)*$", max_length=100)
]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=120)]
Paise = Annotated[int, Field(gt=0, le=10_000_000, description="Integer paise (₹1 = 100)")]
Allergen = Annotated[str, StringConstraints(strip_whitespace=True, to_lower=True, pattern=r"^[a-z_]{2,16}$")]
Tag = Annotated[str, StringConstraints(strip_whitespace=True, to_lower=True, pattern=r"^[a-z0-9_-]{2,32}$")]


class _Request(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ---------------------------------------------------------------- categories
class CategoryCreateRequest(_Request):
    """New category (root when parent_id is null)."""

    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=80)] = Field(
        examples=["Biryani"]
    )
    slug: Slug | None = Field(default=None, description="Defaults to a slug of the name")
    parent_id: uuid.UUID | None = None
    description: str = Field(default="", max_length=1000)
    sort_order: int = Field(default=0, ge=0, le=10_000)


class CategoryUpdateRequest(_Request):
    """Partial update. `parent_id` moves the subtree (cycle + depth checked); send `move_to_root=true` for root."""

    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=80)] | None = None
    description: str | None = Field(default=None, max_length=1000)
    sort_order: int | None = Field(default=None, ge=0, le=10_000)
    parent_id: uuid.UUID | None = None
    move_to_root: bool = False
    is_active: bool | None = None

    @model_validator(mode="after")
    def _one_parent_change(self) -> CategoryUpdateRequest:
        if self.move_to_root and self.parent_id is not None:
            raise ValueError("send either parent_id or move_to_root, not both")
        return self


class CategoryOut(BaseModel):
    """A category node; `children` nested."""

    id: uuid.UUID
    parent_id: uuid.UUID | None
    name: str
    slug: str
    description: str
    sort_order: int
    is_active: bool
    depth: int
    children: list[CategoryOut] = Field(default_factory=list)


# ---------------------------------------------------------------- variants
class VariantIn(_Request):
    """A sellable size/pack of a product."""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "examples": [
                {
                    "sku": "BIR-CHK-200",
                    "label": "200 g",
                    "weight_grams": 200,
                    "price_paise": 19900,
                    "mrp_paise": 21900,
                    "cost_paise": 9000,
                }
            ]
        },
    )

    sku: Annotated[str, StringConstraints(strip_whitespace=True, to_upper=True, pattern=r"^[A-Z0-9-]{3,40}$")]
    label: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)]
    weight_grams: int | None = Field(default=None, gt=0, le=100_000)
    price_paise: Paise
    mrp_paise: Paise
    cost_paise: int = Field(default=0, ge=0, le=10_000_000)
    sort_order: int = Field(default=0, ge=0, le=1000)

    @model_validator(mode="after")
    def _price_le_mrp(self) -> VariantIn:
        if self.price_paise > self.mrp_paise:
            raise ValueError("price_paise must be <= mrp_paise")
        return self


class VariantUpdateRequest(_Request):
    """Partial variant update (price <= MRP re-checked against the merged values)."""

    label: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)] | None = None
    weight_grams: int | None = Field(default=None, gt=0, le=100_000)
    price_paise: Paise | None = None
    mrp_paise: Paise | None = None
    cost_paise: int | None = Field(default=None, ge=0, le=10_000_000)
    sort_order: int | None = Field(default=None, ge=0, le=1000)
    is_active: bool | None = None


class VariantOut(BaseModel):
    """A variant (admin view, catalog price)."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    sku: str
    label: str
    weight_grams: int | None
    price_paise: int
    mrp_paise: int
    cost_paise: int
    sort_order: int
    is_active: bool


# ---------------------------------------------------------------- products
class ProductCreateRequest(_Request):
    """New DRAFT product, optionally with its variants."""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "examples": [
                {
                    "category_id": "01a0...",
                    "name": "Chicken Dum Biryani",
                    "is_veg": False,
                    "spice_level": 2,
                    "allergens": ["dairy"],
                    "hsn_code": "9963",
                    "tax_class": "RESTAURANT_SERVICE",
                    "variants": [
                        {
                            "sku": "BIR-CHK-200",
                            "label": "200 g",
                            "weight_grams": 200,
                            "price_paise": 19900,
                            "mrp_paise": 21900,
                            "cost_paise": 9000,
                        }
                    ],
                }
            ]
        },
    )

    category_id: uuid.UUID
    kind: ProductKind = ProductKind.SIMPLE
    name: Name
    slug: Slug | None = Field(default=None, description="Defaults to a slug of the name")
    description: str = Field(default="", max_length=4000)
    is_veg: bool
    spice_level: int = Field(default=0, ge=0, le=4)
    allergens: list[Allergen] = Field(default_factory=list, max_length=14)
    tags: list[Tag] = Field(default_factory=list, max_length=20)
    nutrition: dict[str, float] = Field(default_factory=dict, max_length=20, examples=[{"kcal": 520}])
    hsn_code: Annotated[str, StringConstraints(pattern=r"^[0-9]{4,8}$")]
    tax_class: ItemTaxClass
    shelf_life_hours: int | None = Field(default=None, gt=0, le=24 * 365)
    variants: list[VariantIn] = Field(default_factory=list, max_length=20)


class ProductUpdateRequest(_Request):
    """Partial product update (kind cannot change)."""

    category_id: uuid.UUID | None = None
    name: Name | None = None
    description: str | None = Field(default=None, max_length=4000)
    is_veg: bool | None = None
    spice_level: int | None = Field(default=None, ge=0, le=4)
    allergens: list[Allergen] | None = Field(default=None, max_length=14)
    tags: list[Tag] | None = Field(default=None, max_length=20)
    nutrition: dict[str, float] | None = Field(default=None, max_length=20)
    hsn_code: Annotated[str, StringConstraints(pattern=r"^[0-9]{4,8}$")] | None = None
    tax_class: ItemTaxClass | None = None
    shelf_life_hours: int | None = Field(default=None, gt=0, le=24 * 365)


class ProductImageRequest(_Request):
    """A completed product_image upload to use as the product image."""

    upload_id: uuid.UUID


class ComboItemIn(_Request):
    """`qty` x a variant of a SIMPLE product."""

    variant_id: uuid.UUID
    qty: int = Field(default=1, ge=1, le=20)


class ComboItemsRequest(_Request):
    """The complete component list of a combo (replaces the existing one)."""

    items: list[ComboItemIn] = Field(min_length=1, max_length=20)


class ProductOut(BaseModel):
    """A product (admin view) with variants and combo items."""

    id: uuid.UUID
    category_id: uuid.UUID
    kind: str
    name: str
    slug: str
    description: str
    is_veg: bool
    spice_level: int
    allergens: list[str]
    tags: list[str]
    nutrition: dict[str, Any]
    hsn_code: str
    tax_class: str
    shelf_life_hours: int | None
    status: str
    published_at: datetime | None
    image_key: str | None
    variants: list[VariantOut]
    combo_items: list[ComboItemIn] = Field(default_factory=list)


class ProductPageOut(BaseModel):
    """Admin product page (keyset)."""

    items: list[ProductOut]
    next_before_id: uuid.UUID | None


# ---------------------------------------------------------------- overrides
class OverrideRequest(_Request):
    """Outlet override of one variant. `price_paise=null` = use the catalog price."""

    price_paise: Paise | None = None
    is_available: bool = True
    version: int | None = Field(
        default=None,
        ge=1,
        description="Send the version you read for strict optimistic locking (409 STALE_VERSION if it changed). "
        "Omit for last-write-wins with automatic retry.",
    )


class OverrideOut(BaseModel):
    """An outlet override."""

    variant_id: uuid.UUID
    sku: str
    product_name: str
    label: str
    catalog_price_paise: int
    price_paise: int | None
    effective_price_paise: int
    is_available: bool
    version: int


# ---------------------------------------------------------------- customer
class AvailabilityOut(BaseModel):
    """8c-3a: can it be ordered right now, and if not why (never a stock number)."""

    available: bool
    reason: StockReason | None = Field(
        description="The FIRST that applies: OUTLET_CLOSED, then MANUAL, then OUT_OF_STOCK; null when available"
    )


class CustomerVariantOut(BaseModel):
    """A variant at this outlet (effective price)."""

    id: str
    label: str
    sku: str
    weight_grams: int | None
    price_paise: int
    mrp_paise: int
    is_available: bool = Field(description="Manual switches AND stock (8c-3a); the hours are in `availability`")
    availability: AvailabilityOut


class CustomerProductOut(BaseModel):
    """A product card in the outlet list."""

    id: str
    type: str = Field(examples=["product"])
    name: str
    slug: str
    is_veg: bool
    spice_level: int
    image_key: str | None
    image_url: str | None = Field(description="Public (CDN) URL of the product image (sanitized WebP), null if none")
    thumbnails: dict[str, str] | None = Field(
        default=None, description='Thumbnail URLs by max side in px, e.g. {"200": url, "800": url}'
    )
    category_id: str
    from_price_paise: int
    is_available: bool = Field(description="Manual switches AND stock (8c-3a); the hours are in `availability`")
    availability: AvailabilityOut
    variants: list[CustomerVariantOut]


class CustomerProductPageOut(BaseModel):
    """One keyset page; pass `next_cursor` back as `cursor` (null = last page)."""

    items: list[CustomerProductOut]
    next_cursor: str | None
    sort: str
    limit: int
