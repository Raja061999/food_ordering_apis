# EXPLAIN: Phase 6a (refunds, webhook events, migration 0024)

Database: food_verify after the live run (205 refunds, 300,804 orders; local Docker Postgres 15). The "Seq Scan on
refunds_1" lines are the helper subqueries that pick a sample id; payment_webhook_events had 4 rows (its PK serves
the replay check at volume).

```
refunds: 205 orders: 300808

### refund job: claim open refunds
SELECT r.id FROM refunds r JOIN payment_intents i ON i.id = r.payment_intent_id WHERE r.status = 'REQUESTED' OR (r.status = 'PROCESSING' AND r.claimed_at < now() - interval '5 minutes') ORDER BY r.created_at LIMIT 100 FOR UPDATE OF r SKIP LOCKED
Limit (actual time=0.238..0.239 rows=0 loops=1)
  ->  LockRows (actual time=0.238..0.238 rows=0 loops=1)
        ->  Sort (actual time=0.238..0.238 rows=0 loops=1)
              Sort Key: r.created_at
              Sort Method: quicksort  Memory: 25kB
              ->  Nested Loop (actual time=0.141..0.141 rows=0 loops=1)
                    ->  Index Scan using ix_refunds_open on refunds r (actual time=0.140..0.140 rows=0 loops=1)
                          Filter: (((status)::text = 'REQUESTED'::text) OR (((status)::text = 'PROCESSING'::text) AND (claimed_at < (now() - '00:05:00'::interval))))
                    ->  Index Scan using pk_payment_intents on payment_intents i (never executed)
                          Index Cond: (id = r.payment_intent_id)
Planning Time: 0.690 ms
Execution Time: 0.475 ms

### refund webhook: by provider ref
SELECT id FROM refunds WHERE provider_ref = (SELECT provider_ref FROM refunds WHERE provider_ref IS NOT NULL LIMIT 1)
Index Scan using uq_refunds_provider_ref on refunds (actual time=0.023..0.024 rows=1 loops=1)
  Index Cond: ((provider_ref)::text = ($0)::text)
  InitPlan 1 (returns $0)
    ->  Limit (actual time=0.003..0.003 rows=1 loops=1)
          ->  Seq Scan on refunds refunds_1 (actual time=0.002..0.003 rows=1 loops=1)
                Filter: (provider_ref IS NOT NULL)
Planning Time: 0.162 ms
Execution Time: 0.030 ms

### settle: open refunds of an order
SELECT count(*) FROM refunds WHERE order_id = (SELECT order_id FROM refunds LIMIT 1) AND status IN ('REQUESTED', 'PROCESSING')
Aggregate (actual time=0.002..0.002 rows=1 loops=1)
  InitPlan 1 (returns $0)
    ->  Limit (never executed)
          ->  Seq Scan on refunds refunds_1 (never executed)
  ->  Index Scan using ix_refunds_open on refunds (actual time=0.001..0.001 rows=0 loops=1)
        Filter: (order_id = $0)
Planning Time: 0.047 ms
Execution Time: 0.011 ms

### planner: orders owing (none now)
SELECT id FROM orders WHERE refund_due_paise > 0 ORDER BY updated_at, id LIMIT 100
Limit (actual time=0.009..0.009 rows=0 loops=1)
  ->  Index Only Scan using ix_orders_refund_due on orders (actual time=0.009..0.009 rows=0 loops=1)
        Heap Fetches: 0
Planning Time: 0.055 ms
Execution Time: 0.013 ms

### webhook replay check
SELECT 1 FROM payment_webhook_events WHERE provider = 'razorpay' AND event_id = 'evt_x'
Seq Scan on payment_webhook_events (actual time=0.002..0.002 rows=0 loops=1)
  Filter: (((provider)::text = 'razorpay'::text) AND ((event_id)::text = 'evt_x'::text))
  Rows Removed by Filter: 3
Planning Time: 0.053 ms
Execution Time: 0.005 ms
```
