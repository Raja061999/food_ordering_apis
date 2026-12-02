# EXPLAIN: Phase 7a (outlet order flow + kitchen, migrations 0027 / 0028)

orders: 300817, kots: 200010 (open: 2002), chef profiles: 8. Each block: the statement, then the plan. Read-only (rolled back).

### outlet queue: open orders of an outlet, oldest first (orders.outlet.queue)
```
SELECT id FROM orders WHERE outlet_id = $1 AND status IN ('PENDING', 'CONFIRMED') ORDER BY placed_at, id LIMIT 100
Limit (actual time=0.086..0.093 rows=100 loops=1)
  Buffers: shared hit=149
  ->  Sort (actual time=0.086..0.088 rows=100 loops=1)
        Sort Key: placed_at, id
        Sort Method: quicksort  Memory: 36kB
        Buffers: shared hit=149
        ->  Bitmap Heap Scan on orders (actual time=0.022..0.073 rows=145 loops=1)
              Recheck Cond: ((outlet_id = '01a15787-dac9-70f2-ab9c-d96948ae79eb'::uuid) AND ((status)::text = ANY ('{PENDING,CONFIRMED}'::text[])))
              Heap Blocks: exact=145
              Buffers: shared hit=149
              ->  Bitmap Index Scan on ix_orders_outlet_open (actual time=0.012..0.012 rows=145 loops=1)
                    Index Cond: ((outlet_id = '01a15787-dac9-70f2-ab9c-d96948ae79eb'::uuid) AND ((status)::text = ANY ('{PENDING,CONFIRMED}'::text[])))
                    Buffers: shared hit=4
Planning Time: 0.067 ms
Execution Time: 0.102 ms
```
0.102 ms; Bitmap Index Scan on ix_orders_outlet_open

### auto-reject: PENDING past the cutoff (orders.outlet.auto_reject_stale)
```
SELECT id FROM orders WHERE status = 'PENDING' AND pending_at < now() - interval '600 seconds' ORDER BY pending_at LIMIT 100
Limit (actual time=0.005..0.048 rows=100 loops=1)
  Buffers: shared hit=102
  ->  Index Scan using ix_orders_pending_since on orders (actual time=0.005..0.044 rows=100 loops=1)
        Index Cond: (pending_at < (now() - '00:10:00'::interval))
        Buffers: shared hit=102
Planning Time: 0.043 ms
Execution Time: 0.056 ms
```
0.056 ms; Index Scan using ix_orders_pending_since on orders

### kitchen queue: open tickets, priority then age (kitchen.service.queue)
```
SELECT id FROM kots WHERE outlet_id = $1 AND status IN ('IN_PROGRESS', 'QUEUED') ORDER BY priority DESC, created_at, id LIMIT 200
Limit (actual time=0.014..0.037 rows=98 loops=1)
  Buffers: shared hit=93
  ->  Incremental Sort (actual time=0.014..0.033 rows=98 loops=1)
        Sort Key: priority DESC, created_at, id
        Presorted Key: priority, created_at
        Full-sort Groups: 4  Sort Method: quicksort  Average Memory: 27kB  Peak Memory: 27kB
        Buffers: shared hit=93
        ->  Index Scan using ix_kots_open_queue on kots (actual time=0.003..0.023 rows=98 loops=1)
              Index Cond: (outlet_id = '01a15787-dac9-70f2-ab9c-d96948ae79eb'::uuid)
              Buffers: shared hit=93
Planning Time: 0.031 ms
Execution Time: 0.044 ms
```
0.044 ms; Index Scan using ix_kots_open_queue on kots

### chef claim: next QUEUED unassigned ticket, SKIP LOCKED (kitchen.service.claim)
```
SELECT id FROM kots WHERE outlet_id = $1 AND status = 'QUEUED' AND chef_id IS NULL ORDER BY priority DESC, created_at, id LIMIT 1 FOR UPDATE SKIP LOCKED
Limit (actual time=0.017..0.017 rows=1 loops=1)
  Buffers: shared hit=32
  ->  LockRows (actual time=0.017..0.017 rows=1 loops=1)
        Buffers: shared hit=32
        ->  Incremental Sort (actual time=0.016..0.017 rows=1 loops=1)
              Sort Key: priority DESC, created_at, id
              Presorted Key: priority, created_at
              Full-sort Groups: 1  Sort Method: quicksort  Average Memory: 27kB  Peak Memory: 27kB
              Buffers: shared hit=30
              ->  Index Scan using ix_kots_open_queue on kots (actual time=0.003..0.012 rows=33 loops=1)
                    Index Cond: (outlet_id = '01a15787-dac9-70f2-ab9c-d96948ae79eb'::uuid)
                    Filter: ((chef_id IS NULL) AND ((status)::text = 'QUEUED'::text))
                    Buffers: shared hit=30
Planning Time: 0.020 ms
Execution Time: 0.022 ms
```
0.022 ms; Index Scan using ix_kots_open_queue on kots

### next KOT number: max(kot_no) of (outlet, today) (kitchen.numbering.next_kot_no)
```
SELECT coalesce(max(kot_no), 0) FROM kots WHERE outlet_id = $1 AND business_date = (SELECT max(business_date) FROM kots WHERE outlet_id = $1)
Result (actual time=0.011..0.011 rows=1 loops=1)
  Buffers: shared hit=8
  InitPlan 2 (returns $1)
    ->  Result (actual time=0.007..0.007 rows=1 loops=1)
          Buffers: shared hit=4
          InitPlan 1 (returns $0)
            ->  Limit (actual time=0.007..0.007 rows=1 loops=1)
                  Buffers: shared hit=4
                  ->  Index Only Scan Backward using uq_kots_outlet_day_no on kots (actual time=0.006..0.006 rows=1 loops=1)
                        Index Cond: ((outlet_id = '01a15787-dac9-70f2-ab9c-d96948ae79eb'::uuid) AND (business_date IS NOT NULL))
                        Heap Fetches: 0
                        Buffers: shared hit=4
  InitPlan 3 (returns $2)
    ->  Limit (actual time=0.010..0.010 rows=1 loops=1)
          Buffers: shared hit=8
          ->  Index Only Scan Backward using uq_kots_outlet_day_no on kots kots_1 (actual time=0.010..0.010 rows=1 loops=1)
                Index Cond: ((outlet_id = '01a15787-dac9-70f2-ab9c-d96948ae79eb'::uuid) AND (business_date = $1) AND (kot_no IS NOT NULL))
                Heap Fetches: 0
                Buffers: shared hit=8
Planning Time: 0.049 ms
Execution Time: 0.019 ms
```
0.019 ms; Index Only Scan Backward using uq_kots_outlet_day_no on kots

### least load: on-shift chefs by open tickets (kitchen.assignment)
```
SELECT c.id FROM chef_profiles c LEFT JOIN kots k ON k.chef_id = c.id AND k.status IN ('IN_PROGRESS', 'QUEUED') WHERE c.outlet_id = $1 AND c.on_shift AND c.is_active GROUP BY c.id ORDER BY count(k.id), c.id LIMIT 1
Limit (actual time=0.008..0.008 rows=0 loops=1)
  Buffers: shared hit=1
  ->  Sort (actual time=0.008..0.008 rows=0 loops=1)
        Sort Key: (count(k.id)), c.id
        Sort Method: quicksort  Memory: 25kB
        Buffers: shared hit=1
        ->  GroupAggregate (actual time=0.006..0.006 rows=0 loops=1)
              Group Key: c.id
              Buffers: shared hit=1
              ->  Sort (actual time=0.006..0.006 rows=0 loops=1)
                    Sort Key: c.id
                    Sort Method: quicksort  Memory: 25kB
                    Buffers: shared hit=1
                    ->  Nested Loop Left Join (actual time=0.002..0.002 rows=0 loops=1)
                          Buffers: shared hit=1
                          ->  Index Scan using ix_chef_profiles_on_shift on chef_profiles c (actual time=0.002..0.002 rows=0 loops=1)
                                Index Cond: (outlet_id = '01a15787-dac9-70f2-ab9c-d96948ae79eb'::uuid)
                                Buffers: shared hit=1
                          ->  Index Scan using ix_kots_chef_open on kots k (never executed)
                                Index Cond: (chef_id = c.id)
Planning Time: 0.057 ms
Execution Time: 0.016 ms
```
0.016 ms; Index Scan using ix_chef_profiles_on_shift on chef_profiles

### an order's tickets (KOT creation: existing stations; void on cancel)
```
SELECT station_code FROM kots WHERE order_id = $1
Index Only Scan using uq_kots_order_station on kots (actual time=0.002..0.002 rows=1 loops=1)
  Index Cond: (order_id = 'a707630d-f23a-488a-a0c7-c0eb7b21b2d7'::uuid)
  Heap Fetches: 0
  Buffers: shared hit=4
Planning Time: 0.011 ms
Execution Time: 0.019 ms
```
0.019 ms; Index Only Scan using uq_kots_order_station on kots

