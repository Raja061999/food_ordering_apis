# EXPLAIN: sold out from stock (8c-3a) and the menu overlay cache (8c-3b)

Raw plans kept in the repo (8c-3b Part 0d: they were only in a session scratch folder before).

## 8c-3a, 300k batches, rolled back: the overlay for 50 variants BEFORE the constant-outlet fix (943 ms)
```
 batches | recipe_lines 
---------+--------------
  300039 |          900
(1 row)

--- the menu overlay for a page of 50 variants (ONE statement)
                                                    QUERY PLAN                                                     
-------------------------------------------------------------------------------------------------------------------
 Result (actual time=943.405..943.408 rows=1 loops=1)
   Buffers: shared hit=1002033, local hit=2
   CTE v
     ->  Bitmap Heap Scan on product_variants pv_1 (actual time=0.040..0.044 rows=50 loops=1)
           Recheck Cond: ((id = ANY ($0)) OR (product_id = ANY ('{}'::uuid[])))
           Filter: is_active
           Heap Blocks: exact=1
           Buffers: shared hit=104, local hit=2
           InitPlan 1 (returns $0)
             ->  Seq Scan on pv (actual time=0.006..0.014 rows=50 loops=1)
                   Filter: (n <= 50)
                   Rows Removed by Filter: 250
                   Buffers: local hit=2
           ->  BitmapOr (actual time=0.038..0.038 rows=0 loops=1)
                 Buffers: shared hit=103, local hit=2
                 ->  Bitmap Index Scan on pk_product_variants (actual time=0.037..0.037 rows=50 loops=1)
                       Index Cond: (id = ANY ($0))
                       Buffers: shared hit=103, local hit=2
                 ->  Bitmap Index Scan on ix_product_variants_product_id (actual time=0.000..0.000 rows=0 loops=1)
                       Index Cond: (product_id = ANY ('{}'::uuid[]))
   InitPlan 4 (returns $3)
     ->  Aggregate (actual time=943.404..943.405 rows=1 loops=1)
           Buffers: shared hit=1002033, local hit=2
           InitPlan 3 (returns $2)
             ->  CTE Scan on v (actual time=0.000..0.002 rows=50 loops=1)
           ->  Hash Right Join (actual time=943.358..943.367 rows=50 loops=1)
                 Hash Cond: (variant_portions.variant_id = v_1.id)
                 Buffers: shared hit=1002033, local hit=2
                 ->  Function Scan on variant_portions (actual time=943.299..943.300 rows=50 loops=1)
                       Buffers: shared hit=1001929
                 ->  Hash (actual time=0.051..0.052 rows=50 loops=1)
                       Buckets: 1024  Batches: 1  Memory Usage: 12kB
                       Buffers: shared hit=104, local hit=2
                       ->  CTE Scan on v v_1 (actual time=0.041..0.048 rows=50 loops=1)
                             Buffers: shared hit=104, local hit=2
 Planning:
   Buffers: shared hit=9
 Planning Time: 0.115 ms
 Execution Time: 943.559 ms
(39 rows)

--- one stock_free_qty (the per-ingredient cost inside it)
                            QUERY PLAN                             
-------------------------------------------------------------------
 Result (actual time=8.550..8.550 rows=1 loops=1)
   Buffers: shared hit=6677, local hit=1
   InitPlan 1 (returns $0)
     ->  Seq Scan on ing (actual time=0.007..0.009 rows=1 loops=1)
           Filter: (n = 1)
           Rows Removed by Filter: 59
           Buffers: local hit=1
 Planning:
   Buffers: shared hit=5
 Planning Time: 0.046 ms
 Execution Time: 8.556 ms
(11 rows)

--- its expired part, unfolded
                                                            QUERY PLAN                                                            
----------------------------------------------------------------------------------------------------------------------------------
 Aggregate (actual time=6.129..6.129 rows=1 loops=1)
   Buffers: shared hit=6675, local hit=1
   InitPlan 1 (returns $0)
     ->  Seq Scan on ing (actual time=0.003..0.005 rows=1 loops=1)
           Filter: (n = 1)
           Rows Removed by Filter: 59
           Buffers: local hit=1
   ->  Index Scan using ix_inventory_batches_open on inventory_batches b (actual time=0.035..6.098 rows=834 loops=1)
         Index Cond: ((outlet_id = '01a15787-dab6-7588-8e40-12eb502e4a95'::uuid) AND (item_id = $0) AND (expires_on IS NOT NULL))
         Filter: (expires_on < outlet_local_date(outlet_id))
         Rows Removed by Filter: 2500
         Buffers: shared hit=6675, local hit=1
 Planning Time: 0.070 ms
 Execution Time: 6.138 ms
(14 rows)

```

## 8c-3a after the fix (migration 0040 edited, dev-DB reset): 40 ms
```
 batches | recipe_lines 
---------+--------------
  300039 |          900
(1 row)

--- the menu overlay for a page of 50 variants (ONE statement)
                                                    QUERY PLAN                                                     
-------------------------------------------------------------------------------------------------------------------
 Result (actual time=40.149..40.150 rows=1 loops=1)
   Buffers: shared hit=126734 read=55 dirtied=1, local hit=2
   I/O Timings: shared read=6.815
   CTE v
     ->  Bitmap Heap Scan on product_variants pv_1 (actual time=0.792..0.796 rows=50 loops=1)
           Recheck Cond: ((id = ANY ($0)) OR (product_id = ANY ('{}'::uuid[])))
           Filter: is_active
           Heap Blocks: exact=1
           Buffers: shared hit=101 read=3, local hit=2
           I/O Timings: shared read=0.721
           InitPlan 1 (returns $0)
             ->  Seq Scan on pv (actual time=0.022..0.034 rows=50 loops=1)
                   Filter: (n <= 50)
                   Rows Removed by Filter: 250
                   Buffers: local hit=2
           ->  BitmapOr (actual time=0.786..0.787 rows=0 loops=1)
                 Buffers: shared hit=101 read=2, local hit=2
                 I/O Timings: shared read=0.718
                 ->  Bitmap Index Scan on pk_product_variants (actual time=0.782..0.783 rows=50 loops=1)
                       Index Cond: (id = ANY ($0))
                       Buffers: shared hit=101 read=2, local hit=2
                       I/O Timings: shared read=0.718
                 ->  Bitmap Index Scan on ix_product_variants_product_id (actual time=0.000..0.000 rows=0 loops=1)
                       Index Cond: (product_id = ANY ('{}'::uuid[]))
   InitPlan 4 (returns $3)
     ->  Aggregate (actual time=40.148..40.148 rows=1 loops=1)
           Buffers: shared hit=126734 read=55 dirtied=1, local hit=2
           I/O Timings: shared read=6.815
           InitPlan 3 (returns $2)
             ->  CTE Scan on v (actual time=0.000..0.002 rows=50 loops=1)
           ->  Hash Right Join (actual time=40.110..40.119 rows=50 loops=1)
                 Hash Cond: (variant_portions.variant_id = v_1.id)
                 Buffers: shared hit=126734 read=55 dirtied=1, local hit=2
                 I/O Timings: shared read=6.815
                 ->  Function Scan on variant_portions (actual time=39.300..39.302 rows=50 loops=1)
                       Buffers: shared hit=126633 read=52 dirtied=1
                       I/O Timings: shared read=6.093
                 ->  Hash (actual time=0.804..0.804 rows=50 loops=1)
                       Buckets: 1024  Batches: 1  Memory Usage: 12kB
                       Buffers: shared hit=101 read=3, local hit=2
                       I/O Timings: shared read=0.721
                       ->  CTE Scan on v v_1 (actual time=0.793..0.800 rows=50 loops=1)
                             Buffers: shared hit=101 read=3, local hit=2
                             I/O Timings: shared read=0.721
 Planning:
   Buffers: shared hit=8 read=1
   I/O Timings: shared read=0.040
 Planning Time: 0.150 ms
 Execution Time: 40.175 ms
(49 rows)

--- one stock_free_qty (the per-ingredient cost inside it)
                            QUERY PLAN                             
-------------------------------------------------------------------
 Result (actual time=0.243..0.244 rows=1 loops=1)
   Buffers: shared hit=841, local hit=1
   InitPlan 1 (returns $0)
     ->  Seq Scan on ing (actual time=0.005..0.007 rows=1 loops=1)
           Filter: (n = 1)
           Rows Removed by Filter: 59
           Buffers: local hit=1
 Planning:
   Buffers: shared hit=5
 Planning Time: 0.038 ms
 Execution Time: 0.247 ms
(11 rows)

--- its expired part, unfolded
                                                            QUERY PLAN                                                            
----------------------------------------------------------------------------------------------------------------------------------
 Aggregate (actual time=6.171..6.171 rows=1 loops=1)
   Buffers: shared hit=6674, local hit=1
   InitPlan 1 (returns $0)
     ->  Seq Scan on ing (actual time=0.001..0.002 rows=1 loops=1)
           Filter: (n = 1)
           Rows Removed by Filter: 59
           Buffers: local hit=1
   ->  Index Scan using ix_inventory_batches_open on inventory_batches b (actual time=0.019..6.141 rows=834 loops=1)
         Index Cond: ((outlet_id = '01a15787-dab6-7588-8e40-12eb502e4a95'::uuid) AND (item_id = $0) AND (expires_on IS NOT NULL))
         Filter: (expires_on < outlet_local_date(outlet_id))
         Rows Removed by Filter: 2500
         Buffers: shared hit=6674, local hit=1
 Planning Time: 0.031 ms
 Execution Time: 6.176 ms
(14 rows)

```

## 8c-3b: the checkout hold statement, before (stock_shortage) vs after (stock_moves)
```
 batches_total | recipe_lines_total | items_with_thresholds | thresholds 
---------------+--------------------+-----------------------+------------
          4092 |               1511 |                     3 |         18
(1 row)

--- BEFORE (0041): the hold statement after the locks = stock_shortage
                                QUERY PLAN                                 
---------------------------------------------------------------------------
 Function Scan on stock_shortage (actual time=4.927..4.928 rows=1 loops=1)
   Buffers: shared hit=363, local hit=2
   InitPlan 1 (returns $0)
     ->  Seq Scan on h (actual time=0.001..0.001 rows=1 loops=1)
           Buffers: local hit=1
   InitPlan 2 (returns $1)
     ->  Seq Scan on h h_1 (actual time=0.000..0.001 rows=1 loops=1)
           Buffers: local hit=1
 Planning Time: 0.011 ms
 Execution Time: 4.935 ms
(10 rows)

--- AFTER (0042): stock_moves = free + short + crossings in ONE statement
                               QUERY PLAN                               
------------------------------------------------------------------------
 Function Scan on stock_moves (actual time=1.268..1.269 rows=3 loops=1)
   Buffers: shared hit=200, local hit=2
   InitPlan 1 (returns $0)
     ->  Seq Scan on h (actual time=0.001..0.001 rows=1 loops=1)
           Buffers: local hit=1
   InitPlan 2 (returns $1)
     ->  Seq Scan on h h_1 (actual time=0.000..0.000 rows=1 loops=1)
           Buffers: local hit=1
 Planning Time: 0.011 ms
 Execution Time: 1.282 ms
(10 rows)

--- its threshold part alone
                                 QUERY PLAN                                  
-----------------------------------------------------------------------------
 Function Scan on stock_thresholds (actual time=0.698..0.699 rows=3 loops=1)
   Buffers: shared hit=156, local hit=1
   InitPlan 1 (returns $0)
     ->  Seq Scan on h (actual time=0.001..0.001 rows=1 loops=1)
           Buffers: local hit=1
 Planning Time: 0.006 ms
 Execution Time: 0.713 ms
(7 rows)

--- mean of 500 calls each (ms)
psql:/private/tmp/claude-501/-Users-ajay-Projects-personal-python-food-ordering-api/2a6b53c2-c620-4a85-bafa-fe02445d986e/scratchpad/explain8c3b_hold.sql:27: NOTICE:  stock_shortage 0.228326.3f ms, stock_moves 0.833856.3f ms, extra 0.60553.3f ms
```

Scripts: `scripts/explain_sold_out.sql` (8c-3a) and `scripts/explain_hold_crossings.sql` (8c-3b).
