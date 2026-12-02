"""variant_portions: free stock read once per distinct ingredient (8c-3b Part 0a)

PURPOSE:    0040's variant_portions called stock_free_qty once per (variant, ingredient) recipe row: a menu page with
            200 tracked variants over 40 ingredients made ~500 calls (each a stock row probe + the expired batches
            sum) instead of 40. Found by the 8c-3b baseline (docs/PERFORMANCE.md): 46.2 ms -> 3.3 ms for 200 variants
            in isolation, overlay mean under load 37.3 ms -> 13.8 ms, identical results.
            Same signature, same rule: recipe_per_unit (the ONE resolution) x stock_free_qty (the ONE free rule);
            the integer division and the "free == need is one portion" boundary are unchanged.
LAYER:      migrations
Revision:   0041  (down: 0040)
Created:    2026-11-13

DOWNGRADE: restores 0040's body exactly (CREATE OR REPLACE; no object is dropped, nothing depends on the plan).
A new revision, not an edit of 0040: 0040 is applied (food_verify, tests); a fix goes forward.

Checklist (see alembic/README.md):
  - new index on an existing table -> create_index_concurrently() (no transaction, IF NOT EXISTS)
  - NOT NULL column on a big table -> add nullable, backfill in batches, then add NOT NULL (expand/contract)
  - downgrade() is real and tested (upgrade -> downgrade -> upgrade)
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0041"
down_revision: str | Sequence[str] | None = "0040"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

PER_ITEM = """
CREATE OR REPLACE FUNCTION variant_portions(p_outlet uuid, p_variants uuid[])
RETURNS TABLE (variant_id uuid, portions bigint)
LANGUAGE sql STABLE PARALLEL SAFE AS $$
    -- MATERIALIZED: the planner must not fold `f` back into the join (that re-evaluates the function per row)
    WITH r AS MATERIALIZED (SELECT * FROM recipe_per_unit(p_variants)),
         f AS MATERIALIZED (SELECT d.item_id, greatest(stock_free_qty(p_outlet, d.item_id), 0) AS free
                              FROM (SELECT DISTINCT item_id FROM r) d)
    SELECT r.variant_id, min(f.free / r.qty)::bigint
    FROM r JOIN f USING (item_id)
    GROUP BY r.variant_id
$$
"""

PER_ROW_0040 = """
CREATE OR REPLACE FUNCTION variant_portions(p_outlet uuid, p_variants uuid[])
RETURNS TABLE (variant_id uuid, portions bigint)
LANGUAGE sql STABLE PARALLEL SAFE AS $$
    SELECT r.variant_id, min(greatest(stock_free_qty(p_outlet, r.item_id), 0) / r.qty)::bigint
    FROM recipe_per_unit(p_variants) r
    GROUP BY r.variant_id
$$
"""


def upgrade() -> None:
    op.execute(PER_ITEM)


def downgrade() -> None:
    op.execute(PER_ROW_0040)
