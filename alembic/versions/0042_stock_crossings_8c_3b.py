"""stock crossings: which stock moves can change "can make one" (8c-3b)

PURPOSE:    Phase 8c-3b (ADR 0039): the menu overlay may be cached only if every stock move that can flip a dish
            between "can make one" and "cannot" bumps the outlet's overlay version. For ONE ingredient the menu's
            answer can change only when its free quantity crosses a per-unit need of some variant using it:
            - stock_thresholds(items[]): per ingredient, the DISTINCT per-unit needs of every variant that uses it,
              from recipe_per_unit (THE resolution the sold-out rule uses: own recipe, or a combo's components x
              their quantity SUMMED per ingredient), so the thresholds cannot drift from the rule;
            - stock_moves(outlet, items[], deltas[]): for a HOLD change (delta = what the hold takes, negative = gives
              back), called AFTER the stock row locks (the statement the hold already ran): per item the free
              quantity BEFORE, `short` (delta > 0 and free < delta: stock_shortage's predicate on the net
              increase; a release is never short) and `crossed` (some
              threshold t has (before >= t) <> (after >= t), after = before - delta);
            - stock_crossed(outlet, items[], before[]): for any other move (adjust, wastage, transfer, count, GRN),
              AFTER its writes are flushed, still under its locks: the items whose free quantity NOW crossed a
              threshold relative to `before` (read under the same locks before the writes).
            Over-bumping is allowed; under-bumping is a bug: a crossing in EITHER direction counts.
            All LANGUAGE sql STABLE: no writes, no locks, nothing to backfill.
LAYER:      migrations
Revision:   0042  (down: 0041)
Created:    2026-11-13

DOWNGRADE: drops the three functions (no code at 0041 calls them).

Checklist (see alembic/README.md):
  - new index on an existing table -> create_index_concurrently() (no transaction, IF NOT EXISTS)
  - NOT NULL column on a big table -> add nullable, backfill in batches, then add NOT NULL (expand/contract)
  - downgrade() is real and tested (upgrade -> downgrade -> upgrade)
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0042"
down_revision: str | Sequence[str] | None = "0041"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

FUNCTIONS = (
    """
CREATE FUNCTION stock_thresholds(p_items uuid[]) RETURNS TABLE (item_id uuid, needs bigint[])
LANGUAGE sql STABLE PARALLEL SAFE AS $$
    -- every variant that may need one of the items: its own recipe uses it (ix recipe_lines item_id), or it is a
    -- combo with a component that does (ix combo_items variant_id); recipe_per_unit then resolves them EXACTLY as the
    -- sold-out rule does (a combo with its own recipe uses only that; components shared ingredients summed)
    WITH users AS (
        SELECT DISTINCT r.variant_id FROM recipe_lines r WHERE r.item_id = ANY(p_items)
    ), combos AS (
        SELECT DISTINCT pv.id AS variant_id
        FROM combo_items ci
        JOIN users u ON u.variant_id = ci.variant_id
        JOIN product_variants pv ON pv.product_id = ci.combo_product_id
    )
    SELECT r.item_id, array_agg(DISTINCT r.qty ORDER BY r.qty)
    FROM recipe_per_unit(ARRAY(SELECT variant_id FROM users UNION SELECT variant_id FROM combos)) r
    WHERE r.item_id = ANY(p_items)
    GROUP BY r.item_id
$$
""",
    """
CREATE FUNCTION stock_moves(p_outlet uuid, p_items uuid[], p_deltas bigint[])
RETURNS TABLE (item_id uuid, free bigint, short boolean, crossed boolean)
LANGUAGE sql STABLE PARALLEL SAFE AS $$
    WITH t AS MATERIALIZED (SELECT * FROM stock_thresholds(p_items)),
         n AS MATERIALIZED (
            SELECT n.item_id, n.delta, stock_free_qty(p_outlet, n.item_id) AS free
            FROM unnest(p_items, p_deltas) AS n(item_id, delta)
         )
    SELECT n.item_id, n.free, n.delta > 0 AND n.free < n.delta,  -- a release (delta <= 0) is never short
           EXISTS (SELECT 1 FROM t, unnest(t.needs) AS x(need)
                   WHERE t.item_id = n.item_id
                     AND least(n.free, n.free - n.delta) < x.need AND x.need <= greatest(n.free, n.free - n.delta))
    FROM n
$$
""",
    """
CREATE FUNCTION stock_crossed(p_outlet uuid, p_items uuid[], p_before bigint[]) RETURNS TABLE (item_id uuid)
LANGUAGE sql STABLE PARALLEL SAFE AS $$
    WITH t AS MATERIALIZED (SELECT * FROM stock_thresholds(p_items)),
         n AS MATERIALIZED (
            SELECT n.item_id, n.before, stock_free_qty(p_outlet, n.item_id) AS now
            FROM unnest(p_items, p_before) AS n(item_id, before)
         )
    SELECT n.item_id FROM n
    WHERE EXISTS (SELECT 1 FROM t, unnest(t.needs) AS x(need)
                  WHERE t.item_id = n.item_id
                    AND least(n.before, n.now) < x.need AND x.need <= greatest(n.before, n.now))
$$
""",
)
DROPS = (
    "DROP FUNCTION stock_crossed(uuid, uuid[], bigint[])",
    "DROP FUNCTION stock_moves(uuid, uuid[], bigint[])",
    "DROP FUNCTION stock_thresholds(uuid[])",
)


def upgrade() -> None:
    for sql in FUNCTIONS:
        op.execute(sql)


def downgrade() -> None:
    for sql in DROPS:
        op.execute(sql)
