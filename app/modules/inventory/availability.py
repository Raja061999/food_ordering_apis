"""
PURPOSE:    Sold out from stock (Phase 8c-3a, ADR 0038): the Python face of the ONE SQL rule of migration 0040. Every
            path asks the same functions, so they agree by construction:
              - checkout's hold (inventory.stock, AFTER locking the stock rows): `shortage`;
              - the menu overlay (catalog.stock_overlay): `portions` for every variant on the page, one statement;
              - add-to-cart (cart.repository.orderable): `portions_of` folded into its one statement;
              - the cart line view and the priced cart: `CART_SHORT_SQL` folded into their line statement.
            Free = on_hand - reserved (HELD holds only) - expired (the 8c-2 predicate, outlet-local, DB clock); a
            portion needs every ingredient of `recipe_per_unit` (own recipe, or a combo's components SUMMED per
            ingredient); integer base units only: free == need is AVAILABLE, free < need is SOLD OUT. A variant with no
            recipe and no tracked component is never sold out from stock (no rows = unlimited).
LAYER:      modules / inventory (query building + reads)
DEPENDS ON: migration 0040 (recipe_per_unit, stock_free_qty, stock_shortage, variant_portions, cart_shortage)
USED BY:    inventory.stock, inventory.recipes, inventory.transfers, catalog.stock_overlay, cart.repository,
            cart.pricing_loader
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy import ARRAY, BigInteger, ColumnElement, Uuid, bindparam, func, select, text
from sqlalchemy.dialects.postgresql import array
from sqlalchemy.ext.asyncio import AsyncSession

_IDS = ARRAY(Uuid())

PER_UNIT = text("SELECT variant_id, item_id, qty FROM recipe_per_unit(:ids)").bindparams(bindparam("ids", type_=_IDS))
SHORTAGE = text("SELECT item_id, need, free FROM stock_shortage(:outlet, :items, :needs)").bindparams(
    bindparam("outlet", type_=Uuid()), bindparam("items", type_=_IDS), bindparam("needs", type_=ARRAY(BigInteger()))
)
FREE = text(
    "SELECT i AS item_id, stock_free_qty(:outlet, i) AS free FROM unnest(CAST(:items AS uuid[])) AS i"
).bindparams(bindparam("outlet", type_=Uuid()), bindparam("items", type_=_IDS))
PORTIONS = text("SELECT variant_id, portions FROM variant_portions(:outlet, :ids)").bindparams(
    bindparam("outlet", type_=Uuid()), bindparam("ids", type_=_IDS)
)
# 8c-3b (migration 0042): a hold change judged AND its menu crossings, in the ONE statement the hold runs after its
# locks; any other move: the crossings of its new free quantities against those read under the same locks before.
MOVES = text("SELECT item_id, free, short, crossed FROM stock_moves(:outlet, :items, :deltas)").bindparams(
    bindparam("outlet", type_=Uuid()), bindparam("items", type_=_IDS), bindparam("deltas", type_=ARRAY(BigInteger()))
)
CROSSED = text("SELECT item_id FROM stock_crossed(:outlet, :items, :before)").bindparams(
    bindparam("outlet", type_=Uuid()), bindparam("items", type_=_IDS), bindparam("before", type_=ARRAY(BigInteger()))
)

# For raw SQL with :outlet, :ids (the cart's variants) and :qtys (their quantities, same order) bound.
CART_SHORT_SQL = "(pv.id IN (SELECT variant_id FROM cart_shortage(:outlet, :ids, :qtys)))"


async def per_unit(session: AsyncSession, variant_ids: Sequence[uuid.UUID]) -> list[tuple[uuid.UUID, uuid.UUID, int]]:
    """(variant, ingredient, base units per ONE unit): THE ingredient resolution. One statement."""
    rows = await session.execute(PER_UNIT, {"ids": list(variant_ids)})
    return [(v, i, int(q)) for v, i, q in rows.tuples()]


async def shortage(
    session: AsyncSession, outlet_id: uuid.UUID, needs: Mapping[uuid.UUID, int]
) -> list[tuple[uuid.UUID, int, int]]:
    """(item, need, free) for every item whose free quantity is below the need. One statement, 0 for no needs."""
    if not needs:
        return []
    items = sorted(needs, key=str)
    rows = await session.execute(SHORTAGE, {"outlet": outlet_id, "items": items, "needs": [needs[i] for i in items]})
    return [(i, int(n), int(f)) for i, n, f in rows.tuples()]


async def free(session: AsyncSession, outlet_id: uuid.UUID, items: Sequence[uuid.UUID]) -> dict[uuid.UUID, int]:
    """Free quantity of each item (on_hand - held - expired). One statement, 0 for no items."""
    if not items:
        return {}
    rows = await session.execute(FREE, {"outlet": outlet_id, "items": sorted(set(items), key=str)})
    return {i: int(f) for i, f in rows.tuples()}


async def moves(
    session: AsyncSession, outlet_id: uuid.UUID, deltas: Mapping[uuid.UUID, int]
) -> tuple[list[uuid.UUID], list[uuid.UUID]]:
    """
    A HOLD change (delta = what the hold takes; negative = gives back), AFTER the stock row locks: (short items,
    crossed items). One statement, 0 when nothing changes. `short` is stock_shortage's predicate on the increases.
    """
    items = sorted((i for i, d in deltas.items() if d), key=str)
    if not items:
        return [], []
    rows = await session.execute(MOVES, {"outlet": outlet_id, "items": items, "deltas": [deltas[i] for i in items]})
    short, crossed = [], []
    for item, _free, is_short, is_crossed in rows.tuples():
        if is_short:
            short.append(item)
        if is_crossed:
            crossed.append(item)
    return short, crossed


async def crossed(session: AsyncSession, outlet_id: uuid.UUID, before: Mapping[uuid.UUID, int]) -> list[uuid.UUID]:
    """Items whose free quantity NOW crossed a menu threshold relative to `before`. One statement, 0 for none."""
    if not before:
        return []
    items = sorted(before, key=str)
    rows = await session.execute(CROSSED, {"outlet": outlet_id, "items": items, "before": [before[i] for i in items]})
    return list(rows.scalars().all())


async def portions(
    session: AsyncSession, outlet_id: uuid.UUID, variant_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, int]:
    """Units of each TRACKED variant the outlet can make now (untracked: absent = unlimited). One statement."""
    if not variant_ids:
        return {}
    rows = await session.execute(PORTIONS, {"outlet": outlet_id, "ids": sorted(set(variant_ids), key=str)})
    return {v: int(p) for v, p in rows.tuples()}


def portions_of(outlet_id: Any, variant_id: Any) -> ColumnElement[Any]:
    """A scalar subquery: portions of ONE variant (NULL = untracked), to fold into another statement."""
    fn = func.variant_portions(outlet_id, array([variant_id], type_=Uuid())).table_valued("variant_id", "portions")
    return select(fn.c.portions).scalar_subquery()
