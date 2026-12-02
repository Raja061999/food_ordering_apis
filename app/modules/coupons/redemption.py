"""
PURPOSE:    Race-safe, idempotent coupon usage: reserve (checkout) -> redeem (paid) | release (compensation / expiry /
            5c cancel or drop: REDEEMED -> RELEASED gives the use back); adjust (5c modify: amount in place).
LAYER:      modules / coupons (application service)
DEPENDS ON: modules.coupons.repository + models, core.metrics, Postgres row locks
USED BY:    Phase 5 checkout saga (reserve / redeem / release), orders.changes (adjust / release, 5c),
            scripts/release_expired_coupons.py, tests

CONCURRENCY (docs/adr/0013-coupon-reservations.md):
  - The coupon row is the ONE serialization point: every write to its counters or to its coupon_redemptions rows
    happens while holding `SELECT ... FOR UPDATE` on it. Limit checks read the counters on that row: O(1), no
    COUNT(*) over redemptions per checkout.
  - `SET LOCAL lock_timeout`: a hot coupon cannot pile up waiters forever; a wait past COUPON_LOCK_TIMEOUT_MS becomes
    503 COUPON_BUSY + Retry-After (retryable; nothing was written).
  - Counters change through SQL `UPDATE ... SET n = n + 1` (not the ORM), so they do NOT bump the coupon's optimistic
    `version`: an admin editing a hot coupon is not made stale by every checkout.
  - Expiry uses the DATABASE clock (`now()`), never an app server's clock. Expired reservations are released LAZILY
    under the lock (partial index ix_coupon_redemptions_reserved_expiry) and by the periodic script.
  - Idempotency: (coupon_id, idempotency_key) is unique. The key is checked before taking the lock (cheap replay) and
    again after it (a concurrent duplicate that was waiting on the lock finds the winner's row).
RULE: the caller owns COMMIT (BaseService rule) and must commit promptly: the row lock is held until then.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import func, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm.attributes import set_committed_value

from app.common.base.service import BaseService
from app.common.static_data.coupons import CouponStatus, RedemptionState, ReleaseReason
from app.core.config import Settings
from app.core.logging import get_logger
from app.core.metrics import COUPON_LOCK_TIMEOUTS, COUPON_OVER_LIMIT_REDEMPTIONS, COUPON_REDEMPTION_OPS
from app.core.uow import UnitOfWork
from app.modules.coupons.errors import (
    CouponBusyError,
    CouponExpiredError,
    CouponInvalidError,
    CouponLimitReachedError,
    CouponRedemptionStateError,
)
from app.modules.coupons.models import Coupon, CouponRedemption
from app.modules.coupons.repository import CouponRepository

log = get_logger()
LOCK_NOT_AVAILABLE = "55P03"  # Postgres SQLSTATE raised when lock_timeout expires


@dataclass(frozen=True, slots=True)
class ReserveRequest:
    """One coupon use to hold for an order. Amounts come from CouponEngine (stored, never recomputed later)."""

    coupon_id: uuid.UUID
    customer_id: uuid.UUID
    order_ref: str
    idempotency_key: str
    item_discount_paise: int
    delivery_discount_paise: int
    engine_version: str
    rounding_strategy: str


def _sqlstate(exc: DBAPIError) -> str | None:
    orig = exc.orig
    state = getattr(orig, "sqlstate", None) or getattr(getattr(orig, "__cause__", None), "sqlstate", None)
    return str(state) if state else None


class CouponRedemptionService(BaseService):
    """Reserve / redeem / release. Each method = one short transaction step owned by the caller's UoW."""

    def __init__(self, uow: UnitOfWork, settings: Settings) -> None:
        super().__init__(uow)
        self.settings = settings

    @property
    def coupons(self) -> CouponRepository:
        return self.uow.repo(CouponRepository)

    # ------------------------------------------------------------ reserve
    async def reserve(self, req: ReserveRequest) -> CouponRedemption:
        """
        Hold one use of the coupon until `now() + COUPON_RESERVATION_TTL_S`.

        Raises: CouponInvalidError (unknown / inactive / deleted), CouponExpiredError, CouponLimitReachedError,
            CouponBusyError (lock wait timed out), CouponRedemptionStateError (key reused by another customer).
        """
        # STEP 1: cheap idempotent replay before queueing on the lock.
        existing = await self._by_key(req.coupon_id, req.idempotency_key)
        if existing is not None:
            return self._replay(existing, req)

        # STEP 2: serialize on the coupon row (bounded wait).
        coupon = await self.lock_coupon(req.coupon_id, "reserve")
        if coupon is None or coupon.status != CouponStatus.ACTIVE:
            COUPON_REDEMPTION_OPS.labels(op="reserve", outcome="invalid").inc()
            raise CouponInvalidError()

        # STEP 3: a duplicate that waited behind the winner finds the winner's row.
        existing = await self._by_key(req.coupon_id, req.idempotency_key)
        if existing is not None:
            return self._replay(existing, req)

        now = await self._db_now()
        if now < coupon.valid_from:
            raise CouponInvalidError()
        if now >= coupon.valid_to:
            COUPON_REDEMPTION_OPS.labels(op="reserve", outcome="expired").inc()
            raise CouponExpiredError()

        # STEP 4: give back abandoned holds, then the O(1) limit checks on the locked counters.
        await self._release_expired_locked(coupon)
        if coupon.total_usage_limit is not None and (
            coupon.reserved_count + coupon.redeemed_count >= coupon.total_usage_limit
        ):
            COUPON_REDEMPTION_OPS.labels(op="reserve", outcome="limit").inc()
            raise CouponLimitReachedError()
        if coupon.per_user_limit is not None:
            uses = (await self.coupons.active_uses([coupon.id], req.customer_id)).get(coupon.id, 0)
            if uses >= coupon.per_user_limit:
                COUPON_REDEMPTION_OPS.labels(op="reserve", outcome="per_user_limit").inc()
                raise CouponLimitReachedError("You have already used this coupon the maximum number of times.")

        # STEP 5: the hold + the counter, in the same transaction, under the same lock.
        redemption = CouponRedemption(
            coupon_id=coupon.id,
            customer_id=req.customer_id,
            order_ref=req.order_ref,
            idempotency_key=req.idempotency_key,
            state=RedemptionState.RESERVED,
            item_discount_paise=req.item_discount_paise,
            delivery_discount_paise=req.delivery_discount_paise,
            amount_paise=req.item_discount_paise + req.delivery_discount_paise,
            engine_version=req.engine_version,
            rounding_strategy=req.rounding_strategy,
            expires_at=func.now() + timedelta(seconds=self.settings.COUPON_RESERVATION_TTL_S),
        )
        self.uow.session.add(redemption)
        await self._bump(coupon, reserved=1)
        await self.uow.session.flush()
        COUPON_REDEMPTION_OPS.labels(op="reserve", outcome="reserved").inc()
        return redemption

    # ------------------------------------------------------------ redeem
    async def redeem(self, redemption_id: uuid.UUID) -> CouponRedemption:
        """
        The order is paid: RESERVED -> REDEEMED (idempotent).

        If the reservation EXPIRED before payment completed, the use is re-acquired atomically under the lock. If the
        limit is full by then, the paid order is HONOURED anyway (the customer was shown and charged the discounted
        price): an over-limit redemption is recorded, `coupon_over_limit_redemptions_total` incremented and a WARN
        logged (ADR 0013). Only a COMPENSATION release (order cancelled / failed) refuses to redeem.
        """
        coupon_id = await self.uow.session.scalar(
            select(CouponRedemption.coupon_id).where(CouponRedemption.id == redemption_id)
        )
        if coupon_id is None:
            raise CouponRedemptionStateError("Unknown coupon reservation.")
        coupon = await self.lock_coupon(coupon_id, "redeem", include_deleted=True)
        if coupon is None:  # pragma: no cover - FK RESTRICT keeps the coupon row
            raise CouponRedemptionStateError()
        await self._release_expired_locked(coupon)
        redemption = await self._get_locked(redemption_id)

        if redemption.state == RedemptionState.REDEEMED:
            COUPON_REDEMPTION_OPS.labels(op="redeem", outcome="replay").inc()
            return redemption
        if redemption.state == RedemptionState.RELEASED and redemption.release_reason != ReleaseReason.EXPIRED:
            COUPON_REDEMPTION_OPS.labels(op="redeem", outcome="refused").inc()
            raise CouponRedemptionStateError("This coupon reservation was cancelled.")

        if redemption.state == RedemptionState.RESERVED:
            # Still held (the lazy release above would have expired it otherwise).
            await self._bump(coupon, reserved=-1, redeemed=1)
            outcome = "redeemed"
        else:
            # Expired hold: re-acquire within the limits, or honour the paid order over the limit.
            total_full = coupon.total_usage_limit is not None and (
                coupon.reserved_count + coupon.redeemed_count >= coupon.total_usage_limit
            )
            user_full = False
            if coupon.per_user_limit is not None:
                uses = (await self.coupons.active_uses([coupon.id], redemption.customer_id)).get(coupon.id, 0)
                user_full = uses >= coupon.per_user_limit
            redemption.over_limit = total_full or user_full
            await self._bump(coupon, redeemed=1)
            outcome = "reacquired"
            if redemption.over_limit:
                outcome = "over_limit"
                COUPON_OVER_LIMIT_REDEMPTIONS.inc()
                log.warning(
                    "coupon.redeemed_over_limit",
                    coupon_id=str(coupon.id),
                    redemption_id=str(redemption.id),
                    order_ref=redemption.order_ref,
                    total_full=total_full,
                    per_user_full=user_full,
                )
        redemption.state = RedemptionState.REDEEMED
        redemption.redeemed_at = func.now()
        redemption.released_at = None
        redemption.release_reason = None
        await self.uow.session.flush()
        await self.uow.session.refresh(redemption)
        COUPON_REDEMPTION_OPS.labels(op="redeem", outcome=outcome).inc()
        return redemption

    # ------------------------------------------------------------ release
    async def release(
        self, redemption_id: uuid.UUID, reason: ReleaseReason = ReleaseReason.COMPENSATION
    ) -> CouponRedemption:
        """Give the use back (order failed / cancelled). Idempotent; a REDEEMED use is given back too (refund)."""
        coupon_id = await self.uow.session.scalar(
            select(CouponRedemption.coupon_id).where(CouponRedemption.id == redemption_id)
        )
        if coupon_id is None:
            raise CouponRedemptionStateError("Unknown coupon reservation.")
        coupon = await self.lock_coupon(coupon_id, "release", include_deleted=True)
        if coupon is None:  # pragma: no cover - FK RESTRICT keeps the coupon row
            raise CouponRedemptionStateError()
        redemption = await self._get_locked(redemption_id)
        if redemption.state == RedemptionState.RELEASED:
            if redemption.release_reason == ReleaseReason.EXPIRED and reason == ReleaseReason.COMPENSATION:
                # The order failed after its hold expired: record the real reason (redeem must now refuse).
                redemption.release_reason = reason
                await self.uow.session.flush()
            COUPON_REDEMPTION_OPS.labels(op="release", outcome="replay").inc()
            return redemption
        if redemption.state == RedemptionState.RESERVED:
            await self._bump(coupon, reserved=-1)
        else:
            await self._bump(coupon, redeemed=-1)
        redemption.state = RedemptionState.RELEASED
        redemption.released_at = func.now()
        redemption.release_reason = reason
        await self.uow.session.flush()
        await self.uow.session.refresh(redemption)
        COUPON_REDEMPTION_OPS.labels(op="release", outcome="released").inc()
        return redemption

    # ------------------------------------------------------------ adjust (5c order modify)
    async def adjust(
        self, redemption_id: uuid.UUID, *, item_discount_paise: int, delivery_discount_paise: int
    ) -> CouponRedemption:
        """
        A modified order's discount changed: update the REDEEMED use's amounts IN PLACE, under the coupon row lock.
        The counters do NOT change (it is the same one use). The previous amounts live in the order revision.
        LOCK: the caller holds the order row; the coupon row is taken LAST (CONCURRENCY.md).
        """
        coupon_id = await self.uow.session.scalar(
            select(CouponRedemption.coupon_id).where(CouponRedemption.id == redemption_id)
        )
        if coupon_id is None:
            raise CouponRedemptionStateError("Unknown coupon reservation.")
        await self.lock_coupon(coupon_id, "adjust", include_deleted=True)
        redemption = await self._get_locked(redemption_id)
        if redemption.state != RedemptionState.REDEEMED:
            raise CouponRedemptionStateError("Only a redeemed coupon use can be adjusted.")
        redemption.item_discount_paise = item_discount_paise
        redemption.delivery_discount_paise = delivery_discount_paise
        redemption.amount_paise = item_discount_paise + delivery_discount_paise
        await self.uow.session.flush()
        COUPON_REDEMPTION_OPS.labels(op="adjust", outcome="adjusted").inc()
        return redemption

    async def release_expired(self, coupon_id: uuid.UUID) -> int:
        """Release this coupon's expired holds now (periodic script; checkout does it lazily)."""
        coupon = await self.lock_coupon(coupon_id, "sweep", include_deleted=True)
        return 0 if coupon is None else await self._release_expired_locked(coupon)

    # ------------------------------------------------------------ internals (all under the coupon lock)
    async def lock_coupon(self, coupon_id: uuid.UUID, op: str, *, include_deleted: bool = False) -> Coupon | None:
        session = self.uow.session
        # Value is an int from validated settings (le=30000), never user input.
        await session.execute(text(f"SET LOCAL lock_timeout = '{int(self.settings.COUPON_LOCK_TIMEOUT_MS)}ms'"))
        try:
            return await self.coupons.lock(coupon_id, include_deleted=include_deleted)
        except DBAPIError as exc:
            if _sqlstate(exc) == LOCK_NOT_AVAILABLE:
                COUPON_LOCK_TIMEOUTS.labels(op=op).inc()
                log.warning("coupon.lock_timeout", coupon_id=str(coupon_id), op=op)
                raise CouponBusyError() from exc
            raise

    async def _release_expired_locked(self, coupon: Coupon) -> int:
        """PERF: ix_coupon_redemptions_reserved_expiry (partial: RESERVED rows only)."""
        released = (
            await self.uow.session.execute(
                update(CouponRedemption)
                .where(
                    CouponRedemption.coupon_id == coupon.id,
                    CouponRedemption.state == RedemptionState.RESERVED,
                    CouponRedemption.expires_at <= func.now(),
                )
                .values(state=RedemptionState.RELEASED, released_at=func.now(), release_reason=ReleaseReason.EXPIRED)
                .returning(CouponRedemption.id)
                .execution_options(synchronize_session=False)
            )
        ).all()
        if released:
            await self._bump(coupon, reserved=-len(released))
            COUPON_REDEMPTION_OPS.labels(op="expire", outcome="released").inc(len(released))
        return len(released)

    async def _bump(self, coupon: Coupon, *, reserved: int = 0, redeemed: int = 0) -> None:
        """Counter change in SQL (no optimistic-version bump); mirrors it on the locked instance for later checks."""
        await self.uow.session.execute(
            update(Coupon)
            .where(Coupon.id == coupon.id)
            .values(
                reserved_count=Coupon.reserved_count + reserved,
                redeemed_count=Coupon.redeemed_count + redeemed,
            )
            .execution_options(synchronize_session=False)
        )
        # Mirror on the locked instance WITHOUT marking it dirty (no ORM UPDATE / version bump at flush).
        set_committed_value(coupon, "reserved_count", coupon.reserved_count + reserved)
        set_committed_value(coupon, "redeemed_count", coupon.redeemed_count + redeemed)

    async def _by_key(self, coupon_id: uuid.UUID, key: str) -> CouponRedemption | None:
        """PERF: uq_coupon_redemptions_idempotency."""
        stmt = (
            select(CouponRedemption)
            .where(CouponRedemption.coupon_id == coupon_id, CouponRedemption.idempotency_key == key)
            .execution_options(populate_existing=True)
        )
        return (await self.uow.session.scalars(stmt)).one_or_none()

    async def _get_locked(self, redemption_id: uuid.UUID) -> CouponRedemption:
        stmt = (
            select(CouponRedemption)
            .where(CouponRedemption.id == redemption_id)
            .execution_options(populate_existing=True)
        )
        return (await self.uow.session.scalars(stmt)).one()

    async def _db_now(self) -> datetime:
        now: datetime = (await self.uow.session.execute(select(func.now()))).scalar_one()
        return now

    @staticmethod
    def _replay(existing: CouponRedemption, req: ReserveRequest) -> CouponRedemption:
        if existing.customer_id != req.customer_id:
            raise CouponRedemptionStateError("This idempotency key belongs to another reservation.")
        COUPON_REDEMPTION_OPS.labels(op="reserve", outcome="replay").inc()
        return existing
