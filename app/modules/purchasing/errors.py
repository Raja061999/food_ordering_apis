"""
PURPOSE:    Purchasing errors (Phase 8b-1), each mapped to one error code.
LAYER:      modules / purchasing (domain)
DEPENDS ON: core.exceptions, static_data.error_codes
USED BY:    purchasing (suppliers, orders, receiving, router)
"""

from __future__ import annotations

from app.common.static_data.error_codes import ErrorCode
from app.core.exceptions import AppError, ConflictError, InvalidInputError


class PurchaseOrderInvalidError(InvalidInputError):
    code = ErrorCode.PURCHASE_ORDER_INVALID


class PurchaseSelfApprovalError(AppError):
    code = ErrorCode.PURCHASE_SELF_APPROVAL  # 403


class InvalidPoTransitionError(ConflictError):
    code = ErrorCode.INVALID_STATE_TRANSITION


class StalePurchaseOrderError(ConflictError):
    code = ErrorCode.STALE_VERSION


class GrnInvalidError(InvalidInputError):
    code = ErrorCode.GRN_INVALID


class GrnOverReceiptError(ConflictError):
    code = ErrorCode.GRN_OVER_RECEIPT
