"""
PURPOSE:    Units of measure for variants (Biryani 200 g / 500 g / 1 kg), recipes/BOM and stock, with integer
            conversion to a base unit per dimension.
LAYER:      common / static_data
DEPENDS ON: stdlib only
USED BY:    catalog variants (Phase 3), inventory + recipes + deduction (Phase 8)

PERF/RULE: stock is stored in BASE units as integers (g, ml, pc). Converting with integer factors avoids float
           drift across millions of deductions.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType


class Dimension(StrEnum):
    """What a unit measures; conversion is only possible within one dimension."""

    MASS = "MASS"
    VOLUME = "VOLUME"
    COUNT = "COUNT"


class Unit(StrEnum):
    """Unit of measure (value = display symbol)."""

    GRAM = "g"
    KILOGRAM = "kg"
    MILLILITRE = "ml"
    LITRE = "l"
    PIECE = "pc"
    DOZEN = "dozen"
    PLATE = "plate"
    PORTION = "portion"


@dataclass(frozen=True, slots=True)
class UnitSpec:
    """How a unit relates to its dimension's base unit."""

    dimension: Dimension
    base: Unit
    factor: int  # 1 of this unit = `factor` base units


UNIT_SPECS: MappingProxyType[Unit, UnitSpec] = MappingProxyType(
    {
        Unit.GRAM: UnitSpec(Dimension.MASS, Unit.GRAM, 1),
        Unit.KILOGRAM: UnitSpec(Dimension.MASS, Unit.GRAM, 1000),
        Unit.MILLILITRE: UnitSpec(Dimension.VOLUME, Unit.MILLILITRE, 1),
        Unit.LITRE: UnitSpec(Dimension.VOLUME, Unit.MILLILITRE, 1000),
        Unit.PIECE: UnitSpec(Dimension.COUNT, Unit.PIECE, 1),
        Unit.DOZEN: UnitSpec(Dimension.COUNT, Unit.PIECE, 12),
        # Sold units for menu items; recipes (BOM) translate a plate/portion into ingredient quantities.
        Unit.PLATE: UnitSpec(Dimension.COUNT, Unit.PLATE, 1),
        Unit.PORTION: UnitSpec(Dimension.COUNT, Unit.PORTION, 1),
    }
)


def to_base(quantity: int, unit: Unit) -> tuple[int, Unit]:
    """Convert an integer quantity to base units, e.g. (2, KILOGRAM) -> (2000, GRAM)."""
    spec = UNIT_SPECS[unit]
    return quantity * spec.factor, spec.base


def convert(quantity: int, source: Unit, target: Unit) -> int:
    """
    Convert between units of the same dimension.

    Raises:
        ValueError: different dimensions, or the result is not a whole number of target units.
    """
    src, dst = UNIT_SPECS[source], UNIT_SPECS[target]
    if src.base is not dst.base:
        raise ValueError(f"cannot convert {source} to {target}")
    base_qty = quantity * src.factor
    if base_qty % dst.factor:
        raise ValueError(f"{quantity} {source} is not a whole number of {target}")
    return base_qty // dst.factor
