# Phase 5b-1: orders + checkout, EXPLAIN (ANALYZE, BUFFERS) on seeded volume

Volume: 300,000 orders, 750,120 order lines, 597,000 status-log rows, 308,966 checkout sagas, 826 idempotency keys, 100,011 customers. Customer: the busiest (3 orders).

## my orders, first page (ix_orders_customer_placed)

0.033 ms; Index Scan using ix_orders_customer_placed on orders

```
Limit (actual time=0.009..0.010 rows=3 loops=1)
  Buffers: shared hit=6
  ->  Index Scan using ix_orders_customer_placed on orders (actual time=0.009..0.010 rows=3 loops=1)
        Index Cond: (customer_id = '0199ffe0-516c-7c81-8220-4c2b4d60ae2f'::uuid)
        Buffers: shared hit=6
Planning:
  Buffers: shared hit=1
Planning Time: 0.024 ms
Execution Time: 0.033 ms
```

## my orders, a cursor page (keyset on (placed_at, id))

0.028 ms; Index Scan using ix_orders_customer_placed on orders

```
Limit (actual time=0.008..0.008 rows=1 loops=1)
  Buffers: shared hit=4
  ->  Index Scan using ix_orders_customer_placed on orders (actual time=0.007..0.008 rows=1 loops=1)
        Index Cond: ((customer_id = '0199ffe0-516c-7c81-8220-4c2b4d60ae2f'::uuid) AND (ROW(placed_at, id) < ROW('2026-04-19 01:53:28.325505+00'::timestamp with time zone, '92cd5b6a-901f-468f-bee9-b15d4ea10791'::uuid)))
        Buffers: shared hit=4
Planning:
  Buffers: shared hit=1
Planning Time: 0.030 ms
Execution Time: 0.028 ms
```

## one order + items + timeline (PK + owner, pk_order_items, ix_order_status_log_order)

0.018 ms; Index Scan using pk_orders on orders

```
Index Scan using pk_orders on orders (actual time=0.005..0.005 rows=1 loops=1)
  Index Cond: (id = '92cd5b6a-901f-468f-bee9-b15d4ea10791'::uuid)
  Filter: (customer_id = '0199ffe0-516c-7c81-8220-4c2b4d60ae2f'::uuid)
  Buffers: shared hit=4
Planning:
  Buffers: shared hit=1
Planning Time: 0.018 ms
Execution Time: 0.018 ms
```

## one order + items + timeline (PK + owner, pk_order_items, ix_order_status_log_order)

0.015 ms; Index Scan using pk_order_items on order_items

```
Index Scan using pk_order_items on order_items (actual time=0.003..0.003 rows=2 loops=1)
  Index Cond: (order_id = '92cd5b6a-901f-468f-bee9-b15d4ea10791'::uuid)
  Buffers: shared hit=4
Planning Time: 0.010 ms
Execution Time: 0.015 ms
```

## one order + items + timeline (PK + owner, pk_order_items, ix_order_status_log_order)

0.015 ms; Index Scan using ix_order_status_log_order on order_status_log

```
Incremental Sort (actual time=0.004..0.005 rows=2 loops=1)
  Sort Key: created_at, id
  Presorted Key: created_at
  Full-sort Groups: 1  Sort Method: quicksort  Average Memory: 25kB  Peak Memory: 25kB
  Buffers: shared hit=5
  ->  Index Scan using ix_order_status_log_order on order_status_log (actual time=0.002..0.002 rows=2 loops=1)
        Index Cond: (order_id = '92cd5b6a-901f-468f-bee9-b15d4ea10791'::uuid)
        Buffers: shared hit=5
Planning Time: 0.010 ms
Execution Time: 0.015 ms
```

## OrderPort.has_open_orders (ix_orders_customer_open, partial)

0.009 ms; Index Only Scan using ix_orders_customer_open on orders

```
Result (actual time=0.002..0.002 rows=1 loops=1)
  Buffers: shared hit=2
  InitPlan 1 (returns $0)
    ->  Index Only Scan using ix_orders_customer_open on orders (actual time=0.002..0.002 rows=0 loops=1)
          Index Cond: (customer_id = '0199ffe0-516c-7c81-8220-4c2b4d60ae2f'::uuid)
          Heap Fetches: 0
          Buffers: shared hit=2
Planning:
  Buffers: shared hit=1
Planning Time: 0.033 ms
Execution Time: 0.009 ms
```

## OrderHistory.prior_orders (first-order coupons)

0.020 ms; Index Scan using ix_orders_customer_placed on orders

```
Aggregate (actual time=0.004..0.004 rows=1 loops=1)
  Buffers: shared hit=6
  ->  Index Scan using ix_orders_customer_placed on orders (actual time=0.002..0.003 rows=3 loops=1)
        Index Cond: (customer_id = '0199ffe0-516c-7c81-8220-4c2b4d60ae2f'::uuid)
        Filter: ((status)::text <> ALL ('{CANCELLED,REJECTED}'::text[]))
        Buffers: shared hit=6
Planning:
  Buffers: shared hit=1
Planning Time: 0.025 ms
Execution Time: 0.020 ms
```

## recovery work list (ix_checkout_sagas_live, partial)

0.017 ms; Index Scan using ix_checkout_sagas_live on checkout_sagas

```
Limit (actual time=0.001..0.001 rows=0 loops=1)
  Buffers: shared hit=1
  ->  Index Scan using ix_checkout_sagas_live on checkout_sagas (actual time=0.000..0.001 rows=0 loops=1)
        Index Cond: (updated_at < '2026-10-23 07:26:27.006594+00'::timestamp with time zone)
        Buffers: shared hit=1
Planning:
  Buffers: shared hit=2
Planning Time: 0.019 ms
Execution Time: 0.017 ms
```

## idempotency key by saga: the final answer read (uq_idempotency_keys_resource, 0020)

0.016 ms; Index Scan using uq_idempotency_keys_resource on idempotency_keys

```
Index Scan using uq_idempotency_keys_resource on idempotency_keys (actual time=0.003..0.003 rows=1 loops=1)
  Index Cond: (resource_id = 'f20ee820-9764-4b01-b419-104d72648d64'::uuid)
  Buffers: shared hit=3
Planning Time: 0.009 ms
Execution Time: 0.016 ms
```

## idempotency lookup (uq_idempotency_keys_customer_scope_key)

0.013 ms; Index Scan using uq_idempotency_keys_customer_scope_key on idempotency_keys

```
Index Scan using uq_idempotency_keys_customer_scope_key on idempotency_keys (actual time=0.003..0.003 rows=1 loops=1)
  Index Cond: ((customer_id = '019a039d-e88c-7757-8bc6-709e3efc8a87'::uuid) AND ((scope)::text = 'checkout'::text) AND ((key)::text = 'seed-3dd4a65c-2213-4627-9c13-4d5feb1117cc'::text))
  Buffers: shared hit=3
Planning Time: 0.013 ms
Execution Time: 0.013 ms
```

## FK action of the carts prune on orders (uq_orders_cart)

0.008 ms; Index Only Scan using uq_orders_cart on orders

```
Index Only Scan using uq_orders_cart on orders (actual time=0.001..0.001 rows=0 loops=1)
  Index Cond: (cart_id = '01a15787-ddac-7865-8738-5f924c8e06ba'::uuid)
  Heap Fetches: 0
  Buffers: shared hit=2
Planning:
  Buffers: shared hit=1
Planning Time: 0.009 ms
Execution Time: 0.008 ms
```

## FK action of the carts prune on checkout_sagas (ix_checkout_sagas_cart)

0.015 ms; Index Only Scan using ix_checkout_sagas_cart on checkout_sagas

```
Index Only Scan using ix_checkout_sagas_cart on checkout_sagas (actual time=0.010..0.010 rows=0 loops=1)
  Index Cond: (cart_id = '01a15787-ddac-7865-8738-5f924c8e06ba'::uuid)
  Heap Fetches: 0
  Buffers: shared hit=2
Planning:
  Buffers: shared hit=2
Planning Time: 0.016 ms
Execution Time: 0.015 ms
```

