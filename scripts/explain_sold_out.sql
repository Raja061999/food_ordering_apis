-- 8c-3a EXPLAIN on seeded volume, inside ONE transaction that is ROLLED BACK (food_verify keeps nothing):
-- 300 active variants get a 3-ingredient recipe over 60 ingredients; Seed Kitchen 1 gets a stock row per ingredient
-- and 300k batches (5k per ingredient: usable, expired and empty mixed). ANALYZE inside the transaction.
BEGIN;
SET LOCAL statement_timeout = '180s';
CREATE TEMP TABLE ing AS
  SELECT gen_random_uuid() AS id, n FROM generate_series(1, 60) n;
INSERT INTO inventory_items (id, code, name, unit, deduction_rule, version)
  SELECT id, 'EXPL-' || n, 'Explain ' || n, 'g', 'FEFO', 1 FROM ing;
CREATE TEMP TABLE pv AS
  SELECT v.id, row_number() OVER (ORDER BY v.id) AS n
  FROM product_variants v JOIN products p ON p.id = v.product_id
  WHERE v.is_active AND p.kind = 'SIMPLE' LIMIT 300;
DELETE FROM recipe_lines WHERE variant_id IN (SELECT id FROM pv);
INSERT INTO recipe_lines (variant_id, item_id, qty)
  SELECT pv.id, ing.id, 50 + k * 10
  FROM pv CROSS JOIN generate_series(0, 2) k JOIN ing ON ing.n = ((pv.n * 7 + k * 13) % 60) + 1;
INSERT INTO inventory_stock (id, outlet_id, item_id, on_hand, reserved, reorder_level, low_alerted, version)
  SELECT gen_random_uuid(), '01a15787-dab6-7588-8e40-12eb502e4a95', id, 5000000, 1000, 0, false, 1 FROM ing;
INSERT INTO inventory_batches (id, outlet_id, item_id, source, qty_received, qty_remaining, expires_on)
  SELECT gen_random_uuid(), '01a15787-dab6-7588-8e40-12eb502e4a95', ing.id, 'ADJUSTMENT', 1000,
         CASE WHEN g % 3 = 0 THEN 0 ELSE 1000 END, current_date + (g % 40) - 10
  FROM ing CROSS JOIN generate_series(1, 5000) g;
ANALYZE inventory_batches; ANALYZE recipe_lines; ANALYZE inventory_stock;
SELECT (SELECT count(*) FROM inventory_batches) AS batches, (SELECT count(*) FROM recipe_lines) AS recipe_lines;
\echo '--- the menu overlay for a page of 50 variants (ONE statement)'
EXPLAIN (ANALYZE, BUFFERS, COSTS OFF)
WITH v AS (
    SELECT pv.id, pv.product_id FROM product_variants pv
    WHERE pv.is_active AND (pv.id = ANY(ARRAY(SELECT id FROM pv WHERE n <= 50)) OR pv.product_id = ANY('{}'::uuid[]))
), p AS (
    SELECT variant_id, portions FROM variant_portions('01a15787-dab6-7588-8e40-12eb502e4a95', ARRAY(SELECT id FROM v))
)
SELECT (SELECT coalesce(json_agg(json_build_array(v.id, v.product_id, p.portions)), '[]'::json)
          FROM v LEFT JOIN p ON p.variant_id = v.id) AS stock;
\echo '--- one stock_free_qty (the per-ingredient cost inside it)'
EXPLAIN (ANALYZE, BUFFERS, COSTS OFF)
SELECT stock_free_qty('01a15787-dab6-7588-8e40-12eb502e4a95', (SELECT id FROM ing WHERE n = 1));
\echo '--- its expired part, unfolded'
EXPLAIN (ANALYZE, BUFFERS, COSTS OFF)
SELECT coalesce(sum(b.qty_remaining), 0) FROM inventory_batches b
WHERE b.outlet_id = '01a15787-dab6-7588-8e40-12eb502e4a95' AND b.item_id = (SELECT id FROM ing WHERE n = 1)
  AND b.qty_remaining > 0 AND inventory_batch_expired(b.expires_on, b.outlet_id);
ROLLBACK;
