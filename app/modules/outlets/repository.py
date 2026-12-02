"""
PURPOSE:    Outlet data access incl. the spatial queries: nearby (ST_DWithin + KNN), serviceability (ST_Covers),
            polygon validation (ST_IsValid), coordinates and GeoJSON out.
LAYER:      modules / outlets (persistence)
DEPENDS ON: SQLAlchemy, PostGIS functions, modules.outlets.models
USED BY:    modules.outlets.service, modules.outlets.router_customer, modules.catalog (outlet visibility)
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

import orjson
from sqlalchemy import delete, func, literal_column, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from app.common.base.repository import BaseRepository
from app.common.static_data.catalog import OutletStatus
from app.modules.outlets.hours import Window
from app.modules.outlets.models import DeliveryZone, Outlet, OutletHoliday, OutletTiming

# A WGS84 point as geography from bind parameters (the CASTs let asyncpg infer float8).
POINT_SQL = "CAST(ST_SetSRID(ST_MakePoint(CAST(:lng AS float8), CAST(:lat AS float8)), 4326) AS geography)"
LAT = func.ST_Y(func.geometry(Outlet.location)).label("lat")
LNG = func.ST_X(func.geometry(Outlet.location)).label("lng")
# Literal (not a bind param) so the partial GiST index `WHERE status = 'ACTIVE'` stays provable in generic plans.
ACTIVE: ColumnElement[str] = literal_column(f"'{OutletStatus.ACTIVE.value}'")


@dataclass(frozen=True, slots=True)
class OutletRow:
    """An outlet with its coordinates decoded."""

    outlet: Outlet
    lat: float
    lng: float
    distance_m: float | None = None


@dataclass(frozen=True, slots=True)
class ZoneRow:
    """A zone with its polygon as GeoJSON."""

    zone: DeliveryZone
    geojson: dict[str, Any]


@dataclass(frozen=True, slots=True)
class ServiceableZone:
    """A zone covering the customer's point, with its outlet."""

    zone_id: uuid.UUID
    zone_name: str
    fee_paise: int
    min_order_paise: int
    eta_minutes: int
    outlet: Outlet


class OutletRepository(BaseRepository[Outlet]):
    """Outlets + timings, holidays and zones."""

    model = Outlet

    def __init__(self, session: AsyncSession) -> None:
        super().__init__(session)

    # ------------------------------------------------------------ outlets
    async def get_with_coords(self, outlet_id: uuid.UUID) -> OutletRow | None:
        """Outlet + lat/lng. PERF: PK."""
        row = (
            await self.session.execute(
                select(Outlet, LAT, LNG).where(Outlet.id == outlet_id, Outlet.deleted_at.is_(None))
            )
        ).one_or_none()
        return OutletRow(row[0], float(row.lat), float(row.lng)) if row else None

    async def list_with_coords(self, *, status: str | None, limit: int) -> list[OutletRow]:
        """Admin list, newest first."""
        stmt = select(Outlet, LAT, LNG).where(Outlet.deleted_at.is_(None)).order_by(Outlet.id.desc()).limit(limit)
        if status:
            stmt = stmt.where(Outlet.status == status)
        return [OutletRow(r[0], float(r.lat), float(r.lng)) for r in (await self.session.execute(stmt)).all()]

    async def get_by_code(self, code: str) -> Outlet | None:
        """PERF: uq_outlets_code (partial)."""
        return (await self.session.scalars(self._select().where(Outlet.code == code))).one_or_none()

    async def get_active(self, outlet_id: uuid.UUID) -> Outlet | None:
        """Customer-visible outlet (ACTIVE, not deleted). PERF: PK."""
        stmt = self._select().where(Outlet.id == outlet_id, Outlet.status == ACTIVE)
        return (await self.session.scalars(stmt)).one_or_none()

    async def nearby(self, *, lat: float, lng: float, radius_m: float, limit: int) -> list[OutletRow]:
        """
        ACTIVE outlets within `radius_m`, nearest first (1 query).

        PERF: ix_outlets_location_active (GiST, partial): ST_DWithin prunes with the index and `<->` (KNN) orders
              by distance from the same index.
        """
        stmt = (
            select(Outlet, LAT, LNG, func.ST_Distance(Outlet.location, text(POINT_SQL)).label("distance_m"))
            .where(
                Outlet.status == ACTIVE,
                Outlet.deleted_at.is_(None),
                func.ST_DWithin(Outlet.location, text(POINT_SQL), text("CAST(:radius AS float8)")),
            )
            .order_by(Outlet.location.op("<->")(text(POINT_SQL)))
            .limit(limit)
        )
        rows = (await self.session.execute(stmt, {"lat": lat, "lng": lng, "radius": radius_m})).all()
        return [OutletRow(r[0], float(r.lat), float(r.lng), float(r.distance_m)) for r in rows]

    # ------------------------------------------------------------ hours
    async def windows_and_holidays(
        self, outlet_ids: Sequence[uuid.UUID], *, around: date
    ) -> tuple[dict[uuid.UUID, list[Window]], dict[uuid.UUID, list[date]]]:
        """Timings + holidays (yesterday..tomorrow) for many outlets: 2 queries, no N+1."""
        windows: dict[uuid.UUID, list[Window]] = {oid: [] for oid in outlet_ids}
        holidays: dict[uuid.UUID, list[date]] = {oid: [] for oid in outlet_ids}
        if not outlet_ids:
            return windows, holidays
        timings = await self.session.scalars(select(OutletTiming).where(OutletTiming.outlet_id.in_(outlet_ids)))
        for t in timings.all():
            windows[t.outlet_id].append(Window(t.weekday, t.opens_at, t.closes_at))
        days = await self.session.scalars(
            select(OutletHoliday).where(
                OutletHoliday.outlet_id.in_(outlet_ids),
                OutletHoliday.day.between(around - timedelta(days=1), around + timedelta(days=1)),
            )
        )
        for h in days.all():
            holidays[h.outlet_id].append(h.day)
        return windows, holidays

    async def timings(self, outlet_id: uuid.UUID) -> Sequence[OutletTiming]:
        """Weekly schedule. PERF: uq_outlet_timings_window (leading outlet_id)."""
        return (
            await self.session.scalars(
                select(OutletTiming)
                .where(OutletTiming.outlet_id == outlet_id)
                .order_by(OutletTiming.weekday, OutletTiming.opens_at)
            )
        ).all()

    async def replace_timings(self, outlet_id: uuid.UUID, windows: list[Window]) -> None:
        """Replace the whole weekly schedule (one transaction)."""
        await self.session.execute(delete(OutletTiming).where(OutletTiming.outlet_id == outlet_id))
        self.session.add_all(
            [
                OutletTiming(outlet_id=outlet_id, weekday=w.weekday, opens_at=w.opens_at, closes_at=w.closes_at)
                for w in windows
            ]
        )
        await self.session.flush()

    async def holidays(self, outlet_id: uuid.UUID) -> Sequence[OutletHoliday]:
        """Holidays, soonest first."""
        return (
            await self.session.scalars(
                select(OutletHoliday).where(OutletHoliday.outlet_id == outlet_id).order_by(OutletHoliday.day)
            )
        ).all()

    # ------------------------------------------------------------ zones
    async def polygon_problem(self, wkt: str) -> str | None:
        """None if valid, else Postgres' explanation (ST_IsValidReason): the authoritative topology check."""
        row = (
            await self.session.execute(
                text(
                    "SELECT ST_IsValid(g) AS ok, ST_IsValidReason(g) AS reason, ST_Area(g::geography) AS area "
                    "FROM (SELECT ST_GeomFromText(:wkt, 4326) AS g) s"
                ),
                {"wkt": wkt},
            )
        ).one()
        if not row.ok:
            return str(row.reason)
        if float(row.area) < 1000:  # m²: smaller than ~30 m x 30 m is a drawing mistake
            return "Polygon area is too small"
        return None

    async def zones(self, outlet_id: uuid.UUID) -> list[ZoneRow]:
        """Zones of an outlet with GeoJSON. PERF: ix_delivery_zones_outlet_id."""
        rows = (
            await self.session.execute(
                select(DeliveryZone, func.ST_AsGeoJSON(DeliveryZone.area).label("geojson"))
                .where(DeliveryZone.outlet_id == outlet_id)
                .order_by(DeliveryZone.name)
            )
        ).all()
        return [ZoneRow(r[0], orjson.loads(r.geojson)) for r in rows]

    async def zone(self, outlet_id: uuid.UUID, zone_id: uuid.UUID) -> DeliveryZone | None:
        """One zone of one outlet (IDOR-safe)."""
        return (
            await self.session.scalars(
                select(DeliveryZone).where(DeliveryZone.id == zone_id, DeliveryZone.outlet_id == outlet_id)
            )
        ).one_or_none()

    async def serviceable(self, *, lat: float, lng: float) -> list[ServiceableZone]:
        """
        Active zones of ACTIVE outlets covering the point, fastest then cheapest first (1 query).

        PERF: ix_delivery_zones_area_active (GiST, partial on is_active): ST_Covers is index-assisted.
        """
        stmt = (
            select(DeliveryZone, Outlet)
            .join(Outlet, Outlet.id == DeliveryZone.outlet_id)
            .where(
                DeliveryZone.is_active,  # plain boolean: matches the partial index predicate `WHERE is_active`
                Outlet.status == ACTIVE,
                Outlet.deleted_at.is_(None),
                func.ST_Covers(DeliveryZone.area, text(POINT_SQL)),
            )
            .order_by(DeliveryZone.eta_minutes, DeliveryZone.fee_paise)
        )
        rows = (await self.session.execute(stmt, {"lat": lat, "lng": lng})).all()
        return [ServiceableZone(z.id, z.name, z.fee_paise, z.min_order_paise, z.eta_minutes, o) for z, o in rows]
