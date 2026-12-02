"""sold out from stock: one shared SQL rule (8c-3a)

PURPOSE:    Phase 8c-3a (ADR 0038): the ONE definition of "can this outlet make it", as SQL functions every path calls
            (the menu overlay, add-to-cart, the cart line view / priced cart, and checkout's hold under its locks),
            so they agree by construction:
            - recipe_per_unit(variants[]): base units per ONE unit of each variant, per ingredient: its own recipe,
              or (a combo without one) its components' recipes x the component quantity, SUMMED per ingredient (an
              ingredient shared by two components needs both portions). Untracked variants return no rows;
            - stock_expired_qty(outlet, item): what of on_hand sits in batches past their use-by date (8c-2's
              inventory_batch_expired);
            - stock_free_qty(outlet, item): on_hand - reserved (HELD holds) - expired; no stock row = 0. Integers only;
            - stock_shortage(outlet, items[], needs[]): the items whose free quantity is below the need (checkout's
              hold calls it AFTER locking the stock rows: a fresh statement, so it sees every commit it waited for);
            - variant_portions(outlet, variants[]): how many units of each tracked variant can be made now (the
              scarcest ingredient decides; integer division of base units: free == need is one portion);
            - cart_shortage(outlet, variants[], qtys[]): the variants of a cart whose ingredients, SUMMED over every
              line, exceed the free quantity (what checkout's hold would refuse).
            All LANGUAGE sql STABLE: no writes, no locks, nothing to backfill.
LAYER:      migrations
Revision:   0040  (down: 0039)
Created:    2026-11-12

DOWNGRADE: drops the functions (no code at 0039 calls them).
EDITED before any shared deployment (stock_expired_qty: the constant outlet, for the index bound); food_verify was
reset to 0039 and upgraded again (alembic/README.md dev-DB reset).

Checklist (see alembic/README.md):
  - new index on an existing table -> create_index_concurrently() (no transaction, IF NOT EXISTS)
  - NOT NULL column on a big table -> add nullable, backfill in batches, then add NOT NULL (expand/contract)
  - downgrade() is real and tested (upgrade -> downgrade -> upgrade)
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0040"
down_revision: str | Sequence[str] | None = "0039"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

FUNCTIONS = (
    """
CREATE FUNCTION recipe_per_unit(p_variants uuid[]) RETURNS TABLE (variant_id uuid, item_id uuid, qty bigint)
LANGUAGE sql STABLE PARALLEL SAFE AS $$
    SELECT x.variant_id, x.item_id, sum(x.qty)::bigint
    FROM (
        SELECT r.variant_id, r.item_id, r.qty::bigint AS qty
        FROM recipe_lines r
        WHERE r.variant_id = ANY(p_variants)
        UNION ALL
        SELECT pv.id, c.item_id, c.qty::bigint * ci.qty
        FROM product_variants pv
        JOIN products p ON p.id = pv.product_id AND p.kind = 'COMBO'
        JOIN combo_items ci ON ci.combo_product_id = p.id
        JOIN recipe_lines c ON c.variant_id = ci.variant_id
        WHERE pv.id = ANY(p_variants)
          AND NOT EXISTS (SELECT 1 FROM recipe_lines own WHERE own.variant_id = pv.id)
    ) x
    GROUP BY x.variant_id, x.item_id
$$
""",
    """
CREATE FUNCTION stock_expired_qty(p_outlet uuid, p_item uuid) RETURNS bigint
LANGUAGE sql STABLE PARALLEL SAFE AS $$
    SELECT coalesce(sum(b.qty_remaining), 0)::bigint
    FROM inventory_batches b
    WHERE b.outlet_id = p_outlet AND b.item_id = p_item AND b.qty_remaining > 0
      -- the outlet as the CONSTANT p_outlet (= b.outlet_id here): the local date is then computed once and bounds
      -- the index range (expires_on < today); with the column it ran once per batch (EXPLAIN: 943 ms -> see PROGRESS)
      AND inventory_batch_expired(b.expires_on, p_outlet)
$$
""",
    """
CREATE FUNCTION stock_free_qty(p_outlet uuid, p_item uuid) RETURNS bigint
LANGUAGE sql STABLE PARALLEL SAFE AS $$
    SELECT coalesce((SELECT (s.on_hand - s.reserved)::bigint FROM inventory_stock s
                      WHERE s.outlet_id = p_outlet AND s.item_id = p_item), 0)
           - stock_expired_qty(p_outlet, p_item)
$$
""",
    """
CREATE FUNCTION stock_shortage(p_outlet uuid, p_items uuid[], p_needs bigint[])
RETURNS TABLE (item_id uuid, need bigint, free bigint)
LANGUAGE sql STABLE PARALLEL SAFE AS $$
    SELECT n.item_id, n.need, f.free
    FROM unnest(p_items, p_needs) AS n(item_id, need)
    CROSS JOIN LATERAL (SELECT stock_free_qty(p_outlet, n.item_id) AS free) f
    WHERE f.free < n.need
$$
""",
    """
CREATE FUNCTION variant_portions(p_outlet uuid, p_variants uuid[]) RETURNS TABLE (variant_id uuid, portions bigint)
LANGUAGE sql STABLE PARALLEL SAFE AS $$
    SELECT r.variant_id, min(greatest(stock_free_qty(p_outlet, r.item_id), 0) / r.qty)::bigint
    FROM recipe_per_unit(p_variants) r
    GROUP BY r.variant_id
$$
""",
    """
CREATE FUNCTION cart_shortage(p_outlet uuid, p_variants uuid[], p_qtys int[]) RETURNS TABLE (variant_id uuid)
LANGUAGE sql STABLE PARALLEL SAFE AS $$
    WITH need AS (
        SELECT r.variant_id, r.item_id, r.qty * l.qty AS need
        FROM unnest(p_variants, p_qtys) AS l(variant_id, qty)
        JOIN recipe_per_unit(p_variants) r ON r.variant_id = l.variant_id
    ), short AS (
        SELECT s.item_id
        FROM stock_shortage(
            p_outlet,
            ARRAY(SELECT item_id FROM need GROUP BY item_id ORDER BY item_id),
            ARRAY(SELECT sum(need)::bigint FROM need GROUP BY item_id ORDER BY item_id)
        ) s
    )
    SELECT DISTINCT n.variant_id FROM need n JOIN short USING (item_id)
$$
""",
)
DROPS = (
    "DROP FUNCTION cart_shortage(uuid, uuid[], int[])",
    "DROP FUNCTION variant_portions(uuid, uuid[])",
    "DROP FUNCTION stock_shortage(uuid, uuid[], bigint[])",
    "DROP FUNCTION stock_free_qty(uuid, uuid)",
    "DROP FUNCTION stock_expired_qty(uuid, uuid)",
    "DROP FUNCTION recipe_per_unit(uuid[])",
)


def upgrade() -> None:
    for sql in FUNCTIONS:
        op.execute(sql)


def downgrade() -> None:
    for sql in DROPS:
        op.execute(sql)
