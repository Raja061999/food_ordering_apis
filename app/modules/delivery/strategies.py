"""
PURPOSE:    Which rider is offered a delivery (9a, ADR 0040): RiderAssignmentStrategy (SPEC 1A item 12) chosen by
            DELIVERY_ASSIGN_STRATEGY: NEAREST (distance to the outlet, PostGIS KNN), LEAST_LOAD (fewest deliveries in
            hand, then distance), MANUAL (none: dispatchers assign).
LAYER:      modules / delivery (domain)
DEPENDS ON: delivery.models, algorithms.geohash, core.config
USED BY:    delivery.dispatch (the loop's offer step)

CANDIDATES (one statement; the same for every strategy, only the ORDER BY differs): the outlet's own riders who are
on duty, active, under capacity, have a FRESH position (DELIVERY_POSITION_MAX_AGE_S) within DELIVERY_RIDER_RADIUS_M
of the outlet, hold no pending offer, and did not already turn THIS delivery down (a rider who rejected it or let it
expire is not asked again; a WITHDRAWN offer, e.g. their shift ended, does not count).
9c-1: for a COD delivery, only riders whose exposure (cash in hand + COD on their ACCEPTED / PICKED_UP deliveries
+ this one) stays under the outlet's cash limit (an indexed sum over <= max_active rows per candidate: the SAME
statement, no new one). Prepaid deliveries skip the condition (`:cod_due = 0`). A pre-filter only: accept / assign
re-check under the rider lock (delivery.cash.check_cash_limit).
Optional geohash pre-filter (DELIVERY_GEOHASH_PREFILTER): `left(geohash, p) = ANY(the
outlet's cell + 8 neighbours)` before ST_DWithin (ADR 0040 measures it).
RULE: a strategy only READS (no locks): its pick is a hint. The offer step locks the rider row and re-checks; the
partial UNIQUE on pending offers makes two concurrent offers to one rider impossible.
"""

from __future__ import annotations

import uuid
from abc import ABC
from dataclasses import dataclass
from typing import ClassVar

from sqlalchemy import ARRAY, String, Uuid, bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.algorithms.geohash import cells_within
from app.common.static_data.delivery import RiderAssign
from app.core.config import Settings


@dataclass(frozen=True, slots=True)
class DispatchTarget:
    """What a strategy needs about one delivery: its id, its outlet and where the outlet is."""

    delivery_id: uuid.UUID
    outlet_id: uuid.UUID
    outlet_lat: float
    outlet_lng: float
    cod_due_paise: int = 0  # 9c-1: > 0 = a COD delivery (the cash limit applies)


_CANDIDATES = """
SELECT r.id
FROM riders r
JOIN rider_positions p ON p.rider_id = r.id
JOIN outlets o ON o.id = :outlet
WHERE r.home_outlet_id = :outlet
  AND r.on_duty AND r.is_active AND r.active_count < r.max_active
  AND p.recorded_at > now() - make_interval(secs => :max_age)
  {prefilter}
  AND ST_DWithin(p.location, o.location, :radius)
  AND NOT EXISTS (SELECT 1 FROM delivery_offers f WHERE f.delivery_id = :delivery AND f.rider_id = r.id
                  AND f.outcome IN ('REJECTED', 'EXPIRED'))
  AND NOT EXISTS (SELECT 1 FROM delivery_offers f WHERE f.rider_id = r.id AND f.outcome = 'PENDING')
  AND (CAST(:cod_due AS int) = 0
       OR r.cash_in_hand_paise
          + (SELECT coalesce(sum(h.cod_due_paise), 0) FROM deliveries h
             WHERE h.rider_id = r.id AND h.status IN ('ACCEPTED', 'PICKED_UP'))
          + CAST(:cod_due AS int) < CAST(:cod_limit AS int))
ORDER BY {order}
LIMIT 1
"""


def candidates_sql(order: str, *, prefilter: bool) -> str:
    return _CANDIDATES.format(
        order=order, prefilter="AND left(p.geohash, :precision) = ANY(:cells)" if prefilter else ""
    )


class RiderAssignmentStrategy(ABC):
    """
    PATTERN:      Strategy.
    WHY:          Fleets differ: a dense city wants the nearest rider (shortest pickup), a small fleet wants work spread
                  evenly (least load), some outlets dispatch by hand. The dispatch loop asks "which rider?" and never
                  knows the rule, so a new rule is a class with an ORDER BY, not an if-chain in the loop.
    HOW TO EXTEND: subclass with `name` (a RiderAssign member) and `order_by` (SQL over r = riders, p = positions, o =
                  the outlet); register it in STRATEGIES. Keep it a READ: the offer step does the locking.
    USED BY:      delivery.dispatch.offer_next via `rider_strategy(settings)`
    """

    name: ClassVar[RiderAssign]
    order_by: ClassVar[str] = ""

    async def pick(self, session: AsyncSession, settings: Settings, target: DispatchTarget) -> uuid.UUID | None:
        """The rider to offer `target` to, or None (nobody suitable now: the delivery waits for the next pass)."""
        prefilter = settings.DELIVERY_GEOHASH_PREFILTER
        params: dict[str, object] = {
            "outlet": target.outlet_id,
            "delivery": target.delivery_id,
            "max_age": float(settings.DELIVERY_POSITION_MAX_AGE_S),
            "radius": float(settings.DELIVERY_RIDER_RADIUS_M),
            "cod_due": target.cod_due_paise,
            "cod_limit": settings.cod_cash_limit(target.outlet_id),
        }
        stmt = text(candidates_sql(self.order_by, prefilter=prefilter)).bindparams(
            bindparam("outlet", type_=Uuid()), bindparam("delivery", type_=Uuid())
        )
        if prefilter:
            precision, cells = cells_within(target.outlet_lat, target.outlet_lng, settings.DELIVERY_RIDER_RADIUS_M)
            params.update(precision=precision, cells=cells)
            stmt = stmt.bindparams(bindparam("cells", type_=ARRAY(String())))
        rider: uuid.UUID | None = await session.scalar(stmt, params)  # PERF: see ADR 0040 / docs/explain
        return rider


class NearestStrategy(RiderAssignmentStrategy):
    """The rider closest to the outlet (KNN `<->` on geography; ties: rider id, deterministic)."""

    name = RiderAssign.NEAREST
    order_by = "p.location <-> o.location, r.id"


class LeastLoadStrategy(RiderAssignmentStrategy):
    """The rider carrying the fewest deliveries now; then the nearest; then rider id."""

    name = RiderAssign.LEAST_LOAD
    order_by = "r.active_count, p.location <-> o.location, r.id"


class ManualStrategy(RiderAssignmentStrategy):
    """Nobody: deliveries wait UNASSIGNED for a dispatcher (the AssignRider command)."""

    name = RiderAssign.MANUAL

    async def pick(self, session: AsyncSession, settings: Settings, target: DispatchTarget) -> uuid.UUID | None:
        return None


STRATEGIES: dict[RiderAssign, RiderAssignmentStrategy] = {
    s.name: s for s in (NearestStrategy(), LeastLoadStrategy(), ManualStrategy())
}


def rider_strategy(settings: Settings) -> RiderAssignmentStrategy:
    return STRATEGIES[settings.DELIVERY_ASSIGN_STRATEGY]
