"""
PURPOSE:    Coupon persistence queries: the fixed 2-statement validate pipeline (coupons + scopes by code; customer
            allowlist + usage), availability listing, locks, counter drift, report aggregates.
LAYER:      modules / coupons (persistence)
DEPENDS ON: SQLAlchemy, modules.coupons.models, modules.coupons.engine (CouponRule)
USED BY:    modules.coupons (validation, redemption, admin services)
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import ARRAY, ColumnElement, Uuid, and_, bindparam, func, literal_column, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.base.repository import BaseRepository
from app.common.static_data.coupons import CouponStatus, RedemptionState
from app.modules.coupons.engine import CouponRule
from app.modules.coupons.models import Coupon, CouponCustomer, CouponRedemption, CouponScope
from app.modules.customers.models import Customer

ACTIVE_STATES = (RedemptionState.RESERVED.value, RedemptionState.REDEEMED.value)
NIL_UUID = uuid.UUID(int=0)
# 5a-1: per-user uses count the customer AND the deleted accounts linked to its identity (tombstones), so delete +
# re-register cannot reset a per-user limit. Same single statement on every path (anti-enumeration query parity).
_CUSTOMER_USAGE = text(
    """
    WITH me AS (
        SELECT array_prepend(CAST(:customer AS uuid),
                             coalesce((SELECT linked_customer_ids FROM customers WHERE id = :customer), '{}'::uuid[]))
               AS ids
    )
    SELECT x.id,
           EXISTS (SELECT 1 FROM coupon_customers cc WHERE cc.coupon_id = x.id AND cc.customer_id = :customer),
           (SELECT count(*) FROM coupon_redemptions r
             WHERE r.coupon_id = x.id AND r.customer_id = ANY(me.ids)
               AND r.state IN ('RESERVED', 'REDEEMED')
               AND (r.state = 'REDEEMED' OR r.expires_at > now())),
           me.ids
      FROM unnest(:ids) AS x(id), me
    """
).bindparams(bindparam("ids", type_=ARRAY(Uuid())), bindparam("customer", type_=Uuid()))


def to_rule(coupon: Coupon, scopes: Sequence[tuple[str, uuid.UUID]] = ()) -> CouponRule:
    """ORM row -> the engine's immutable view."""
    return CouponRule(
        id=coupon.id,
        code=coupon.code,
        type=coupon.type,
        status=coupon.status,
        valid_from=coupon.valid_from,
        valid_to=coupon.valid_to,
        created_at=coupon.created_at,
        percent_bps=coupon.percent_bps,
        flat_paise=coupon.flat_paise,
        max_discount_paise=coupon.max_discount_paise,
        min_order_paise=coupon.min_order_paise,
        total_usage_limit=coupon.total_usage_limit,
        per_user_limit=coupon.per_user_limit,
        reserved_count=coupon.reserved_count,
        redeemed_count=coupon.redeemed_count,
        stackable=coupon.stackable,
        priority=coupon.priority,
        outlet_id=coupon.outlet_id,
        targeted=coupon.targeted,
        first_order_only=coupon.first_order_only,
        scopes=tuple(scopes),
    )


class CouponRepository(BaseRepository[Coupon]):
    model = Coupon

    def __init__(self, session: AsyncSession) -> None:
        super().__init__(session)

    # ------------------------------------------------------------ validate pipeline (fixed: 2 statements)
    async def for_validation(self, codes: Sequence[str]) -> list[tuple[Coupon, list[tuple[str, uuid.UUID]]]]:
        """
        STEP 1 of validate: live coupons for these codes (case-insensitive) WITH their scopes aggregated in, and the
        usage counters (reserved_count / redeemed_count) as columns of the same row. Same statement whether or not a
        code exists. PERF: uq_coupons_code_lower (one probe per code) + uq_coupon_scopes_target per hit.
        """
        scopes = (
            select(
                func.coalesce(
                    func.json_agg(func.json_build_array(CouponScope.scope_type, CouponScope.target_id)),
                    literal_column("'[]'::json"),
                )
            )
            .where(CouponScope.coupon_id == Coupon.id)
            .scalar_subquery()
        )
        stmt = select(Coupon, scopes).where(
            func.lower(Coupon.code).in_([c.lower() for c in codes]), Coupon.deleted_at.is_(None)
        )
        rows = (await self.session.execute(stmt)).all()
        return [(coupon, [(t, uuid.UUID(i)) for t, i in agg]) for coupon, agg in rows]

    async def customer_usage(
        self, coupon_ids: Sequence[uuid.UUID], customer_id: uuid.UUID
    ) -> tuple[frozenset[uuid.UUID], dict[uuid.UUID, int], tuple[uuid.UUID, ...]]:
        """
        STEP 2 of validate: per matched coupon, is this customer allowlisted and how many active uses (unexpired
        RESERVED + REDEEMED) do they hold, counting the deleted accounts linked to the identity too. Also returns the
        identity's customer ids (self first) for the first-order rule. No match -> runs against the nil UUID (same
        statement, zero hits).
        PERF: coupon_customers PK (coupon_id, customer_id); ix_coupon_redemptions_customer_active (partial);
        customers PK.
        """
        rows = (
            await self.session.execute(
                _CUSTOMER_USAGE, {"ids": list(coupon_ids) or [NIL_UUID], "customer": customer_id}
            )
        ).all()
        allowlisted = frozenset(cid for cid, listed, _, _ in rows if listed)
        uses = {cid: int(n) for cid, _, n, _ in rows if n}
        identity = tuple(rows[0][3]) if rows else (customer_id,)
        return allowlisted, uses, identity

    async def code_taken(self, code: str, exclude_id: uuid.UUID | None = None) -> bool:
        stmt = select(Coupon.id).where(func.lower(Coupon.code) == code.lower(), Coupon.deleted_at.is_(None))
        if exclude_id is not None:
            stmt = stmt.where(Coupon.id != exclude_id)
        return (await self.session.scalar(stmt)) is not None

    async def scopes_for(self, coupon_ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, list[tuple[str, uuid.UUID]]]:
        """Scopes per coupon (admin reads). PERF: uq_coupon_scopes_target (coupon_id leading)."""
        out: dict[uuid.UUID, list[tuple[str, uuid.UUID]]] = {cid: [] for cid in coupon_ids}
        rows = await self.session.execute(
            select(CouponScope.coupon_id, CouponScope.scope_type, CouponScope.target_id).where(
                CouponScope.coupon_id.in_(list(coupon_ids) or [NIL_UUID])
            )
        )
        for coupon_id, scope_type, target in rows.all():
            out.setdefault(coupon_id, []).append((scope_type, target))
        return out

    async def active_uses(self, coupon_ids: Sequence[uuid.UUID], customer_id: uuid.UUID) -> dict[uuid.UUID, int]:
        """RESERVED (unexpired) + REDEEMED uses per coupon by this customer.

        PERF: ix_coupon_redemptions_customer_active.
        """
        rows = await self.session.execute(
            select(CouponRedemption.coupon_id, func.count())
            .where(
                CouponRedemption.coupon_id.in_(list(coupon_ids) or [NIL_UUID]),
                # the customer AND the deleted accounts linked to its identity (5a-1 tombstones)
                or_(
                    CouponRedemption.customer_id == customer_id,
                    # unnest: `= ANY (SELECT array ...)` would compare the uuid with each ROW (an array): uuid = uuid[]
                    CouponRedemption.customer_id.in_(
                        select(func.unnest(Customer.linked_customer_ids)).where(Customer.id == customer_id)
                    ),
                ),
                CouponRedemption.state.in_(ACTIVE_STATES),
                or_(CouponRedemption.state == RedemptionState.REDEEMED, CouponRedemption.expires_at > func.now()),
            )
            .group_by(CouponRedemption.coupon_id)
        )
        return {coupon_id: int(n) for coupon_id, n in rows.all()}

    async def available_for(self, outlet_id: uuid.UUID, customer_id: uuid.UUID | None) -> list[Coupon]:
        """
        ACTIVE coupons valid NOW (DB clock) for the outlet (or global): public ones, plus targeted ones the customer is
        allowlisted for. PERF: ix_coupons_active_outlet (partial on ACTIVE).
        """
        visible: ColumnElement[bool] = Coupon.targeted.is_(False)
        if customer_id is not None:
            visible = or_(
                visible,
                Coupon.id.in_(select(CouponCustomer.coupon_id).where(CouponCustomer.customer_id == customer_id)),
            )
        stmt = (
            select(Coupon)
            .where(
                Coupon.status == literal_column(f"'{CouponStatus.ACTIVE.value}'"),  # literal: partial-index match
                Coupon.deleted_at.is_(None),
                or_(Coupon.outlet_id == outlet_id, Coupon.outlet_id.is_(None)),
                Coupon.valid_from <= func.now(),
                Coupon.valid_to > func.now(),
                visible,
            )
            .order_by(Coupon.priority.desc(), Coupon.created_at, Coupon.id)
            .limit(50)
        )
        return list((await self.session.scalars(stmt)).all())

    async def lock(self, coupon_id: uuid.UUID, *, include_deleted: bool = False) -> Coupon | None:
        """
        SELECT ... FOR UPDATE: the single serialization point of a coupon's counters and redemptions.

        include_deleted: redeem / release of an order placed before the coupon was deleted must still work.
        """
        stmt = select(Coupon).where(Coupon.id == coupon_id).with_for_update().execution_options(populate_existing=True)
        if not include_deleted:
            stmt = stmt.where(Coupon.deleted_at.is_(None))
        return (await self.session.scalars(stmt)).one_or_none()

    async def coupons_with_expired_holds(self, limit: int = 500) -> list[uuid.UUID]:
        """PERF: ix_coupon_redemptions_reserved_expiry (partial: RESERVED only)."""
        rows = await self.session.scalars(
            select(CouponRedemption.coupon_id)
            .where(CouponRedemption.state == RedemptionState.RESERVED, CouponRedemption.expires_at <= func.now())
            .distinct()
            .limit(limit)
        )
        return list(rows.all())

    async def counter_drift(self) -> list[tuple[uuid.UUID, str, int, int, int, int]]:
        """
        Recount every coupon's counters from coupon_redemptions and return the coupons that differ:
        (id, code, stored_reserved, actual_reserved, stored_redeemed, actual_redeemed). Full scan: ops tool only.
        """
        counts = (
            select(
                CouponRedemption.coupon_id.label("cid"),
                func.count().filter(CouponRedemption.state == RedemptionState.RESERVED).label("reserved"),
                func.count().filter(CouponRedemption.state == RedemptionState.REDEEMED).label("redeemed"),
            )
            .group_by(CouponRedemption.coupon_id)
            .subquery()
        )
        actual_reserved = func.coalesce(counts.c.reserved, 0)
        actual_redeemed = func.coalesce(counts.c.redeemed, 0)
        rows = await self.session.execute(
            select(
                Coupon.id, Coupon.code, Coupon.reserved_count, actual_reserved, Coupon.redeemed_count, actual_redeemed
            )
            .outerjoin(counts, counts.c.cid == Coupon.id)
            .where(or_(Coupon.reserved_count != actual_reserved, Coupon.redeemed_count != actual_redeemed))
            .order_by(Coupon.code)
        )
        return [(r[0], r[1], int(r[2]), int(r[3]), int(r[4]), int(r[5])) for r in rows.all()]

    async def admin_page(
        self, *, outlet_scope: Any, status: str | None, limit: int, before_id: uuid.UUID | None
    ) -> list[Coupon]:
        stmt = select(Coupon).where(Coupon.deleted_at.is_(None)).order_by(Coupon.id.desc()).limit(min(limit, 100))
        if status:
            stmt = stmt.where(Coupon.status == status)
        if before_id:
            stmt = stmt.where(Coupon.id < before_id)
        if outlet_scope is not None:
            stmt = stmt.where(outlet_scope)
        return list((await self.session.scalars(stmt)).all())

    async def report(
        self, *, since: datetime, until: datetime, outlet_scope: Any
    ) -> tuple[list[Any], list[Any], tuple[int, int]]:
        """Redemptions per day, top coupons, totals (REDEEMED only). PERF: ix_coupon_redemptions_redeemed."""
        base = and_(
            CouponRedemption.state == RedemptionState.REDEEMED,
            CouponRedemption.redeemed_at >= since,
            CouponRedemption.redeemed_at < until,
        )
        scoped = select(CouponRedemption).join(Coupon, Coupon.id == CouponRedemption.coupon_id).where(base)
        if outlet_scope is not None:
            scoped = scoped.where(outlet_scope)
        sub = scoped.subquery()
        day = func.date_trunc("day", func.timezone("Asia/Kolkata", sub.c.redeemed_at)).label("day")
        by_day = (
            await self.session.execute(
                select(day, func.count(), func.sum(sub.c.amount_paise)).group_by(day).order_by(day)
            )
        ).all()
        top = (
            await self.session.execute(
                select(Coupon.code, func.count(), func.sum(sub.c.amount_paise), func.bool_or(sub.c.over_limit))
                .join(Coupon, Coupon.id == sub.c.coupon_id)
                .group_by(Coupon.code)
                .order_by(func.count().desc(), Coupon.code)
                .limit(10)
            )
        ).all()
        totals = (
            await self.session.execute(select(func.count(), func.coalesce(func.sum(sub.c.amount_paise), 0)))
        ).one()
        return list(by_day), list(top), (int(totals[0]), int(totals[1]))
