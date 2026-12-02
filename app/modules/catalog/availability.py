"""
PURPOSE:    THE combo availability rule as one SQL expression: a COMBO is orderable at an outlet only while EVERY
            component variant is active, its product published and not deleted, and the outlet has not overridden it
            unavailable. Shared by the customer menu (read_repository), add-to-cart (cart.repository.orderable),
            the cart's line view (cart.repository.lines) and validate's server-side pricer (coupons.pricing).
            The priced-cart loader (cart.pricing_loader, raw SQL) states the same rule; a parity test pins both.
LAYER:      modules / catalog (query building, no I/O)
DEPENDS ON: SQLAlchemy, catalog models
USED BY:    catalog.read_repository, cart.repository, coupons.pricing
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import and_, exists, literal, literal_column, not_, or_, select
from sqlalchemy.orm import aliased
from sqlalchemy.sql.elements import ColumnElement

from app.common.static_data.catalog import ProductStatus
from app.modules.catalog.models import ComboItem, OutletVariantOverride, Product, ProductVariant

_PUBLISHED: ColumnElement[str] = literal_column(f"'{ProductStatus.PUBLISHED.value}'")


def combo_blocked(combo_product_id: Any, outlet_id: uuid.UUID | Any) -> ColumnElement[bool]:
    """
    EXISTS (a component of this combo that cannot be ordered at the outlet). False for a product with no combo
    items (a SIMPLE product), so callers can apply it to any product. Correlates with the caller's `combo_product_id`
    column. PERF: pk_combo_items (combo_product_id leading) + PK probes + the (outlet, variant) override probe.
    """
    cv = aliased(ProductVariant, name="cv")
    co = aliased(OutletVariantOverride, name="co")
    cp = aliased(Product, name="cp")
    return exists(
        select(literal(1))
        .select_from(ComboItem)
        .join(cv, cv.id == ComboItem.variant_id)
        .join(cp, cp.id == cv.product_id)
        .outerjoin(co, and_(co.variant_id == cv.id, co.outlet_id == outlet_id))
        .where(
            ComboItem.combo_product_id == combo_product_id,
            or_(not_(cv.is_active), co.is_available.is_(False), cp.status != _PUBLISHED, cp.deleted_at.is_not(None)),
        )
    )
