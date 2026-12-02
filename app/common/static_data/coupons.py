"""
PURPOSE:    Coupon enums, reason codes, limits and the code alphabet (SPEC Part 1A #12 Strategy; 3c-1).
LAYER:      common / static_data
DEPENDS ON: stdlib only
USED BY:    modules.coupons (engine, services, schemas), migration 0013 (CHECK constraints)

MONEY: integer paise everywhere; percentages in BASIS POINTS (1 bps = 0.01 %, 10000 = 100 %). No floats, ever.
"""

from __future__ import annotations

from enum import StrEnum

ENGINE_VERSION = "coupon-engine/1"  # stored on every redemption: a later engine/flag change cannot alter old amounts
BPS_DENOMINATOR = 10_000
MAX_COUPONS_PER_CART_DEFAULT = 3
MAX_CART_LINES = 50
MAX_LINE_QTY = 99

# Server-generated codes: no 0/O, 1/I/L, 5/S, 2/Z, 8/B lookalikes (read aloud / typed from a poster without errors).
CODE_ALPHABET = "ACDEFGHJKMNPQRTUVWXY34679"
GENERATED_CODE_LENGTH = 10
MIN_RECOMMENDED_CODE_LENGTH = 8  # shorter vanity codes are allowed but answered with a warning (easy to guess)


class CouponType(StrEnum):
    """Which discount Strategy applies."""

    PERCENT = "PERCENT"  # percent_bps of the eligible item subtotal, capped by max_discount_paise
    FLAT = "FLAT"  # flat_paise off the eligible item subtotal
    FREE_DELIVERY = "FREE_DELIVERY"  # the delivery fee (capped by max_discount_paise when set)
    BOGO = "BOGO"  # eligible units paired by price: the cheaper of each pair is free


class CouponStatus(StrEnum):
    DRAFT = "DRAFT"  # being configured; never applies
    ACTIVE = "ACTIVE"  # applies inside its validity window
    INACTIVE = "INACTIVE"  # switched off (can be re-activated)


class ScopeType(StrEnum):
    """Restrict a coupon to some lines (no scope rows = every line is eligible)."""

    CATEGORY = "CATEGORY"  # the category AND its sub-categories
    PRODUCT = "PRODUCT"
    VARIANT = "VARIANT"


class RedemptionState(StrEnum):
    RESERVED = "RESERVED"  # held for an order in checkout; expires (DB clock) unless redeemed
    REDEEMED = "REDEEMED"  # the order was paid / placed
    RELEASED = "RELEASED"  # compensation (order failed / cancelled) or expiry: the use is given back


class ReleaseReason(StrEnum):
    EXPIRED = "EXPIRED"
    COMPENSATION = "COMPENSATION"  # saga rollback (the checkout failed)
    ORDER_CANCELLED = "ORDER_CANCELLED"  # 5c: the customer cancelled the PENDING order (REDEEMED -> RELEASED)
    COUPON_DROPPED = "COUPON_DROPPED"  # 5c: a modify no longer qualified and the customer dropped the coupon
    ORDER_REJECTED = "ORDER_REJECTED"  # 7a: the outlet (or the auto-reject job) rejected the PENDING order


class CouponReason(StrEnum):
    """
    Why a coupon does not apply. The first group is UNIFORM: the customer gets the same COUPON_INVALID answer as for a
    code that does not exist, so the endpoint cannot be used to discover codes, unreleased promotions or targeted
    offers. The second group is only reachable once the coupon is genuinely available to this customer.
    """

    # uniform (never shown distinctly to customers)
    NOT_FOUND = "NOT_FOUND"
    INACTIVE = "INACTIVE"
    NOT_ALLOWLISTED = "NOT_ALLOWLISTED"
    WRONG_OUTLET = "WRONG_OUTLET"
    NOT_YET_VALID = "NOT_YET_VALID"
    # specific
    EXPIRED = "EXPIRED"
    MIN_ORDER = "MIN_ORDER"
    NO_ELIGIBLE_ITEMS = "NO_ELIGIBLE_ITEMS"
    USAGE_LIMIT_REACHED = "USAGE_LIMIT_REACHED"
    PER_USER_LIMIT = "PER_USER_LIMIT"
    FIRST_ORDER_ONLY = "FIRST_ORDER_ONLY"
    NOT_STACKABLE = "NOT_STACKABLE"
    TOO_MANY_COUPONS = "TOO_MANY_COUPONS"
    DUPLICATE_CODE = "DUPLICATE_CODE"


UNIFORM_REASONS = frozenset(
    {
        CouponReason.NOT_FOUND,
        CouponReason.INACTIVE,
        CouponReason.NOT_ALLOWLISTED,
        CouponReason.WRONG_OUTLET,
        CouponReason.NOT_YET_VALID,
    }
)
PUBLIC_INVALID_CODE = "COUPON_INVALID"
PUBLIC_INVALID_MESSAGE = "This code can't be applied."

# Customer-facing messages for the specific reasons ({...} filled from the evaluation).
REASON_MESSAGES: dict[CouponReason, str] = {
    CouponReason.EXPIRED: "This coupon has expired.",
    CouponReason.MIN_ORDER: "Add items worth {shortfall_paise} paise more to use this coupon.",
    CouponReason.NO_ELIGIBLE_ITEMS: "None of the items in your cart are eligible for this coupon.",
    CouponReason.USAGE_LIMIT_REACHED: "This coupon has been fully used.",
    CouponReason.PER_USER_LIMIT: "You have already used this coupon the maximum number of times.",
    CouponReason.FIRST_ORDER_ONLY: "This coupon is only valid on your first order.",
    CouponReason.NOT_STACKABLE: "This coupon can't be combined with the other coupons in your cart.",
    CouponReason.TOO_MANY_COUPONS: "Too many coupons in one cart.",
    CouponReason.DUPLICATE_CODE: "This coupon is already applied.",
}
