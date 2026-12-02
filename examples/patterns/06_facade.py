"""
PURPOSE:    Facade demo: one `place_order()` hides inventory, payment and kitchen, incl. compensation on failure.
LAYER:      examples
DEPENDS ON: stdlib only
USED BY:    docs/PATTERNS.md, tests/unit/test_pattern_demos_core.py. Real usage: app/modules/media/facade.py
            (FileUploadFacade); Phase 5b CheckoutFacade.
"""

from __future__ import annotations


class Inventory:
    def __init__(self, stock: dict[str, int]) -> None:
        self.stock = stock

    def take(self, sku: str, qty: int) -> None:
        if self.stock.get(sku, 0) < qty:
            raise RuntimeError(f"out of stock: {sku}")
        self.stock[sku] -= qty


def charge(amount_paise: int) -> str:  # the payment subsystem: declines anything above Rs 1000
    if amount_paise > 100_000:
        raise RuntimeError("card declined")
    return f"pay-{amount_paise}"


class OrderFacade:
    """
    PATTERN: Facade. One simple entry point for a multi-step use case over several subsystems.
    WHY: callers (an HTTP route, a POS screen) need "place an order", not the right sequence of reserve / charge /
        ticket calls and which step to undo when a later one fails. That knowledge lives in ONE place.
    HOW TO EXTEND: add a step (e.g. loyalty points) inside the facade; callers do not change.
    USED BY: this demo; real: FileUploadFacade (S3 + Postgres + rules + state machine, with compensation).
    """

    def __init__(self, inventory: Inventory) -> None:
        self.inventory = inventory
        self.kitchen_tickets: list[str] = []

    def place_order(self, sku: str, qty: int, unit_paise: int) -> str:
        self.inventory.take(sku, qty)
        try:
            payment = charge(qty * unit_paise)
        except RuntimeError:
            self.inventory.stock[sku] += qty  # compensation: the caller never sees half an order
            raise
        self.kitchen_tickets.append(f"{qty} x {sku}")
        return payment


if __name__ == "__main__":
    facade = OrderFacade(Inventory({"biryani": 5}))
    print(facade.place_order("biryani", 2, 24_900), facade.kitchen_tickets, facade.inventory.stock)
