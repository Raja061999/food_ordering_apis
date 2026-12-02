"""
PURPOSE:    The POS bill lifecycle (State pattern, light): the ONE transition table (static_data.pos.BILL_TRANSITIONS)
            enforced on every status change, with each target's entry columns. Only POS commands and the send step
            change a bill's status, always through `move()`, under the bill's row lock.
LAYER:      modules / pos (domain)
DEPENDS ON: static_data.pos, pos.models, pos.errors
USED BY:    pos.commands (hold / resume / void), pos.service (send), pos.payments (paid)
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import func

from app.common.static_data.pos import BILL_TRANSITIONS, EDITABLE, BillStatus
from app.modules.pos.errors import BillNotEditableError, InvalidBillTransitionError
from app.modules.pos.models import PosBill

ENTRY_VALUES: dict[BillStatus, Any] = {
    BillStatus.HELD: lambda reason: {"held_at": func.now()},
    BillStatus.OPEN: lambda reason: {"held_at": None},
    BillStatus.SENT: lambda reason: {"sent_at": func.now()},
    BillStatus.PAID: lambda reason: {"paid_at": func.now()},  # 7c-2: by pos.payments when the tenders settle it
    BillStatus.VOID: lambda reason: {"voided_at": func.now(), "void_reason": reason or "void"},
}


def require_editable(bill: PosBill) -> None:
    if BillStatus(bill.status) not in EDITABLE:
        raise BillNotEditableError(f"This bill is {bill.status}; only an OPEN bill can be changed.")


def move(bill: PosBill, target: BillStatus, reason: str | None = None) -> None:
    """Set the new status + its entry columns (the caller holds the row lock and flushes: ORM version CAS)."""
    current = BillStatus(bill.status)
    if target not in BILL_TRANSITIONS[current]:
        raise InvalidBillTransitionError(f"A bill cannot go from {current} to {target}.")
    bill.status = target.value
    for column, value in ENTRY_VALUES[target](reason).items():
        setattr(bill, column, value)
