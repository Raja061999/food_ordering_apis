"""
PURPOSE:    Standalone demo of the Strategy pattern with coupon discounts (percent / flat / free delivery / BOGO) and
            a GST split (CGST+SGST vs IGST). No framework, integer paise only. Run:
                uv run python examples/patterns/12_strategy.py
LAYER:      examples
DEPENDS ON: stdlib only
USED BY:    docs/PATTERNS.md, tests/unit/test_pattern_demos.py.
            Real usage: app/modules/coupons/engine.py (DiscountStrategy, RoundingStrategy); later TaxStrategy
            (Phase 5), Rider/ChefAssignmentStrategy (Phase 7), StockDeductionStrategy (Phase 8).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass

BPS = 10_000  # basis points: 1 bps = 0.01 %


def half_up(numerator: int, denominator: int) -> int:
    """Integer division rounding half up: the ONE place money is rounded (never floats)."""
    return (numerator + denominator // 2) // denominator


@dataclass(frozen=True)
class Cart:
    unit_prices_paise: tuple[int, ...]  # one entry per unit (2 x Rs 199 -> (19900, 19900))
    delivery_fee_paise: int

    @property
    def items_paise(self) -> int:
        return sum(self.unit_prices_paise)


@dataclass(frozen=True)
class Discount:
    items_paise: int = 0
    delivery_paise: int = 0

    @property
    def total_paise(self) -> int:
        return self.items_paise + self.delivery_paise


class DiscountStrategy(ABC):
    """
    PATTERN: Strategy. One interface ("how much does this coupon take off this cart?"), one class per algorithm,
        picked at RUNTIME from data (the coupon row's `type`), never by an if/elif chain in the checkout code.

    WHY: checkout must not change when marketing invents a new discount. Each algorithm is small, testable alone
        and swappable; the caller (Checkout) is closed for modification and open for extension.

    HOW TO EXTEND: subclass DiscountStrategy, implement `discount()`, register it in STRATEGIES under a new type
        name. Nothing else changes (see the "spend X get Y" example at the bottom).

    USED BY: this demo; app/modules/coupons/engine.py (PercentStrategy, FlatStrategy, FreeDeliveryStrategy,
        BogoStrategy behind CouponEngine).
    """

    @abstractmethod
    def discount(self, cart: Cart) -> Discount: ...


@dataclass(frozen=True)
class Percent(DiscountStrategy):
    bps: int
    cap_paise: int | None = None

    def discount(self, cart: Cart) -> Discount:
        amount = half_up(cart.items_paise * self.bps, BPS)  # rounded ONCE
        return Discount(items_paise=min(amount, self.cap_paise) if self.cap_paise is not None else amount)


@dataclass(frozen=True)
class Flat(DiscountStrategy):
    paise: int

    def discount(self, cart: Cart) -> Discount:
        return Discount(items_paise=min(self.paise, cart.items_paise))  # never below zero


class FreeDelivery(DiscountStrategy):
    def discount(self, cart: Cart) -> Discount:
        return Discount(delivery_paise=cart.delivery_fee_paise)


class Bogo(DiscountStrategy):
    """Units sorted by price (desc) and paired; the cheaper unit of each pair is free; an odd last unit pays."""

    def discount(self, cart: Cart) -> Discount:
        ordered = sorted(cart.unit_prices_paise, reverse=True)
        return Discount(items_paise=sum(ordered[1::2]))


STRATEGIES: dict[str, type[DiscountStrategy]] = {
    "PERCENT": Percent,
    "FLAT": Flat,
    "FREE_DELIVERY": FreeDelivery,
    "BOGO": Bogo,
}


def strategy_for(row: dict[str, int | str | None]) -> DiscountStrategy:
    """Runtime selection from data (a coupon row), the way CouponEngine does it."""
    kind = str(row["type"])
    if kind == "PERCENT":
        cap = row.get("max_discount_paise")
        return Percent(int(row["percent_bps"] or 0), int(cap) if cap is not None else None)
    if kind == "FLAT":
        return Flat(int(row["flat_paise"] or 0))
    return STRATEGIES[kind]()


class Checkout:
    """Context: knows nothing about any particular discount algorithm."""

    def __init__(self, strategy: DiscountStrategy) -> None:
        self.strategy = strategy

    def payable_paise(self, cart: Cart) -> int:
        d = self.strategy.discount(cart)
        return cart.items_paise + cart.delivery_fee_paise - d.total_paise


# ---------------------------------------------------------------- a second family: chosen from SETTINGS, not data
class TaxStrategy(ABC):
    """GST split: intra-state = CGST + SGST (half each), inter-state = IGST (all of it)."""

    @abstractmethod
    def split(self, tax_paise: int) -> dict[str, int]: ...


class IntraState(TaxStrategy):
    def split(self, tax_paise: int) -> dict[str, int]:
        cgst = tax_paise // 2
        return {"CGST": cgst, "SGST": tax_paise - cgst}  # the odd paisa goes to SGST: parts always sum exactly


class InterState(TaxStrategy):
    def split(self, tax_paise: int) -> dict[str, int]:
        return {"IGST": tax_paise}


def tax_strategy(outlet_state: str, customer_state: str) -> TaxStrategy:
    return IntraState() if outlet_state == customer_state else InterState()


if __name__ == "__main__":
    cart = Cart(unit_prices_paise=(34900, 19900, 19900), delivery_fee_paise=4000)
    rows: list[dict[str, int | str | None]] = [
        {"type": "PERCENT", "percent_bps": 2000, "max_discount_paise": 10000},
        {"type": "PERCENT", "percent_bps": 1250, "max_discount_paise": None},
        {"type": "FLAT", "flat_paise": 15000},
        {"type": "FREE_DELIVERY"},
        {"type": "BOGO"},
    ]
    print(f"cart: items {cart.items_paise} + delivery {cart.delivery_fee_paise} paise")
    for row in rows:
        strategy = strategy_for(row)
        print(f"{type(strategy).__name__:13} -> payable {Checkout(strategy).payable_paise(cart)} paise")

    # Extension without touching Checkout: "spend Rs 500, get Rs 75 off".
    class SpendAndSave(DiscountStrategy):
        def discount(self, cart: Cart) -> Discount:
            return Discount(items_paise=7500 if cart.items_paise >= 50000 else 0)

    print(f"{'SpendAndSave':13} -> payable {Checkout(SpendAndSave()).payable_paise(cart)} paise")
    print("GST on 1001 paise:", tax_strategy("29", "29").split(1001), tax_strategy("29", "33").split(1001))
