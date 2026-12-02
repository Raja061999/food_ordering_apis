# EXPLAIN: dispatch candidate search (Phase 9a)

5,000 on-duty riders over 20 outlets (250 at Seed Kitchen 1, a quarter within 5 km), positions on GiST, all rolled back.
Result: plain ST_DWithin + KNN 0.279 ms vs geohash pre-filter 0.285 ms (300 calls each): the pre-filter is only an
extra FILTER on the same GiST scan (precision 4 for a 5 km radius: 9 cells of ~20 km). DELIVERY_GEOHASH_PREFILTER stays
off; the unused geohash index was removed from 0043. Python's encoder matches PostGIS ST_GeoHash (reference points and
the outlet's own position).

```
 riders | at_outlet 
--------+-----------
   5000 |       250
(1 row)

--- candidates, plain (ST_DWithin + KNN on GiST)
                                                                                     QUERY PLAN                                                                                      
-------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------
 Limit (actual time=0.297..0.298 rows=1 loops=1)
   Buffers: shared hit=666
   ->  Sort (actual time=0.297..0.297 rows=1 loops=1)
         Sort Key: ((p.location <-> o.location)), r.id
         Sort Method: top-N heapsort  Memory: 25kB
         Buffers: shared hit=666
         ->  Nested Loop Anti Join (actual time=0.051..0.280 rows=58 loops=1)
               Buffers: shared hit=663
               ->  Nested Loop (actual time=0.048..0.255 rows=58 loops=1)
                     Buffers: shared hit=547
                     ->  Nested Loop (actual time=0.041..0.137 rows=136 loops=1)
                           Buffers: shared hit=81
                           ->  Seq Scan on outlets o (actual time=0.003..0.005 rows=1 loops=1)
                                 Filter: (id = '01a15787-dab6-7588-8e40-12eb502e4a95'::uuid)
                                 Rows Removed by Filter: 20
                                 Buffers: shared hit=2
                           ->  Index Scan using ix_rider_positions_location on rider_positions p (actual time=0.031..0.120 rows=136 loops=1)
                                 Index Cond: (location && _st_expand(o.location, '5000'::double precision))
                                 Filter: ((recorded_at > (now() - '00:05:00'::interval)) AND st_dwithin(location, o.location, '5000'::double precision, true))
                                 Rows Removed by Filter: 59
                                 Buffers: shared hit=79
                     ->  Index Scan using pk_riders on riders r (actual time=0.001..0.001 rows=0 loops=136)
                           Index Cond: (id = p.rider_id)
                           Filter: (on_duty AND is_active AND (active_count < max_active) AND (home_outlet_id = '01a15787-dab6-7588-8e40-12eb502e4a95'::uuid) AND (NOT (SubPlan 1)))
                           Rows Removed by Filter: 1
                           Buffers: shared hit=466
                           SubPlan 1
                             ->  Bitmap Heap Scan on delivery_offers f_1 (actual time=0.000..0.000 rows=0 loops=58)
                                   Recheck Cond: (rider_id = r.id)
                                   Filter: (((outcome)::text = ANY ('{REJECTED,EXPIRED}'::text[])) AND (delivery_id = gen_random_uuid()))
                                   Buffers: shared hit=58
                                   ->  Bitmap Index Scan on ix_delivery_offers_delivery_rider (actual time=0.000..0.000 rows=0 loops=58)
                                         Index Cond: (rider_id = r.id)
                                         Buffers: shared hit=58
               ->  Index Only Scan using uq_delivery_offers_rider_pending on delivery_offers f (actual time=0.000..0.000 rows=0 loops=58)
                     Index Cond: (rider_id = r.id)
                     Heap Fetches: 0
                     Buffers: shared hit=116
 Planning:
   Buffers: shared hit=301 read=7
   I/O Timings: shared read=0.354
 Planning Time: 1.500 ms
 Execution Time: 0.326 ms
(43 rows)

--- the Python encoder agrees with PostGIS ST_GeoHash on every seeded position (0 = all agree)
 count 
-------
     0
(1 row)

--- candidates, plain (ST_DWithin + KNN on GiST), positions re-hashed
                                                                                     QUERY PLAN                                                                                      
-------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------
 Limit (actual time=0.279..0.280 rows=1 loops=1)
   Buffers: shared hit=777
   ->  Sort (actual time=0.279..0.279 rows=1 loops=1)
         Sort Key: ((p.location <-> o.location)), r.id
         Sort Method: top-N heapsort  Memory: 25kB
         Buffers: shared hit=777
         ->  Nested Loop Anti Join (actual time=0.021..0.274 rows=58 loops=1)
               Buffers: shared hit=777
               ->  Nested Loop (actual time=0.018..0.249 rows=58 loops=1)
                     Buffers: shared hit=661
                     ->  Nested Loop (actual time=0.015..0.140 rows=136 loops=1)
                           Buffers: shared hit=195
                           ->  Seq Scan on outlets o (actual time=0.002..0.003 rows=1 loops=1)
                                 Filter: (id = '01a15787-dab6-7588-8e40-12eb502e4a95'::uuid)
                                 Rows Removed by Filter: 20
                                 Buffers: shared hit=2
                           ->  Index Scan using ix_rider_positions_location on rider_positions p (actual time=0.011..0.130 rows=136 loops=1)
                                 Index Cond: (location && _st_expand(o.location, '5000'::double precision))
                                 Filter: ((recorded_at > (now() - '00:05:00'::interval)) AND st_dwithin(location, o.location, '5000'::double precision, true))
                                 Rows Removed by Filter: 59
                                 Buffers: shared hit=193
                     ->  Index Scan using pk_riders on riders r (actual time=0.001..0.001 rows=0 loops=136)
                           Index Cond: (id = p.rider_id)
                           Filter: (on_duty AND is_active AND (active_count < max_active) AND (home_outlet_id = '01a15787-dab6-7588-8e40-12eb502e4a95'::uuid) AND (NOT (SubPlan 1)))
                           Rows Removed by Filter: 1
                           Buffers: shared hit=466
                           SubPlan 1
                             ->  Bitmap Heap Scan on delivery_offers f_1 (actual time=0.000..0.000 rows=0 loops=58)
                                   Recheck Cond: (rider_id = r.id)
                                   Filter: (((outcome)::text = ANY ('{REJECTED,EXPIRED}'::text[])) AND (delivery_id = gen_random_uuid()))
                                   Buffers: shared hit=58
                                   ->  Bitmap Index Scan on ix_delivery_offers_delivery_rider (actual time=0.000..0.000 rows=0 loops=58)
                                         Index Cond: (rider_id = r.id)
                                         Buffers: shared hit=58
               ->  Index Only Scan using uq_delivery_offers_rider_pending on delivery_offers f (actual time=0.000..0.000 rows=0 loops=58)
                     Index Cond: (rider_id = r.id)
                     Heap Fetches: 0
                     Buffers: shared hit=116
 Planning:
   Buffers: shared hit=58
 Planning Time: 0.274 ms
 Execution Time: 0.291 ms
(42 rows)

--- candidates, geohash pre-filter (precision 4, 9 cells)
                                                                                                                           QUERY PLAN                                                                                                                            
-----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------
 Limit (actual time=0.282..0.283 rows=1 loops=1)
   Buffers: shared hit=777
   ->  Sort (actual time=0.282..0.282 rows=1 loops=1)
         Sort Key: ((p.location <-> o.location)), r.id
         Sort Method: top-N heapsort  Memory: 25kB
         Buffers: shared hit=777
         ->  Nested Loop Anti Join (actual time=0.023..0.278 rows=58 loops=1)
               Buffers: shared hit=777
               ->  Nested Loop (actual time=0.021..0.255 rows=58 loops=1)
                     Buffers: shared hit=661
                     ->  Nested Loop (actual time=0.018..0.148 rows=136 loops=1)
                           Buffers: shared hit=195
                           ->  Seq Scan on outlets o (actual time=0.002..0.002 rows=1 loops=1)
                                 Filter: (id = '01a15787-dab6-7588-8e40-12eb502e4a95'::uuid)
                                 Rows Removed by Filter: 20
                                 Buffers: shared hit=2
                           ->  Index Scan using ix_rider_positions_location on rider_positions p (actual time=0.015..0.137 rows=136 loops=1)
                                 Index Cond: (location && _st_expand(o.location, '5000'::double precision))
                                 Filter: ((recorded_at > (now() - '00:05:00'::interval)) AND ("left"((geohash)::text, 4) = ANY ('{tdnz,tdpp,tdpr,tdqb,tdqc,tdr0,tdr1,tdr2,tdr3}'::text[])) AND st_dwithin(location, o.location, '5000'::double precision, true))
                                 Rows Removed by Filter: 59
                                 Buffers: shared hit=193
                     ->  Index Scan using pk_riders on riders r (actual time=0.001..0.001 rows=0 loops=136)
                           Index Cond: (id = p.rider_id)
                           Filter: (on_duty AND is_active AND (active_count < max_active) AND (home_outlet_id = '01a15787-dab6-7588-8e40-12eb502e4a95'::uuid) AND (NOT (SubPlan 1)))
                           Rows Removed by Filter: 1
                           Buffers: shared hit=466
                           SubPlan 1
                             ->  Bitmap Heap Scan on delivery_offers f_1 (actual time=0.000..0.000 rows=0 loops=58)
                                   Recheck Cond: (rider_id = r.id)
                                   Filter: (((outcome)::text = ANY ('{REJECTED,EXPIRED}'::text[])) AND (delivery_id = gen_random_uuid()))
                                   Buffers: shared hit=58
                                   ->  Bitmap Index Scan on ix_delivery_offers_delivery_rider (actual time=0.000..0.000 rows=0 loops=58)
                                         Index Cond: (rider_id = r.id)
                                         Buffers: shared hit=58
               ->  Index Only Scan using uq_delivery_offers_rider_pending on delivery_offers f (actual time=0.000..0.000 rows=0 loops=58)
                     Index Cond: (rider_id = r.id)
                     Heap Fetches: 0
                     Buffers: shared hit=116
 Planning:
   Buffers: shared hit=37
 Planning Time: 0.266 ms
 Execution Time: 0.295 ms
(42 rows)

--- mean of 300 calls each (ms)
psql:/private/tmp/claude-501/-Users-ajay-Projects-personal-python-food-ordering-api/2a6b53c2-c620-4a85-bafa-fe02445d986e/scratchpad/explain9a.sql:116: NOTICE:  plain 0.279 ms, geohash pre-filter 0.285 ms
```
