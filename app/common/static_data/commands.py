"""
PURPOSE:    Every kind of undoable command recorded in command_log (Command pattern): kitchen (7a) and POS (7c).
LAYER:      common / static_data
DEPENDS ON: stdlib only
USED BY:    kitchen.commands, pos.commands, delivery.commands (9a),
            kitchen.models (CHECK on command_log.kind), migrations 0027 / 0030 / 0043

RULE: append-only (the CHECK lists them; a new kind = a member + a CHECK swap in a migration).
"""

from __future__ import annotations

from enum import StrEnum


class CommandKind(StrEnum):
    # ---- kitchen (7a): target = a KOT
    ASSIGN_CHEF = "ASSIGN_CHEF"
    REVOKE_CHEF = "REVOKE_CHEF"
    # ---- POS (7c-1): target = a POS bill
    ADD_ITEM = "ADD_ITEM"
    REMOVE_ITEM = "REMOVE_ITEM"
    CHANGE_QTY = "CHANGE_QTY"
    APPLY_DISCOUNT = "APPLY_DISCOUNT"
    HOLD_BILL = "HOLD_BILL"
    RESUME_BILL = "RESUME_BILL"
    VOID_BILL = "VOID_BILL"
    # ---- delivery (9a): target = a delivery
    ASSIGN_RIDER = "ASSIGN_RIDER"
    REASSIGN_RIDER = "REASSIGN_RIDER"
    REVOKE_RIDER = "REVOKE_RIDER"


KITCHEN_COMMANDS: frozenset[CommandKind] = frozenset({CommandKind.ASSIGN_CHEF, CommandKind.REVOKE_CHEF})
DELIVERY_COMMANDS: frozenset[CommandKind] = frozenset(
    {CommandKind.ASSIGN_RIDER, CommandKind.REASSIGN_RIDER, CommandKind.REVOKE_RIDER}
)
POS_COMMANDS: frozenset[CommandKind] = frozenset(CommandKind) - KITCHEN_COMMANDS - DELIVERY_COMMANDS
