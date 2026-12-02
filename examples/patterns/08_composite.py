"""
PURPOSE:    Composite demo: a menu tree where a category and a dish answer the same questions (cheapest price,
            dish count), so callers never check which one they hold.
LAYER:      examples
DEPENDS ON: stdlib only
USED BY:    docs/PATTERNS.md, tests/unit/test_pattern_demos_core.py. Real: app/modules/catalog/composite.py.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field


class MenuNode(ABC):
    """
    PATTERN: Composite. Leaves and containers share one interface; containers delegate to their children.
    WHY: a menu is a tree of any depth (Mains > Biryani > Chicken); "from Rs X" and counts roll up without the
        caller writing recursion or isinstance checks.
    HOW TO EXTEND: a new node kind (a combo) implements the same two methods; the tree code does not change.
    USED BY: this demo; real: catalog MenuNode (availability, "from" price, combo saving roll up).
    """

    @abstractmethod
    def min_price_paise(self) -> int | None: ...

    @abstractmethod
    def dish_count(self) -> int: ...


@dataclass
class Dish(MenuNode):
    name: str
    price_paise: int
    available: bool = True

    def min_price_paise(self) -> int | None:
        return self.price_paise if self.available else None

    def dish_count(self) -> int:
        return 1


@dataclass
class Category(MenuNode):
    name: str
    children: list[MenuNode] = field(default_factory=list)

    def min_price_paise(self) -> int | None:
        prices = [p for child in self.children if (p := child.min_price_paise()) is not None]
        return min(prices) if prices else None

    def dish_count(self) -> int:
        return sum(child.dish_count() for child in self.children)


if __name__ == "__main__":
    biryani = Category("Biryani", [Dish("Chicken 500g", 29_900), Dish("Veg 500g", 21_900, available=False)])
    menu = Category("Mains", [biryani, Dish("Paneer tikka", 24_900)])
    print(menu.dish_count(), menu.min_price_paise())  # 3 dishes, from Rs 249 (the cheaper veg one is unavailable)
