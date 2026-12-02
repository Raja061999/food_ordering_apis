# Phase 5b-2: payments, EXPLAIN (ANALYZE, BUFFERS) on food_verify

Volume: 395 payment intents (live run + 2 benchmark runs), 309778 checkout sagas (5b-1 seed + live).

## intent by saga (consumer, reconciliation, compensation): uq_payment_intents_saga

```
Index Scan using uq_payment_intents_saga on payment_intents (actual time=0.015..0.015 rows=1 loops=1)
  Index Cond: (checkout_saga_id = '01a16db1-988f-74e9-a81f-7ba324f8f0db'::uuid)
  Buffers: shared hit=3
Planning:
  Buffers: shared hit=210
Planning Time: 0.350 ms
Execution Time: 0.040 ms
```

## intent by provider reference (the notification): uq_payment_intents_gateway_ref

```
Index Scan using uq_payment_intents_gateway_ref on payment_intents (actual time=0.022..0.022 rows=1 loops=1)
  Index Cond: (((gateway)::text = 'mock'::text) AND ((gateway_ref)::text = 'mock_pi_326cb3a437e2459ffc4e73c7'::text))
  Buffers: shared hit=3
Planning:
  Buffers: shared hit=211
Planning Time: 0.697 ms
Execution Time: 0.048 ms
```

## late captures to refund (alert / Phase 6 queue): ix_payment_intents_needs_refund (partial)

```
Index Scan using ix_payment_intents_needs_refund on payment_intents (actual time=0.001..0.001 rows=0 loops=1)
  Buffers: shared hit=1
Planning:
  Buffers: shared hit=159
Planning Time: 0.231 ms
Execution Time: 0.046 ms
```

## one live checkout per customer (the INSERT's unique check): uq_checkout_sagas_customer_live (partial)

```
Index Only Scan using uq_checkout_sagas_customer_live on checkout_sagas (actual time=0.024..0.024 rows=0 loops=1)
  Index Cond: (customer_id = '01a16db7-ca6e-7435-afc3-ab43540324c2'::uuid)
  Heap Fetches: 0
  Buffers: shared hit=2
Planning:
  Buffers: shared hit=204
Planning Time: 0.323 ms
Execution Time: 0.042 ms
```

