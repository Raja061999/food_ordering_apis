# Phase 9c-2a / 9c-2b EXPLAIN: rider pay and payouts (food_verify, 2026-11-30)

Seeded volume, one transaction, rolled back (`scripts/explain_rider_pay.sql`): the outlet with 1,206 riders; 100
payout batches of 1,206 lines (120,600 lines: 95 cancelled batches of REVERSED lines, 5 approved ones mostly PAID with
70 lines still APPROVED / SENDING); 235,170 earnings-ledger rows (a PAYOUT per line + a reversal per cancelled one);
20,001 overage variances over 100 days, all but the newest 40 confirmed by a second person. PostgreSQL 15.19, warm
cache. Every seeded row was gone after the run (counts checked).

| Query | Plan | Time |
|---|---|---|
| 9c-2a review queue (`REVIEW`, 51) | Seq Scans of the variances + their resolutions, hash aggregate over all 20,001, then HAVING | **30.9 ms** |
| 9c-2a earnings read, today / week (`PERIODS`) | Bitmap scan of ix_rider_earnings_ledger_rider (the window) | 0.16 ms |
| 9c-2a earnings read, newest 50 | Index Scan Backward ix_rider_earnings_ledger_rider (LIMIT stops early) | 0.05 ms |
| 9c-2b-1 draft, the outlet's payable riders (`PAYABLE`, FOR UPDATE) | Seq Scans riders + accounts (the whole outlet is the whole table here), hash join | 2.2 ms |
| 9c-2b-1 `GET /rider/payouts` (`MY_LINES`, 20) | Index Scan Backward ix_rider_payout_lines_rider + PK of the batch | 0.37 ms |
| 9c-2b-1 batch detail (`LINES_OF`, 1,206 lines) | Bitmap scan uq_rider_payout_lines_batch_rider + names, Sort | 2.5 ms |
| 9c-2b-2 job claim (`CLAIM_ANY`, 20) | ix_rider_payout_lines_open (29 rows read), LockRows SKIP LOCKED, UPDATE by PK | 3.7 ms (20 rows dirtied) |
| 9c-2b-2 consumer claim (`CLAIM_BATCH`) | ix_rider_payout_lines_open + batch filter | 0.03 ms (0 left: CLAIM_ANY took them) |
| 9c-2b-2 stuck claim (`CLAIM_STUCK`, 20) | ix_rider_payout_lines_open (status = SENDING, sent_at order) | 2.1 ms (20 rows dirtied) |
| 9c-2b-2 stuck gauge (`STUCK`) | ix_rider_payout_lines_open (70 open lines) + the batches | 0.09 ms |
| 9c-2b-2 open lines of a batch (`OPEN_LINES`, every settle) | ix_rider_payout_lines_open + batch filter | 0.03 ms |
| 9c-2b-2 unregistered lines (`UNREGISTERED`) | ix_rider_payout_lines_open | 0.04 ms |

Notes:
* Every payout hot path (the three claims, the gauge, the per-settle count) reads only the open lines through the
  partial index ix_rider_payout_lines_open: its cost follows the lines waiting for the bank, never the 120,600 of
  history. A settle's `OPEN_LINES` is 0.03 ms, so locking the batch row for it stays short.
* **The review queue is the one query that grows with history.** It aggregates every variance the outlet ever had
  with its resolutions and only then keeps the open ones (HAVING), so it reads all 20,001 to return 40. The ledger
  is append-only (a variance can never be marked closed), so no index can skip the closed ones. 20,000 variances is
  about ten years of one outlet at five a day, so 31 ms is not a problem today, but it is unbounded: open item in
  ADR 0044 (a mutable "open variances" row per variance, deleted when closed, like rider_earnings_pending; or a
  bounded review window).
* PAYABLE reads the outlet's riders with Seq Scans because the seeded outlet holds every rider of food_verify; with
  21 outlets the planner uses ix_riders_home_outlet (9c-1's plans). It is bounded by one outlet's riders.

## Raw plans

```
VOLUME
 lines  | open_lines | batches | earnings_rows | variances | outlet_riders 
--------+------------+---------+---------------+-----------+---------------
 120600 |         70 |     100 |        235170 |     20001 |          1206
(1 row)

=== 9c-2a REVIEW (variance review queue, 51)
                                                                                        QUERY PLAN                                                                                         
-------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------
 Limit  (cost=4596.98..4597.11 rows=51 width=115) (actual time=30.782..30.790 rows=41 loops=1)
   Buffers: shared hit=1570 read=48
   I/O Timings: shared read=1.904
   ->  Sort  (cost=4596.98..4597.11 rows=51 width=115) (actual time=30.781..30.787 rows=41 loops=1)
         Sort Key: v.created_at, v.id
         Sort Method: quicksort  Memory: 35kB
         Buffers: shared hit=1570 read=48
         I/O Timings: shared read=1.904
         ->  HashAggregate  (cost=4145.81..4595.53 rows=51 width=115) (actual time=28.246..30.690 rows=41 loops=1)
               Group Key: v.id, a.name
               Filter: (((v.amount_paise < 0) AND ((v.shortfall_paise + COALESCE(sum(r.shortfall_paise), '0'::bigint)) > 0)) OR ((v.amount_paise > 0) AND (count(r.id) = 0)))
               Batches: 1  Memory Usage: 4625kB
               Rows Removed by Filter: 19960
               Buffers: shared hit=1570 read=48
               I/O Timings: shared read=1.904
               ->  Hash Anti Join  (cost=2267.46..3945.99 rows=19982 width=119) (actual time=12.405..24.035 rows=20001 loops=1)
                     Hash Cond: (v.id = x.reverses_id)
                     Buffers: shared hit=1570 read=48
                     I/O Timings: shared read=1.904
                     ->  Hash Join  (cost=1759.75..3186.00 rows=19982 width=119) (actual time=12.337..22.042 rows=20001 loops=1)
                           Hash Cond: (rd.admin_user_id = a.id)
                           Buffers: shared hit=1569 read=48
                           I/O Timings: shared read=1.904
                           ->  Hash Join  (cost=1675.40..3049.06 rows=19982 width=128) (actual time=9.954..17.254 rows=20001 loops=1)
                                 Hash Cond: (v.rider_id = rd.id)
                                 Buffers: shared hit=1568
                                 ->  Hash Right Join  (cost=1618.27..2939.28 rows=19982 width=112) (actual time=9.543..14.580 rows=20001 loops=1)
                                       Hash Cond: (r.related_id = v.id)
                                       Buffers: shared hit=1538
                                       ->  Seq Scan on rider_cash_ledger r  (cost=0.00..1268.58 rows=19978 width=36) (actual time=0.676..2.167 rows=19960 loops=1)
                                             Filter: ((kind)::text = 'RESOLUTION'::text)
                                             Rows Removed by Filter: 20006
                                             Buffers: shared hit=769
                                       ->  Hash  (cost=1368.49..1368.49 rows=19982 width=92) (actual time=8.853..8.854 rows=20001 loops=1)
                                             Buckets: 32768  Batches: 1  Memory Usage: 2757kB
                                             Buffers: shared hit=769
                                             ->  Seq Scan on rider_cash_ledger v  (cost=0.00..1368.49 rows=19982 width=92) (actual time=0.004..3.035 rows=20001 loops=1)
                                                   Filter: ((outlet_id = '01a15787-dab6-7588-8e40-12eb502e4a95'::uuid) AND ((kind)::text = 'VARIANCE'::text))
                                                   Rows Removed by Filter: 19965
                                                   Buffers: shared hit=769
                                 ->  Hash  (cost=42.06..42.06 rows=1206 width=32) (actual time=0.357..0.357 rows=1206 loops=1)
                                       Buckets: 2048  Batches: 1  Memory Usage: 92kB
                                       Buffers: shared hit=30
                                       ->  Seq Scan on riders rd  (cost=0.00..42.06 rows=1206 width=32) (actual time=0.004..0.079 rows=1206 loops=1)
                                             Buffers: shared hit=30
                           ->  Hash  (cost=64.71..64.71 rows=1571 width=23) (actual time=2.370..2.370 rows=1575 loops=1)
                                 Buckets: 2048  Batches: 1  Memory Usage: 102kB
                                 Buffers: shared hit=1 read=48
                                 I/O Timings: shared read=1.904
                                 ->  Seq Scan on admin_users a  (cost=0.00..64.71 rows=1571 width=23) (actual time=0.091..2.035 rows=1575 loops=1)
                                       Buffers: shared hit=1 read=48
                                       I/O Timings: shared read=1.904
                     ->  Hash  (cost=8.14..8.14 rows=39966 width=16) (actual time=0.009..0.009 rows=0 loops=1)
                           Buckets: 65536  Batches: 1  Memory Usage: 512kB
                           Buffers: shared hit=1
                           ->  Index Only Scan using uq_rider_cash_ledger_reverses on rider_cash_ledger x  (cost=0.12..8.14 rows=39966 width=16) (actual time=0.009..0.009 rows=0 loops=1)
                                 Heap Fetches: 0
                                 Buffers: shared hit=1
 Planning:
   Buffers: shared hit=112 read=10
   I/O Timings: shared read=0.482
 Planning Time: 1.575 ms
 Execution Time: 30.938 ms
(63 rows)

=== 9c-2a PERIODS (earnings read, today / week)
                                                                                                                                           QUERY PLAN                                                                                                                                           
------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------
 Aggregate  (cost=263.69..263.70 rows=1 width=32) (actual time=0.129..0.130 rows=1 loops=1)
   Buffers: shared hit=3 read=2
   I/O Timings: shared read=0.011
   ->  Nested Loop Left Join  (cost=9.11..260.77 rows=65 width=36) (actual time=0.116..0.125 rows=1 loops=1)
         Buffers: shared hit=3 read=2
         I/O Timings: shared read=0.011
         ->  Seq Scan on outlets o  (cost=0.00..2.26 rows=1 width=13) (actual time=0.007..0.015 rows=1 loops=1)
               Filter: (id = '01a15787-dab6-7588-8e40-12eb502e4a95'::uuid)
               Rows Removed by Filter: 20
               Buffers: shared hit=1 read=1
               I/O Timings: shared read=0.006
         ->  Bitmap Heap Scan on rider_earnings_ledger l  (cost=9.11..257.86 rows=65 width=23) (actual time=0.106..0.107 rows=0 loops=1)
               Recheck Cond: ((rider_id = '0008aca3-62b6-4700-8718-13c4264d4e7e'::uuid) AND (created_at >= LEAST((date_trunc('day'::text, (now() AT TIME ZONE o.timezone)) AT TIME ZONE o.timezone), (date_trunc('week'::text, (now() AT TIME ZONE o.timezone)) AT TIME ZONE o.timezone))))
               Buffers: shared hit=2 read=1
               I/O Timings: shared read=0.005
               ->  Bitmap Index Scan on ix_rider_earnings_ledger_rider  (cost=0.00..9.09 rows=65 width=0) (actual time=0.020..0.020 rows=0 loops=1)
                     Index Cond: ((rider_id = '0008aca3-62b6-4700-8718-13c4264d4e7e'::uuid) AND (created_at >= LEAST((date_trunc('day'::text, (now() AT TIME ZONE o.timezone)) AT TIME ZONE o.timezone), (date_trunc('week'::text, (now() AT TIME ZONE o.timezone)) AT TIME ZONE o.timezone))))
                     Buffers: shared hit=2 read=1
                     I/O Timings: shared read=0.005
 Planning:
   Buffers: shared hit=45 read=3
   I/O Timings: shared read=0.024
 Planning Time: 0.306 ms
 Execution Time: 0.161 ms
(24 rows)

=== 9c-2a newest entries (earnings read, 50)
                                                                                    QUERY PLAN                                                                                    
----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------
 Limit  (cost=6.87..210.95 rows=50 width=207) (actual time=0.034..0.043 rows=50 loops=1)
   Buffers: shared hit=49 read=3
   I/O Timings: shared read=0.012
   ->  Incremental Sort  (cost=6.87..798.69 rows=194 width=207) (actual time=0.034..0.040 rows=50 loops=1)
         Sort Key: created_at DESC, id DESC
         Presorted Key: created_at
         Full-sort Groups: 2  Sort Method: quicksort  Average Memory: 33kB  Peak Memory: 33kB
         Buffers: shared hit=49 read=3
         I/O Timings: shared read=0.012
         ->  Index Scan Backward using ix_rider_earnings_ledger_rider on rider_earnings_ledger  (cost=0.42..791.75 rows=194 width=207) (actual time=0.010..0.026 rows=51 loops=1)
               Index Cond: (rider_id = '0008aca3-62b6-4700-8718-13c4264d4e7e'::uuid)
               Buffers: shared hit=49 read=3
               I/O Timings: shared read=0.012
 Planning:
   Buffers: shared hit=36 read=1
   I/O Timings: shared read=0.009
 Planning Time: 0.054 ms
 Execution Time: 0.051 ms
(18 rows)

=== 9c-2b-1 PAYABLE (the draft: the outlet riders, FOR UPDATE)
                                                                    QUERY PLAN                                                                    
--------------------------------------------------------------------------------------------------------------------------------------------------
 Limit  (cost=230.17..245.25 rows=1206 width=123) (actual time=1.413..2.117 rows=1206 loops=1)
   Buffers: shared hit=2438 read=79 dirtied=26 written=38
   I/O Timings: shared read=0.223 write=0.432
   ->  LockRows  (cost=230.17..245.25 rows=1206 width=123) (actual time=1.413..2.066 rows=1206 loops=1)
         Buffers: shared hit=2438 read=79 dirtied=26 written=38
         I/O Timings: shared read=0.223 write=0.432
         ->  Sort  (cost=230.17..233.19 rows=1206 width=123) (actual time=1.407..1.485 rows=1206 loops=1)
               Sort Key: r.id
               Sort Method: quicksort  Memory: 256kB
               Buffers: shared hit=32 read=79 written=38
               I/O Timings: shared read=0.223 write=0.432
               ->  Hash Right Join  (cost=63.17..168.45 rows=1206 width=123) (actual time=0.519..1.205 rows=1206 loops=1)
                     Hash Cond: (a.rider_id = r.id)
                     Buffers: shared hit=32 read=79 written=38
                     I/O Timings: shared read=0.223 write=0.432
                     ->  Seq Scan on rider_payout_accounts a  (cost=0.00..93.06 rows=1206 width=103) (actual time=0.301..0.824 rows=1206 loops=1)
                           Buffers: shared hit=2 read=79 written=38
                           I/O Timings: shared read=0.223 write=0.432
                     ->  Hash  (cost=48.09..48.09 rows=1206 width=42) (actual time=0.216..0.216 rows=1206 loops=1)
                           Buckets: 2048  Batches: 1  Memory Usage: 104kB
                           Buffers: shared hit=30
                           ->  Seq Scan on riders r  (cost=0.00..48.09 rows=1206 width=42) (actual time=0.003..0.126 rows=1206 loops=1)
                                 Filter: ((earnings_balance_paise >= 0) AND (home_outlet_id = '01a15787-dab6-7588-8e40-12eb502e4a95'::uuid))
                                 Buffers: shared hit=30
 Planning:
   Buffers: shared hit=52 read=6
   I/O Timings: shared read=0.044
 Planning Time: 0.208 ms
 Execution Time: 2.186 ms
(29 rows)

=== 9c-2b-1 MY_LINES (GET /rider/payouts, 20)
                                                                                     QUERY PLAN                                                                                     
------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------
 Limit  (cost=8.33..103.52 rows=20 width=192) (actual time=0.349..0.350 rows=20 loops=1)
   Buffers: shared hit=119 read=6 written=6
   I/O Timings: shared read=0.179 write=0.087
   ->  Incremental Sort  (cost=8.33..484.29 rows=100 width=192) (actual time=0.348..0.349 rows=20 loops=1)
         Sort Key: l.created_at DESC, l.id DESC
         Presorted Key: l.created_at
         Full-sort Groups: 1  Sort Method: quicksort  Average Memory: 27kB  Peak Memory: 27kB
         Buffers: shared hit=119 read=6 written=6
         I/O Timings: shared read=0.179 write=0.087
         ->  Nested Loop  (cost=0.70..480.72 rows=100 width=192) (actual time=0.278..0.332 rows=21 loops=1)
               Buffers: shared hit=119 read=6 written=6
               I/O Timings: shared read=0.179 write=0.087
               ->  Index Scan Backward using ix_rider_payout_lines_rider on rider_payout_lines l  (cost=0.42..409.98 rows=100 width=175) (actual time=0.088..0.114 rows=21 loops=1)
                     Index Cond: (rider_id = '0008aca3-62b6-4700-8718-13c4264d4e7e'::uuid)
                     Buffers: shared hit=39 read=5 written=5
                     I/O Timings: shared read=0.018 write=0.076
               ->  Memoize  (cost=0.28..1.09 rows=1 width=33) (actual time=0.010..0.010 rows=1 loops=21)
                     Cache Key: l.batch_id
                     Cache Mode: logical
                     Hits: 0  Misses: 21  Evictions: 0  Overflows: 0  Memory Usage: 4kB
                     Buffers: shared hit=80 read=1 written=1
                     I/O Timings: shared read=0.161 write=0.012
                     ->  Index Scan using pk_rider_payout_batches on rider_payout_batches b  (cost=0.27..1.08 rows=1 width=33) (actual time=0.010..0.010 rows=1 loops=21)
                           Index Cond: (id = l.batch_id)
                           Buffers: shared hit=80 read=1 written=1
                           I/O Timings: shared read=0.161 write=0.012
 Planning:
   Buffers: shared hit=49 read=3 dirtied=1 written=3
   I/O Timings: shared read=0.027 write=0.093
 Planning Time: 0.311 ms
 Execution Time: 0.370 ms
(31 rows)

=== 9c-2b-1 LINES_OF (batch detail, 1206 lines)
                                                                             QUERY PLAN                                                                             
--------------------------------------------------------------------------------------------------------------------------------------------------------------------
 Sort  (cost=3806.72..3809.78 rows=1222 width=250) (actual time=2.406..2.471 rows=1206 loops=1)
   Sort Key: l.rider_id
   Sort Method: quicksort  Memory: 294kB
   Buffers: shared hit=1285 read=11 written=11
   I/O Timings: shared read=0.087 write=0.111
   ->  Hash Join  (cost=315.37..3744.06 rows=1222 width=250) (actual time=0.799..2.181 rows=1206 loops=1)
         Hash Cond: (r.admin_user_id = a.id)
         Buffers: shared hit=1285 read=11 written=11
         I/O Timings: shared read=0.087 write=0.111
         ->  Hash Join  (cost=231.02..3656.50 rows=1222 width=259) (actual time=0.491..1.736 rows=1206 loops=1)
               Hash Cond: (l.rider_id = r.id)
               Buffers: shared hit=1236 read=11 written=11
               I/O Timings: shared read=0.087 write=0.111
               ->  Bitmap Heap Scan on rider_payout_lines l  (cost=173.89..3596.14 rows=1222 width=243) (actual time=0.353..1.452 rows=1206 loops=1)
                     Recheck Cond: (batch_id = 'd729255d-419a-4106-839d-295437e59348'::uuid)
                     Heap Blocks: exact=1206
                     Buffers: shared hit=1206 read=11 written=11
                     I/O Timings: shared read=0.087 write=0.111
                     ->  Bitmap Index Scan on uq_rider_payout_lines_batch_rider  (cost=0.00..173.58 rows=1222 width=0) (actual time=0.277..0.277 rows=1206 loops=1)
                           Index Cond: (batch_id = 'd729255d-419a-4106-839d-295437e59348'::uuid)
                           Buffers: shared read=11 written=11
                           I/O Timings: shared read=0.087 write=0.111
               ->  Hash  (cost=42.06..42.06 rows=1206 width=32) (actual time=0.132..0.133 rows=1206 loops=1)
                     Buckets: 2048  Batches: 1  Memory Usage: 92kB
                     Buffers: shared hit=30
                     ->  Seq Scan on riders r  (cost=0.00..42.06 rows=1206 width=32) (actual time=0.003..0.064 rows=1206 loops=1)
                           Buffers: shared hit=30
         ->  Hash  (cost=64.71..64.71 rows=1571 width=23) (actual time=0.306..0.307 rows=1575 loops=1)
               Buckets: 2048  Batches: 1  Memory Usage: 102kB
               Buffers: shared hit=49
               ->  Seq Scan on admin_users a  (cost=0.00..64.71 rows=1571 width=23) (actual time=0.002..0.209 rows=1575 loops=1)
                     Buffers: shared hit=49
 Planning:
   Buffers: shared hit=56 read=4 dirtied=1 written=4
   I/O Timings: shared read=0.026 write=0.026
 Planning Time: 0.187 ms
 Execution Time: 2.513 ms
(37 rows)

=== 9c-2b-2 CLAIM_ANY (the job, 20)
                                                                                         QUERY PLAN                                                                                          
---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------
 Update on rider_payout_lines l  (cost=69.32..237.96 rows=20 width=104) (actual time=0.568..3.224 rows=20 loops=1)
   Buffers: shared hit=407 read=44 dirtied=79 written=44
   I/O Timings: shared read=0.807 write=1.245
   ->  Nested Loop  (cost=69.32..237.96 rows=20 width=104) (actual time=0.218..0.597 rows=20 loops=1)
         Buffers: shared hit=130 dirtied=20
         ->  HashAggregate  (cost=68.91..69.11 rows=20 width=56) (actual time=0.208..0.215 rows=20 loops=1)
               Group Key: "ANY_subquery".id
               Batches: 1  Memory Usage: 24kB
               Buffers: shared hit=50 dirtied=20
               ->  Subquery Scan on "ANY_subquery"  (cost=68.41..68.86 rows=20 width=56) (actual time=0.080..0.200 rows=20 loops=1)
                     Buffers: shared hit=50 dirtied=20
                     ->  Limit  (cost=68.41..68.66 rows=20 width=22) (actual time=0.055..0.168 rows=20 loops=1)
                           Buffers: shared hit=50 dirtied=20
                           ->  LockRows  (cost=68.41..68.76 rows=28 width=22) (actual time=0.054..0.165 rows=20 loops=1)
                                 Buffers: shared hit=50 dirtied=20
                                 ->  Sort  (cost=68.41..68.48 rows=28 width=22) (actual time=0.029..0.032 rows=20 loops=1)
                                       Sort Key: rider_payout_lines.id
                                       Sort Method: quicksort  Memory: 26kB
                                       Buffers: shared hit=30
                                       ->  Index Scan using ix_rider_payout_lines_open on rider_payout_lines  (cost=0.14..67.73 rows=28 width=22) (actual time=0.005..0.020 rows=29 loops=1)
                                             Index Cond: ((status)::text = 'APPROVED'::text)
                                             Filter: (beneficiary_ref IS NOT NULL)
                                             Buffers: shared hit=30
         ->  Index Scan using pk_rider_payout_lines on rider_payout_lines l  (cost=0.42..8.44 rows=1 width=26) (actual time=0.018..0.018 rows=1 loops=20)
               Index Cond: (id = "ANY_subquery".id)
               Buffers: shared hit=80
 Planning:
   Buffers: shared hit=14 read=1 dirtied=1 written=1
   I/O Timings: shared read=0.002 write=0.013
 Planning Time: 0.141 ms
 Trigger for constraint fk_rider_payout_lines_batch_id_rider_payout_batches: time=0.286 calls=20
 Trigger for constraint fk_rider_payout_lines_rider_id_riders: time=0.103 calls=20
 Execution Time: 3.748 ms
(33 rows)

=== 9c-2b-2 CLAIM_BATCH (the consumer, one batch, 20)
                                                                                        QUERY PLAN                                                                                         
-------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------
 Update on rider_payout_lines l  (cost=68.26..76.29 rows=1 width=104) (actual time=0.014..0.015 rows=0 loops=1)
   Buffers: shared hit=30
   ->  Nested Loop  (cost=68.26..76.29 rows=1 width=104) (actual time=0.014..0.015 rows=0 loops=1)
         Buffers: shared hit=30
         ->  HashAggregate  (cost=67.84..67.85 rows=1 width=56) (actual time=0.014..0.014 rows=0 loops=1)
               Group Key: "ANY_subquery".id
               Batches: 1  Memory Usage: 24kB
               Buffers: shared hit=30
               ->  Subquery Scan on "ANY_subquery"  (cost=67.81..67.84 rows=1 width=56) (actual time=0.014..0.014 rows=0 loops=1)
                     Buffers: shared hit=30
                     ->  Limit  (cost=67.81..67.83 rows=1 width=22) (actual time=0.014..0.014 rows=0 loops=1)
                           Buffers: shared hit=30
                           ->  LockRows  (cost=67.81..67.83 rows=1 width=22) (actual time=0.013..0.013 rows=0 loops=1)
                                 Buffers: shared hit=30
                                 ->  Sort  (cost=67.81..67.82 rows=1 width=22) (actual time=0.013..0.013 rows=0 loops=1)
                                       Sort Key: rider_payout_lines.id
                                       Sort Method: quicksort  Memory: 25kB
                                       Buffers: shared hit=30
                                       ->  Index Scan using ix_rider_payout_lines_open on rider_payout_lines  (cost=0.14..67.80 rows=1 width=22) (actual time=0.011..0.012 rows=0 loops=1)
                                             Index Cond: ((status)::text = 'APPROVED'::text)
                                             Filter: ((beneficiary_ref IS NOT NULL) AND (batch_id = 'd729255d-419a-4106-839d-295437e59348'::uuid))
                                             Rows Removed by Filter: 9
                                             Buffers: shared hit=30
         ->  Index Scan using pk_rider_payout_lines on rider_payout_lines l  (cost=0.42..8.44 rows=1 width=26) (never executed)
               Index Cond: (id = "ANY_subquery".id)
 Planning:
   Buffers: shared hit=8
 Planning Time: 0.072 ms
 Execution Time: 0.030 ms
(29 rows)

=== 9c-2b-2 CLAIM_STUCK (the job, 20)
                                                                                      QUERY PLAN                                                                                      
--------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------
 Update on rider_payout_lines l  (cost=13.00..37.94 rows=3 width=66) (actual time=0.249..1.873 rows=20 loops=1)
   Buffers: shared hit=411 read=31 dirtied=72 written=35
   I/O Timings: shared read=0.387 write=0.565
   ->  Nested Loop  (cost=13.00..37.94 rows=3 width=66) (actual time=0.169..0.414 rows=20 loops=1)
         Buffers: shared hit=121 dirtied=19
         ->  HashAggregate  (cost=12.58..12.61 rows=3 width=56) (actual time=0.156..0.162 rows=20 loops=1)
               Group Key: "ANY_subquery".id
               Batches: 1  Memory Usage: 24kB
               Buffers: shared hit=41 dirtied=19
               ->  Subquery Scan on "ANY_subquery"  (cost=0.15..12.58 rows=3 width=56) (actual time=0.013..0.150 rows=20 loops=1)
                     Buffers: shared hit=41 dirtied=19
                     ->  Limit  (cost=0.15..12.55 rows=3 width=30) (actual time=0.012..0.143 rows=20 loops=1)
                           Buffers: shared hit=41 dirtied=19
                           ->  LockRows  (cost=0.15..12.55 rows=3 width=30) (actual time=0.011..0.141 rows=20 loops=1)
                                 Buffers: shared hit=41 dirtied=19
                                 ->  Index Scan using ix_rider_payout_lines_open on rider_payout_lines  (cost=0.15..12.52 rows=3 width=30) (actual time=0.004..0.028 rows=20 loops=1)
                                       Index Cond: (((status)::text = 'SENDING'::text) AND (sent_at < (now() - '00:10:00'::interval)))
                                       Buffers: shared hit=21
         ->  Index Scan using pk_rider_payout_lines on rider_payout_lines l  (cost=0.42..8.44 rows=1 width=26) (actual time=0.012..0.012 rows=1 loops=20)
               Index Cond: (id = "ANY_subquery".id)
               Buffers: shared hit=80
 Planning:
   Buffers: shared hit=8
 Planning Time: 0.078 ms
 Trigger for constraint fk_rider_payout_lines_batch_id_rider_payout_batches: time=0.076 calls=20
 Trigger for constraint fk_rider_payout_lines_rider_id_riders: time=0.127 calls=20
 Execution Time: 2.096 ms
(27 rows)

=== 9c-2b-2 STUCK gauge
                                                                            QUERY PLAN                                                                            
------------------------------------------------------------------------------------------------------------------------------------------------------------------
 Aggregate  (cost=204.76..204.77 rows=1 width=8) (actual time=0.079..0.079 rows=1 loops=1)
   Buffers: shared hit=91
   ->  Hash Join  (cost=18.14..204.56 rows=80 width=0) (actual time=0.032..0.076 rows=70 loops=1)
         Hash Cond: (l.batch_id = b.id)
         Buffers: shared hit=91
         ->  Index Scan using ix_rider_payout_lines_open on rider_payout_lines l  (cost=0.14..186.34 rows=80 width=16) (actual time=0.003..0.040 rows=70 loops=1)
               Buffers: shared hit=76
         ->  Hash  (cost=16.75..16.75 rows=100 width=16) (actual time=0.027..0.027 rows=100 loops=1)
               Buckets: 1024  Batches: 1  Memory Usage: 13kB
               Buffers: shared hit=15
               ->  Seq Scan on rider_payout_batches b  (cost=0.00..16.75 rows=100 width=16) (actual time=0.013..0.021 rows=100 loops=1)
                     Filter: (decided_at < (now() - '01:00:00'::interval))
                     Buffers: shared hit=15
 Planning:
   Buffers: shared hit=8
 Planning Time: 0.092 ms
 Execution Time: 0.093 ms
(17 rows)

=== 9c-2b-2 OPEN_LINES (each settle)
                                                                       QUERY PLAN                                                                       
--------------------------------------------------------------------------------------------------------------------------------------------------------
 Aggregate  (cost=186.54..186.55 rows=1 width=8) (actual time=0.019..0.019 rows=1 loops=1)
   Buffers: shared hit=76
   ->  Index Scan using ix_rider_payout_lines_open on rider_payout_lines  (cost=0.14..186.54 rows=1 width=0) (actual time=0.014..0.018 rows=14 loops=1)
         Filter: (batch_id = 'd729255d-419a-4106-839d-295437e59348'::uuid)
         Rows Removed by Filter: 56
         Buffers: shared hit=76
 Planning Time: 0.025 ms
 Execution Time: 0.028 ms
(8 rows)

=== 9c-2b-2 UNREGISTERED (the job)
                                                                         QUERY PLAN                                                                          
-------------------------------------------------------------------------------------------------------------------------------------------------------------
 Limit  (cost=67.74..67.75 rows=1 width=16) (actual time=0.012..0.012 rows=0 loops=1)
   Buffers: shared hit=30
   ->  Sort  (cost=67.74..67.75 rows=1 width=16) (actual time=0.011..0.011 rows=0 loops=1)
         Sort Key: id
         Sort Method: quicksort  Memory: 25kB
         Buffers: shared hit=30
         ->  Index Scan using ix_rider_payout_lines_open on rider_payout_lines  (cost=0.14..67.73 rows=1 width=16) (actual time=0.010..0.010 rows=0 loops=1)
               Index Cond: ((status)::text = 'APPROVED'::text)
               Filter: (beneficiary_ref IS NULL)
               Rows Removed by Filter: 9
               Buffers: shared hit=30
 Planning Time: 0.022 ms
 Execution Time: 0.038 ms
(13 rows)

```
