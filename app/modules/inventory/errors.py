"""
PURPOSE:    Inventory errors (Phase 8a; 8b-2 wastage / transfers; 8c-1 counts), each mapped to one error code.
LAYER:      modules / inventory (domain)
DEPENDS ON: core.exceptions, static_data.error_codes
USED BY:    inventory (service, wastage, transfers, router), pos.service (send)
"""

from __future__ import annotations

from app.common.static_data.error_codes import ErrorCode
from app.core.exceptions import AppError, ConflictError, InvalidInputError


class StockBelowReservedError(ConflictError):
    code = ErrorCode.STOCK_BELOW_RESERVED


class OutOfStockError(ConflictError):
    code = ErrorCode.OUT_OF_STOCK


class RecipeInvalidError(InvalidInputError):
    code = ErrorCode.RECIPE_INVALID


# ---- 8b-2
class WastageInvalidError(InvalidInputError):
    code = ErrorCode.WASTAGE_INVALID


class TransferInvalidError(InvalidInputError):
    code = ErrorCode.TRANSFER_INVALID


class InvalidTransferTransitionError(ConflictError):
    code = ErrorCode.INVALID_STATE_TRANSITION


class StaleTransferError(ConflictError):
    code = ErrorCode.STALE_VERSION


# ---- 8c-1
class CountInvalidError(InvalidInputError):
    code = ErrorCode.COUNT_INVALID


class CountAlreadyOpenError(ConflictError):
    code = ErrorCode.COUNT_ALREADY_OPEN


class CountSelfApprovalError(AppError):
    code = ErrorCode.COUNT_SELF_APPROVAL  # 403


class InvalidCountTransitionError(ConflictError):
    code = ErrorCode.INVALID_STATE_TRANSITION


class StaleCountError(ConflictError):
    code = ErrorCode.STALE_VERSION


class ParBelowReorderError(InvalidInputError):
    code = ErrorCode.PAR_BELOW_REORDER  # 422 (8c-2): also the mapping of the CHECK ck_inventory_stock_par_level
