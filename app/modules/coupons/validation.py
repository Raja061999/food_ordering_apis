"""
PURPOSE:    Customer coupon validation: price the cart on the server, evaluate the codes with CouponEngine and
            answer with one uniform response shape; throttle failed attempts per customer and per IP.
LAYER:      modules / coupons (application service)
DEPENDS ON: modules.coupons (pricing, repository, engine), Redis (failure counters only; NEVER a queue)
USED BY:    modules.coupons.router_customer (POST /coupons/validate)

ANTI-ENUMERATION (ADR 0013):
  - unknown, inactive, not-allowlisted, wrong-outlet and not-yet-valid codes all answer `COUPON_INVALID` with the same
    message; the chain checks them FIRST, so no specific reason leaks for a coupon the customer cannot use.
  - every outcome is HTTP 200 with the same JSON shape (`valid` + `applied` + `rejected`).
  - every path runs the SAME fixed pipeline of statements: pricing (outlet + DB clock, lines, category ancestry,
    + delivery zone when located), then coupon fetch (rows + scopes + usage counters) and customer usage (allowlist +
    active uses; against the nil UUID when nothing matched). The query count never tells "exists" from "doesn't".
  - CODE failures (uniform, EXPIRED, usage/per-user/first-order limits) count towards a lockout: more than
    COUPON_VALIDATE_FAILURE_LIMIT in COUPON_VALIDATE_FAILURE_WINDOW_S per customer OR per IP -> 429
    COUPON_VALIDATION_LOCKED for this endpoint only (Redis down: the same limit from a bounded in-process fallback).
    CART failures (min order, no eligible items, stacking) do not count: they are a customer editing their cart, not
    guessing codes.
  - the security log records failures with the code MASKED.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass

from redis.asyncio import Redis

from app.algorithms.lru_ttl import FixedWindowCounter
from app.common.base.service import BaseService
from app.common.static_data.cache_keys import KeyPurpose, infra_key
from app.common.static_data.coupons import (
    UNIFORM_REASONS,
    CouponReason,
)
from app.common.static_data.feature_flags import Audience, FlagKey
from app.core.config import Settings
from app.core.logging import LoggerName, get_logger
from app.core.metrics import COUPON_THROTTLE_FALLBACK, COUPON_VALIDATIONS
from app.core.uow import UnitOfWork
from app.modules.auth.revocation import REDIS_ERRORS
from app.modules.coupons.engine import (
    CartSnapshot,
    CouponEngine,
    CustomerContext,
    HalfEvenRounding,
    HalfUpRounding,
    OrderHistoryProvider,
    RejectedCoupon,
    RoundingStrategy,
    StackResult,
)
from app.modules.coupons.errors import CouponValidationLockedError
from app.modules.coupons.masking import public_reason
from app.modules.coupons.pricing import CartPricer
from app.modules.coupons.repository import CouponRepository, to_rule
from app.modules.flags.evaluator import FlagContext
from app.modules.flags.service import FlagService
from app.modules.orders.ports import OrderHistory

security_log = get_logger(LoggerName.SECURITY)
log = get_logger()

# Reasons that say something about the CODE (guessing signal) rather than the cart.
CODE_FAILURES = UNIFORM_REASONS | {
    CouponReason.EXPIRED,
    CouponReason.USAGE_LIMIT_REACHED,
    CouponReason.PER_USER_LIMIT,
    CouponReason.FIRST_ORDER_ONLY,
}


def mask_code(code: str) -> str:
    """What may appear in logs: the first 2 characters only (`SU***`)."""
    return f"{code[:2]}***" if len(code) > 2 else "***"


def normalize_code(code: str) -> str:
    return code.strip().upper()


_PROCESS_FALLBACK: FixedWindowCounter | None = None


def process_fallback(settings: Settings) -> FixedWindowCounter:
    """The worker's in-process fallback counter (created once per process, bounded by an LRU)."""
    global _PROCESS_FALLBACK  # noqa: PLW0603 - one bounded counter per worker process, by design
    if _PROCESS_FALLBACK is None:
        _PROCESS_FALLBACK = FixedWindowCounter(
            settings.COUPON_FALLBACK_LIMITER_CAPACITY, settings.COUPON_VALIDATE_FAILURE_WINDOW_S
        )
    return _PROCESS_FALLBACK


class ValidationThrottle:
    """
    Failed-validation counters per customer and per IP.

    Primary: Redis (`INCR` + `EXPIRE NX`), shared by every worker. Redis unreachable -> the SAME limit is enforced
    with an in-process FixedWindowCounter (per worker, LRU-capped at COUPON_FALLBACK_LIMITER_CAPACITY keys, entries
    expire with the window), so enumeration stays throttled during a Redis outage. Weaker than Redis on purpose: each
    worker counts separately (effective limit = limit x workers) and LRU eviction can forget a key under a flood of
    distinct keys; memory stays bounded. Fail OPEN only if the fallback itself errors (logged + metric).
    """

    def __init__(self, redis: Redis, settings: Settings, *, fallback: FixedWindowCounter | None = None) -> None:
        self.redis = redis
        self.settings = settings
        self.fallback = fallback if fallback is not None else process_fallback(settings)

    def _keys(self, customer_id: uuid.UUID, ip: str) -> tuple[str, str]:
        env = self.settings.ENV.value
        return (
            infra_key(env, KeyPurpose.COUPON_FAILURES, "cust", str(customer_id)),
            infra_key(env, KeyPurpose.COUPON_FAILURES, "ip", ip),
        )

    async def ensure_allowed(self, customer_id: uuid.UUID, ip: str) -> None:
        """429 while either counter is at the limit (Redis, or the in-process fallback when Redis is down)."""
        keys = self._keys(customer_id, ip)
        try:
            values = await self.redis.mget(keys)
            blocked = [k for k, v in zip(keys, values, strict=True) if int(v or 0) >= self.limit]
            ttls = [int(await self.redis.ttl(k)) for k in blocked]
        except REDIS_ERRORS as exc:
            blocked, ttls = self._fallback_check(keys, exc)
        if not blocked:
            return
        COUPON_VALIDATIONS.labels(result="locked").inc()
        security_log.warning(
            "security.coupon_validation_locked",
            customer_id=str(customer_id),
            client_ip=ip,
            by=["customer" if "cust" in k.split(":") else "ip" for k in blocked],
        )
        ttl = max(ttls)
        raise CouponValidationLockedError(ttl if ttl > 0 else self.settings.COUPON_VALIDATE_FAILURE_WINDOW_S)

    async def record_failure(self, customer_id: uuid.UUID, ip: str) -> None:
        keys = self._keys(customer_id, ip)
        try:
            pipe = self.redis.pipeline(transaction=True)
            for key in keys:
                pipe.incr(key)
                pipe.expire(key, self.settings.COUPON_VALIDATE_FAILURE_WINDOW_S, nx=True)
            await pipe.execute()
        except REDIS_ERRORS as exc:
            try:
                for key in keys:
                    self.fallback.incr(key)
                COUPON_THROTTLE_FALLBACK.labels(op="record", outcome="fallback").inc()
            except Exception as fallback_exc:  # noqa: BLE001 - the fallback must never break validate
                self._fallback_failed("record", exc, fallback_exc)

    def _fallback_check(self, keys: tuple[str, str], exc: BaseException) -> tuple[list[str], list[int]]:
        log.warning("coupon_throttle.redis_unavailable", policy="in_process_fallback", error=type(exc).__name__)
        try:
            blocked = [k for k in keys if self.fallback.count(k) >= self.limit]
            COUPON_THROTTLE_FALLBACK.labels(op="check", outcome="fallback").inc()
            return blocked, [int(self.fallback.ttl(k)) for k in blocked]
        except Exception as fallback_exc:  # noqa: BLE001 - only now do we fail open
            self._fallback_failed("check", exc, fallback_exc)
            return [], []

    @staticmethod
    def _fallback_failed(op: str, redis_exc: BaseException, fallback_exc: BaseException) -> None:
        COUPON_THROTTLE_FALLBACK.labels(op=op, outcome="fail_open").inc()
        log.error(
            "coupon_throttle.fail_open",
            op=op,
            redis_error=type(redis_exc).__name__,
            fallback_error=type(fallback_exc).__name__,
        )

    @property
    def limit(self) -> int:
        return self.settings.COUPON_VALIDATE_FAILURE_LIMIT


def rounding_for(flags: FlagService | None, customer_id: uuid.UUID | None, outlet_id: uuid.UUID) -> RoundingStrategy:
    """
    THE coupon rounding choice (flag `coupon.rounding_v2`), shared by validate, cart apply and the priced cart (5a-2)
    so all three agree. In-process flag snapshot: 0 queries. No FlagService or no customer (guest: no coupon
    possible) -> the safe default half_up.
    """
    if flags is None or customer_id is None:
        return HalfUpRounding()
    ctx = FlagContext(subject_id=str(customer_id), audience=Audience.CUSTOMER, outlet_id=str(outlet_id))
    return HalfEvenRounding() if flags.is_on(FlagKey.COUPON_ROUNDING_V2, ctx) else HalfUpRounding()


@dataclass(frozen=True, slots=True)
class ValidationOutcome:
    """The engine result + the snapshot it was computed on (the router renders both)."""

    cart: CartSnapshot
    result: StackResult


class CouponValidationService(BaseService):
    """Validate codes against a server-priced cart for one customer."""

    def __init__(
        self,
        uow: UnitOfWork,
        redis: Redis,
        settings: Settings,
        *,
        history: OrderHistoryProvider | None = None,
        flags: FlagService | None = None,
    ) -> None:
        super().__init__(uow)
        self.settings = settings
        self.throttle = ValidationThrottle(redis, settings)
        self.history: OrderHistoryProvider = history or OrderHistory(uow.session)  # 5b: real prior orders
        self.flags = flags

    def rounding_for(self, customer_id: uuid.UUID, outlet_id: uuid.UUID) -> RoundingStrategy:
        """
        RULE: the flag `coupon.rounding_v2` is evaluated ONCE per cart, here. The chosen strategy's NAME is returned
        in the validate result (`rounding_strategy`); checkout / reserve use THAT recorded name and never evaluate
        the flag again, so ramping the flag cannot change a customer's discount mid-checkout. In-process snapshot:
        0 queries, 0 Redis calls. No FlagService (scripts / tests) -> the safe default (half_up).
        """
        return rounding_for(self.flags, customer_id, outlet_id)

    async def validate(
        self,
        *,
        customer_id: uuid.UUID,
        ip: str,
        outlet_id: uuid.UUID,
        items: Sequence[tuple[uuid.UUID, int]],
        codes: Sequence[str],
        lat: float | None = None,
        lng: float | None = None,
    ) -> ValidationOutcome:
        # STEP 1: throttled callers stop here (before any DB work).
        await self.throttle.ensure_allowed(customer_id, ip)

        # STEP 2: server-side prices / categories / delivery fee / DB clock.
        cart = await CartPricer(self.uow.session).snapshot(outlet_id, items, lat=lat, lng=lng)

        # STEP 3: the SAME two statements on every path (coupon fetch; customer usage, nil UUID when no match).
        normalized: list[str] = []
        duplicates: list[str] = []
        for raw in codes:
            code = normalize_code(raw)
            (duplicates if code in normalized else normalized).append(code)
        repo = self.uow.repo(CouponRepository)
        found = {c.code.upper(): (c, scopes) for c, scopes in await repo.for_validation(normalized)}
        allowlisted, uses, identity = await repo.customer_usage([c.id for c, _ in found.values()], customer_id)
        prior_orders = await self.history.prior_orders(identity)  # incl. deleted accounts of the same identity

        # STEP 4: pure evaluation.
        rules = [to_rule(c, scopes) for c, scopes in found.values()]
        customer = CustomerContext(customer_id, allowlisted, uses, prior_orders)
        engine = CouponEngine(self.rounding_for(customer_id, outlet_id), max_coupons=self.settings.COUPON_MAX_PER_CART)
        result = engine.evaluate_stack(cart, rules, customer)
        missing = tuple(RejectedCoupon(None, code, CouponReason.NOT_FOUND) for code in normalized if code not in found)
        dupes = tuple(RejectedCoupon(None, code, CouponReason.DUPLICATE_CODE) for code in duplicates)
        result = StackResult(
            applied=result.applied,
            rejected=(*result.rejected, *missing, *dupes),
            items_subtotal_paise=result.items_subtotal_paise,
            delivery_fee_paise=result.delivery_fee_paise,
            engine_version=result.engine_version,
            rounding_strategy=result.rounding_strategy,
        )

        # STEP 5: metrics, security log, failure counting.
        for _ in result.applied:
            COUPON_VALIDATIONS.labels(result="applied").inc()
        code_failures = [r for r in result.rejected if r.reason in CODE_FAILURES]
        for r in result.rejected:
            COUPON_VALIDATIONS.labels(result=public_reason(r.reason).lower()).inc()
        if code_failures:
            security_log.info(
                "security.coupon_validation_failed",
                customer_id=str(customer_id),
                client_ip=ip,
                codes=[mask_code(r.code) for r in code_failures],
                reasons=[str(r.reason) for r in code_failures],  # internal reason: logs only, never the response
            )
            await self.throttle.record_failure(customer_id, ip)
        return ValidationOutcome(cart=cart, result=result)
