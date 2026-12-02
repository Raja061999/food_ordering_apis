"""
PURPOSE:    The stock overlay of the customer menu (Phase 8c-3a, ADR 0038): stock-derived availability applied AFTER
            the cached catalog payload, never stored in it. The product list / detail / tree are cached with version-
            bump invalidation (CachedProductRepository); a sale does not bump a version (8c-3b adds precise
            invalidation on "can still make one" crossings), so a sold-out flag inside the cached JSON would be stale
            for up to CATALOG_CACHE_TTL_S. The overlay is computed fresh on every request in ONE set-based statement
            for every variant / product on the page (the shared rule `variant_portions`, migration 0040: the same
            function add-to-cart, the cart and checkout's hold use), plus the outlet's open state.
            Each variant and product gets `availability: {available, reason}`; reason MANUAL (the kitchen's switch /
            an outlet override / a combo component switched off: the cached flag) | OUT_OF_STOCK (the outlet cannot
            make ONE now) | OUTLET_CLOSED | null. `is_available` keeps its meaning (manual AND stock; not the hours).
            No stock numbers leave this module.
LAYER:      modules / catalog (read model, query + payload patch)
DEPENDS ON: inventory.availability (variant_portions), outlets.hours (is_open_now), catalog models
USED BY:    catalog.router_customer (product list, detail, menu tree)
PERF: ONE statement whatever the page size: variants by PK (= ANY) / ix_product_variants_product_id, the function's
      recipe_lines / combo_items PK probes, the stock row PK and ix_inventory_batches_open per ingredient.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from typing import Any

from sqlalchemy import ARRAY, Uuid, bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.static_data.catalog import OutletStatus, StockReason
from app.modules.outlets.hours import Window, is_open_now

OVERLAY = text("""
WITH v AS (
    SELECT pv.id, pv.product_id
    FROM product_variants pv
    WHERE pv.is_active AND (pv.id = ANY(:vids) OR pv.product_id = ANY(:pids))
), p AS (
    SELECT variant_id, portions FROM variant_portions(:outlet, ARRAY(SELECT id FROM v))
)
SELECT o.timezone, o.is_open, o.status, o.deleted_at IS NOT NULL AS deleted,
       (SELECT coalesce(json_agg(json_build_array(t.weekday, t.opens_at, t.closes_at)), '[]'::json)
          FROM outlet_timings t WHERE t.outlet_id = o.id) AS timings,
       (SELECT coalesce(array_agg(h.day), '{}'::date[]) FROM outlet_holidays h
         WHERE h.outlet_id = o.id
           AND h.day BETWEEN (now() AT TIME ZONE o.timezone)::date - 1 AND (now() AT TIME ZONE o.timezone)::date)
          AS holidays,
       (SELECT coalesce(json_agg(json_build_array(v.id, v.product_id, p.portions)), '[]'::json)
          FROM v LEFT JOIN p ON p.variant_id = v.id) AS stock
FROM outlets o
WHERE o.id = :outlet
""").bindparams(
    bindparam("outlet", type_=Uuid()), bindparam("vids", type_=ARRAY(Uuid())), bindparam("pids", type_=ARRAY(Uuid()))
)


@dataclass(frozen=True, slots=True)
class StockState:
    """What the overlay knows: the outlet is open now; which variants (by id) cannot be made; per product, whether any
    of its active variants can be."""

    open_now: bool
    sold_out: frozenset[str]
    product_makeable: dict[str, bool]


def availability(cached: bool, stock_ok: bool, open_now: bool) -> dict[str, Any]:
    """THE combination (OR of the reasons): closed > manual > out of stock."""
    if not open_now:
        return {"available": False, "reason": StockReason.OUTLET_CLOSED.value}
    if not cached:
        return {"available": False, "reason": StockReason.MANUAL.value}
    if not stock_ok:
        return {"available": False, "reason": StockReason.OUT_OF_STOCK.value}
    return {"available": True, "reason": None}


async def stock_state(
    session: AsyncSession, outlet_id: uuid.UUID, variant_ids: set[str], product_ids: set[str]
) -> StockState:
    row = (
        await session.execute(
            OVERLAY,
            {
                "outlet": outlet_id,
                "vids": [uuid.UUID(v) for v in variant_ids],
                "pids": [uuid.UUID(p) for p in product_ids],
            },
        )
    ).one()
    open_now = is_open_now(
        now_utc=datetime.now(UTC),
        timezone=row.timezone,
        manual_open=row.is_open,
        active=row.status == OutletStatus.ACTIVE and not row.deleted,
        windows=[Window(int(d), time.fromisoformat(o), time.fromisoformat(c)) for d, o, c in row.timings],
        holidays=[d if isinstance(d, date) else date.fromisoformat(d) for d in row.holidays],
    )
    sold_out: set[str] = set()
    makeable: dict[str, bool] = {}
    for vid, pid, portions in row.stock:
        ok = portions is None or int(portions) >= 1  # untracked (no recipe): never sold out from stock
        if not ok:
            sold_out.add(str(vid))
        makeable[str(pid)] = makeable.get(str(pid), False) or ok
    return StockState(open_now, frozenset(sold_out), makeable)


def _variants(node: dict[str, Any]) -> Iterator[dict[str, Any]]:
    yield from node.get("variants") or ()
    yield from node.get("components") or ()  # a combo's component variants (same shape + product / qty)


def _products(payload: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """Every product / combo dict in a list page, a detail or a menu tree (its `products` leaves, recursively)."""
    if "items" in payload:
        yield from payload["items"]
    elif payload.get("type") in ("product", "combo"):
        yield payload
    for node in payload.get("tree") or payload.get("categories") or ():
        yield from _tree_products(node)


def _tree_products(node: dict[str, Any]) -> Iterator[dict[str, Any]]:
    yield from node.get("products") or ()
    for child in node.get("children") or ():
        yield from _tree_products(child)


def _ids(products: list[dict[str, Any]]) -> tuple[set[str], set[str]]:
    variants = {str(v["id"]) for p in products for v in _variants(p)}
    leaves = {str(p["id"]) for p in products if not p.get("variants")}  # tree leaves: product-level only
    return variants, leaves


def _apply(product: dict[str, Any], state: StockState) -> None:
    variants = list(_variants(product))
    for v in variants:
        stock_ok = str(v["id"]) not in state.sold_out
        v["availability"] = availability(bool(v["is_available"]), stock_ok, state.open_now)
        v["is_available"] = bool(v["is_available"]) and stock_ok
    own = product.get("variants") or []
    if own:
        stock_ok = any(str(v["id"]) not in state.sold_out for v in own)
    else:
        stock_ok = state.product_makeable.get(str(product["id"]), True)
    cached = bool(product["is_available"])
    product["availability"] = availability(cached, stock_ok, state.open_now)
    product["is_available"] = cached and stock_ok
    components = product.get("components") or []
    # a combo is sold out when ANY component cannot be made (its own variant's rule already sums shared ingredients)
    if product["is_available"] and any(str(c["id"]) in state.sold_out for c in components):
        product["is_available"] = False
        product["availability"] = availability(True, False, state.open_now)


def _rollup(node: dict[str, Any]) -> bool:
    """A category is available when any product or sub-category in it is (its cached flag says the same for MANUAL)."""
    child = [_rollup(c) for c in node.get("children") or ()]
    leaf = [bool(p["is_available"]) for p in node.get("products") or ()]
    if "products" in node or child:
        node["is_available"] = bool(node.get("is_available")) and any(child + leaf) if (child + leaf) else False
    return bool(node.get("is_available"))


async def overlay(
    session: AsyncSession, outlet_id: uuid.UUID, payload: dict[str, Any], *, state: StockState | None = None
) -> dict[str, Any]:
    """
    Apply stock availability to a (cached, shared) payload: patches a COPY-free dict the caller owns. `state` (8c-3b):
    the outlet's cached overlay state (catalog.overlay_cache, flag on); None = compute it fresh for this page (8c-3a).
    """
    products = list(_products(payload))
    if state is None:
        variants, leaves = _ids(products)
        state = await stock_state(session, outlet_id, variants, leaves)
    for product in products:
        _apply(product, state)
    for node in payload.get("tree") or payload.get("categories") or ():
        if "products" in node or node.get("children"):
            _rollup(node)
    return payload
