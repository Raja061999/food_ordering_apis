"""
PURPOSE:    Delivery errors (9a), each mapped to one error code.
LAYER:      modules / delivery (domain)
DEPENDS ON: core.exceptions, static_data.error_codes
USED BY:    delivery (states, dispatch, service, commands, cash, earnings, settlement, routers), admin_users
"""

from __future__ import annotations

from app.common.static_data.error_codes import ErrorCode
from app.core.exceptions import AppError, ConflictError, InvalidInputError


class InvalidDeliveryTransitionError(ConflictError):
    code = ErrorCode.INVALID_DELIVERY_TRANSITION


class StaleDeliveryError(ConflictError):
    """The delivery changed meanwhile (compare-and-set matched nothing, or a stale expected version)."""

    code = ErrorCode.STALE_VERSION


class RiderProfileRequiredError(AppError):
    code = ErrorCode.RIDER_PROFILE_REQUIRED


class RiderKycNotVerifiedError(ConflictError):
    code = ErrorCode.RIDER_KYC_NOT_VERIFIED


class RiderNotOnDutyError(ConflictError):
    code = ErrorCode.RIDER_NOT_ON_DUTY


class RiderAlreadyOnDutyError(ConflictError):
    code = ErrorCode.RIDER_ALREADY_ON_DUTY


class RiderHasDeliveriesError(ConflictError):
    code = ErrorCode.RIDER_HAS_DELIVERIES


class RiderAtCapacityError(ConflictError):
    code = ErrorCode.RIDER_AT_CAPACITY


class OfferNotPendingError(ConflictError):
    code = ErrorCode.OFFER_NOT_PENDING


class OrderNotReadyError(ConflictError):
    code = ErrorCode.ORDER_NOT_READY


class DeliveryOtpInvalidError(InvalidInputError):
    code = ErrorCode.DELIVERY_OTP_INVALID


class DeliveryOtpLockedError(ConflictError):
    code = ErrorCode.DELIVERY_OTP_LOCKED


class DeliveryPhotoWindowClosedError(ConflictError):
    """9c-3: not PICKED_UP, and not DELIVERED / FAILED within DELIVERY_PHOTO_WINDOW_MINUTES of the finish."""

    code = ErrorCode.DELIVERY_PHOTO_WINDOW_CLOSED


class DeliveryPhotoExistsError(ConflictError):
    """9c-3: the delivery already has a live photo (one per delivery; a REJECTED / FAILED one may be replaced)."""

    code = ErrorCode.DELIVERY_PHOTO_EXISTS


class DeliveryInProgressError(ConflictError):
    code = ErrorCode.DELIVERY_IN_PROGRESS


# ---------------------------------------------------------------- 9c-1: COD cash
class RiderCashLimitError(ConflictError):
    code = ErrorCode.RIDER_CASH_LIMIT


class RiderCashBalanceChangedError(ConflictError):
    code = ErrorCode.RIDER_CASH_BALANCE_CHANGED


class RiderCashNothingHeldError(ConflictError):
    code = ErrorCode.RIDER_CASH_NOTHING_HELD


class RiderCashSelfDepositError(AppError):
    code = ErrorCode.RIDER_CASH_SELF_DEPOSIT


class VarianceReasonRequiredError(InvalidInputError):
    code = ErrorCode.RIDER_CASH_VARIANCE_REASON_REQUIRED


class RiderCashNotReversibleError(ConflictError):
    code = ErrorCode.RIDER_CASH_NOT_REVERSIBLE


class RiderHoldsCashError(ConflictError):
    code = ErrorCode.RIDER_HOLDS_CASH


class CodAmountMismatchError(ConflictError):
    code = ErrorCode.COD_AMOUNT_MISMATCH


# ---------------------------------------------------------------- 9c-2a: rider pay (ADR 0044)
class RiderReviewSelfError(AppError):
    """403: the cashier who counted a variance, or its rider, decides on it; or a rider's own adjustment."""

    code = ErrorCode.RIDER_REVIEW_SELF


class VarianceNotOpenError(ConflictError):
    code = ErrorCode.RIDER_VARIANCE_NOT_OPEN


class VarianceChangedError(ConflictError):
    code = ErrorCode.RIDER_VARIANCE_CHANGED


class DeductionCapError(ConflictError):
    code = ErrorCode.RIDER_DEDUCTION_CAP


class AdjustmentInsufficientError(ConflictError):
    code = ErrorCode.RIDER_ADJUSTMENT_INSUFFICIENT


class AdjustmentUseReversalError(ConflictError):
    code = ErrorCode.RIDER_ADJUSTMENT_USE_REVERSAL


class RateCardConflictError(ConflictError):
    code = ErrorCode.RIDER_RATE_CARD_CONFLICT


class AdjustmentSelfApprovalError(AppError):
    """403: the requester decides their own adjustment (maker-checker; CHECK four_eyes refuses it too)."""

    code = ErrorCode.ADJUSTMENT_SELF_APPROVAL


class AdjustmentNotPendingError(ConflictError):
    code = ErrorCode.ADJUSTMENT_NOT_PENDING


class StaleAdjustmentError(ConflictError):
    code = ErrorCode.STALE_VERSION


class AdjustmentExpiredError(ConflictError):
    code = ErrorCode.RIDER_ADJUSTMENT_EXPIRED


class AdjustmentLargeError(AppError):
    """403: above RIDER_ADJUSTMENT_LARGE_PAISE, approving needs rider_pay:adjust_approve_large as well."""

    code = ErrorCode.RIDER_ADJUSTMENT_LARGE


# ---------------------------------------------------------------- 9c-2b-1: payouts (ADR 0045)
class PayoutDraftExistsError(ConflictError):
    """409: one DRAFT batch per outlet at a time (partial unique index uq_rider_payout_batches_outlet_draft)."""

    code = ErrorCode.RIDER_PAYOUT_DRAFT_EXISTS


class PayoutStaleError(ConflictError):
    """409: the batch's version is not the one the caller saw."""

    code = ErrorCode.STALE_VERSION


class PayoutNothingToPayError(ConflictError):
    code = ErrorCode.RIDER_PAYOUT_NOTHING_TO_PAY


class PayoutNotDraftError(ConflictError):
    code = ErrorCode.RIDER_PAYOUT_NOT_DRAFT


class PayoutExpiredError(ConflictError):
    code = ErrorCode.RIDER_PAYOUT_EXPIRED


class PayoutSelfApprovalError(AppError):
    """403: the drafter approves their own batch (maker-checker; CHECK four_eyes refuses it too)."""

    code = ErrorCode.RIDER_PAYOUT_SELF_APPROVAL


class PayoutLargeError(AppError):
    """403: above RIDER_PAYOUT_LARGE_BATCH_PAISE, approving needs rider_pay:payout_approve_large as well."""

    code = ErrorCode.RIDER_PAYOUT_LARGE


# ---------------------------------------------------------------- 9c-2b-2: the payout bank (ADR 0046)
class PayoutBankUnavailableError(AppError):
    """503: the bank did not answer a beneficiary registration (down, timeout, breaker open): nothing was saved."""

    code = ErrorCode.RIDER_PAYOUT_BANK_UNAVAILABLE


class PayoutAccountRejectedError(AppError):
    """422: the bank answered and refused the account (its code is kept; the input is never echoed)."""

    code = ErrorCode.RIDER_PAYOUT_ACCOUNT_REJECTED
