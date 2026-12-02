"""
PURPOSE:    Kitchen errors (7a), each mapped to one error code.
LAYER:      modules / kitchen (domain)
DEPENDS ON: core.exceptions, static_data.error_codes
USED BY:    kitchen (states, tickets, commands, chefs, router)
"""

from __future__ import annotations

from app.common.static_data.error_codes import ErrorCode
from app.core.exceptions import AppError, ConflictError


class InvalidKotTransitionError(ConflictError):
    code = ErrorCode.INVALID_STATE_TRANSITION


class StaleKotError(ConflictError):
    """The ticket changed meanwhile (compare-and-set on version matched nothing, or a stale expected version)."""

    code = ErrorCode.STALE_VERSION


class KotAssignedToOtherError(ConflictError):
    code = ErrorCode.KOT_ASSIGNED_TO_OTHER


class ChefProfileRequiredError(AppError):
    code = ErrorCode.CHEF_PROFILE_REQUIRED


class ChefNotOnShiftError(ConflictError):
    code = ErrorCode.CHEF_NOT_ON_SHIFT


class CommandNotUndoableError(ConflictError):
    code = ErrorCode.COMMAND_NOT_UNDOABLE


class StationAtCapacityError(ConflictError):
    """7b: the station already cooks `capacity` tickets (IN_PROGRESS); a kitchen manager may still start one."""

    code = ErrorCode.STATION_AT_CAPACITY
