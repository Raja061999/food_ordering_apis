"""
PURPOSE:    The menu as a Composite: categories contain sub-categories and products; combos contain variants.
            One interface (MenuNode: get_price / get_availability / render) for leaves and containers.
LAYER:      modules / catalog (domain, pure: no I/O)
DEPENDS ON: stdlib only
USED BY:    modules.catalog.read_repository (product detail, outlet menu tree), tests/unit/test_composite.py

Prices are integer paise, already resolved for ONE outlet (override price if set, else the catalog price).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True, slots=True)
class VariantView:
    """A sellable variant at one outlet (effective price + availability already resolved)."""

    id: str
    label: str
    sku: str
    weight_grams: int | None
    price_paise: int
    mrp_paise: int
    available: bool

    def render(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "sku": self.sku,
            "weight_grams": self.weight_grams,
            "price_paise": self.price_paise,
            "mrp_paise": self.mrp_paise,
            "is_available": self.available,
        }


class MenuNode(ABC):
    """
    PATTERN: Composite. Category (container), Product (leaf) and Combo (leaf that itself bundles variants) share
        one interface, so a client prices / filters / renders a whole subtree without asking "what are you?".

    WHY: the menu is a tree of arbitrary depth (Biryani > Hyderabadi > Chicken) and a combo is a "product made of
        products". Without a common interface every consumer (menu API, POS, future recommendations) would repeat
        the recursion and the "is anything inside available?" / "from ₹X" rules, and get them subtly different.

    HOW TO EXTEND: add a node type (e.g. a "Meal builder" with choice groups) by subclassing MenuNode and
        implementing the three methods; containers need no change.

    USED BY: read_repository.ProductReadRepository (detail + menu), tests/unit/test_composite.py.
    """

    @abstractmethod
    def get_price(self) -> int | None:
        """Lowest available price in paise ("from ₹X"), or None if nothing inside is available."""

    @abstractmethod
    def get_availability(self) -> bool:
        """True if the customer can order something from this node right now (at this outlet)."""

    @abstractmethod
    def render(self) -> dict[str, Any]:
        """JSON-ready representation (recursive for containers)."""


@dataclass(slots=True)
class ProductNode(MenuNode):
    """Leaf: a SIMPLE product with its variants (e.g. Chicken Biryani 200g / 500g)."""

    id: str
    name: str
    slug: str
    is_veg: bool
    variants: list[VariantView]
    extra: dict[str, Any] = field(default_factory=dict)

    def get_price(self) -> int | None:
        prices = [v.price_paise for v in self.variants if v.available]
        return min(prices) if prices else None

    def get_availability(self) -> bool:
        return any(v.available for v in self.variants)

    def render(self) -> dict[str, Any]:
        return {
            "type": "product",
            "id": self.id,
            "name": self.name,
            "slug": self.slug,
            "is_veg": self.is_veg,
            "from_price_paise": self.get_price(),
            "is_available": self.get_availability(),
            "variants": [v.render() for v in self.variants],
            **self.extra,
        }


@dataclass(frozen=True, slots=True)
class ComboComponent:
    """`qty` x a variant of another product."""

    product_name: str
    variant: VariantView
    qty: int


@dataclass(slots=True)
class ComboNode(MenuNode):
    """
    Leaf that bundles variants. RULE (decision 5): a combo has its OWN fixed price (its single variant); the sum of
    its components is shown only as `components_total_paise` / `saving_paise`. It is available only if its own
    variant AND every component are available at the outlet.
    """

    id: str
    name: str
    slug: str
    is_veg: bool
    own: VariantView
    components: list[ComboComponent]
    extra: dict[str, Any] = field(default_factory=dict)

    def components_total(self) -> int:
        return sum(c.variant.price_paise * c.qty for c in self.components)

    def get_price(self) -> int | None:
        return self.own.price_paise if self.get_availability() else None

    def get_availability(self) -> bool:
        return self.own.available and bool(self.components) and all(c.variant.available for c in self.components)

    def render(self) -> dict[str, Any]:
        total = self.components_total()
        return {
            "type": "combo",
            "id": self.id,
            "name": self.name,
            "slug": self.slug,
            "is_veg": self.is_veg,
            "from_price_paise": self.get_price(),
            "price_paise": self.own.price_paise,
            "is_available": self.get_availability(),
            "variants": [self.own.render()],
            "components": [{"product": c.product_name, "qty": c.qty, **c.variant.render()} for c in self.components],
            "components_total_paise": total,
            "saving_paise": max(0, total - self.own.price_paise),
            **self.extra,
        }


@dataclass(slots=True)
class CategoryNode(MenuNode):
    """Container: sub-categories and products, any depth."""

    id: str
    name: str
    slug: str
    children: list[MenuNode] = field(default_factory=list)
    render_products: bool = True

    def add(self, node: MenuNode) -> None:
        self.children.append(node)

    def get_price(self) -> int | None:
        prices = [p for p in (c.get_price() for c in self.children) if p is not None]
        return min(prices) if prices else None

    def get_availability(self) -> bool:
        return any(c.get_availability() for c in self.children)

    def product_count(self) -> int:
        return sum(c.product_count() if isinstance(c, CategoryNode) else 1 for c in self.children)

    def render(self) -> dict[str, Any]:
        subcategories = [c for c in self.children if isinstance(c, CategoryNode)]
        products = [c for c in self.children if not isinstance(c, CategoryNode)]
        return {
            "type": "category",
            "id": self.id,
            "name": self.name,
            "slug": self.slug,
            "from_price_paise": self.get_price(),
            "is_available": self.get_availability(),
            "product_count": self.product_count(),
            "children": [c.render() for c in subcategories],
            **({"products": [p.render() for p in products]} if self.render_products else {}),
        }


@dataclass(slots=True)
class ProductSummaryNode(MenuNode):
    """
    Leaf for the menu tree: a product (simple or combo) whose outlet price / availability were aggregated in SQL
    (one row per product instead of one per variant), so a 500-item menu stays one cheap query.
    """

    id: str
    name: str
    slug: str
    kind: str
    is_veg: bool
    from_price_paise: int | None
    available: bool

    def get_price(self) -> int | None:
        return self.from_price_paise if self.available else None

    def get_availability(self) -> bool:
        return self.available

    def render(self) -> dict[str, Any]:
        return {
            "type": "combo" if self.kind == "COMBO" else "product",
            "id": self.id,
            "name": self.name,
            "slug": self.slug,
            "is_veg": self.is_veg,
            "from_price_paise": self.from_price_paise,
            "is_available": self.available,
        }
