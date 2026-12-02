# EXPLAIN: Phase 5c (order modify / cancel, migrations 0022 / 0023)

Database: `food_verify` (local Docker Postgres 15, M-series Mac): 300,797 orders (306 MB heap), 751,711 order lines,
the seeded volume of 5b-1. To give the refund queue a realistic shape, 200 of the 393 paid ONLINE orders were made to
owe 500 paise each, CONSISTENTLY with the derived rule: `captured_paise = payable + 500`, `refund_due_paise = 500`.
`scripts/verify_orders.py` reports 0 problems over all 300k orders before and after; it runs in 2.5 s.

Migration 0022's backfill (`pending_at`, `captured_paise`, `zone_fee_paise` for 300k orders) ran as ONE UPDATE in
~9 s on this volume. That is fine before the first shared deployment. On a large live table, batch it (expand /
contract, Phase 12): the columns are added with constant defaults (metadata only), and only the backfill touches rows.

```
seeded: UPDATE 200
orders: 300797 owing: 200
index size: 16 kB orders heap: 306 MB

### refund queue (Phase 6), oldest first
SELECT id, refund_due_paise FROM orders WHERE refund_due_paise > 0 ORDER BY updated_at, id LIMIT 100
Limit (actual time=0.003..0.048 rows=100 loops=1)
  Buffers: shared hit=86
  ->  Index Scan using ix_orders_refund_due on orders (actual time=0.003..0.043 rows=100 loops=1)
        Buffers: shared hit=86
Planning:
  Buffers: shared hit=6
Planning Time: 0.031 ms
Execution Time: 0.054 ms

### refund queue size (alert / dashboard)
SELECT count(*), sum(refund_due_paise) FROM orders WHERE refund_due_paise > 0
Aggregate (actual time=0.081..0.082 rows=1 loops=1)
  Buffers: shared hit=120
  ->  Bitmap Heap Scan on orders (actual time=0.013..0.074 rows=200 loops=1)
        Recheck Cond: (refund_due_paise > 0)
        Heap Blocks: exact=119
        Buffers: shared hit=120
        ->  Bitmap Index Scan on ix_orders_refund_due (actual time=0.005..0.005 rows=200 loops=1)
              Buffers: shared hit=1
Planning:
  Buffers: shared hit=3
Planning Time: 0.028 ms
Execution Time: 0.089 ms

### modify / cancel: lock the order + DB clock
SELECT o.*, now() FROM orders o WHERE o.id = (SELECT id FROM orders WHERE payment_method = 'ONLINE' LIMIT 1) FOR UPDATE OF o
LockRows (actual time=0.012..0.013 rows=1 loops=1)
  Buffers: shared hit=6
  InitPlan 1 (returns $0)
    ->  Limit (actual time=0.003..0.003 rows=1 loops=1)
          Buffers: shared hit=1
          ->  Seq Scan on orders (actual time=0.003..0.003 rows=1 loops=1)
                Filter: ((payment_method)::text = 'ONLINE'::text)
                Buffers: shared hit=1
  ->  Index Scan using pk_orders on orders o (actual time=0.009..0.009 rows=1 loops=1)
        Index Cond: (id = $0)
        Buffers: shared hit=5
Planning:
  Buffers: shared hit=148
Planning Time: 0.136 ms
Execution Time: 0.028 ms

### revisions of one order
SELECT * FROM order_revisions WHERE order_id = (SELECT id FROM orders LIMIT 1) ORDER BY revision_no
Sort (actual time=0.003..0.003 rows=0 loops=1)
  Sort Key: order_revisions.revision_no
  Sort Method: quicksort  Memory: 25kB
  InitPlan 1 (returns $0)
    ->  Limit (never executed)
          ->  Seq Scan on orders (never executed)
  ->  Seq Scan on order_revisions (actual time=0.001..0.001 rows=0 loops=1)
        Filter: (order_id = $0)
Planning:
  Buffers: shared hit=53
Planning Time: 0.057 ms
Execution Time: 0.008 ms

### zone covering the order's point
SELECT z.id FROM orders o LEFT JOIN LATERAL (SELECT z.id FROM delivery_zones z WHERE z.outlet_id = o.outlet_id AND z.is_active AND ST_Covers(z.area, o.delivery_location) ORDER BY z.eta_minutes, z.fee_paise, z.id LIMIT 1) z ON true WHERE o.id = (SELECT id FROM orders LIMIT 1)
Nested Loop Left Join (actual time=0.360..0.361 rows=1 loops=1)
  Buffers: shared hit=29 read=2
  I/O Timings: shared read=0.281
  InitPlan 1 (returns $0)
    ->  Limit (actual time=0.002..0.003 rows=1 loops=1)
          Buffers: shared hit=1
          ->  Seq Scan on orders (actual time=0.002..0.002 rows=1 loops=1)
                Buffers: shared hit=1
  ->  Index Scan using pk_orders on orders o (actual time=0.006..0.007 rows=1 loops=1)
        Index Cond: (id = $0)
        Buffers: shared hit=5
  ->  Limit (actual time=0.353..0.353 rows=1 loops=1)
        Buffers: shared hit=24 read=2
        I/O Timings: shared read=0.281
        ->  Sort (actual time=0.353..0.353 rows=1 loops=1)
              Sort Key: z.eta_minutes, z.fee_paise, z.id
              Sort Method: quicksort  Memory: 25kB
              Buffers: shared hit=24 read=2
              I/O Timings: shared read=0.281
              ->  Index Scan using ix_delivery_zones_area_active on delivery_zones z (actual time=0.349..0.349 rows=1 loops=1)
                    Index Cond: (area && o.delivery_location)
                    Filter: ((outlet_id = o.outlet_id) AND st_covers(area, o.delivery_location))
                    Buffers: shared hit=24 read=2
                    I/O Timings: shared read=0.281
Planning:
  Buffers: shared hit=124 read=17 written=1
  I/O Timings: shared read=2.880 write=0.012
Planning Time: 3.204 ms
Execution Time: 0.387 ms
```

## order_revisions after the live run (9 revisions; `enable_seqscan = off` to show the index plan a 9-row table would
## otherwise skip)
```
revisions: 9

SELECT * FROM order_revisions WHERE order_id = $1 ORDER BY revision_no
Sort (actual time=0.021..0.022 rows=2 loops=1)
  Sort Key: revision_no
  Sort Method: quicksort  Memory: 27kB
  Buffers: shared hit=2
  ->  Bitmap Heap Scan on order_revisions (actual time=0.008..0.009 rows=2 loops=1)
        Recheck Cond: (order_id = '01a17235-4010-74b3-a54e-2433d68afba9'::uuid)
        Heap Blocks: exact=1
        Buffers: shared hit=2
        ->  Bitmap Index Scan on uq_order_revisions_order_no (actual time=0.007..0.007 rows=2 loops=1)
              Index Cond: (order_id = '01a17235-4010-74b3-a54e-2433d68afba9'::uuid)
              Buffers: shared hit=1
Planning:
  Buffers: shared hit=57
Planning Time: 0.065 ms
Execution Time: 0.073 ms

SELECT * FROM order_revisions WHERE order_id = $1 AND revision_no IN (1, 2) ORDER BY revision_no
Sort (actual time=0.004..0.004 rows=2 loops=1)
  Sort Key: revision_no
  Sort Method: quicksort  Memory: 27kB
  Buffers: shared hit=2
  ->  Bitmap Heap Scan on order_revisions (actual time=0.002..0.003 rows=2 loops=1)
        Recheck Cond: (order_id = '01a17235-4010-74b3-a54e-2433d68afba9'::uuid)
        Filter: (revision_no = ANY ('{1,2}'::integer[]))
        Heap Blocks: exact=1
        Buffers: shared hit=2
        ->  Bitmap Index Scan on uq_order_revisions_order_no (actual time=0.001..0.001 rows=2 loops=1)
              Index Cond: (order_id = '01a17235-4010-74b3-a54e-2433d68afba9'::uuid)
              Buffers: shared hit=1
Planning:
  Buffers: shared hit=8
Planning Time: 0.032 ms
Execution Time: 0.019 ms
```
