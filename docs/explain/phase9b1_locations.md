# EXPLAIN: rider location history (Phase 9b-1)

500 riders, ~2.1M fixes over the previous and current UTC months, inserted in time order, inside one transaction that is
rolled back (`scripts/explain_rider_locations.sql`). Results:

| Query | Partitions read | Time |
|---|---|---|
| a delivery track: one rider, a 45-minute window | 1 (3 pruned), the PK index | 0.755 ms |
| a track across the month boundary | 2 (2 pruned), the PK indexes | 0.081 ms |
| every fix of the last 10 minutes (BRIN) | 1 + 2 empty future months | 0.225 ms (2,528 rows rechecked) |
| the same BEFORE autosummarize (ranges unsummarized) | 1 | 137.6 ms (1,161,936 rows rechecked) |

```
psql:scripts/explain_rider_locations.sql:25: error: unterminated quoted string

--- background as ranges fill; here, inside one transaction, explicitly):
                 relname                  | ranges_summarized 
------------------------------------------+-------------------
 rider_locations_y2026m10_recorded_at_idx |                 1
 rider_locations_y2026m11_recorded_at_idx |                 3
 rider_locations_y2026m12_recorded_at_idx |                 0
 rider_locations_y2027m01_recorded_at_idx |                 0
(4 rows)

         relname          |  rows   
--------------------------+---------
 rider_locations_y2026m10 |  936000
 rider_locations_y2026m11 | 1163500
 rider_locations_y2026m12 |       0
 rider_locations_y2027m01 |       0
(4 rows)

--- a delivery track: one rider, a 45-minute window this month (expect ONE partition, the PK index)
                                                                        QUERY PLAN                                                                         
-----------------------------------------------------------------------------------------------------------------------------------------------------------
 Limit (actual time=0.705..0.706 rows=4 loops=1)
   Buffers: shared hit=4 read=3, local hit=5
   I/O Timings: shared read=0.015
   InitPlan 1 (returns $0)
     ->  Seq Scan on rs (actual time=0.026..0.067 rows=1 loops=1)
           Filter: (g = 7)
           Rows Removed by Filter: 499
           Buffers: local hit=5
   ->  Sort (actual time=0.705..0.705 rows=4 loops=1)
         Sort Key: rider_locations.recorded_at
         Sort Method: quicksort  Memory: 25kB
         Buffers: shared hit=4 read=3, local hit=5
         I/O Timings: shared read=0.015
         ->  Append (actual time=0.698..0.700 rows=4 loops=1)
               Buffers: shared hit=4 read=3, local hit=5
               I/O Timings: shared read=0.015
               Subplans Removed: 3
               ->  Index Scan using rider_locations_y2026m11_pkey on rider_locations_y2026m11 rider_locations_1 (actual time=0.694..0.697 rows=4 loops=1)
                     Index Cond: ((rider_id = $0) AND (recorded_at >= (now() - '02:00:00'::interval)) AND (recorded_at <= (now() - '01:15:00'::interval)))
                     Buffers: shared hit=4 read=3, local hit=5
                     I/O Timings: shared read=0.015
 Planning:
   Buffers: shared hit=119 read=5
   I/O Timings: shared read=0.032
 Planning Time: 0.329 ms
 Execution Time: 0.755 ms
(26 rows)

--- a track across the month boundary (expect TWO partitions)
                                                                                                      QUERY PLAN                                                                                                       
-----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------
 Limit (actual time=0.066..0.067 rows=12 loops=1)
   Buffers: shared hit=14 read=4, local hit=5
   I/O Timings: shared read=0.025
   InitPlan 1 (returns $0)
     ->  Seq Scan on rs (actual time=0.002..0.013 rows=1 loops=1)
           Filter: (g = 7)
           Rows Removed by Filter: 499
           Buffers: local hit=5
   ->  Sort (actual time=0.066..0.067 rows=12 loops=1)
         Sort Key: rider_locations.recorded_at
         Sort Method: quicksort  Memory: 25kB
         Buffers: shared hit=14 read=4, local hit=5
         I/O Timings: shared read=0.025
         ->  Append (actual time=0.041..0.065 rows=12 loops=1)
               Buffers: shared hit=14 read=4, local hit=5
               I/O Timings: shared read=0.025
               Subplans Removed: 2
               ->  Bitmap Heap Scan on rider_locations_y2026m10 rider_locations_1 (actual time=0.041..0.044 rows=6 loops=1)
                     Recheck Cond: ((rider_id = $0) AND (recorded_at >= (date_trunc('month'::text, now()) - '01:00:00'::interval)) AND (recorded_at <= (date_trunc('month'::text, now()) + '01:00:00'::interval)))
                     Heap Blocks: exact=6
                     Buffers: shared hit=6 read=3, local hit=5
                     I/O Timings: shared read=0.022
                     ->  Bitmap Index Scan on rider_locations_y2026m10_pkey (actual time=0.039..0.039 rows=6 loops=1)
                           Index Cond: ((rider_id = $0) AND (recorded_at >= (date_trunc('month'::text, now()) - '01:00:00'::interval)) AND (recorded_at <= (date_trunc('month'::text, now()) + '01:00:00'::interval)))
                           Buffers: shared read=3, local hit=5
                           I/O Timings: shared read=0.022
               ->  Index Only Scan using rider_locations_y2026m11_pkey on rider_locations_y2026m11 rider_locations_2 (actual time=0.016..0.020 rows=6 loops=1)
                     Index Cond: ((rider_id = $0) AND (recorded_at >= (date_trunc('month'::text, now()) - '01:00:00'::interval)) AND (recorded_at <= (date_trunc('month'::text, now()) + '01:00:00'::interval)))
                     Heap Fetches: 6
                     Buffers: shared hit=8 read=1
                     I/O Timings: shared read=0.003
 Planning:
   Buffers: shared hit=6
 Planning Time: 0.094 ms
 Execution Time: 0.081 ms
(35 rows)

--- every fix of the last 10 minutes, all riders (BRIN on recorded_at)
                                                         QUERY PLAN                                                          
-----------------------------------------------------------------------------------------------------------------------------
 Aggregate (actual time=0.208..0.209 rows=1 loops=1)
   Buffers: shared hit=42 read=1
   I/O Timings: shared read=0.004
   ->  Append (actual time=0.113..0.185 rows=780 loops=1)
         Buffers: shared hit=42 read=1
         I/O Timings: shared read=0.004
         Subplans Removed: 1
         ->  Bitmap Heap Scan on rider_locations_y2026m11 rider_locations_1 (actual time=0.113..0.155 rows=780 loops=1)
               Recheck Cond: (recorded_at >= (now() - '00:10:00'::interval))
               Rows Removed by Index Recheck: 2528
               Heap Blocks: lossy=38
               Buffers: shared hit=42 read=1
               I/O Timings: shared read=0.004
               ->  Bitmap Index Scan on rider_locations_y2026m11_recorded_at_idx (actual time=0.015..0.015 rows=380 loops=1)
                     Index Cond: (recorded_at >= (now() - '00:10:00'::interval))
                     Buffers: shared hit=4 read=1
                     I/O Timings: shared read=0.004
         ->  Seq Scan on rider_locations_y2026m12 rider_locations_2 (actual time=0.001..0.001 rows=0 loops=1)
               Filter: (recorded_at >= (now() - '00:10:00'::interval))
         ->  Seq Scan on rider_locations_y2027m01 rider_locations_3 (actual time=0.001..0.001 rows=0 loops=1)
               Filter: (recorded_at >= (now() - '00:10:00'::interval))
 Planning:
   Buffers: shared hit=11 read=1
   I/O Timings: shared read=0.004
 Planning Time: 0.062 ms
 Execution Time: 0.225 ms
(26 rows)

```
