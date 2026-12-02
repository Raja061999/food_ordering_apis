"""
PURPOSE:    What a set of order lines uses (Phase 8a): per-ingredient base units from the variants' recipes (BOM). A
            combo without its own recipe uses its components' recipes x their quantities. A variant with neither is
            NOT tracked (always available: inventory can be rolled out dish by dish).
LAYER:      modules / inventory (domain + persistence)
DEPENDS ON: inventory.models, catalog.models, checkout.stock (StockLine)
USED BY:    inventory.stock (reserve / replace), inventory.service (recipe views)
PERF: ONE statement whatever the number of lines (the SQL function recipe_per_unit, migration 0040: own recipes
      UNION ALL combo components' recipes, summed per ingredient; THE resolution the menu, cart and checkout share).
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence

from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.checkout.stock import StockLine
from app.modules.inventory.availability import per_unit

Needs = dict[uuid.UUID, int]  # item id -> base units


def combine(
    lines: Iterable[StockLine],
    recipes: Mapping[uuid.UUID, Sequence[tuple[uuid.UUID, int]]],
    combos: Mapping[uuid.UUID, Sequence[tuple[uuid.UUID, int]]],
) -> Needs:
    """Pure: line qty x recipe (or x each component's recipe x its qty). Untracked variants add nothing."""
    needs: dict[uuid.UUID, int] = defaultdict(int)
    for line in lines:
        if line.variant_id in recipes:
            for item_id, per_unit in recipes[line.variant_id]:
                needs[item_id] += per_unit * line.qty
            continue
        for component, component_qty in combos.get(line.variant_id, ()):
            for item_id, per_unit in recipes.get(component, ()):
                needs[item_id] += per_unit * component_qty * line.qty
    return {k: v for k, v in needs.items() if v > 0}


async def ingredient_needs(session: AsyncSession, lines: Sequence[StockLine]) -> Needs:
    """Per-ingredient base units for the lines (untracked variants add nothing). PERF: ONE statement (the SQL function
    recipe_per_unit: recipe_lines PK, combo_items PK, product / variant PK), 0 for no lines."""
    if not lines:
        return {}
    variant_ids = sorted({line.variant_id for line in lines}, key=str)
    by_variant: dict[uuid.UUID, list[tuple[uuid.UUID, int]]] = defaultdict(list)
    for variant_id, item_id, qty in await per_unit(session, variant_ids):  # THE resolution (recipe_per_unit, 8c-3a)
        by_variant[variant_id].append((item_id, qty))
    return combine(lines, by_variant, {})
