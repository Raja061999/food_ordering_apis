"""
PURPOSE:    Decorator demo: price adjustments stacked as wrappers around a base calculator; the order is data.
LAYER:      examples
DEPENDS ON: stdlib only
USED BY:    docs/PATTERNS.md, tests/unit/test_pattern_demos_core.py. Real usage: app/pricing/calculators.py
            (LineSubtotals -> Coupon -> PackagingFee -> DeliveryFee -> Tax -> Totals), order in app/pricing/pipeline.py.
"""

from __future__ import annotations

from abc import ABC, abstractmethod


class Calculator(ABC):  # the component interface
    @abstractmethod
    def price(self, subtotal_paise: int) -> list[tuple[str, int]]: ...


class Base(Calculator):  # the innermost component
    def price(self, subtotal_paise: int) -> list[tuple[str, int]]:
        return [("items", subtotal_paise)]


class Step(Calculator):
    """
    PATTERN: Decorator. Wraps a component with the same interface and adds behaviour before / after delegating.
    WHY: each adjustment (discount, fee, tax) is a small class tested alone; adding one never edits the others, and
        the ORDER is a list (one place), not an if-ladder inside one big function.
    HOW TO EXTEND: subclass Step, implement adjust(); add it to the list passed to stack().
    USED BY: this demo; real: PriceStep subclasses in app/pricing/calculators.py.
    """

    def __init__(self, inner: Calculator) -> None:
        self.inner = inner

    def price(self, subtotal_paise: int) -> list[tuple[str, int]]:
        rows = self.inner.price(subtotal_paise)  # inner first: steps see what earlier steps produced
        return [*rows, self.adjust(rows)]

    @abstractmethod
    def adjust(self, rows: list[tuple[str, int]]) -> tuple[str, int]: ...


def _sum(rows: list[tuple[str, int]]) -> int:
    return sum(v for _, v in rows)


class TenPercentOff(Step):
    def adjust(self, rows: list[tuple[str, int]]) -> tuple[str, int]:
        return ("discount", -((_sum(rows) * 1000 + 5000) // 10000))


class PackagingFee(Step):
    def adjust(self, rows: list[tuple[str, int]]) -> tuple[str, int]:
        return ("packaging", 1000)


class FivePercentTax(Step):
    def adjust(self, rows: list[tuple[str, int]]) -> tuple[str, int]:
        return ("tax", (_sum(rows) * 500 + 5000) // 10000)


def stack(steps: list[type[Step]]) -> Calculator:
    calc: Calculator = Base()
    for step in steps:  # first in the list = innermost = runs first
        calc = step(calc)
    return calc


if __name__ == "__main__":
    print(stack([TenPercentOff, PackagingFee, FivePercentTax]).price(29900))
    print(stack([PackagingFee, TenPercentOff, FivePercentTax]).price(29900))  # order changes the discount base
