"""
PURPOSE:    Customer account (customer surface, JWT aud="customer"), its delivery addresses, and identity tombstones of
            deleted accounts.
LAYER:      modules / customers (persistence)
DEPENDS ON: common.base.models, modules.auth.subject, geoalchemy2
USED BY:    modules/auth (customer auth service), modules.customers (profile / address services), app.db_models

RULE: phone (E.164) is the primary identity and is unique among non-deleted customers; email is optional,
      stored lower-cased, unique when present. A deleted account frees both (partial unique indexes) but leaves a
      keyed-HMAC TOMBSTONE of each, so per-user coupon limits / first-order rules cannot be reset by delete +
      re-register (5b consults it).
PII: address lines, landmark, pincode and location are personal data: never logged (logging redacts these keys; the
     DB profiler logs parameter TYPES only).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from geoalchemy2 import Geography
from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, Index, String, Uuid, func, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column

from app.common.base.models import AuditMixin, Base, SoftDeleteMixin, TimestampMixin, UUIDPrimaryKeyMixin
from app.common.static_data.allergens import Allergen
from app.common.static_data.diet import DietPreference
from app.modules.auth.subject import STATUS_CHECK, AuthSubjectMixin

_DIET_CHECK = "diet_preference IS NULL OR diet_preference IN ('" + "', '".join(DietPreference) + "')"
_ALLERGENS_CHECK = "allergens <@ ARRAY['" + "', '".join(Allergen) + "']::varchar[]"


class Customer(UUIDPrimaryKeyMixin, AuthSubjectMixin, TimestampMixin, SoftDeleteMixin, AuditMixin, Base):
    """A customer who orders online."""

    __tablename__ = "customers"

    # NULL only for a deleted (scrubbed) account: CHECK phone_present (5a-1 erasure)
    phone: Mapped[str | None] = mapped_column(String(16), default=None)
    email: Mapped[str | None] = mapped_column(String(254), default=None)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    phone_verified_at: Mapped[datetime | None] = mapped_column(default=None)
    diet_preference: Mapped[str | None] = mapped_column(String(12), default=None)
    allergens: Mapped[list[str]] = mapped_column(
        ARRAY(String(24)), nullable=False, default=list, server_default=text("'{}'::varchar[]")
    )
    # Deleted accounts this identity (phone / email) belonged to, found through the tombstones when the phone is
    # verified or a contact change is confirmed. Per-user coupon limits and the first-order rule count them too.
    linked_customer_ids: Mapped[list[uuid.UUID]] = mapped_column(
        ARRAY(Uuid()), nullable=False, default=list, server_default=text("'{}'::uuid[]")
    )

    __table_args__ = (
        CheckConstraint(STATUS_CHECK, name="status"),
        CheckConstraint(_DIET_CHECK, name="diet_preference"),
        CheckConstraint(_ALLERGENS_CHECK, name="allergens"),
        CheckConstraint("phone IS NOT NULL OR deleted_at IS NOT NULL", name="phone_present"),
        # PERF: login / registration lookup by phone; partial so a soft-deleted account frees its number.
        Index("uq_customers_phone", "phone", unique=True, postgresql_where=text("deleted_at IS NULL")),
        # PERF: login by email; partial: most customers have no email, and deleted ones free theirs.
        Index(
            "uq_customers_email",
            "email",
            unique=True,
            postgresql_where=text("email IS NOT NULL AND deleted_at IS NULL"),
        ),
    )


class CustomerAddress(UUIDPrimaryKeyMixin, TimestampMixin, SoftDeleteMixin, Base):
    """
    A delivery address. At most ADDRESS_MAX_PER_CUSTOMER live ones; exactly one default while any exist.

    RULE: every write runs under the customer-row lock (lock order: customer -> carts -> addresses, CONCURRENCY.md).
    No GiST index here: zone lookup probes the ZONES' GiST index with this point.
    """

    __tablename__ = "customer_addresses"

    customer_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("customers.id", ondelete="CASCADE"), nullable=False)
    label: Mapped[str] = mapped_column(String(40), nullable=False)
    line1: Mapped[str] = mapped_column(String(200), nullable=False)
    line2: Mapped[str | None] = mapped_column(String(200), default=None)
    landmark: Mapped[str | None] = mapped_column(String(120), default=None)
    city: Mapped[str] = mapped_column(String(80), nullable=False)
    pincode: Mapped[str] = mapped_column(String(6), nullable=False)
    state_code: Mapped[str] = mapped_column(String(2), nullable=False)  # GST state code (static_data.gst_states)
    location: Mapped[Any] = mapped_column(
        Geography(geometry_type="POINT", srid=4326, spatial_index=False), nullable=False
    )
    is_default: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")

    __table_args__ = (
        CheckConstraint("pincode ~ '^[1-9][0-9]{5}$'", name="pincode_format"),
        CheckConstraint("state_code ~ '^[0-9]{2}$'", name="state_code_format"),
        # PERF: "my addresses" (newest first), the live count for the cap, and "promote the most recent remaining
        # address" when the default is deleted: all one range scan of this partial index.
        Index(
            "ix_customer_addresses_customer_live",
            "customer_id",
            text("created_at DESC"),
            postgresql_where=text("deleted_at IS NULL"),
        ),
        # RULE: one default per customer (checked row by row, so default changes are TWO statements in one
        # transaction under the customer lock: unset the old one, then set the new one).
        Index(
            "uq_customer_addresses_default",
            "customer_id",
            unique=True,
            postgresql_where=text("is_default AND deleted_at IS NULL"),
        ),
    )


class IdentityTombstone(UUIDPrimaryKeyMixin, Base):
    """
    Keyed HMAC of a deleted account's phone / email (key id stored, like OTPs: rotation-safe lookups).

    5b: the first-order-only rule and per-user coupon limits look the NEW account's identifiers up here.
    """

    __tablename__ = "customer_identity_tombstones"

    kind: Mapped[str] = mapped_column(String(8), nullable=False)
    key_id: Mapped[str] = mapped_column(String(32), nullable=False)
    identifier_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    customer_id: Mapped[uuid.UUID] = mapped_column(nullable=False)  # the deleted account (no FK: may be anonymized)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        CheckConstraint("kind IN ('PHONE', 'EMAIL')", name="kind"),
        # PERF: 5b "was this phone / email ever used by a deleted account?" (hashes under every configured key)
        Index("ix_customer_identity_tombstones_hash", "identifier_hash"),
    )
