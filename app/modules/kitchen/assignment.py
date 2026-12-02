"""
PURPOSE:    Who cooks a new KOT (7a decision D4): the auto-assign strategies, chosen by KITCHEN_ASSIGN_STRATEGY.
LAYER:      modules / kitchen (domain)
DEPENDS ON: kitchen.models, static_data.kitchen, core.config
USED BY:    kitchen.tickets (KOT creation, when KITCHEN_AUTO_ASSIGN)

RULE: assignment is a load-balancing HINT, not an invariant: two tickets created at the same instant may pick the
same chef (no lock is taken on chefs). What IS guaranteed is elsewhere: a ticket has at most one chef (its row),
and two chefs never claim the same unassigned ticket (FOR UPDATE SKIP LOCKED in kitchen.tickets.claim).
"""

from __future__ import annotations

import uuid
from abc import ABC, abstractmethod
from typing import ClassVar

from sqlalchemy import Select, and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.static_data.kitchen import DEFAULT_STATION, OPEN_KOT_STATUSES, AssignStrategy
from app.core.config import Settings
from app.modules.kitchen.models import ChefProfile, Kot


class ChefAssignmentStrategy(ABC):
    """
    PATTERN:      Strategy.
    WHY:          Kitchens differ: a small one balances load across everyone, a large one with a tandoor specialist
                  wants skills respected. The ticket service asks "which chef?" and never knows the rule, so a new
                  rule is a class, not an if-chain in the KOT code.
    HOW TO EXTEND: subclass, set `name` (a new AssignStrategy member), implement `pick`; register it in STRATEGIES.
                  A strategy only READS (no locks); returning None leaves the ticket for a chef to claim.
    USED BY:      kitchen.tickets.KotService.create_for_order via `assignment_strategy(settings)`
    """

    name: ClassVar[AssignStrategy]

    @abstractmethod
    async def pick(self, session: AsyncSession, outlet_id: uuid.UUID, station_code: str) -> uuid.UUID | None:
        """The chef profile id for a new ticket of `station_code`, or None (nobody suitable on shift)."""

    @staticmethod
    def _by_load(outlet_id: uuid.UUID) -> Select[tuple[uuid.UUID]]:
        """On-shift chefs of the outlet, fewest open tickets first (ties: profile id, deterministic).
        PERF: ix_chef_profiles_on_shift (partial) + ix_kots_chef_open (partial) for the counts."""
        open_kot = and_(Kot.chef_id == ChefProfile.id, Kot.status.in_(sorted(OPEN_KOT_STATUSES)))
        return (
            select(ChefProfile.id)
            .outerjoin(Kot, open_kot)
            .where(ChefProfile.outlet_id == outlet_id, ChefProfile.on_shift, ChefProfile.is_active)
            .group_by(ChefProfile.id)
            .order_by(func.count(Kot.id), ChefProfile.id)
            .limit(1)
        )


class LeastLoadStrategy(ChefAssignmentStrategy):
    """The on-shift chef with the fewest open tickets, whatever their skills (the default)."""

    name = AssignStrategy.LEAST_LOAD

    async def pick(self, session: AsyncSession, outlet_id: uuid.UUID, station_code: str) -> uuid.UUID | None:
        chef: uuid.UUID | None = await session.scalar(self._by_load(outlet_id))
        return chef


class SkillMatchStrategy(ChefAssignmentStrategy):
    """
    The least-loaded on-shift chef who can cook the station: its code in their skills, or no skills listed (= any
    station). MAIN, the fallback station, is everyone's. No match: unassigned, left for a qualified chef to claim.
    """

    name = AssignStrategy.SKILL_MATCH

    async def pick(self, session: AsyncSession, outlet_id: uuid.UUID, station_code: str) -> uuid.UUID | None:
        stmt = self._by_load(outlet_id)
        if station_code != DEFAULT_STATION:
            stmt = stmt.where(
                or_(ChefProfile.skills.contains([station_code]), func.cardinality(ChefProfile.skills) == 0)
            )
        chef: uuid.UUID | None = await session.scalar(stmt)
        return chef


STRATEGIES: dict[AssignStrategy, ChefAssignmentStrategy] = {
    s.name: s for s in (LeastLoadStrategy(), SkillMatchStrategy())
}


def assignment_strategy(settings: Settings) -> ChefAssignmentStrategy:
    return STRATEGIES[settings.KITCHEN_ASSIGN_STRATEGY]
