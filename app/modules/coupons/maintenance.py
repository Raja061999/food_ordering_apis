"""
PURPOSE:    Coupon ops jobs: release expired reservations in bulk; verify (and optionally repair) the denormalized
            reserved_count / redeemed_count counters against coupon_redemptions.
LAYER:      modules / coupons (application, ops)
DEPENDS ON: modules.coupons (repository, redemption)
USED BY:    scripts/release_expired_coupons.py, scripts/verify_coupon_counters.py, tests

WHY a verifier: the counters are an O(1) shortcut kept in step by code running under the coupon row lock. Any bug,
manual SQL fix or partial restore could make them drift; the source of truth is the redemption rows. The verifier
recounts and reports drift (exit 1); `--fix` rewrites the counters under the same lock checkout uses.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.uow import UnitOfWork
from app.modules.coupons.models import Coupon
from app.modules.coupons.redemption import CouponRedemptionService
from app.modules.coupons.repository import CouponRepository


@dataclass(frozen=True, slots=True)
class CounterDrift:
    coupon_id: uuid.UUID
    code: str
    stored_reserved: int
    actual_reserved: int
    stored_redeemed: int
    actual_redeemed: int


async def release_expired_all(factory: async_sessionmaker[AsyncSession], settings: Settings) -> int:
    """Release every expired hold, one short transaction per coupon (never one long lock across coupons)."""
    async with UnitOfWork(factory) as uow:
        coupon_ids = await uow.repo(CouponRepository).coupons_with_expired_holds()
    released = 0
    for coupon_id in coupon_ids:
        async with UnitOfWork(factory) as uow:
            released += await CouponRedemptionService(uow, settings).release_expired(coupon_id)
            await uow.commit()
    return released


async def verify_counters(
    factory: async_sessionmaker[AsyncSession], settings: Settings, *, fix: bool = False
) -> list[CounterDrift]:
    """Coupons whose counters differ from a recount. `fix=True` rewrites them (recounted again under the lock)."""
    async with UnitOfWork(factory) as uow:
        drift = [CounterDrift(*row) for row in await uow.repo(CouponRepository).counter_drift()]
    if not fix:
        return drift
    for item in drift:
        async with UnitOfWork(factory) as uow:
            service = CouponRedemptionService(uow, settings)
            coupon = await service.lock_coupon(item.coupon_id, "verify", include_deleted=True)
            if coupon is None:
                continue
            fresh = {d[0]: d for d in await uow.repo(CouponRepository).counter_drift()}.get(item.coupon_id)
            if fresh is not None:
                await uow.session.execute(
                    update(Coupon)
                    .where(Coupon.id == item.coupon_id)
                    .values(reserved_count=fresh[3], redeemed_count=fresh[5])
                    .execution_options(synchronize_session=False)
                )
            await uow.commit()
    return drift
