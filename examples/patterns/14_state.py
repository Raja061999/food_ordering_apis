"""
PURPOSE:    State demo: an order's allowed transitions and "can the customer modify it?" live in one class per state.
LAYER:      examples
DEPENDS ON: stdlib only
USED BY:    docs/PATTERNS.md, tests/unit/test_pattern_demos_core.py. Real usage: app/modules/media/states.py
            (UploadState per FileUpload state); Phase 5b/5c order states.
"""

from __future__ import annotations


class InvalidTransitionError(Exception): ...


class OrderState:
    """
    PATTERN: State. Behaviour that depends on the object's state lives in one class per state; the object delegates.
    WHY: no `if status == ... elif ...` scattered over services: each state declares its own allowed transitions and
        rules (only a PENDING order can be modified), so an illegal move is impossible to write by accident.
    HOW TO EXTEND: a new status = a new OrderState subclass + entries in `allowed`; the order code does not change.
    USED BY: this demo; real: UploadState (INITIATED -> UPLOADED -> PROCESSING -> READY / REJECTED / FAILED).
    """

    name = "?"
    allowed: frozenset[str] = frozenset()  # terminal states (DELIVERED, CANCELLED) allow nothing
    customer_can_modify = False

    def move(self, order: Order, target: str) -> None:
        if target not in self.allowed:
            raise InvalidTransitionError(f"{self.name} -> {target}")
        order.state = STATES[target]


class Pending(OrderState):
    name, allowed, customer_can_modify = "PENDING", frozenset({"CONFIRMED", "CANCELLED"}), True


class Confirmed(OrderState):
    name, allowed = "CONFIRMED", frozenset({"DELIVERED", "CANCELLED"})


class Terminal(OrderState):  # DELIVERED / CANCELLED: `allowed` stays empty
    def __init__(self, name: str) -> None:
        self.name = name


STATES: dict[str, OrderState] = {
    s.name: s for s in (Pending(), Confirmed(), Terminal("DELIVERED"), Terminal("CANCELLED"))
}


class Order:
    def __init__(self) -> None:
        self.state: OrderState = STATES["PENDING"]


if __name__ == "__main__":
    order = Order()
    order.state.move(order, "CONFIRMED")
    print(order.state.name, order.state.customer_can_modify)  # CONFIRMED False
