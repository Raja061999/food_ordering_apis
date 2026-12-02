# Phase 9c-3 EXPLAIN: delivery photos (food_verify, 2026-12-01)

Seeded volume, one transaction, rolled back (`scripts/explain_delivery_photo.sql`): 100,000 DELIVERED deliveries over
90 days, each with a photo upload (60,000 past 30 days already PURGED, so 40,000 live; 6,667 of those due), plus
50,000 unrelated product-image uploads. PostgreSQL 15.19, warm cache. Every seeded row was gone after the run.

| Query | Plan | Time |
|---|---|---|
| The one-photo claim (`CLAIM`: one delivery) | pk_deliveries (+ pk_file_uploads only when a photo exists) | 3.0 ms (an UPDATE) |
| The purge queue (`DUE`, 200, FOR UPDATE SKIP LOCKED) | ix_file_uploads_delivery_photo_live in created_at order + uq_deliveries_photo_upload per row, LIMIT stops at 200 | 1.3 ms |
| The customer's photos of an order | uq_deliveries_order_attempt (backward) | 0.03 ms |

Notes:
* The purge reads only LIVE delivery photos (READY / FAILED) through the partial index: purged photos (the history,
  60,000 here) and every other category (50,000) are never read. Oldest first, so the due ones come first and the
  LIMIT stops early.
* The claim is a primary-key UPDATE; its EXISTS runs only when the delivery already has a photo.
* `has_photo` on the customer's order and on DeliveryOut reads the column on the delivery row already loaded: 0 extra
  statements.

## Raw plans

```
VOLUME
 deliveries | with_photo | uploads | live  | due  
------------+------------+---------+-------+------
     100008 |     100000 |  150000 | 40000 | 6667
(1 row)

=== CLAIM (the one-photo claim: one delivery)
                                                                                                                                      QUERY PLAN                                                                                                                                      
--------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------
 Update on deliveries d  (cost=0.42..16.90 rows=1 width=34) (actual time=0.031..0.032 rows=0 loops=1)
   Buffers: shared hit=1 read=3 written=3
   I/O Timings: shared read=0.010 write=0.009
   ->  Index Scan using pk_deliveries on deliveries d  (cost=0.42..16.90 rows=1 width=34) (actual time=0.031..0.031 rows=0 loops=1)
         Index Cond: (id = '7ce97e42-b09e-4ca3-bd45-b616cb2ec822'::uuid)
         Filter: ((rider_id = '3af469ff-04a2-49d6-bee3-d6bbe55bb548'::uuid) AND (((status)::text = 'PICKED_UP'::text) OR (((status)::text = ANY ('{DELIVERED,FAILED}'::text[])) AND (finished_at >= (now() - '00:30:00'::interval)))) AND ((photo_upload_id IS NULL) OR (SubPlan 1)))
         Rows Removed by Filter: 1
         Buffers: shared hit=1 read=3 written=3
         I/O Timings: shared read=0.010 write=0.009
         SubPlan 1
           ->  Index Scan using pk_file_uploads on file_uploads f  (cost=0.42..8.44 rows=1 width=0) (never executed)
                 Index Cond: (id = d.photo_upload_id)
                 Filter: ((state)::text = ANY ('{REJECTED,ABORTED,EXPIRED,FAILED}'::text[]))
 Planning:
   Buffers: shared hit=21
 Planning Time: 0.381 ms
 Execution Time: 2.998 ms
(17 rows)

=== DUE (the purge queue, 200)
                                                                                   QUERY PLAN                                                                                    
---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------
 Limit  (cost=0.71..296.45 rows=200 width=96) (actual time=0.030..1.277 rows=200 loops=1)
   Buffers: shared hit=895 read=172 written=169
   I/O Timings: shared read=0.204 write=0.467
   ->  LockRows  (cost=0.71..59342.46 rows=40131 width=96) (actual time=0.029..1.267 rows=200 loops=1)
         Buffers: shared hit=895 read=172 written=169
         I/O Timings: shared read=0.204 write=0.467
         ->  Nested Loop Left Join  (cost=0.71..58941.15 rows=40131 width=96) (actual time=0.027..1.213 rows=200 loops=1)
               Filter: (((d.id IS NULL) AND (f.created_at < (now() - '24:00:00'::interval))) OR (d.finished_at < (now() - '30 days'::interval)))
               Buffers: shared hit=695 read=172 written=169
               I/O Timings: shared read=0.204 write=0.467
               ->  Index Scan using ix_file_uploads_delivery_photo_live on file_uploads f  (cost=0.29..19914.49 rows=59971 width=90) (actual time=0.005..0.096 rows=200 loops=1)
                     Filter: (((state)::text = ANY ('{READY,FAILED}'::text[])) AND ((category)::text = 'delivery_photo'::text))
                     Buffers: shared hit=67
               ->  Index Scan using uq_deliveries_photo_upload on deliveries d  (cost=0.42..0.63 rows=1 width=46) (actual time=0.005..0.005 rows=1 loops=200)
                     Index Cond: (photo_upload_id = f.id)
                     Buffers: shared hit=628 read=172 written=169
                     I/O Timings: shared read=0.204 write=0.467
 Planning:
   Buffers: shared hit=15
 Planning Time: 0.144 ms
 Execution Time: 1.293 ms
(21 rows)

=== the customer: an
unterminated quoted string
                                                                    QUERY PLAN                                                                     
---------------------------------------------------------------------------------------------------------------------------------------------------
 Index Scan Backward using uq_deliveries_order_attempt on deliveries  (cost=0.42..8.44 rows=1 width=263) (actual time=0.022..0.022 rows=1 loops=1)
   Index Cond: (order_id = '006c26c6-8071-43df-915e-4b99d6628870'::uuid)
   Filter: (photo_upload_id IS NOT NULL)
   Buffers: shared hit=2 read=3 written=3
   I/O Timings: shared read=0.004 write=0.010
 Planning:
   Buffers: shared hit=40
 Planning Time: 0.052 ms
 Execution Time: 0.027 ms
(9 rows)

```
