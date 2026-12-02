"""
PURPOSE:    Coupon persistence: coupons, coupon_scopes, coupon_customers (allowlist), coupon_redemptions.
LAYER:      modules / coupons (persistence)
DEPENDS ON: common.base.models, static_data.coupons
USED BY:    modules.coupons (repository, services), migration 0013

RULES enforced by the database (not only by code):
  - one live coupon per code, case-insensitively (unique index on lower(code) among non-deleted coupons)
  - type-specific values: PERCENT 1..10000 bps (no flat), FLAT > 0 paise (no bps), FREE_DELIVERY / BOGO neither
  - counters never negative; validity window ordered
  - one redemption per (coupon, idempotency key)
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    func,
    text,
)
from sqlalchemy.orm import Mapped, declared_attr, mapped_column

from app.common.base.models import (
    AuditMixin,
    Base,
    OptimisticLockMixin,
    SoftDeleteMixin,
    TimestampMixin,
    UUIDPrimaryKeyMixin,
)
from app.common.static_data.coupons import CouponStatus, CouponType, RedemptionState, ScopeType

_TYPE = "type IN ('" + "', '".join(CouponType) + "')"
_STATUS = "status IN ('" + "', '".join(CouponStatus) + "')"
_SCOPE = "scope_type IN ('" + "', '".join(ScopeType) + "')"
_STATE = "state IN ('" + "', '".join(RedemptionState) + "')"
_VALUES = (
    "(type = 'PERCENT' AND percent_bps BETWEEN 1 AND 10000 AND flat_paise IS NULL)"
    " OR (type = 'FLAT' AND flat_paise > 0 AND percent_bps IS NULL)"
    " OR (type IN ('FREE_DELIVERY', 'BOGO') AND percent_bps IS NULL AND flat_paise IS NULL)"
)


class Coupon(UUIDPrimaryKeyMixin, TimestampMixin, SoftDeleteMixin, AuditMixin, OptimisticLockMixin, Base):
    """A discount definition + its live usage counters (updated only under the row lock)."""

    __tablename__ = "coupons"

    @declared_attr.directive
    def __mapper_args__(cls) -> dict[str, Any]:  # noqa: N805 - declared_attr receives the mapped class
        # SAFETY: a plain `__mapper_args__ = {...}` here would SHADOW OptimisticLockMixin's directive and silently
        # turn optimistic locking off (found by test: PATCH never moved `version`). Merge both settings instead.
        return {"version_id_col": cls.__table__.c.version, "eager_defaults": True}

    code: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    type: Mapped[str] = mapped_column(String(16), nullable=False)
    percent_bps: Mapped[int | None] = mapped_column(Integer, default=None)
    flat_paise: Mapped[int | None] = mapped_column(Integer, default=None)
    max_discount_paise: Mapped[int | None] = mapped_column(Integer, default=None)
    min_order_paise: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    valid_from: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    valid_to: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    total_usage_limit: Mapped[int | None] = mapped_column(Integer, default=None)
    per_user_limit: Mapped[int | None] = mapped_column(Integer, default=None)
    reserved_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    redeemed_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    stackable: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default=CouponStatus.DRAFT)
    outlet_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("outlets.id", ondelete="RESTRICT"), default=None)
    targeted: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)  # allowlist-only
    first_order_only: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    __table_args__ = (
        CheckConstraint(_TYPE, name="type"),
        CheckConstraint(_STATUS, name="status"),
        CheckConstraint(_VALUES, name="type_values"),
        CheckConstraint("max_discount_paise IS NULL OR max_discount_paise > 0", name="max_discount_positive"),
        CheckConstraint("min_order_paise >= 0", name="min_order_non_negative"),
        CheckConstraint("valid_to > valid_from", name="validity_window"),
        CheckConstraint("total_usage_limit IS NULL OR total_usage_limit > 0", name="total_limit_positive"),
        CheckConstraint("per_user_limit IS NULL OR per_user_limit > 0", name="per_user_limit_positive"),
        CheckConstraint("reserved_count >= 0 AND redeemed_count >= 0", name="counters_non_negative"),
        # PERF: validate by code (case-insensitive) -> one index probe.
        Index("uq_coupons_code_lower", text("lower(code)"), unique=True, postgresql_where=text("deleted_at IS NULL")),
        # PERF: "coupons available at outlet X" (outlet_id = X OR NULL) for ACTIVE coupons only; tiny partial index.
        Index(
            "ix_coupons_active_outlet",
            "outlet_id",
            "priority",
            postgresql_where=text("status = 'ACTIVE' AND deleted_at IS NULL"),
        ),
    )


class CouponScope(UUIDPrimaryKeyMixin, Base):
    """Restricts a coupon to categories (incl. sub-categories), products or variants."""

    __tablename__ = "coupon_scopes"

    coupon_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("coupons.id", ondelete="CASCADE"), nullable=False)
    scope_type: Mapped[str] = mapped_column(String(16), nullable=False)
    target_id: Mapped[uuid.UUID] = mapped_column(nullable=False)

    __table_args__ = (
        CheckConstraint(_SCOPE, name="scope_type"),
        # PERF: scopes of the coupons being validated (coupon_id leading) + no duplicate scope rows.
        Index("uq_coupon_scopes_target", "coupon_id", "scope_type", "target_id", unique=True),
    )


class CouponCustomer(Base):
    """Allowlist of a targeted coupon."""

    __tablename__ = "coupon_customers"

    coupon_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("coupons.id", ondelete="CASCADE"), primary_key=True)
    customer_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("customers.id", ondelete="CASCADE"), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        # PERF: "targeted coupons for THIS customer" (listing) + FK.
        Index("ix_coupon_customers_customer", "customer_id"),
    )


class CouponRedemption(UUIDPrimaryKeyMixin, Base):
    """One use of a coupon by one customer for one order (reserve -> redeem | release)."""

    __tablename__ = "coupon_redemptions"
    __mapper_args__ = {"eager_defaults": True}  # noqa: RUF012 - SQLAlchemy declarative attribute

    coupon_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("coupons.id", ondelete="RESTRICT"), nullable=False)
    customer_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("customers.id", ondelete="RESTRICT"), nullable=False)
    order_ref: Mapped[str] = mapped_column(String(64), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(80), nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    item_discount_paise: Mapped[int] = mapped_column(Integer, nullable=False)
    delivery_discount_paise: Mapped[int] = mapped_column(Integer, nullable=False)
    amount_paise: Mapped[int] = mapped_column(Integer, nullable=False)
    # what computed the amount: a later engine release or rounding flag change cannot alter a committed amount
    engine_version: Mapped[str] = mapped_column(String(32), nullable=False)
    rounding_strategy: Mapped[str] = mapped_column(String(32), nullable=False)
    reserved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    redeemed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    released_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    release_reason: Mapped[str | None] = mapped_column(String(16), default=None)
    over_limit: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")

    __table_args__ = (
        CheckConstraint(_STATE, name="state"),
        CheckConstraint(
            "item_discount_paise >= 0 AND delivery_discount_paise >= 0 "
            "AND amount_paise = item_discount_paise + delivery_discount_paise",
            name="amounts",
        ),
        # Idempotent reserve: a replayed (coupon, key) finds the existing row (and the DB refuses a duplicate).
        Index("uq_coupon_redemptions_idempotency", "coupon_id", "idempotency_key", unique=True),
        # PERF: lazy release of expired reservations under the coupon lock: only RESERVED rows are in this index.
        Index(
            "ix_coupon_redemptions_reserved_expiry",
            "coupon_id",
            "expires_at",
            postgresql_where=text("state = 'RESERVED'"),
        ),
        # PERF: per-user limit = active uses of THIS coupon by THIS customer.
        Index(
            "ix_coupon_redemptions_customer_active",
            "coupon_id",
            "customer_id",
            postgresql_where=text("state IN ('RESERVED', 'REDEEMED')"),
        ),
        # PERF: usage report (redemptions by day / per coupon over a period).
        Index("ix_coupon_redemptions_redeemed", "redeemed_at", postgresql_where=text("state = 'REDEEMED'")),
    )
