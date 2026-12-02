# Phase 9c-1 EXPLAIN: rider COD cash (food_verify, 2026-11-20)

Seeded volume: 21,204 riders over 21 outlets; 2,042 holding cash (about 10%), 1,019 of them for more than 24 h; the
busiest outlet holds 123 riders with cash. The seed was deleted afterwards (only riders + staff rows; no ledger rows
are needed for these plans). PostgreSQL 15.19, warm cache.

| Query | Plan | Time |
|---|---|---|
| Outlet page, first (most cash first, 51 rows) | Index Scan ix_riders_holding_cash (ordered, LIMIT stops early) + PK join for names | 0.150 ms |
| Outlet page, after a cursor (first version: an OR predicate) | BitmapOr of two ranges + Sort | 0.159 ms |
| Outlet page, after a cursor (as shipped: `cash <= c AND NOT (cash = c AND id <= last)`) | one Bitmap Index Scan on ix_riders_holding_cash + Sort | 0.097 ms |
| Outlet totals (a separate aggregate) | Bitmap scan of ix_riders_home_outlet (the outlet's 944 riders) | 0.527 ms |
| Aging job, one chunk of 500 (rolled back) | ix_riders_cash_aging, Sort by held-since, LockRows (SKIP LOCKED), UPDATE | 41.1 ms (500 rows dirtied) |
| Aging gauges | ix_riders_holding_cash (every rider with cash) | 0.544 ms |
| Exposure sum per candidate (the offer pre-filter) | SubPlan per rider on ix_deliveries_rider_holding (at most max_active rows) | 0.060 ms for 50 |

Notes:
* After a cursor the page was changed from `cash < c OR (cash = c AND id > last)` (two index ranges, a BitmapOr) to one
  range with a filter. With so few holding riders per outlet the planner still sorts the range; that is bounded by
  one outlet's riders holding cash, never by the table.
* The totals read every rider of the outlet (944 here) in one bitmap scan. At ten times that it is still a few ms; an
  incremental per-outlet total is not worth its write contention yet.
* The aging chunk's cost is the UPDATE itself (500 rows dirtied); its candidate scan is 0.7 ms.

## Raw plans (the first-version cursor plan is the one below; the shipped one is in the table)

```
VOLUME riders=21204 holding=2042 older_than_24h=1019 busiest_outlet_holding=123
=== outlet page (first)
Limit  (cost=0.56..528.36 rows=51 width=56) (actual time=0.007..0.139 rows=51 loops=1)
  Buffers: shared hit=205
  ->  Nested Loop  (cost=0.56..942.31 rows=91 width=56) (actual time=0.006..0.136 rows=51 loops=1)
        Buffers: shared hit=205
        ->  Index Scan using ix_riders_holding_cash on riders r  (cost=0.28..326.78 rows=91 width=49) (actual time=0.003..0.020 rows=51 loops=1)
              Index Cond: (home_outlet_id = '01a15787-dac7-7620-a96b-534de06f6b0e'::uuid)
              Buffers: shared hit=52
        ->  Index Scan using pk_admin_users on admin_users u  (cost=0.29..6.76 rows=1 width=23) (actual time=0.002..0.002 rows=1 loops=51)
              Index Cond: (id = r.admin_user_id)
              Buffers: shared hit=153
Planning:
  Buffers: shared hit=63
Planning Time: 0.170 ms
Execution Time: 0.150 ms
=== outlet page (after a cursor)
Limit  (cost=137.10..137.23 rows=51 width=20) (actual time=0.125..0.131 rows=51 loops=1)
  Buffers: shared hit=58
  ->  Sort  (cost=137.10..137.32 rows=86 width=20) (actual time=0.124..0.127 rows=51 loops=1)
        Sort Key: cash_in_hand_paise DESC, id
        Sort Method: quicksort  Memory: 29kB
        Buffers: shared hit=58
        ->  Bitmap Heap Scan on riders r  (cost=9.15..134.34 rows=86 width=20) (actual time=0.022..0.097 rows=58 loops=1)
              Recheck Cond: (((home_outlet_id = '01a15787-dac7-7620-a96b-534de06f6b0e'::uuid) AND (cash_in_hand_paise < 200000) AND (cash_in_hand_paise > 0)) OR ((home_outlet_id = '01a15787-dac7-7620-a96b-534de06f6b0e'::uuid) AND (cash_in_hand_paise = 200000) AND (cash_in_hand_paise > 0) AND (id > '00000000-0000-0000-0000-000000000000'::uuid)))
              Heap Blocks: exact=53
              Buffers: shared hit=58
              ->  BitmapOr  (cost=9.15..9.15 rows=43 width=0) (actual time=0.014..0.014 rows=0 loops=1)
                    Buffers: shared hit=5
                    ->  Bitmap Index Scan on ix_riders_holding_cash  (cost=0.00..4.81 rows=43 width=0) (actual time=0.012..0.012 rows=58 loops=1)
                          Index Cond: ((home_outlet_id = '01a15787-dac7-7620-a96b-534de06f6b0e'::uuid) AND (cash_in_hand_paise < 200000) AND (cash_in_hand_paise > 0))
                          Buffers: shared hit=3
                    ->  Bitmap Index Scan on ix_riders_holding_cash  (cost=0.00..4.29 rows=1 width=0) (actual time=0.001..0.001 rows=0 loops=1)
                          Index Cond: ((home_outlet_id = '01a15787-dac7-7620-a96b-534de06f6b0e'::uuid) AND (cash_in_hand_paise = 200000) AND (cash_in_hand_paise > 0) AND (id > '00000000-0000-0000-0000-000000000000'::uuid))
                          Buffers: shared hit=2
Planning:
  Buffers: shared hit=7
Planning Time: 0.296 ms
Execution Time: 0.159 ms
=== outlet totals
Aggregate  (cost=443.00..443.01 rows=1 width=40) (actual time=0.508..0.508 rows=1 loops=1)
  Buffers: shared hit=344
  ->  Bitmap Heap Scan on riders  (cost=15.60..419.40 rows=944 width=16) (actual time=0.048..0.459 rows=944 loops=1)
        Recheck Cond: (home_outlet_id = '01a15787-dac7-7620-a96b-534de06f6b0e'::uuid)
        Heap Blocks: exact=342
        Buffers: shared hit=344
        ->  Bitmap Index Scan on ix_riders_home_outlet  (cost=0.00..15.37 rows=944 width=0) (actual time=0.027..0.027 rows=944 loops=1)
              Index Cond: (home_outlet_id = '01a15787-dac7-7620-a96b-534de06f6b0e'::uuid)
              Buffers: shared hit=2
Planning:
  Buffers: shared hit=2 read=1
  I/O Timings: shared read=1.251
Planning Time: 1.323 ms
Execution Time: 0.527 ms
=== aging job (one chunk, rolled back)
Update on riders r  (cost=261.75..675.47 rows=5 width=54) (actual time=6.568..37.874 rows=500 loops=1)
  Buffers: shared hit=8286 dirtied=14 written=14
  CTE cand
    ->  Limit  (cost=237.16..238.38 rows=98 width=30) (actual time=0.558..0.725 rows=500 loops=1)
          Buffers: shared hit=857
          ->  LockRows  (cost=237.16..238.38 rows=98 width=30) (actual time=0.556..0.703 rows=500 loops=1)
                Buffers: shared hit=857
                ->  Sort  (cost=237.16..237.40 rows=98 width=30) (actual time=0.550..0.572 rows=500 loops=1)
                      Sort Key: riders.cash_held_since
                      Sort Method: quicksort  Memory: 96kB
                      Buffers: shared hit=357
                      ->  Bitmap Heap Scan on riders  (cost=5.29..233.92 rows=98 width=30) (actual time=0.054..0.472 rows=1019 loops=1)
                            Recheck Cond: ((cash_held_since IS NOT NULL) AND (cash_held_since < (now() - '24:00:00'::interval)) AND (cash_hold_alerted_at IS NULL))
                            Heap Blocks: exact=354
                            Buffers: shared hit=357
                            ->  Bitmap Index Scan on ix_riders_cash_aging  (cost=0.00..5.26 rows=98 width=0) (actual time=0.033..0.033 rows=1019 loops=1)
                                  Index Cond: ((cash_held_since IS NOT NULL) AND (cash_held_since < (now() - '24:00:00'::interval)))
                                  Buffers: shared hit=3
  ->  Hash Join  (cost=23.36..437.08 rows=5 width=54) (actual time=0.863..1.470 rows=500 loops=1)
        Hash Cond: (r.id = cand.id)
        Buffers: shared hit=1214
        ->  Bitmap Heap Scan on riders r  (cost=20.18..430.01 rows=1019 width=22) (actual time=0.034..0.458 rows=1019 loops=1)
              Recheck Cond: ((cash_held_since < (now() - '24:00:00'::interval)) AND (cash_hold_alerted_at IS NULL))
              Heap Blocks: exact=354
              Buffers: shared hit=357
              ->  Bitmap Index Scan on ix_riders_cash_aging  (cost=0.00..19.93 rows=1019 width=0) (actual time=0.020..0.020 rows=1019 loops=1)
                    Index Cond: (cash_held_since < (now() - '24:00:00'::interval))
                    Buffers: shared hit=3
        ->  Hash  (cost=1.96..1.96 rows=98 width=56) (actual time=0.819..0.821 rows=500 loops=1)
              Buckets: 1024  Batches: 1  Memory Usage: 50kB
              Buffers: shared hit=857
              ->  CTE Scan on cand  (cost=0.00..1.96 rows=98 width=56) (actual time=0.564..0.780 rows=500 loops=1)
                    Buffers: shared hit=857
Planning:
  Buffers: shared hit=9
Planning Time: 0.089 ms
Execution Time: 41.102 ms
=== aging gauges
Aggregate  (cost=554.77..554.78 rows=1 width=16) (actual time=0.535..0.535 rows=1 loops=1)
  Buffers: shared hit=403
  ->  Bitmap Heap Scan on riders  (cost=99.30..528.54 rows=2099 width=8) (actual time=0.079..0.457 rows=2042 loops=1)
        Recheck Cond: (cash_in_hand_paise > 0)
        Heap Blocks: exact=382
        Buffers: shared hit=403
        ->  Bitmap Index Scan on ix_riders_holding_cash  (cost=0.00..98.78 rows=2099 width=0) (actual time=0.061..0.061 rows=2542 loops=1)
              Buffers: shared hit=21
Planning Time: 0.042 ms
Execution Time: 0.544 ms
=== exposure sum per candidate
Limit  (cost=5.00..533.29 rows=50 width=24) (actual time=0.024..0.060 rows=50 loops=1)
  Buffers: shared hit=96
  ->  Bitmap Heap Scan on riders r  (cost=5.00..987.62 rows=93 width=24) (actual time=0.024..0.058 rows=50 loops=1)
        Recheck Cond: ((home_outlet_id = '01a15787-dac7-7620-a96b-534de06f6b0e'::uuid) AND (cash_in_hand_paise > 0))
        Heap Blocks: exact=43
        Buffers: shared hit=96
        ->  Bitmap Index Scan on ix_riders_holding_cash  (cost=0.00..4.98 rows=93 width=0) (actual time=0.008..0.008 rows=154 loops=1)
              Index Cond: (home_outlet_id = '01a15787-dac7-7620-a96b-534de06f6b0e'::uuid)
              Buffers: shared hit=3
        SubPlan 1
          ->  Aggregate  (cost=8.16..8.17 rows=1 width=8) (actual time=0.000..0.000 rows=1 loops=50)
                Buffers: shared hit=50
                ->  Index Scan using ix_deliveries_rider_holding on deliveries h  (cost=0.14..8.16 rows=1 width=4) (actual time=0.000..0.000 rows=0 loops=50)
                      Index Cond: (rider_id = r.id)
                      Buffers: shared hit=50
Planning:
  Buffers: shared hit=182
Planning Time: 1.621 ms
Execution Time: 0.071 ms
```
