"""
PURPOSE:    POS errors (7c-1 bills, 7c-2 payments and shift close), each mapped to one error code.
LAYER:      modules / pos (domain)
DEPENDS ON: core.exceptions, static_data.error_codes
USED BY:    pos (states, commands, service, router)
"""

from __future__ import annotations

from app.common.static_data.error_codes import ErrorCode
from app.core.exceptions import AppError, ConflictError, InvalidInputError, ServiceUnavailableError


class ShiftRequiredError(ConflictError):
    code = ErrorCode.POS_SHIFT_REQUIRED


class ShiftAlreadyOpenError(ConflictError):
    code = ErrorCode.POS_SHIFT_ALREADY_OPEN


class BillNotEditableError(ConflictError):
    code = ErrorCode.POS_BILL_NOT_EDITABLE


class DiscountLimitError(AppError):
    code = ErrorCode.POS_DISCOUNT_LIMIT


class BillEmptyError(InvalidInputError):
    code = ErrorCode.POS_BILL_EMPTY


class BillBlockedError(AppError):
    code = ErrorCode.POS_BILL_BLOCKED


class BillLimitError(InvalidInputError):
    code = ErrorCode.POS_BILL_LIMIT


class InvalidBillTransitionError(ConflictError):
    code = ErrorCode.INVALID_STATE_TRANSITION


class StaleBillError(ConflictError):
    code = ErrorCode.STALE_VERSION


# ---- 7c-2
class BillNotPayableError(ConflictError):
    code = ErrorCode.POS_BILL_NOT_PAYABLE


class OverpaymentError(InvalidInputError):
    code = ErrorCode.POS_OVERPAYMENT


class PaymentPendingError(ConflictError):
    code = ErrorCode.POS_PAYMENT_PENDING


class BillHasPaymentsError(ConflictError):
    code = ErrorCode.POS_BILL_HAS_PAYMENTS


class ShiftNotClearError(ConflictError):
    code = ErrorCode.POS_SHIFT_NOT_CLEAR


class VarianceReasonRequiredError(InvalidInputError):
    code = ErrorCode.POS_VARIANCE_REASON_REQUIRED


class GatewayDownError(ServiceUnavailableError):
    code = ErrorCode.PAYMENT_GATEWAY_UNAVAILABLE
