-- 8c-3b EXPLAIN of the checkout hold statement, before (stock_shortage, 0041) vs after (stock_moves, 0042), on
-- food_verify after scripts/bench_menu_overlay.py seeded ingredients 'BENCH3B4-*' at Seed Kitchen 1. Read-only (a TEMP table).
-- Run: psql "$MIGRATION_DSN/food_verify" -f scripts/explain_hold_crossings.sql
\pset pager off
CREATE TEMP TABLE h AS
  SELECT array_agg(id ORDER BY id) AS items, array_agg(150::bigint ORDER BY id) AS needs
  FROM (SELECT id FROM inventory_items WHERE code LIKE 'BENCH3B4-%' ORDER BY code LIMIT 3) x;
SELECT (SELECT count(*) FROM inventory_batches) AS batches_total,
       (SELECT count(*) FROM recipe_lines) AS recipe_lines_total,
       (SELECT count(*) FROM stock_thresholds((SELECT items FROM h))) AS items_with_thresholds,
       (SELECT sum(cardinality(needs)) FROM stock_thresholds((SELECT items FROM h))) AS thresholds;
\echo '--- BEFORE (0041): the hold statement after the locks = stock_shortage'
EXPLAIN (ANALYZE, BUFFERS, COSTS OFF) SELECT item_id, need, free FROM stock_shortage('01a15787-dab6-7588-8e40-12eb502e4a95', (SELECT items FROM h), (SELECT needs FROM h));
\echo '--- AFTER (0042): stock_moves = free + short + crossings in ONE statement'
EXPLAIN (ANALYZE, BUFFERS, COSTS OFF) SELECT item_id, free, short, crossed FROM stock_moves('01a15787-dab6-7588-8e40-12eb502e4a95', (SELECT items FROM h), (SELECT needs FROM h));
\echo '--- its threshold part alone'
EXPLAIN (ANALYZE, BUFFERS, COSTS OFF) SELECT * FROM stock_thresholds((SELECT items FROM h));
\echo '--- mean of 500 calls each (ms)'
DO $$
DECLARE t0 timestamptz; i int; it uuid[]; nd bigint[]; a float; b float;
BEGIN
  SELECT items, needs INTO it, nd FROM h;
  t0 := clock_timestamp();
  FOR i IN 1..500 LOOP PERFORM * FROM stock_shortage('01a15787-dab6-7588-8e40-12eb502e4a95', it, nd); END LOOP;
  a := extract(epoch FROM clock_timestamp() - t0) * 1000 / 500;
  t0 := clock_timestamp();
  FOR i IN 1..500 LOOP PERFORM * FROM stock_moves('01a15787-dab6-7588-8e40-12eb502e4a95', it, nd); END LOOP;
  b := extract(epoch FROM clock_timestamp() - t0) * 1000 / 500;
  RAISE NOTICE 'stock_shortage %.3f ms, stock_moves %.3f ms, extra %.3f ms', a, b, b - a;
END $$;
