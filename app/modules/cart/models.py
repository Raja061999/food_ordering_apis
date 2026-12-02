"""
PURPOSE:    carts (one per customer or guest token; bound to one outlet) and cart_items ((variant, qty) per cart).
LAYER:      modules / cart (persistence)
DEPENDS ON: common.base.models, static_data.cart
USED BY:    modules.cart (repository, service), retention (carts policy), migration 0017

RULES:
  - NO prices on cart lines: every read prices from the catalog (5a-2), never from a stored or cached price.
  - One ACTIVE cart per customer (partial unique index); a guest cart is found by sha256(token) only (the token is
    returned once and never stored).
  - `version` = optimistic lock: every mutation bumps it; PATCH of a quantity must send the version it saw.
  - Lock order (CONCURRENCY.md): customer row -> carts (id order) -> addresses.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, SmallInteger, String, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.common.base.models import Base, OptimisticLockMixin, TimestampMixin, UUIDPrimaryKeyMixin
from app.common.static_data.cart import CartStatus

_STATUS = "status IN ('" + "', '".join(CartStatus) + "')"


class Cart(UUIDPrimaryKeyMixin, TimestampMixin, OptimisticLockMixin, Base):
    """A shopping cart. Exactly one owner: a customer, or a guest token hash."""

    __tablename__ = "carts"

    customer_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("customers.id", ondelete="CASCADE"), default=None)
    guest_token_hash: Mapped[str | None] = mapped_column(String(64), default=None)  # sha256 hex of the guest token
    outlet_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("outlets.id"), default=None)  # set by the 1st item
    status: Mapped[str] = mapped_column(String(12), nullable=False, default=CartStatus.ACTIVE)
    applied_coupon_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("coupons.id", ondelete="SET NULL"), default=None
    )
    merged_into_cart_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("carts.id", ondelete="SET NULL"), default=None
    )
    merge_report: Mapped[dict[str, Any] | None] = mapped_column(JSONB, default=None)  # replayed on a repeat merge
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        CheckConstraint(_STATUS, name="status"),
        CheckConstraint("customer_id IS NOT NULL OR guest_token_hash IS NOT NULL", name="has_owner"),
        # RULE + PERF: "my cart" (every customer cart request) and one ACTIVE cart per customer.
        Index(
            "uq_carts_active_customer",
            "customer_id",
            unique=True,
            postgresql_where=text("status = 'ACTIVE' AND customer_id IS NOT NULL"),
        ),
        # RULE + PERF: guest lookup by token hash (every guest request, the merge); unique even after MERGED, so a
        # repeat merge with the same token finds the same row.
        Index(
            "uq_carts_guest_token_hash",
            "guest_token_hash",
            unique=True,
            postgresql_where=text("guest_token_hash IS NOT NULL"),
        ),
        # PERF: FK index for the self-reference: deleting (pruning) a cart sets merged_into_cart_id NULL on the guest
        # carts merged into it; tiny (only MERGED rows).
        Index(
            "ix_carts_merged_into",
            "merged_into_cart_id",
            postgresql_where=text("merged_into_cart_id IS NOT NULL"),
        ),
    )


class CartItem(Base):
    """One line: a variant and its quantity. The PK (cart_id, variant_id) is what the atomic add upserts on."""

    __tablename__ = "cart_items"

    cart_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("carts.id", ondelete="CASCADE"), primary_key=True)
    variant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("product_variants.id"), primary_key=True)
    qty: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    __table_args__ = (CheckConstraint("qty > 0", name="qty_positive"),)
