"""
PURPOSE:    Coupon errors (each maps to one catalogue code -> HTTP status via the error middleware).
LAYER:      modules / coupons
DEPENDS ON: core.exceptions, static_data.error_codes
USED BY:    modules.coupons services
"""

from __future__ import annotations

from app.common.static_data.error_codes import ErrorCode
from app.core.exceptions import AppError, ConflictError, ServiceUnavailableError


class CouponInvalidError(AppError):
    """422 COUPON_INVALID: unknown / inactive / not available to this customer (uniform: no detail)."""

    code = ErrorCode.COUPON_INVALID


class CouponExpiredError(AppError):
    """422 COUPON_EXPIRED."""

    code = ErrorCode.COUPON_EXPIRED


class CouponLimitReachedError(ConflictError):
    """409 COUPON_LIMIT_REACHED (total or per-customer limit)."""

    code = ErrorCode.COUPON_LIMIT_REACHED


class CouponCodeTakenError(ConflictError):
    """409 COUPON_CODE_TAKEN."""

    code = ErrorCode.COUPON_CODE_TAKEN


class CouponRedemptionStateError(ConflictError):
    """409 COUPON_REDEMPTION_STATE (e.g. redeem after a compensation release)."""

    code = ErrorCode.COUPON_REDEMPTION_STATE


class CouponBusyError(ServiceUnavailableError):
    """503 COUPON_BUSY + Retry-After: the coupon row lock was not granted within COUPON_LOCK_TIMEOUT_MS (retryable)."""

    code = ErrorCode.COUPON_BUSY

    def __init__(self) -> None:
        super().__init__(headers={"Retry-After": "1"})


class CouponValidationLockedError(AppError):
    """429 COUPON_VALIDATION_LOCKED + Retry-After: too many failed validations (per customer or per IP)."""

    code = ErrorCode.COUPON_VALIDATION_LOCKED

    def __init__(self, retry_after_s: int) -> None:
        super().__init__(headers={"Retry-After": str(max(1, retry_after_s))})
