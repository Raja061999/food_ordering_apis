"""
PURPOSE:    Order modify / cancel / transition errors (5c), each mapped to one error code.
LAYER:      modules / orders (domain)
DEPENDS ON: core.exceptions, static_data.error_codes
USED BY:    orders.states, orders.changes, orders.router
"""

from __future__ import annotations

from app.common.static_data.error_codes import ErrorCode
from app.core.exceptions import AppError, ConflictError, ServiceUnavailableError


class OrderNotModifiableError(ConflictError):
    code = ErrorCode.ORDER_NOT_MODIFIABLE


class OrderNotCancellableError(ConflictError):
    code = ErrorCode.ORDER_NOT_CANCELLABLE


class InvalidOrderTransitionError(ConflictError):
    code = ErrorCode.INVALID_STATE_TRANSITION


class StaleOrderError(ConflictError):
    """expected_order_version is not the current one, or a compare-and-set lost (someone changed the order)."""

    code = ErrorCode.STALE_VERSION


class ModifyWindowClosedError(ConflictError):
    code = ErrorCode.ORDER_MODIFY_WINDOW_CLOSED


class ModifyLimitReachedError(ConflictError):
    code = ErrorCode.ORDER_MODIFY_LIMIT_REACHED


class OrderTotalIncreaseError(ConflictError):
    code = ErrorCode.ORDER_TOTAL_INCREASE


class CouponNoLongerAppliesError(ConflictError):
    code = ErrorCode.COUPON_NO_LONGER_APPLIES


class OrderBlockedError(AppError):
    code = ErrorCode.ORDER_BLOCKED


class OrderOutOfStockError(ConflictError):
    """StockPort.replace could not hold an increase (Phase 8): nothing was written."""

    code = ErrorCode.OUT_OF_STOCK


class OrderBusyError(ServiceUnavailableError):
    """The order row lock was not granted within ORDER_LOCK_TIMEOUT_MS (retryable: nothing was written)."""

    code = ErrorCode.ORDER_BUSY
