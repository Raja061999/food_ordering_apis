"""
PURPOSE:    Builder demo: an invoice summary assembled step by step, frozen once, and REFUSED when a step is missing.
LAYER:      examples
DEPENDS ON: stdlib only
USED BY:    docs/PATTERNS.md, tests/unit/test_pattern_demos_core.py. Real usage: app/pricing/builder.py
            (PriceBreakdownBuilder + PriceDirector).
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Bill:  # the product: immutable, every field required
    subtotal_paise: int
    discount_paise: int
    tax_paise: int
    total_paise: int


class IncompleteBillError(RuntimeError):
    pass


class BillBuilder:
    """
    PATTERN: Builder. Collects the parts of a complex object one call at a time and creates it in build().
    WHY: a bill has parts computed by different steps; a constructor with every field forces one place to know all
        of them, and a mutable object can be read half-done. build() is the single gate that refuses a missing part
        (a forgotten tax step is an exception, not a silent 0 on an invoice).
    HOW TO EXTEND: a new part = a setter + a check in build().
    USED BY: this demo; real: PriceBreakdownBuilder (six pipeline steps fill it, build() lists missing steps).
    """

    def __init__(self) -> None:
        self._parts: dict[str, int] = {}

    def subtotal(self, paise: int) -> BillBuilder:
        self._parts["subtotal"] = paise
        return self

    def discount(self, paise: int) -> BillBuilder:
        self._parts["discount"] = paise
        return self

    def tax(self, paise: int) -> BillBuilder:
        self._parts["tax"] = paise
        return self

    def build(self) -> Bill:
        missing = [p for p in ("subtotal", "discount", "tax") if p not in self._parts]
        if missing:
            raise IncompleteBillError(f"missing: {', '.join(missing)}")
        p = self._parts
        return Bill(p["subtotal"], p["discount"], p["tax"], p["subtotal"] - p["discount"] + p["tax"])


class BillDirector:
    """
    PATTERN: Director. Knows the ORDER of the builder steps for one kind of product.
    WHY: callers ask for "a bill for this cart" and never sequence the steps themselves.
    USED BY: this demo; real: PriceDirector (runs the pricing pipeline, hashes, builds).
    """

    def bill(self, subtotal: int, discount_bps: int, tax_bps: int) -> Bill:
        discount = (subtotal * discount_bps + 5000) // 10000
        tax = ((subtotal - discount) * tax_bps + 5000) // 10000
        return BillBuilder().subtotal(subtotal).discount(discount).tax(tax).build()


if __name__ == "__main__":
    print(BillDirector().bill(29900, 1000, 500))
    try:
        BillBuilder().subtotal(100).build()
    except IncompleteBillError as exc:
        print("refused:", exc)
