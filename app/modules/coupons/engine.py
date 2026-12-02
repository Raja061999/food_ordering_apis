"""
PURPOSE:    CouponEngine: a PURE function of (cart snapshot, coupon definitions, customer context) -> discounts. No I/O,
            no clock reads (the snapshot carries `now`), integer paise only: trivially testable, property-tested.
LAYER:      modules / coupons (domain)
DEPENDS ON: stdlib, static_data.coupons
USED BY:    modules.coupons.validation (customer validate), the Phase 5 checkout (price breakdown + reserve), the 5c
            order modify (EvaluationMode.POST_REDEMPTION)

MONEY RULES (ADR 0013):
  - integer paise; percentages in basis points: discount = (base * bps + 5000) // 10000, i.e. round half up ONCE, at
    the end of each coupon (RoundingStrategy; 3c-2 adds an alternative behind a feature flag)
  - two components never mixed: item_discount_paise (capped by the eligible item subtotal) and
    delivery_discount_paise (capped by the delivery fee); each also capped by max_discount_paise
  - each coupon's item discount is ALLOCATED PER LINE with the largest-remainder method: the line amounts sum exactly
    to the total and no line goes below zero (Phase 5 needs per-line amounts for GST)
STACKING (deterministic): coupons sorted by priority DESC, then created_at, then id. The first ELIGIBLE coupon decides:
  non-stackable -> it applies alone, every other coupon is NOT_STACKABLE; stackable -> later stackable coupons apply
  too, each on the REMAINING base of its own eligible lines (tracked per line), non-stackable ones are NOT_STACKABLE.
  At most COUPON_MAX_PER_CART coupons. This can be less generous than the best possible combination: intentional
  (predictable for customers and support, no combinatorial search).
"""

from __future__ import annotations

import uuid
from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import ClassVar, Protocol

from app.common.static_data.coupons import (
    BPS_DENOMINATOR,
    ENGINE_VERSION,
    MAX_COUPONS_PER_CART_DEFAULT,
    CouponReason,
    CouponStatus,
    CouponType,
    ScopeType,
)


# ================================================================ inputs
@dataclass(frozen=True, slots=True)
class CartLine:
    """One priced line (prices come from the server: outlet effective price, never from the client)."""

    line_no: int
    variant_id: uuid.UUID
    product_id: uuid.UUID
    category_ids: frozenset[uuid.UUID]  # the product's category AND all its ancestors
    qty: int
    unit_price_paise: int

    @property
    def amount_paise(self) -> int:
        return self.qty * self.unit_price_paise


@dataclass(frozen=True, slots=True)
class CartSnapshot:
    outlet_id: uuid.UUID
    lines: tuple[CartLine, ...]
    delivery_fee_paise: int
    now: datetime  # the DATABASE clock, read once by the caller

    @property
    def items_subtotal_paise(self) -> int:
        return sum(line.amount_paise for line in self.lines)


@dataclass(frozen=True, slots=True)
class CouponRule:
    """What the engine needs from a coupon (a snapshot; counters as read under the caller's isolation)."""

    id: uuid.UUID
    code: str
    type: str
    status: str
    valid_from: datetime
    valid_to: datetime
    created_at: datetime
    percent_bps: int | None = None
    flat_paise: int | None = None
    max_discount_paise: int | None = None
    min_order_paise: int = 0
    total_usage_limit: int | None = None
    per_user_limit: int | None = None
    reserved_count: int = 0
    redeemed_count: int = 0
    stackable: bool = False
    priority: int = 0
    outlet_id: uuid.UUID | None = None
    targeted: bool = False
    first_order_only: bool = False
    scopes: tuple[tuple[str, uuid.UUID], ...] = ()


@dataclass(frozen=True, slots=True)
class CustomerContext:
    customer_id: uuid.UUID | None
    allowlisted: frozenset[uuid.UUID] = frozenset()  # coupon ids this customer is allowlisted for
    uses: Mapping[uuid.UUID, int] = field(default_factory=dict)  # active uses (RESERVED + REDEEMED) per coupon
    prior_orders: int = 0


class OrderHistoryProvider(Protocol):
    """
    How many completed orders an IDENTITY has (first-order coupons): `customer_ids` = the customer first, then the
    deleted accounts linked to its phone / email (tombstones), so delete + re-register is not a "first order" again.
    Real implementation: Phase 5b orders.
    """

    async def prior_orders(self, customer_ids: Sequence[uuid.UUID]) -> int: ...


class NoOrderHistory:
    """Until Phase 5b: every customer has 0 prior orders, so FIRST_ORDER_ONLY always passes (PROGRESS open item)."""

    async def prior_orders(self, customer_ids: Sequence[uuid.UUID]) -> int:
        return 0


# ================================================================ rounding
class RoundingStrategy(Protocol):
    name: str

    def divide(self, numerator: int, denominator: int) -> int:
        """Integer division of non-negative integers with this rounding rule."""
        ...


class HalfUpRounding:
    """Round half up: (n + d // 2) // d. For bps: (base * bps + 5000) // 10000."""

    name = "half_up"

    def divide(self, numerator: int, denominator: int) -> int:
        return (numerator + denominator // 2) // denominator


class HalfEvenRounding:
    """
    Round half to even (banker's rounding): exact halves go to the even neighbour, so over many carts the rounding
    error averages to zero instead of always favouring the customer. 500.5 -> 500, 501.5 -> 502, 500.6 -> 501.
    Selected by the flag `coupon.rounding_v2` (evaluated once per cart at validate; recorded, never re-evaluated).
    """

    name = "half_even"

    def divide(self, numerator: int, denominator: int) -> int:
        quotient, remainder = divmod(numerator, denominator)
        doubled = 2 * remainder
        if doubled > denominator or (doubled == denominator and quotient % 2 == 1):
            return quotient + 1
        return quotient


ROUNDINGS: Mapping[str, RoundingStrategy] = {r.name: r for r in (HalfUpRounding(), HalfEvenRounding())}


def rounding_named(name: str) -> RoundingStrategy:
    """The strategy RECORDED on a validate result / redemption (KeyError for an unknown name: never guess)."""
    return ROUNDINGS[name]


# ================================================================ eligibility: Chain of Responsibility
@dataclass(frozen=True, slots=True)
class Rejection:
    reason: CouponReason
    detail: Mapping[str, int] = field(default_factory=dict)


@dataclass(slots=True)
class EvalContext:
    rule: CouponRule
    cart: CartSnapshot
    customer: CustomerContext
    eligible_lines: tuple[CartLine, ...] = ()


class EligibilityHandler(ABC):
    """
    PATTERN: Chain of Responsibility. Each handler checks ONE rule and either rejects (stopping the chain) or passes
        the request to the next handler.

    WHY: coupon eligibility is an ordered list of independent rules whose ORDER matters for security: the rules that
        must answer with the uniform COUPON_INVALID (inactive, allowlist, outlet, not-yet-valid) run before the ones
        that reveal details (expired, minimum order, limits). One class per rule keeps each testable alone and lets
        the order be read in one place (`default_chain()`).

    HOW TO EXTEND: subclass, implement `check()`, insert it in `default_chain()` at the right position.

    USED BY: CouponEngine (every coupon of every evaluation).
    """

    def __init__(self) -> None:
        self._next: EligibilityHandler | None = None

    def then(self, handler: EligibilityHandler) -> EligibilityHandler:
        self._next = handler
        return handler

    def handle(self, ctx: EvalContext) -> Rejection | None:
        rejection = self.check(ctx)
        if rejection is not None or self._next is None:
            return rejection
        return self._next.handle(ctx)

    @abstractmethod
    def check(self, ctx: EvalContext) -> Rejection | None: ...


class ActiveHandler(EligibilityHandler):
    def check(self, ctx: EvalContext) -> Rejection | None:
        return None if ctx.rule.status == CouponStatus.ACTIVE else Rejection(CouponReason.INACTIVE)


class AllowlistHandler(EligibilityHandler):
    def check(self, ctx: EvalContext) -> Rejection | None:
        if ctx.rule.targeted and ctx.rule.id not in ctx.customer.allowlisted:
            return Rejection(CouponReason.NOT_ALLOWLISTED)
        return None


class OutletHandler(EligibilityHandler):
    def check(self, ctx: EvalContext) -> Rejection | None:
        if ctx.rule.outlet_id is not None and ctx.rule.outlet_id != ctx.cart.outlet_id:
            return Rejection(CouponReason.WRONG_OUTLET)
        return None


class ValidityWindowHandler(EligibilityHandler):
    def check(self, ctx: EvalContext) -> Rejection | None:
        if ctx.cart.now < ctx.rule.valid_from:
            return Rejection(CouponReason.NOT_YET_VALID)  # uniform: must not leak unreleased promotions
        if ctx.cart.now >= ctx.rule.valid_to:
            return Rejection(CouponReason.EXPIRED)
        return None


class MinOrderHandler(EligibilityHandler):
    def check(self, ctx: EvalContext) -> Rejection | None:
        subtotal = ctx.cart.items_subtotal_paise
        if subtotal < ctx.rule.min_order_paise:
            return Rejection(CouponReason.MIN_ORDER, {"shortfall_paise": ctx.rule.min_order_paise - subtotal})
        return None


class ScopeHandler(EligibilityHandler):
    """Computes the eligible lines (no scope rows = every line); a coupon with no eligible line does not apply."""

    def check(self, ctx: EvalContext) -> Rejection | None:
        ctx.eligible_lines = tuple(line for line in ctx.cart.lines if in_scope(ctx.rule, line))
        if not ctx.eligible_lines:
            return Rejection(CouponReason.NO_ELIGIBLE_ITEMS)
        return None


class TotalLimitHandler(EligibilityHandler):
    def check(self, ctx: EvalContext) -> Rejection | None:
        limit = ctx.rule.total_usage_limit
        if limit is not None and ctx.rule.reserved_count + ctx.rule.redeemed_count >= limit:
            return Rejection(CouponReason.USAGE_LIMIT_REACHED)
        return None


class PerUserLimitHandler(EligibilityHandler):
    def check(self, ctx: EvalContext) -> Rejection | None:
        limit = ctx.rule.per_user_limit
        if limit is not None and ctx.customer.uses.get(ctx.rule.id, 0) >= limit:
            return Rejection(CouponReason.PER_USER_LIMIT)
        return None


class FirstOrderHandler(EligibilityHandler):
    def check(self, ctx: EvalContext) -> Rejection | None:
        if ctx.rule.first_order_only and ctx.customer.prior_orders > 0:
            return Rejection(CouponReason.FIRST_ORDER_ONLY)
        return None


def default_chain() -> EligibilityHandler:
    """The ORDER is the security contract: uniform-answer rules first (see static_data UNIFORM_REASONS)."""
    head = ActiveHandler()
    (
        head.then(AllowlistHandler())
        .then(OutletHandler())
        .then(ValidityWindowHandler())
        .then(MinOrderHandler())
        .then(ScopeHandler())
        .then(TotalLimitHandler())
        .then(PerUserLimitHandler())
        .then(FirstOrderHandler())
    )
    return head


class EvaluationMode(StrEnum):
    """
    Which rules the chain checks.
    CHECKOUT:        every rule (validate, the priced cart, checkout).
    POST_REDEMPTION: a coupon ALREADY redeemed by this order, re-checked after a modify (5c, ADR 0024). Only the
                     cart-dependent rules run (outlet, minimum order, scope / eligible items; the strategies re-apply
                     BOGO pairing and the max-discount cap). Skipped, because the order's own use already passed them
                     and still counts: active status and validity window (the coupon may have been deactivated or
                     expired since placement), the allowlist, total and per-user limits (the order's own redemption
                     is one of the counted uses: re-checking would double-count it), first-order-only (the order
                     itself is now a prior order).
    """

    CHECKOUT = "checkout"
    POST_REDEMPTION = "post_redemption"


def post_redemption_chain() -> EligibilityHandler:
    """The cart-dependent subset of default_chain(), in the same relative order (see EvaluationMode)."""
    head = OutletHandler()
    head.then(MinOrderHandler()).then(ScopeHandler())
    return head


CHAINS = {EvaluationMode.CHECKOUT: default_chain, EvaluationMode.POST_REDEMPTION: post_redemption_chain}


def in_scope(rule: CouponRule, line: CartLine) -> bool:
    if not rule.scopes:
        return True
    for scope_type, target in rule.scopes:
        if (
            (scope_type == ScopeType.VARIANT and target == line.variant_id)
            or (scope_type == ScopeType.PRODUCT and target == line.product_id)
            or (scope_type == ScopeType.CATEGORY and target in line.category_ids)
        ):
            return True
    return False


# ================================================================ discount: Strategy
@dataclass(frozen=True, slots=True)
class LineBase:
    """An eligible line and what can still be discounted on it (after earlier stacked coupons)."""

    line: CartLine
    remaining_paise: int


@dataclass(frozen=True, slots=True)
class StrategyOutcome:
    item_discount_paise: int
    weights: Mapping[int, int]  # line_no -> allocation weight (largest-remainder input)
    delivery_discount_paise: int = 0


def _cap(amount: int, *caps: int | None) -> int:
    return max(0, min([amount, *[c for c in caps if c is not None]]))


class DiscountStrategy(ABC):
    """
    PATTERN: Strategy. One class per coupon type computes the discount; the engine picks it by `coupon.type`.

    WHY: percent, flat, free delivery and BOGO differ only in "how much", while eligibility, stacking, caps and
        allocation are shared. Swapping the algorithm by type (and, in 3c-2, the rounding rule by feature flag) keeps
        each formula isolated, unit-testable and free of if/elif chains in the engine.

    HOW TO EXTEND: subclass, implement `compute()`, register it in STRATEGIES under a new CouponType (+ the DB CHECK).

    USED BY: CouponEngine.evaluate_stack.
    """

    kind: ClassVar[CouponType]

    @abstractmethod
    def compute(
        self, rule: CouponRule, lines: Sequence[LineBase], delivery_remaining_paise: int, rounding: RoundingStrategy
    ) -> StrategyOutcome: ...


class PercentStrategy(DiscountStrategy):
    kind = CouponType.PERCENT

    def compute(
        self, rule: CouponRule, lines: Sequence[LineBase], delivery_remaining_paise: int, rounding: RoundingStrategy
    ) -> StrategyOutcome:
        base = sum(lb.remaining_paise for lb in lines)
        raw = rounding.divide(base * (rule.percent_bps or 0), BPS_DENOMINATOR)  # rounded ONCE, here
        return StrategyOutcome(
            _cap(raw, rule.max_discount_paise, base), {lb.line.line_no: lb.remaining_paise for lb in lines}
        )


class FlatStrategy(DiscountStrategy):
    kind = CouponType.FLAT

    def compute(
        self, rule: CouponRule, lines: Sequence[LineBase], delivery_remaining_paise: int, rounding: RoundingStrategy
    ) -> StrategyOutcome:
        base = sum(lb.remaining_paise for lb in lines)
        return StrategyOutcome(
            _cap(rule.flat_paise or 0, rule.max_discount_paise, base),
            {lb.line.line_no: lb.remaining_paise for lb in lines},
        )


class FreeDeliveryStrategy(DiscountStrategy):
    kind = CouponType.FREE_DELIVERY

    def compute(
        self, rule: CouponRule, lines: Sequence[LineBase], delivery_remaining_paise: int, rounding: RoundingStrategy
    ) -> StrategyOutcome:
        return StrategyOutcome(0, {}, _cap(delivery_remaining_paise, rule.max_discount_paise))


class BogoStrategy(DiscountStrategy):
    """
    Units of the eligible lines sorted by unit price DESC (ties: variant id, then line order), paired 1st+2nd, 3rd+4th,
    ...; the cheaper unit of each pair is free; an odd leftover unit pays full price. Example: 3 x 300 + 1 x 100 ->
    [300, 300 | 300, 100] -> free 300 + 100 = 400.
    """

    kind = CouponType.BOGO

    def compute(
        self, rule: CouponRule, lines: Sequence[LineBase], delivery_remaining_paise: int, rounding: RoundingStrategy
    ) -> StrategyOutcome:
        units = sorted(
            (
                (lb.line.unit_price_paise, str(lb.line.variant_id), lb.line.line_no)
                for lb in lines
                for _ in range(lb.line.qty)
            ),
            key=lambda u: (-u[0], u[1], u[2]),
        )
        weights: dict[int, int] = {}
        for i in range(1, len(units), 2):  # the second (cheaper or equal) unit of each pair
            price, _, line_no = units[i]
            weights[line_no] = weights.get(line_no, 0) + price
        base = sum(lb.remaining_paise for lb in lines)
        return StrategyOutcome(_cap(sum(weights.values()), rule.max_discount_paise, base), weights)


STRATEGIES: Mapping[str, DiscountStrategy] = {
    s.kind.value: s for s in (PercentStrategy(), FlatStrategy(), FreeDeliveryStrategy(), BogoStrategy())
}


# ================================================================ allocation (largest remainder)
def allocate(total: int, weights: Mapping[int, int], caps: Mapping[int, int]) -> dict[int, int]:
    """
    Split `total` paise over lines proportionally to `weights` with the largest-remainder method, never giving a line
    more than its cap (its remaining base). Sum is EXACTLY `total` (requires total <= sum of caps over the lines).
    Ties: lower line_no first. Deterministic.
    """
    lines = sorted(no for no in weights if caps.get(no, 0) > 0)
    if total <= 0 or not lines:
        return {}
    effective = {no: max(weights[no], 0) for no in lines}
    if not any(effective.values()):  # all-zero weights: split evenly
        effective = dict.fromkeys(lines, 1)
    weight_sum = sum(effective.values())
    shares: dict[int, int] = {}
    remainders: list[tuple[int, int]] = []
    for no in lines:
        share, rem = divmod(total * effective[no], weight_sum)
        shares[no] = min(share, caps[no])
        remainders.append((rem, no))
    left = total - sum(shares.values())
    # 1) leftover paise by largest remainder (ties: lower line_no); 2) anything still left (caps hit) by headroom
    for _rem, no in sorted(remainders, key=lambda r: (-r[0], r[1])):
        if left == 0:
            break
        if shares[no] < caps[no]:
            shares[no] += 1
            left -= 1
    while left > 0:
        progressed = False
        for no in lines:
            room = caps[no] - shares[no]
            if room > 0 and left > 0:
                take = min(room, left)
                shares[no] += take
                left -= take
                progressed = True
        if not progressed:
            raise ValueError("allocation total exceeds the lines' capacity")
    return {no: amount for no, amount in shares.items() if amount > 0}


# ================================================================ results + engine
@dataclass(frozen=True, slots=True)
class AppliedCoupon:
    coupon_id: uuid.UUID
    code: str
    item_discount_paise: int
    delivery_discount_paise: int
    line_allocations: Mapping[int, int]  # line_no -> paise (sums to item_discount_paise)

    @property
    def total_paise(self) -> int:
        return self.item_discount_paise + self.delivery_discount_paise


@dataclass(frozen=True, slots=True)
class RejectedCoupon:
    coupon_id: uuid.UUID | None
    code: str
    reason: CouponReason
    detail: Mapping[str, int] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class StackResult:
    applied: tuple[AppliedCoupon, ...]
    rejected: tuple[RejectedCoupon, ...]
    items_subtotal_paise: int
    delivery_fee_paise: int
    engine_version: str
    rounding_strategy: str

    @property
    def item_discount_paise(self) -> int:
        return sum(a.item_discount_paise for a in self.applied)

    @property
    def delivery_discount_paise(self) -> int:
        return sum(a.delivery_discount_paise for a in self.applied)

    @property
    def line_allocations(self) -> dict[int, int]:
        out: dict[int, int] = {}
        for applied in self.applied:
            for no, amount in applied.line_allocations.items():
                out[no] = out.get(no, 0) + amount
        return out


class CouponEngine:
    """Pure evaluator. Construct once per request with the rounding strategy in force."""

    def __init__(
        self,
        rounding: RoundingStrategy | None = None,
        *,
        max_coupons: int = MAX_COUPONS_PER_CART_DEFAULT,
        mode: EvaluationMode = EvaluationMode.CHECKOUT,
    ) -> None:
        self.rounding: RoundingStrategy = rounding or HalfUpRounding()
        self.max_coupons = max_coupons
        self.mode = mode
        self.chain = CHAINS[mode]()

    def evaluate(self, cart: CartSnapshot, rule: CouponRule, customer: CustomerContext) -> StackResult:
        return self.evaluate_stack(cart, [rule], customer)

    def evaluate_stack(self, cart: CartSnapshot, rules: Sequence[CouponRule], customer: CustomerContext) -> StackResult:
        ordered = sorted(rules, key=lambda r: (-r.priority, r.created_at, str(r.id)))
        rejected: list[RejectedCoupon] = [
            RejectedCoupon(r.id, r.code, CouponReason.TOO_MANY_COUPONS) for r in ordered[self.max_coupons :]
        ]
        remaining = {line.line_no: line.amount_paise for line in cart.lines}
        delivery_remaining = cart.delivery_fee_paise
        applied: list[AppliedCoupon] = []
        exclusive = False
        for rule in ordered[: self.max_coupons]:
            ctx = EvalContext(rule, cart, customer)
            rejection = self.chain.handle(ctx)
            if rejection is not None:
                rejected.append(RejectedCoupon(rule.id, rule.code, rejection.reason, rejection.detail))
                continue
            if applied and (exclusive or not rule.stackable):
                rejected.append(RejectedCoupon(rule.id, rule.code, CouponReason.NOT_STACKABLE))
                continue
            bases = [LineBase(line, remaining[line.line_no]) for line in ctx.eligible_lines]
            outcome = STRATEGIES[rule.type].compute(rule, bases, delivery_remaining, self.rounding)
            caps = {lb.line.line_no: lb.remaining_paise for lb in bases}
            # RULE: a coupon's item discount is bounded by what is LEFT on the lines it is attributed to (its
            # weights): e.g. a BOGO after another stacked coupon cannot exceed the remaining value of the lines that
            # own the free units (found by the Hypothesis property test).
            attributable = sum(caps.get(no, 0) for no in outcome.weights if outcome.weights.get(no, 0) > 0)
            item = min(outcome.item_discount_paise, attributable)
            allocation = allocate(item, outcome.weights, caps)
            for no, amount in allocation.items():
                remaining[no] -= amount
            delivery = min(outcome.delivery_discount_paise, delivery_remaining)
            delivery_remaining -= delivery
            applied.append(AppliedCoupon(rule.id, rule.code, item, delivery, allocation))
            exclusive = exclusive or (len(applied) == 1 and not rule.stackable)
        return StackResult(
            applied=tuple(applied),
            rejected=tuple(rejected),
            items_subtotal_paise=cart.items_subtotal_paise,
            delivery_fee_paise=cart.delivery_fee_paise,
            engine_version=ENGINE_VERSION,
            rounding_strategy=self.rounding.name,
        )
