"""
PURPOSE:    The kitchen's staff use cases (7a): the ticket queue, a chef's claim / start / done, void, reprint,
            priority; chef profiles (skills, shift); stations; station routing of categories / products. Every write
            is audited (@audit_log: the audit row and the change commit together).
LAYER:      modules / kitchen (application)
DEPENDS ON: kitchen (tickets, states, events, models, errors), orders.states, audit, rbac (EffectivePermissions)
USED BY:    kitchen.router_admin

CONCURRENCY:
  - claim: the oldest highest-priority QUEUED, unassigned ticket the chef can cook, `FOR UPDATE SKIP LOCKED`: two
    chefs claiming at once get two different tickets (or one gets none), never the same one, and nobody waits.
  - start / done / void: order row FIRST, then the ticket (LOCK ORDER, CONCURRENCY.md), because the order follows
    its tickets (kitchen.tickets.advance_order) and a cancel voids them under the same order lock.
RULES: a chef works their own tickets; a ticket assigned to someone else -> 409 KOT_ASSIGNED_TO_OTHER unless the
       caller holds kitchen:manage at the outlet. An unassigned ticket a chef starts becomes theirs.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import Any

from sqlalchemy import func, select

from app.common.static_data.kitchen import DEFAULT_STATION, OPEN_KOT_STATUSES, KotEvent, KotPriority, KotStatus
from app.common.static_data.order_status import OrderStatus
from app.common.static_data.permissions_catalogue import Permission
from app.core.container import AppContainer
from app.core.exceptions import ConflictError, NotFoundError
from app.core.uow import UnitOfWork
from app.modules.admin_users.models import AdminUser
from app.modules.audit.decorator import audit_log
from app.modules.auth.principal import Principal
from app.modules.catalog.models import Category, OutletVariantOverride, Product
from app.modules.catalog.service import CatalogService
from app.modules.kitchen.errors import (
    ChefNotOnShiftError,
    ChefProfileRequiredError,
    InvalidKotTransitionError,
    KotAssignedToOtherError,
    StaleKotError,
    StationAtCapacityError,
)
from app.modules.kitchen.events import kot_event
from app.modules.kitchen.models import ChefProfile, KitchenStation, Kot, KotItem
from app.modules.kitchen.states import KotStateMachine, kot_state
from app.modules.kitchen.tickets import advance_order
from app.modules.orders.models import Order, OrderItem
from app.modules.orders.states import OrderStateMachine
from app.modules.outlets.models import Outlet
from app.modules.rbac.effective import EffectivePermissions

ADMIN = "ADMIN"


class KitchenService:
    """Staff kitchen use cases at one outlet (see module docstring)."""

    def __init__(
        self, uow: UnitOfWork, container: AppContainer, actor: Principal, permissions: EffectivePermissions
    ) -> None:
        self.uow = uow
        self.container = container
        self.settings = container.settings
        self.actor = actor
        self.permissions = permissions

    # ------------------------------------------------------------------ reads
    async def queue(
        self, outlet_id: uuid.UUID, *, statuses: Sequence[KotStatus] | None, station: str | None
    ) -> list[Kot]:
        """
        Tickets of an outlet, highest priority then oldest first. Default: the open ones.
        PERF: ix_kots_open_queue (partial: open tickets only) for the default / open filters.
        """
        wanted = sorted(statuses or OPEN_KOT_STATUSES)
        stmt = select(Kot).where(Kot.outlet_id == outlet_id, Kot.status.in_(wanted))
        if station is not None:
            stmt = stmt.where(Kot.station_code == station)
        stmt = stmt.order_by(Kot.priority.desc(), Kot.created_at, Kot.id).limit(self.settings.KITCHEN_QUEUE_LIMIT)
        return list((await self.uow.session.scalars(stmt)).all())

    async def items_of(self, kot_ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, list[KotItem]]:
        """PERF: one query for a whole page (kot_items PK range per ticket)."""
        out: dict[uuid.UUID, list[KotItem]] = {k: [] for k in kot_ids}
        if kot_ids:
            rows = await self.uow.session.scalars(
                select(KotItem).where(KotItem.kot_id.in_(kot_ids)).order_by(KotItem.kot_id, KotItem.line_no)
            )
            for row in rows:
                out[row.kot_id].append(row)
        return out

    async def get(self, outlet_id: uuid.UUID, kot_id: uuid.UUID) -> Kot:
        kot = await self.uow.session.scalar(
            select(Kot).where(Kot.id == kot_id, Kot.outlet_id == outlet_id).execution_options(populate_existing=True)
        )
        if kot is None:
            raise NotFoundError("Ticket not found")  # another outlet's ticket is "not found" (IDOR)
        return kot

    async def chefs(self, outlet_id: uuid.UUID) -> list[tuple[ChefProfile, str, int]]:
        """(profile, staff name, open tickets). PERF: chef_profiles by outlet + ix_kots_chef_open counts."""
        open_count = (
            select(func.count())
            .where(Kot.chef_id == ChefProfile.id, Kot.status.in_(sorted(OPEN_KOT_STATUSES)))
            .correlate(ChefProfile)
            .scalar_subquery()
        )
        rows = await self.uow.session.execute(
            select(ChefProfile, AdminUser.name, open_count)
            .join(AdminUser, AdminUser.id == ChefProfile.admin_user_id)
            .where(ChefProfile.outlet_id == outlet_id)
            .order_by(AdminUser.name, ChefProfile.id)
        )
        return [(p, name, int(n)) for p, name, n in rows.tuples()]

    async def stations(self, outlet_id: uuid.UUID) -> list[KitchenStation]:
        rows = await self.uow.session.scalars(
            select(KitchenStation).where(KitchenStation.outlet_id == outlet_id).order_by(KitchenStation.code)
        )
        return list(rows.all())

    # ------------------------------------------------------------------ snapshots (audit)
    async def _snap_kot(self, kot_id: uuid.UUID) -> dict[str, Any] | None:
        kot = await self.uow.session.get(Kot, kot_id, populate_existing=True)
        if kot is None:
            return None
        return {
            "status": kot.status,
            "chef_id": kot.chef_id,
            "priority": kot.priority,
            "print_count": kot.print_count,
            "version": kot.version,
        }

    async def _snap_chef(self, chef_id: uuid.UUID) -> dict[str, Any] | None:
        chef = await self.uow.session.get(ChefProfile, chef_id, populate_existing=True)
        if chef is None:
            return None
        return {"skills": list(chef.skills), "on_shift": chef.on_shift, "is_active": chef.is_active}

    async def _snap_station(self, station_id: uuid.UUID) -> dict[str, Any] | None:
        row = await self.uow.session.get(KitchenStation, station_id, populate_existing=True)
        if row is None:
            return None
        return {"code": row.code, "name": row.name, "is_active": row.is_active, "capacity": row.capacity}

    async def _snap_category(self, category_id: uuid.UUID) -> dict[str, Any] | None:
        row = await self.uow.session.get(Category, category_id, populate_existing=True)
        return None if row is None else {"station_code": row.station_code}

    async def _snap_product(self, product_id: uuid.UUID) -> dict[str, Any] | None:
        row = await self.uow.session.get(Product, product_id, populate_existing=True)
        return None if row is None else {"station_code": row.station_code}

    # ------------------------------------------------------------------ chef: claim / start / done
    async def _my_profile(self, outlet_id: uuid.UUID) -> ChefProfile | None:
        """PERF: uq_chef_profiles_user_outlet (probe)."""
        chef: ChefProfile | None = await self.uow.session.scalar(
            select(ChefProfile).where(
                ChefProfile.admin_user_id == self.actor.subject_id,
                ChefProfile.outlet_id == outlet_id,
                ChefProfile.is_active,
            )
        )
        return chef

    def _manages(self, outlet_id: uuid.UUID) -> bool:
        return self.permissions.allows(Permission.KITCHEN_MANAGE, str(outlet_id))

    @audit_log("kot.claim", entity="kot", entity_arg=None, snapshot="_snap_kot")
    async def claim(self, *, outlet_id: uuid.UUID) -> Kot | None:
        """The next ticket for the calling chef (None: nothing waiting). See CONCURRENCY in the module docstring."""
        chef = await self._my_profile(outlet_id)
        if chef is None:
            raise ChefProfileRequiredError()
        if not chef.on_shift:
            raise ChefNotOnShiftError("Start your shift before claiming tickets.")
        stmt = select(Kot).where(
            Kot.outlet_id == outlet_id, Kot.status == KotStatus.QUEUED.value, Kot.chef_id.is_(None)
        )
        if chef.skills:  # no skills listed = any station
            # the chef's stations, plus MAIN (the fallback station every chef can cook)
            stmt = stmt.where(Kot.station_code.in_(sorted({*chef.skills, DEFAULT_STATION})))
        stmt = (
            stmt.order_by(Kot.priority.desc(), Kot.created_at, Kot.id)
            .limit(1)
            .with_for_update(skip_locked=True)  # PERF: ix_kots_open_queue; a locked ticket is skipped, not waited on
            .execution_options(populate_existing=True)
        )
        kot = (await self.uow.session.scalars(stmt)).one_or_none()
        if kot is None:
            return None
        kot.chef_id = chef.id
        kot.assigned_at = func.now()
        await self.uow.session.flush()
        await self.uow.session.refresh(kot)
        self.uow.add_event(kot_event(kot, KotEvent.ASSIGNED))
        return kot

    async def _locked_pair(self, outlet_id: uuid.UUID, kot_id: uuid.UUID) -> tuple[Any, Kot]:
        """LOCK ORDER: the ticket's order FIRST, then the ticket."""
        order_id = await self.uow.session.scalar(
            select(Kot.order_id).where(Kot.id == kot_id, Kot.outlet_id == outlet_id)
        )
        if order_id is None:
            raise NotFoundError("Ticket not found")
        locked = await OrderStateMachine(self.uow.session, self.settings).lock(order_id)
        assert locked is not None  # noqa: S101 - FK: a ticket's order exists
        kot = await KotStateMachine(self.uow.session).lock(kot_id, outlet_id=outlet_id)
        assert kot is not None  # noqa: S101 - tickets are never deleted
        return locked.order, kot

    def _check_expected(self, kot: Kot, expected_version: int | None) -> None:
        if expected_version is not None and kot.version != expected_version:
            raise StaleKotError(f"The ticket is at version {kot.version}; reload it and retry.")

    @audit_log("kot.start", entity="kot", entity_arg="kot_id", snapshot="_snap_kot")
    async def start(self, *, outlet_id: uuid.UUID, kot_id: uuid.UUID, expected_version: int | None) -> Kot:
        order, kot = await self._locked_pair(outlet_id, kot_id)
        self._check_expected(kot, expected_version)
        also: dict[str, Any] = {}
        mine = await self._my_profile(outlet_id)
        if kot.chef_id is None:
            if mine is None and not self._manages(outlet_id):
                raise ChefProfileRequiredError()
            if mine is not None:
                also = {"chef_id": mine.id, "assigned_at": func.now()}  # an unassigned ticket becomes the starter's
        elif (mine is None or kot.chef_id != mine.id) and not self._manages(outlet_id):
            raise KotAssignedToOtherError()
        await self._check_capacity(outlet_id, kot)
        await KotStateMachine(self.uow.session).transition(kot, KotStatus.IN_PROGRESS, also_set=also)
        self.uow.add_event(kot_event(kot, KotEvent.STARTED))
        await advance_order(self.uow, self.settings, order, actor_type=ADMIN, actor_id=self.actor.subject_id)
        return kot

    async def _check_capacity(self, outlet_id: uuid.UUID, kot: Kot) -> None:
        """
        7b: a station with a capacity cooks at most that many tickets at once. LOCK 3 (after order -> ticket): the
        station row FOR UPDATE, so two chefs starting the last free slot serialise and the second counts the first's
        ticket (Read Committed: a fresh snapshot after the lock). MAIN / no row / NULL capacity: unlimited. A kitchen
        manager may start beyond it (a rush). PERF: uq_kitchen_stations_outlet_code + ix_kots_open_queue.
        """
        station = await self.uow.session.scalar(
            select(KitchenStation)
            .where(
                KitchenStation.outlet_id == outlet_id,
                KitchenStation.code == kot.station_code,
                KitchenStation.is_active,
            )
            .with_for_update()
        )
        if station is None or station.capacity is None or self._manages(outlet_id):
            return
        cooking = await self.uow.session.scalar(
            select(func.count()).where(
                Kot.outlet_id == outlet_id,
                Kot.station_code == kot.station_code,
                Kot.status == KotStatus.IN_PROGRESS.value,
            )
        )
        if int(cooking or 0) >= station.capacity:
            raise StationAtCapacityError(
                f"{station.code} is cooking {cooking} of {station.capacity} tickets; finish one first."
            )

    async def loads(self, outlet_id: uuid.UUID) -> list[dict[str, Any]]:
        """
        7b: per station: capacity, queued, cooking (MAIN and stations with open tickets always listed).
        PERF: two queries: the outlet's stations + one GROUP BY over its OPEN tickets (ix_kots_open_queue, partial).
        """
        counts: dict[tuple[str, str], int] = {
            (code, status): int(n)
            for code, status, n in (
                await self.uow.session.execute(
                    select(Kot.station_code, Kot.status, func.count())
                    .where(Kot.outlet_id == outlet_id, Kot.status.in_(sorted(OPEN_KOT_STATUSES)))
                    .group_by(Kot.station_code, Kot.status)
                )
            ).tuples()
        }
        stations = {s.code: s for s in await self.stations(outlet_id) if s.is_active}
        codes = sorted({DEFAULT_STATION, *stations, *(code for code, _ in counts)})
        return [
            {
                "station_code": code,
                "name": stations[code].name if code in stations else code.title(),
                "capacity": stations[code].capacity if code in stations else None,
                "queued": counts.get((code, KotStatus.QUEUED.value), 0),
                "cooking": counts.get((code, KotStatus.IN_PROGRESS.value), 0),
            }
            for code in codes
        ]

    @audit_log("kot.done", entity="kot", entity_arg="kot_id", snapshot="_snap_kot")
    async def done(self, *, outlet_id: uuid.UUID, kot_id: uuid.UUID, expected_version: int | None) -> Kot:
        order, kot = await self._locked_pair(outlet_id, kot_id)
        self._check_expected(kot, expected_version)
        if kot.chef_id is not None and not self._manages(outlet_id):
            mine = await self._my_profile(outlet_id)
            if mine is None or kot.chef_id != mine.id:
                raise KotAssignedToOtherError()
        await KotStateMachine(self.uow.session).transition(kot, KotStatus.DONE)
        self.uow.add_event(kot_event(kot, KotEvent.DONE))
        await advance_order(self.uow, self.settings, order, actor_type=ADMIN, actor_id=self.actor.subject_id)
        return kot

    # ------------------------------------------------------------------ manager: void / reprint / priority
    @audit_log("kot.void", entity="kot", entity_arg="kot_id", snapshot="_snap_kot")
    async def void(self, *, outlet_id: uuid.UUID, kot_id: uuid.UUID, reason: str, expected_version: int | None) -> Kot:
        order, kot = await self._locked_pair(outlet_id, kot_id)
        self._check_expected(kot, expected_version)
        await KotStateMachine(self.uow.session).transition(kot, KotStatus.VOID, reason=reason)
        self.uow.add_event(kot_event(kot, KotEvent.VOIDED))
        # the other tickets may now all be cooked: the order follows (READY)
        await advance_order(self.uow, self.settings, order, actor_type=ADMIN, actor_id=self.actor.subject_id)
        return kot

    @audit_log("kot.reprint", entity="kot", entity_arg="kot_id", snapshot="_snap_kot")
    async def reprint(self, *, outlet_id: uuid.UUID, kot_id: uuid.UUID) -> Kot:
        kot = await KotStateMachine(self.uow.session).lock(kot_id, outlet_id=outlet_id)
        if kot is None:
            raise NotFoundError("Ticket not found")
        if kot.status == KotStatus.VOID:
            raise InvalidKotTransitionError("A void ticket is not reprinted.")
        kot.print_count = kot.print_count + 1
        await self.uow.session.flush()
        await self.uow.session.refresh(kot)
        self.uow.add_event(kot_event(kot, KotEvent.REPRINTED))
        return kot

    @audit_log("kot.priority", entity="kot", entity_arg="kot_id", snapshot="_snap_kot")
    async def set_priority(self, *, outlet_id: uuid.UUID, kot_id: uuid.UUID, priority: KotPriority) -> Kot:
        kot = await KotStateMachine(self.uow.session).lock(kot_id, outlet_id=outlet_id)
        if kot is None:
            raise NotFoundError("Ticket not found")
        if not kot_state(kot).is_open:
            raise InvalidKotTransitionError(f"The ticket is {kot.status}; its priority no longer matters.")
        if kot.priority != priority:
            kot.priority = int(priority)
            await self.uow.session.flush()
            await self.uow.session.refresh(kot)
            self.uow.add_event(kot_event(kot, KotEvent.PRIORITY_CHANGED))
        return kot

    # ------------------------------------------------------------------ chefs
    @audit_log("chef.create", entity="chef_profile", entity_arg=None, snapshot="_snap_chef")
    async def create_chef(
        self, *, outlet_id: uuid.UUID, admin_user_id: uuid.UUID, skills: Sequence[str], on_shift: bool
    ) -> ChefProfile:
        await self._outlet(outlet_id)
        user = await self.uow.session.get(AdminUser, admin_user_id)
        if user is None:
            raise NotFoundError("Staff member not found")
        exists = await self.uow.session.scalar(
            select(ChefProfile.id).where(ChefProfile.admin_user_id == admin_user_id, ChefProfile.outlet_id == outlet_id)
        )
        if exists is not None:
            raise ConflictError("This staff member already has a chef profile at this outlet.")
        chef = ChefProfile(
            admin_user_id=admin_user_id, outlet_id=outlet_id, skills=sorted(set(skills)), on_shift=on_shift
        )
        self.uow.session.add(chef)
        await self.uow.session.flush()
        await self.uow.session.refresh(chef)
        return chef

    async def _outlet(self, outlet_id: uuid.UUID) -> None:
        outlet = await self.uow.session.get(Outlet, outlet_id)
        if outlet is None or outlet.deleted_at is not None:
            raise NotFoundError("Outlet not found")

    async def _chef_at(self, outlet_id: uuid.UUID, chef_id: uuid.UUID, version: int) -> ChefProfile:
        chef = await self.uow.session.get(ChefProfile, chef_id, populate_existing=True)
        if chef is None or chef.outlet_id != outlet_id:
            raise NotFoundError("Chef not found")
        if chef.version != version:
            raise StaleKotError("The chef profile changed meanwhile. Reload it and retry.")
        return chef

    @audit_log("chef.update", entity="chef_profile", entity_arg="chef_id", snapshot="_snap_chef")
    async def update_chef(
        self, *, outlet_id: uuid.UUID, chef_id: uuid.UUID, version: int, changes: dict[str, Any]
    ) -> ChefProfile:
        """skills / on_shift / is_active. Going off shift keeps the chef's tickets (a manager reassigns them)."""
        chef = await self._chef_at(outlet_id, chef_id, version)
        if "skills" in changes:
            chef.skills = sorted(set(changes["skills"]))
        for field in ("on_shift", "is_active"):
            if field in changes:
                setattr(chef, field, bool(changes[field]))
        await self.uow.session.flush()
        await self.uow.session.refresh(chef)
        return chef

    # ------------------------------------------------------------------ stations + routing
    @audit_log("kitchen_station.create", entity="kitchen_station", entity_arg=None, snapshot="_snap_station")
    async def create_station(
        self, *, outlet_id: uuid.UUID, code: str, name: str, capacity: int | None = None
    ) -> KitchenStation:
        await self._outlet(outlet_id)
        if code == DEFAULT_STATION:
            raise ConflictError("MAIN is the built-in fallback station; it needs no row.")
        exists = await self.uow.session.scalar(
            select(KitchenStation.id).where(KitchenStation.outlet_id == outlet_id, KitchenStation.code == code)
        )
        if exists is not None:
            raise ConflictError(f"Station {code} already exists at this outlet.")
        row = KitchenStation(outlet_id=outlet_id, code=code, name=name, capacity=capacity)
        self.uow.session.add(row)
        await self.uow.session.flush()
        await self.uow.session.refresh(row)
        return row

    @audit_log("kitchen_station.update", entity="kitchen_station", entity_arg="station_id", snapshot="_snap_station")
    async def update_station(
        self, *, outlet_id: uuid.UUID, station_id: uuid.UUID, version: int, changes: dict[str, Any]
    ) -> KitchenStation:
        """name / is_active / capacity (null = unlimited). An inactive station's new tickets go to MAIN (open ones stay
        where they are); a lower capacity never stops tickets already cooking."""
        row = await self.uow.session.get(KitchenStation, station_id, populate_existing=True)
        if row is None or row.outlet_id != outlet_id:
            raise NotFoundError("Station not found")
        if row.version != version:
            raise StaleKotError("The station changed meanwhile. Reload it and retry.")
        for field in ("name", "is_active", "capacity"):
            if field in changes:
                setattr(row, field, changes[field])
        await self.uow.session.flush()
        await self.uow.session.refresh(row)
        return row

    @audit_log("category.station", entity="category", entity_arg="category_id", snapshot="_snap_category")
    async def route_category(self, *, category_id: uuid.UUID, station_code: str | None) -> Category:
        row = await self.uow.session.get(Category, category_id)
        if row is None:
            raise NotFoundError("Category not found")
        row.station_code = station_code
        await self.uow.session.flush()
        return row

    @audit_log("product.station", entity="product", entity_arg="product_id", snapshot="_snap_product")
    async def route_product(self, *, product_id: uuid.UUID, station_code: str | None) -> Product:
        row = await self.uow.session.get(Product, product_id)
        if row is None or row.deleted_at is not None:
            raise NotFoundError("Product not found")
        row.station_code = station_code
        await self.uow.session.flush()
        return row

    # ------------------------------------------------------------------ 7b: sold out from the kitchen
    async def set_availability(
        self, *, outlet_id: uuid.UUID, variant_id: uuid.UUID, available: bool
    ) -> list[uuid.UUID]:
        """
        Sold out / back at this outlet: the SAME per-outlet override customers' carts and checkout read (one source of
        truth; its price is kept), through CatalogService.set_override (audited `outlet_override.set`, the outlet's
        catalog cache bumped after commit). Returns the outlet's PENDING orders that contain the variant (staff
        decide: reject with ITEM_OUT_OF_STOCK, or call the customer). Last write wins (no version from the kitchen).
        """
        current = await self.uow.session.scalar(
            select(OutletVariantOverride.price_paise).where(
                OutletVariantOverride.outlet_id == outlet_id, OutletVariantOverride.variant_id == variant_id
            )
        )
        await CatalogService(self.uow, self.container, self.actor).set_override(
            outlet_id=outlet_id,
            variant_id=variant_id,
            price_paise=current,
            is_available=available,
            expected_version=None,
        )  # commits (with its audit row)
        return await self.pending_with(outlet_id, variant_id)

    async def pending_with(self, outlet_id: uuid.UUID, variant_id: uuid.UUID) -> list[uuid.UUID]:
        """PENDING orders of the outlet with this variant. PERF: ix_orders_outlet_open (partial) + order_items PK."""
        rows = await self.uow.session.scalars(
            select(Order.id)
            .where(
                Order.outlet_id == outlet_id,
                Order.status == OrderStatus.PENDING.value,
                select(OrderItem.order_id)
                .where(OrderItem.order_id == Order.id, OrderItem.variant_id == variant_id)
                .exists(),
            )
            .order_by(Order.placed_at)
        )
        return list(rows.all())
