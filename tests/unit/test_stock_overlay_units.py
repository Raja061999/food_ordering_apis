"""
Phase 8c-3a overlay units (no DB): the availability combination is an OR of the reasons in a fixed order (closed >
manual > out of stock); a product is available when ANY of its variants is; a combo is sold out when ANY component is;
a category rolls up from its products; `is_available` keeps "manual AND stock" (the hours only in `availability`);
the cached payload's flags are patched, never trusted for stock.
"""

from __future__ import annotations

import copy
from typing import Any

import pytest

from app.modules.catalog.stock_overlay import StockState, _apply, _rollup, availability


@pytest.mark.parametrize(
    ("cached", "stock_ok", "open_now", "expected"),
    [
        (True, True, True, (True, None)),
        (False, True, True, (False, "MANUAL")),
        (True, False, True, (False, "OUT_OF_STOCK")),
        (False, False, True, (False, "MANUAL")),
        (True, True, False, (False, "OUTLET_CLOSED")),
        (False, False, False, (False, "OUTLET_CLOSED")),
    ],
)
def test_reasons_combine_as_an_or_in_a_fixed_order(
    cached: bool, stock_ok: bool, open_now: bool, expected: tuple[bool, str | None]
) -> None:
    got = availability(cached, stock_ok, open_now)
    assert (got["available"], got["reason"]) == expected


def _product(*variants: tuple[str, bool], **extra: Any) -> dict[str, Any]:
    return {
        "id": "p",
        "type": "product",
        "is_available": any(a for _, a in variants),
        "variants": [{"id": v, "is_available": a} for v, a in variants],
        **extra,
    }


def test_a_product_is_available_while_any_variant_can_be_made() -> None:
    state = StockState(True, frozenset({"small"}), {})
    p = _product(("small", True), ("large", True))
    _apply(p, state)
    assert [v["availability"]["reason"] for v in p["variants"]] == ["OUT_OF_STOCK", None]
    assert p["is_available"] is True and p["availability"] == {"available": True, "reason": None}
    _apply(q := _product(("small", True)), state)
    assert q["is_available"] is False and q["availability"]["reason"] == "OUT_OF_STOCK"


def test_a_combo_with_a_sold_out_component_is_sold_out() -> None:
    combo = _product(("feast", True), type="combo", components=[{"id": "small", "is_available": True, "qty": 1}])
    _apply(combo, StockState(True, frozenset({"small"}), {}))
    assert combo["is_available"] is False and combo["availability"]["reason"] == "OUT_OF_STOCK"


def test_closed_keeps_is_available_and_a_tree_rolls_up() -> None:
    p = _product(("small", True))
    _apply(p, StockState(False, frozenset(), {}))
    assert p["is_available"] is True and p["availability"]["reason"] == "OUTLET_CLOSED"
    leaf_ok = {"id": "a", "type": "product", "is_available": True}
    leaf_out = {"id": "b", "type": "product", "is_available": True}
    tree: dict[str, Any] = {
        "is_available": True,
        "products": [],
        "children": [{"is_available": True, "products": [leaf_ok, leaf_out]}],
    }
    for leaf in (leaf_ok, leaf_out):
        _apply(leaf, StockState(True, frozenset(), {"a": True, "b": False}))
    _rollup(tree)
    assert tree["is_available"] is True and tree["children"][0]["is_available"] is True
    only_out = copy.deepcopy(tree)
    only_out["children"][0]["products"] = [leaf_out]
    _rollup(only_out)
    assert only_out["is_available"] is False
