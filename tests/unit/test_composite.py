"""Composite menu: pricing ("from ₹X"), availability roll-up, combo fixed price + saving, rendering."""

from __future__ import annotations

from app.modules.catalog.composite import (
    CategoryNode,
    ComboComponent,
    ComboNode,
    ProductNode,
    ProductSummaryNode,
    VariantView,
)


def _v(price: int, available: bool = True, mrp: int | None = None, vid: str = "v") -> VariantView:
    return VariantView(vid, f"{price}", f"SKU-{price}", None, price, mrp or price, available)


def test_product_price_is_cheapest_available_variant() -> None:
    biryani = ProductNode("p1", "Biryani", "biryani", False, [_v(19900), _v(34900)])
    assert biryani.get_price() == 19900 and biryani.get_availability()
    sold_out_small = ProductNode("p1", "Biryani", "biryani", False, [_v(19900, False), _v(34900)])
    assert sold_out_small.get_price() == 34900
    nothing = ProductNode("p1", "Biryani", "biryani", False, [_v(19900, False)])
    assert nothing.get_price() is None and not nothing.get_availability()


def test_combo_has_own_price_and_shows_saving() -> None:
    combo = ComboNode(
        "c1",
        "Biryani + Coke",
        "biryani-coke",
        False,
        own=_v(24900),
        components=[ComboComponent("Biryani", _v(19900), 1), ComboComponent("Coke", _v(4000), 2)],
    )
    assert combo.get_price() == 24900  # decision 5: fixed combo price, not the components' sum
    rendered = combo.render()
    assert rendered["components_total_paise"] == 27900 and rendered["saving_paise"] == 3000


def test_combo_unavailable_if_any_component_unavailable() -> None:
    combo = ComboNode(
        "c1",
        "Combo",
        "combo",
        True,
        own=_v(24900),
        components=[ComboComponent("A", _v(100), 1), ComboComponent("B", _v(100, False), 1)],
    )
    assert not combo.get_availability() and combo.get_price() is None
    assert not ComboNode("c2", "Empty", "empty", True, own=_v(100), components=[]).get_availability()


def test_category_rolls_up_recursively() -> None:
    root = CategoryNode("r", "Mains", "mains")
    biryani = CategoryNode("b", "Biryani", "biryani")
    root.add(biryani)
    biryani.add(ProductNode("p1", "Chicken", "chicken", False, [_v(19900), _v(34900)]))
    biryani.add(ProductNode("p2", "Veg", "veg", True, [_v(14900, False)]))
    root.add(ProductSummaryNode("p3", "Curry", "curry", "SIMPLE", False, 17900, True))
    assert root.get_price() == 17900 and root.get_availability() and root.product_count() == 3
    rendered = root.render()
    assert rendered["children"][0]["from_price_paise"] == 19900  # unavailable veg ignored
    assert [p["id"] for p in rendered["products"]] == ["p3"]


def test_empty_or_all_unavailable_category() -> None:
    empty = CategoryNode("e", "Empty", "empty")
    assert empty.get_price() is None and not empty.get_availability() and empty.product_count() == 0
    no_products = CategoryNode("x", "X", "x", render_products=False)
    no_products.add(ProductSummaryNode("p", "P", "p", "COMBO", True, 100, False))
    out = no_products.render()
    assert "products" not in out and out["is_available"] is False and out["from_price_paise"] is None
