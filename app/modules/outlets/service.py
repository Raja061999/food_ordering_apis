"""
PURPOSE:    Outlet use cases: create / update / open-close / soft delete, weekly timings, holidays, delivery zones
            (admin, audited), plus nearby outlets and serviceability (customer, read-only).
LAYER:      modules / outlets (application service)
DEPENDS ON: modules.outlets.repository (PostGIS queries), modules.audit (@audit_log), common.events (EventBus)
USED BY:    modules.outlets.router_admin, modules.outlets.router_customer

RULE: every admin write goes through @audit_log (change + audit row in ONE transaction).
RULE: writes that change what customers see in the catalog (status, open/close, delete) publish
      CatalogChanged(outlet_id) AFTER COMMIT, which bumps that outlet's catalog cache version.
RULE: zone polygons are validated twice: shape in pydantic (closed ring, ranges, size) and topology in PostGIS
      (ST_IsValid: no self-intersection) before insert -> 422 INVALID_GEOMETRY with Postgres' reason.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime
from itertools import pairwise
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.common.base.service import BaseService
from app.common.static_data.catalog import NEARBY_MAX_RESULTS, OutletStatus
from app.common.static_data.error_codes import ErrorCode
from app.common.static_data.gst_states import gstin_matches_state
from app.core.container import AppContainer
from app.core.exceptions import AppError, ConflictError, InvalidInputError, NotFoundError
from app.core.uow import UnitOfWork
from app.modules.audit.decorator import audit_log
from app.modules.auth.principal import Principal
from app.modules.catalog.events import CatalogChanged
from app.modules.invoices.errors import InvoiceSeriesLockedError
from app.modules.invoices.models import Invoice
from app.modules.outlets.geo import GeoJsonPolygon, point_ewkt
from app.modules.outlets.hours import Window, is_open_now
from app.modules.outlets.models import DeliveryZone, Outlet, OutletHoliday
from app.modules.outlets.repository import OutletRepository, OutletRow, ServiceableZone, ZoneRow
from app.modules.rbac.effective import OutletScope


class InvalidGeometryError(AppError):
    """422 INVALID_GEOMETRY (self-intersecting, degenerate or tiny polygon)."""

    code = ErrorCode.INVALID_GEOMETRY


_OUTLET_FIELDS = (
    "name",
    "address_line",
    "timezone",
    "fssai_number",
    "gstin",
    "auto_accept",
    "status",
    "invoice_series",
)


@dataclass(frozen=True, slots=True)
class NearbyOutlet:
    """Nearby result with live open state."""

    row: OutletRow
    open_now: bool


@dataclass(frozen=True, slots=True)
class ServiceOption:
    """One way to deliver to the point."""

    zone: ServiceableZone
    open_now: bool


class OutletService(BaseService):
    """Outlet use cases for one actor (admin) or anonymous reads (customer: actor=None)."""

    def __init__(self, uow: UnitOfWork, container: AppContainer, actor: Principal | None = None) -> None:
        super().__init__(uow)
        self.container = container
        self._actor = actor

    @property
    def actor(self) -> Principal:
        """The admin performing a write (required by @audit_log)."""
        if self._actor is None:
            raise RuntimeError("admin write without an actor")
        return self._actor

    @property
    def outlets(self) -> OutletRepository:
        return self.uow.repo(OutletRepository)

    # ------------------------------------------------------------ admin reads
    async def get(self, outlet_id: uuid.UUID) -> OutletRow:
        """Outlet with coordinates, or 404."""
        row = await self.outlets.get_with_coords(outlet_id)
        if row is None:
            raise NotFoundError("Outlet not found")
        return row

    async def list_outlets(self, *, scope: OutletScope, status: str | None, limit: int) -> list[OutletRow]:
        """Outlets the caller may see (global grant: all; outlet-scoped grant: only those outlets)."""
        rows = await self.outlets.list_with_coords(status=status, limit=limit if scope.only is None else 500)
        return [r for r in rows if scope.contains(str(r.outlet.id))][:limit]

    async def timings(self, outlet_id: uuid.UUID) -> list[Window]:
        await self.get(outlet_id)
        return [Window(t.weekday, t.opens_at, t.closes_at) for t in await self.outlets.timings(outlet_id)]

    async def holidays(self, outlet_id: uuid.UUID) -> list[OutletHoliday]:
        await self.get(outlet_id)
        return list(await self.outlets.holidays(outlet_id))

    async def zones(self, outlet_id: uuid.UUID) -> list[ZoneRow]:
        await self.get(outlet_id)
        return await self.outlets.zones(outlet_id)

    # ------------------------------------------------------------ outlet writes
    @audit_log("outlet.create", entity="outlet", entity_arg=None, snapshot="_snapshot")
    async def create(self, *, data: dict[str, Any]) -> Outlet:
        """New DRAFT outlet (customers cannot see it until status=ACTIVE)."""
        if await self.outlets.get_by_code(data["code"]):
            raise ConflictError("An outlet with this code already exists.")
        lat, lng = data.pop("lat"), data.pop("lng")
        if data.get("invoice_series") is None:
            data.pop("invoice_series", None)  # 7c-2: the DB assigns 4 digits (outlet_invoice_series_seq)
        outlet = Outlet(
            **data,
            location=point_ewkt(lat, lng),
            status=OutletStatus.DRAFT,
            is_open=False,
            created_by=self.actor.subject_id,
        )
        self.uow.session.add(outlet)
        try:
            await self.uow.session.flush()
        except IntegrityError as exc:  # uq_outlets_code / uq_outlets_invoice_series (a concurrent create)
            raise ConflictError("An outlet with this code or invoice series already exists.") from exc
        await self.uow.session.refresh(outlet)  # the server-assigned invoice_series
        return outlet

    @audit_log("outlet.update", entity="outlet", entity_arg="outlet_id", snapshot="_snapshot")
    async def update(self, *, outlet_id: uuid.UUID, changes: dict[str, Any]) -> Outlet:
        """Partial update (only sent fields)."""
        outlet = await self._lock(outlet_id)
        if (
            "gstin" in changes
            and changes["gstin"] is not None
            and not gstin_matches_state(changes["gstin"], outlet.state_code)
        ):
            raise InvalidInputError("gstin must start with the outlet's state_code")  # RULE (5a-1); DB CHECK backs it
        series = changes.get("invoice_series")
        if series is not None and series != outlet.invoice_series:
            if await self.uow.session.scalar(select(Invoice.id).where(Invoice.outlet_id == outlet_id).limit(1)):
                raise InvoiceSeriesLockedError()  # RULE (7c-2): one series per outlet once numbers are out
            if await self.uow.session.scalar(select(Outlet.id).where(Outlet.invoice_series == series)):
                raise ConflictError("Another outlet uses this invoice series.")  # uq_outlets_invoice_series backs it
        lat, lng = changes.pop("lat", None), changes.pop("lng", None)
        if lat is not None and lng is not None:
            outlet.location = point_ewkt(lat, lng)
        for key, value in changes.items():
            if key in _OUTLET_FIELDS:
                setattr(outlet, key, value)
        if outlet.status != OutletStatus.ACTIVE:
            outlet.is_open = False  # RULE: only ACTIVE outlets can be open
        outlet.updated_by = self.actor.subject_id
        try:
            async with self.uow.session.begin_nested():
                await self.uow.session.flush()
        except IntegrityError as exc:  # uq_outlets_invoice_series under a concurrent change
            raise ConflictError("Another outlet uses this invoice series.") from exc
        self._catalog_changed(outlet_id, "outlet.update")
        return outlet

    @audit_log("outlet.open_state", entity="outlet", entity_arg="outlet_id", snapshot="_snapshot")
    async def set_open(self, *, outlet_id: uuid.UUID, is_open: bool) -> Outlet:
        """Manual open/close switch (still subject to timings and holidays for 'open now')."""
        outlet = await self._lock(outlet_id)
        if is_open and outlet.status != OutletStatus.ACTIVE:
            raise ConflictError("Only an ACTIVE outlet can be opened.")
        outlet.is_open = is_open
        outlet.updated_by = self.actor.subject_id
        await self.uow.session.flush()
        self._catalog_changed(outlet_id, "outlet.open_state")
        return outlet

    @audit_log("outlet.delete", entity="outlet", entity_arg="outlet_id", snapshot="_snapshot")
    async def delete(self, *, outlet_id: uuid.UUID) -> None:
        """Soft delete (orders/roles referencing it stay valid); hidden from customers and lists."""
        outlet = await self._lock(outlet_id)
        outlet.is_open = False
        await self.outlets.soft_delete(outlet, actor_id=self.actor.subject_id)
        self._catalog_changed(outlet_id, "outlet.delete")

    # ------------------------------------------------------------ hours
    @audit_log("outlet.timings.replace", entity="outlet", entity_arg="outlet_id", snapshot="_snapshot_hours")
    async def replace_timings(self, *, outlet_id: uuid.UUID, windows: list[Window]) -> list[Window]:
        """Replace the weekly schedule. Overlapping windows on the same weekday are rejected."""
        await self._lock(outlet_id)
        _reject_overlaps(windows)
        await self.outlets.replace_timings(outlet_id, windows)
        return windows

    @audit_log("outlet.holiday.add", entity="outlet", entity_arg="outlet_id", snapshot="_snapshot_hours")
    async def add_holiday(self, *, outlet_id: uuid.UUID, day: date, reason: str | None) -> OutletHoliday:
        await self._lock(outlet_id)
        holiday = OutletHoliday(outlet_id=outlet_id, day=day, reason=reason)
        self.uow.session.add(holiday)
        try:
            await self.uow.session.flush()
        except IntegrityError as exc:  # uq_outlet_holidays_day
            raise ConflictError("This day is already a holiday.") from exc
        return holiday

    @audit_log("outlet.holiday.delete", entity="outlet", entity_arg="outlet_id", snapshot="_snapshot_hours")
    async def delete_holiday(self, *, outlet_id: uuid.UUID, holiday_id: uuid.UUID) -> None:
        await self._lock(outlet_id)
        holiday = await self.uow.session.get(OutletHoliday, holiday_id)
        if holiday is None or holiday.outlet_id != outlet_id:  # IDOR: another outlet's holiday -> 404
            raise NotFoundError("Holiday not found")
        await self.uow.session.delete(holiday)
        await self.uow.session.flush()

    # ------------------------------------------------------------ zones
    @audit_log("outlet.zone.create", entity="delivery_zone", entity_arg=None, snapshot="_snapshot_zone")
    async def create_zone(self, *, outlet_id: uuid.UUID, data: dict[str, Any], area: GeoJsonPolygon) -> DeliveryZone:
        await self._lock(outlet_id)
        zone = DeliveryZone(
            outlet_id=outlet_id, area=await self._valid_area(area), created_by=self.actor.subject_id, **data
        )
        self.uow.session.add(zone)
        await self.uow.session.flush()
        return zone

    @audit_log("outlet.zone.update", entity="delivery_zone", entity_arg="zone_id", snapshot="_snapshot_zone")
    async def update_zone(
        self, *, outlet_id: uuid.UUID, zone_id: uuid.UUID, data: dict[str, Any], area: GeoJsonPolygon
    ) -> DeliveryZone:
        zone = await self._zone(outlet_id, zone_id)
        zone.area = await self._valid_area(area)
        for key, value in data.items():
            setattr(zone, key, value)
        zone.updated_by = self.actor.subject_id
        await self.uow.session.flush()
        return zone

    @audit_log("outlet.zone.delete", entity="delivery_zone", entity_arg="zone_id", snapshot="_snapshot_zone")
    async def delete_zone(self, *, outlet_id: uuid.UUID, zone_id: uuid.UUID) -> None:
        zone = await self._zone(outlet_id, zone_id)
        await self.uow.session.delete(zone)
        await self.uow.session.flush()

    # ------------------------------------------------------------ customer reads
    async def nearby(self, *, lat: float, lng: float, radius_km: float) -> list[NearbyOutlet]:
        """ACTIVE outlets within radius, nearest first, with live open state (3 queries: outlets, timings, days)."""
        rows = await self.outlets.nearby(lat=lat, lng=lng, radius_m=radius_km * 1000, limit=NEARBY_MAX_RESULTS)
        opens = await self._open_now([r.outlet for r in rows])
        return [NearbyOutlet(r, opens[r.outlet.id]) for r in rows]

    async def serviceability(self, *, lat: float, lng: float) -> list[ServiceOption]:
        """Zones covering the point (fastest first), each with its outlet's live open state."""
        zones = await self.outlets.serviceable(lat=lat, lng=lng)
        opens = await self._open_now(list({z.outlet.id: z.outlet for z in zones}.values()))
        return [ServiceOption(z, opens[z.outlet.id]) for z in zones]

    async def _open_now(self, outlets: list[Outlet]) -> dict[uuid.UUID, bool]:
        now = datetime.now(UTC)
        windows, holidays = await self.outlets.windows_and_holidays([o.id for o in outlets], around=now.date())
        return {
            o.id: is_open_now(
                now_utc=now,
                timezone=o.timezone,
                manual_open=o.is_open,
                active=o.status == OutletStatus.ACTIVE,
                windows=windows[o.id],
                holidays=holidays[o.id],
            )
            for o in outlets
        }

    # ------------------------------------------------------------ helpers
    async def _lock(self, outlet_id: uuid.UUID) -> Outlet:
        """SAFETY: row lock so concurrent edits of one outlet serialize (and its children see a live parent)."""
        outlet = await self.outlets.get(outlet_id, for_update=True)
        if outlet is None:
            raise NotFoundError("Outlet not found")
        return outlet

    async def _zone(self, outlet_id: uuid.UUID, zone_id: uuid.UUID) -> DeliveryZone:
        await self._lock(outlet_id)
        zone = await self.outlets.zone(outlet_id, zone_id)
        if zone is None:
            raise NotFoundError("Delivery zone not found")
        return zone

    async def _valid_area(self, area: GeoJsonPolygon) -> str:
        wkt = area.to_wkt()
        problem = await self.outlets.polygon_problem(wkt)
        if problem:
            raise InvalidGeometryError(f"Invalid zone polygon: {problem}")
        return f"SRID=4326;{wkt}"

    def _catalog_changed(self, outlet_id: uuid.UUID, reason: str) -> None:
        bus = self.container.events

        async def publish() -> None:
            await bus.publish(CatalogChanged(outlet_id=outlet_id, reason=reason))

        self.uow.after_commit(publish)

    # ------------------------------------------------------------ audit snapshots (no secrets)
    async def _snapshot(self, outlet_id: uuid.UUID) -> dict[str, Any] | None:
        row = await self.outlets.get_with_coords(outlet_id)
        if row is None:
            return None
        o = row.outlet
        return {
            "code": o.code,
            **{f: getattr(o, f) for f in _OUTLET_FIELDS},
            "is_open": o.is_open,
            "lat": row.lat,
            "lng": row.lng,
        }

    async def _snapshot_hours(self, outlet_id: uuid.UUID) -> dict[str, Any] | None:
        timings = await self.outlets.timings(outlet_id)
        holidays = await self.outlets.holidays(outlet_id)
        return {
            "timings": [[t.weekday, t.opens_at.isoformat(), t.closes_at.isoformat()] for t in timings],
            "holidays": [h.day.isoformat() for h in holidays],
        }

    async def _snapshot_zone(self, zone_id: uuid.UUID) -> dict[str, Any] | None:
        zone = await self.uow.session.get(DeliveryZone, zone_id, populate_existing=True)
        if zone is None:
            return None
        return {
            "outlet_id": zone.outlet_id,
            "name": zone.name,
            "fee_paise": zone.fee_paise,
            "min_order_paise": zone.min_order_paise,
            "eta_minutes": zone.eta_minutes,
            "is_active": zone.is_active,
        }


def _minutes(t: Any) -> int:
    return int(t.hour) * 60 + int(t.minute)


def _reject_overlaps(windows: list[Window]) -> None:
    """RULE: windows on the same weekday must not overlap (overnight windows run to 24:00 on their start day)."""
    by_day: dict[int, list[tuple[int, int]]] = {}
    for w in windows:
        end = 24 * 60 if w.overnight else _minutes(w.closes_at)
        by_day.setdefault(w.weekday, []).append((_minutes(w.opens_at), end))
    for day, spans in by_day.items():
        spans.sort()
        for (_, prev_end), (start, _) in pairwise(spans):
            if start < prev_end:
                raise AppError(f"Opening windows overlap on weekday {day}.")
