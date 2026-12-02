"""
PURPOSE:    Outlet, OutletTiming, OutletHoliday, DeliveryZone (PostGIS geography, SRID 4326).
LAYER:      modules / outlets (persistence)
DEPENDS ON: GeoAlchemy2, common.base.models
USED BY:    modules.outlets.repository / service / router, modules.catalog (overrides FK), rbac (user_roles FK)

Why geography (not geometry): distances and containment in metres on the real Earth without choosing a projection;
ST_DWithin / ST_Covers / KNN `<->` all have geography implementations backed by GiST.
"""

from __future__ import annotations

import uuid
from datetime import date, time
from typing import Any

from geoalchemy2 import Geography
from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    FetchedValue,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    Time,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.common.base.models import AuditMixin, Base, SoftDeleteMixin, TimestampMixin, UUIDPrimaryKeyMixin
from app.common.static_data.catalog import OutletStatus

_STATUS = "status IN ('" + "', '".join(OutletStatus) + "')"


class Outlet(UUIDPrimaryKeyMixin, TimestampMixin, SoftDeleteMixin, AuditMixin, Base):
    """A kitchen / store that sells and delivers."""

    __tablename__ = "outlets"

    code: Mapped[str] = mapped_column(String(16), nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    address_line: Mapped[str] = mapped_column(Text, nullable=False)
    city: Mapped[str] = mapped_column(String(80), nullable=False)
    state_code: Mapped[str] = mapped_column(String(2), nullable=False)  # GST state code, e.g. "29" (Karnataka)
    pincode: Mapped[str] = mapped_column(String(6), nullable=False)
    location: Mapped[Any] = mapped_column(
        Geography(geometry_type="POINT", srid=4326, spatial_index=False), nullable=False
    )
    timezone: Mapped[str] = mapped_column(String(64), nullable=False, default="Asia/Kolkata")
    fssai_number: Mapped[str] = mapped_column(String(14), nullable=False)
    gstin: Mapped[str] = mapped_column(String(15), nullable=False)
    # 7c-2: the invoice number prefix (`BLR1/2627/000123`): 1-4 characters starting with a letter, or (not given) 4
    # digits from the DB sequence `outlet_invoice_series_seq` (server default): the two forms never collide.
    invoice_series: Mapped[str] = mapped_column(String(4), nullable=False, server_default=FetchedValue())
    is_open: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    auto_accept: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default=OutletStatus.DRAFT)

    __table_args__ = (
        CheckConstraint(_STATUS, name="status"),
        CheckConstraint("fssai_number ~ '^[0-9]{14}$'", name="fssai_format"),
        CheckConstraint("gstin ~ '^[0-9]{2}[A-Z0-9]{13}$'", name="gstin_format"),
        # RULE (5a-1): a GSTIN's first two digits are its state; the outlet's GSTIN must belong to the outlet's state.
        # Added NOT VALID by migration 0017 (enforced for every new write; existing rows were LISTED, not changed).
        CheckConstraint("left(gstin, 2) = state_code", name="gstin_matches_state"),
        CheckConstraint("invoice_series ~ '^([A-Z][A-Z0-9]{0,3}|[0-9]{4})$'", name="invoice_series_format"),
        # RULE (7c-2, migration 0033 CONCURRENTLY): a series is unique across outlets (deleted ones too: their
        # invoices keep the numbers), so invoice numbers are unique per GSTIN per financial year.
        Index("uq_outlets_invoice_series", "invoice_series", unique=True),
        # RULE + PERF: outlet by code (admin lookup); unique among live outlets.
        Index("uq_outlets_code", "code", unique=True, postgresql_where=text("deleted_at IS NULL")),
        # PERF: customer "nearby outlets" (ST_DWithin + KNN <->) over ACTIVE outlets only.
        Index(
            "ix_outlets_location_active",
            "location",
            postgresql_using="gist",
            postgresql_where=text("status = 'ACTIVE' AND deleted_at IS NULL"),
        ),
    )


class OutletTiming(UUIDPrimaryKeyMixin, Base):
    """
    One opening window on a weekday (0 = Monday). `closes_at <= opens_at` means the window runs past midnight.

    A day may have several windows (lunch + dinner).
    """

    __tablename__ = "outlet_timings"

    outlet_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("outlets.id", ondelete="CASCADE"), nullable=False)
    weekday: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    opens_at: Mapped[time] = mapped_column(Time, nullable=False)
    closes_at: Mapped[time] = mapped_column(Time, nullable=False)

    __table_args__ = (
        CheckConstraint("weekday BETWEEN 0 AND 6", name="weekday"),
        CheckConstraint("opens_at <> closes_at", name="non_empty"),
        # RULE + PERF: no duplicate windows; leading column = "timings of an outlet" (FK index too).
        Index("uq_outlet_timings_window", "outlet_id", "weekday", "opens_at", unique=True),
    )


class OutletHoliday(UUIDPrimaryKeyMixin, Base):
    """A local date on which the outlet is closed all day."""

    __tablename__ = "outlet_holidays"

    outlet_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("outlets.id", ondelete="CASCADE"), nullable=False)
    day: Mapped[date] = mapped_column(Date, nullable=False)
    reason: Mapped[str | None] = mapped_column(String(200), default=None)

    __table_args__ = (
        # RULE + PERF: one row per outlet per day; serves "is today a holiday" and the FK.
        Index("uq_outlet_holidays_day", "outlet_id", "day", unique=True),
    )


class DeliveryZone(UUIDPrimaryKeyMixin, TimestampMixin, AuditMixin, Base):
    """A polygon an outlet delivers to, with its fee, minimum order and ETA."""

    __tablename__ = "delivery_zones"

    outlet_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("outlets.id", ondelete="CASCADE"), nullable=False)
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    area: Mapped[Any] = mapped_column(
        Geography(geometry_type="POLYGON", srid=4326, spatial_index=False), nullable=False
    )
    fee_paise: Mapped[int] = mapped_column(Integer, nullable=False)
    min_order_paise: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    eta_minutes: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")

    __table_args__ = (
        CheckConstraint("fee_paise >= 0 AND min_order_paise >= 0", name="money_non_negative"),
        CheckConstraint("eta_minutes BETWEEN 1 AND 300", name="eta"),
        # PERF: serviceability = "active zones that cover this point" (ST_Covers on GiST).
        Index("ix_delivery_zones_area_active", "area", postgresql_using="gist", postgresql_where=text("is_active")),
        # PERF: zones of an outlet (admin list) + FK.
        Index("ix_delivery_zones_outlet_id", "outlet_id"),
    )
