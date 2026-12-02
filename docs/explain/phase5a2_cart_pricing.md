# Phase 5a-2: priced cart, EXPLAIN (ANALYZE, BUFFERS) on seeded volume

Volume: 100,008 customers, 200,292 addresses, 55,042 carts, 134,944 cart lines, 15,001 variants, 105 categories, 15,001 overrides, 503 coupons, 200,000 redemptions, 525 holidays.

Cart: the biggest seeded cart with a coupon and a default address (8 lines).
Statements sent by `CartPricingLoader`: **4**.

## (1) cart + ordered items + coupon row + DB clock

0.035 ms; Index Scan using pk_cart_items on cart_items; Index Scan using pk_coupons on coupons; Index Scan using uq_carts_active_customer on carts

```
Nested Loop Left Join (actual time=0.018..0.019 rows=1 loops=1)
  Buffers: shared hit=12
  ->  Index Scan using uq_carts_active_customer on carts (actual time=0.003..0.004 rows=1 loops=1)
        Index Cond: (customer_id = '019a013a-c86c-7ad6-8791-d91ad2f76e69'::uuid)
        Buffers: shared hit=5
  ->  Index Scan using pk_coupons on coupons (actual time=0.001..0.001 rows=1 loops=1)
        Index Cond: (id = carts.applied_coupon_id)
        Buffers: shared hit=3
  SubPlan 1
    ->  Aggregate (actual time=0.012..0.012 rows=1 loops=1)
          Buffers: shared hit=4
          ->  Index Scan using pk_cart_items on cart_items (actual time=0.003..0.003 rows=8 loops=1)
                Index Cond: (cart_id = carts.id)
                Buffers: shared hit=4
Planning:
  Buffers: shared hit=6
Planning Time: 0.073 ms
Execution Time: 0.035 ms
```

## (2) prices / availability / tax class / combo components / category ancestry of ALL lines

0.297 ms; Index Scan using pk_categories on categories; Index Scan using pk_product_variants on product_variants; Index Scan using pk_products on products; Index Scan using uq_outlet_variant_overrides_outlet_variant on outlet_variant_overrides; Seq Scan on categories

```
CTE Scan on v (actual time=0.214..0.225 rows=8 loops=1)
  Buffers: shared hit=86
  CTE v
    ->  Nested Loop Left Join (actual time=0.032..0.093 rows=8 loops=1)
          Buffers: shared hit=80
          ->  Nested Loop (actual time=0.017..0.067 rows=8 loops=1)
                Buffers: shared hit=64
                ->  Nested Loop (actual time=0.013..0.055 rows=8 loops=1)
                      Buffers: shared hit=48
                      ->  Index Scan using pk_product_variants on product_variants pv (actual time=0.005..0.021 rows=8 loops=1)
                            Index Cond: (id = ANY ('{01a15787-dacf-752e-a187-7887d26ef697,01a15787-daec-774a-a5fa-699b259116f1,01a15787-dafc-721f-8358-56a1add4b9d5,01a15787-db04-7192-a47f-07c5032438f0,01a15787-db06-765a-b3a8-8c658a044d1f,01a15787-db07-7519-8d22-96eb6ec794a8,01a15787-db08-71aa-965f-d83ac96fcd03,01a15787-db0b-74b5-93f6-d7eafc471620}'::uuid[]))
                            Buffers: shared hit=24
                      ->  Index Scan using pk_products on products p (actual time=0.003..0.003 rows=1 loops=8)
                            Index Cond: (id = pv.product_id)
                            Buffers: shared hit=24
                ->  Index Scan using pk_categories on categories c (actual time=0.001..0.001 rows=1 loops=8)
                      Index Cond: (id = p.category_id)
                      Buffers: shared hit=16
          ->  Index Scan using uq_outlet_variant_overrides_outlet_variant on outlet_variant_overrides o (actual time=0.003..0.003 rows=0 loops=8)
                Index Cond: ((outlet_id = '01a15787-dac8-7753-8923-ef23b88628b6'::uuid) AND (variant_id = pv.id))
                Buffers: shared hit=16
          SubPlan 1
            ->  Nested Loop Left Join (never executed)
                  Filter: ((NOT cv.is_active) OR (co.is_available IS FALSE) OR ((cp.status)::text <> 'PUBLISHED'::text) OR (cp.deleted_at IS NOT NULL))
                  ->  Nested Loop (never executed)
                        ->  Nested Loop (never executed)
                              ->  Bitmap Heap Scan on combo_items ci (never executed)
                                    Recheck Cond: (combo_product_id = p.id)
                                    ->  Bitmap Index Scan on pk_combo_items (never executed)
                                          Index Cond: (combo_product_id = p.id)
                              ->  Index Scan using pk_product_variants on product_variants cv (never executed)
                                    Index Cond: (id = ci.variant_id)
                        ->  Index Scan using pk_products on products cp (never executed)
                              Index Cond: (id = cv.product_id)
                  ->  Index Scan using uq_outlet_variant_overrides_outlet_variant on outlet_variant_overrides co (never executed)
                        Index Cond: ((outlet_id = '01a15787-dac8-7753-8923-ef23b88628b6'::uuid) AND (variant_id = cv.id))
  CTE up
    ->  Recursive Union (actual time=0.078..0.163 rows=21 loops=1)
          Buffers: shared hit=76
          ->  Hash Semi Join (actual time=0.077..0.122 rows=7 loops=1)
                Hash Cond: (c_1.id = v_1.category_id)
                Buffers: shared hit=72
                ->  Seq Scan on categories c_1 (actual time=0.003..0.023 rows=105 loops=1)
                      Buffers: shared hit=2
                ->  Hash (actual time=0.067..0.067 rows=8 loops=1)
                      Buckets: 1024  Batches: 1  Memory Usage: 9kB
                      Buffers: shared hit=70
                      ->  CTE Scan on v v_1 (actual time=0.001..0.065 rows=8 loops=1)
                            Buffers: shared hit=70
          ->  Hash Join (actual time=0.006..0.012 rows=5 loops=3)
                Hash Cond: (p_1.id = up.parent_id)
                Buffers: shared hit=4
                ->  Seq Scan on categories p_1 (actual time=0.001..0.005 rows=105 loops=2)
                      Buffers: shared hit=4
                ->  Hash (actual time=0.002..0.002 rows=5 loops=3)
                      Buckets: 1024  Batches: 1  Memory Usage: 9kB
                      ->  WorkTable Scan on up (actual time=0.001..0.001 rows=7 loops=3)
                            Filter: (d < 32)
  SubPlan 5
    ->  Aggregate (actual time=0.023..0.023 rows=1 loops=8)
          Buffers: shared hit=76
          ->  CTE Scan on up up_1 (actual time=0.017..0.022 rows=3 loops=8)
                Filter: (leaf = v.category_id)
                Rows Removed by Filter: 18
                Buffers: shared hit=76
Planning:
  Buffers: shared hit=92
Planning Time: 0.502 ms
Execution Time: 0.297 ms
```

## (3) outlet + windows + holidays + default address + covering zone (ST_Covers)

0.083 ms; Index Only Scan using uq_outlet_holidays_day on outlet_holidays; Index Scan using ix_delivery_zones_area_active on delivery_zones; Index Scan using uq_customer_addresses_default on customer_addresses; Seq Scan on outlet_timings; Seq Scan on outlets

```
Nested Loop Left Join (actual time=0.057..0.058 rows=1 loops=1)
  Buffers: shared hit=12
  ->  Nested Loop Left Join (actual time=0.014..0.015 rows=1 loops=1)
        Buffers: shared hit=5
        ->  Seq Scan on outlets o (actual time=0.005..0.006 rows=1 loops=1)
              Filter: (id = '01a15787-dac8-7753-8923-ef23b88628b6'::uuid)
              Rows Removed by Filter: 20
              Buffers: shared hit=1
        ->  Limit (actual time=0.007..0.007 rows=1 loops=1)
              Buffers: shared hit=4
              ->  Index Scan using uq_customer_addresses_default on customer_addresses ca (actual time=0.007..0.007 rows=1 loops=1)
                    Index Cond: (customer_id = '019a013a-c86c-7ad6-8791-d91ad2f76e69'::uuid)
                    Buffers: shared hit=4
  ->  Limit (actual time=0.011..0.011 rows=0 loops=1)
        Buffers: shared hit=1
        ->  Sort (actual time=0.011..0.011 rows=0 loops=1)
              Sort Key: z.eta_minutes, z.fee_paise, z.id
              Sort Method: quicksort  Memory: 25kB
              Buffers: shared hit=1
              ->  Index Scan using ix_delivery_zones_area_active on delivery_zones z (actual time=0.008..0.008 rows=0 loops=1)
                    Index Cond: (area && ca.location)
                    Filter: ((outlet_id = o.id) AND st_covers(area, ca.location))
                    Buffers: shared hit=1
  SubPlan 1
    ->  Aggregate (actual time=0.022..0.022 rows=1 loops=1)
          Buffers: shared hit=4
          ->  Seq Scan on outlet_timings t (actual time=0.008..0.013 rows=14 loops=1)
                Filter: (outlet_id = o.id)
                Rows Removed by Filter: 280
                Buffers: shared hit=4
  SubPlan 2
    ->  Aggregate (actual time=0.007..0.007 rows=1 loops=1)
          Buffers: shared hit=2
          ->  Index Only Scan using uq_outlet_holidays_day on outlet_holidays h (actual time=0.004..0.004 rows=0 loops=1)
                Index Cond: ((outlet_id = o.id) AND (day >= (((now() AT TIME ZONE o.timezone))::date - 1)) AND (day <= ((now() AT TIME ZONE o.timezone))::date))
                Heap Fetches: 0
                Buffers: shared hit=2
Planning Time: 0.131 ms
Execution Time: 0.083 ms
```

## (4) coupon scopes + allowlist + per-user uses across linked identities

0.046 ms; Bitmap Index Scan on uq_coupon_scopes_target; Index Only Scan using pk_coupon_customers on coupon_customers; Index Scan using ix_coupon_redemptions_customer_active on coupon_redemptions; Index Scan using pk_customers on customers

```
Result (actual time=0.026..0.026 rows=1 loops=1)
  Buffers: shared hit=16
  InitPlan 1 (returns $0)
    ->  Aggregate (actual time=0.011..0.012 rows=1 loops=1)
          Buffers: shared hit=3
          ->  Bitmap Heap Scan on coupon_scopes s (actual time=0.005..0.006 rows=4 loops=1)
                Recheck Cond: (coupon_id = '14df4387-b0c7-4d82-bc78-b3f8ea60bd20'::uuid)
                Heap Blocks: exact=1
                Buffers: shared hit=3
                ->  Bitmap Index Scan on uq_coupon_scopes_target (actual time=0.003..0.003 rows=4 loops=1)
                      Index Cond: (coupon_id = '14df4387-b0c7-4d82-bc78-b3f8ea60bd20'::uuid)
                      Buffers: shared hit=2
  InitPlan 2 (returns $1)
    ->  Index Only Scan using pk_coupon_customers on coupon_customers cc (actual time=0.002..0.002 rows=0 loops=1)
          Index Cond: ((coupon_id = '14df4387-b0c7-4d82-bc78-b3f8ea60bd20'::uuid) AND (customer_id = '019a013a-c86c-7ad6-8791-d91ad2f76e69'::uuid))
          Heap Fetches: 0
          Buffers: shared hit=2
  InitPlan 4 (returns $3)
    ->  Aggregate (actual time=0.009..0.009 rows=1 loops=1)
          Buffers: shared hit=7
          InitPlan 3 (returns $2)
            ->  Index Scan using pk_customers on customers (actual time=0.003..0.004 rows=1 loops=1)
                  Index Cond: (id = '019a013a-c86c-7ad6-8791-d91ad2f76e69'::uuid)
                  Buffers: shared hit=4
          ->  Index Scan using ix_coupon_redemptions_customer_active on coupon_redemptions r (actual time=0.009..0.009 rows=0 loops=1)
                Index Cond: ((coupon_id = '14df4387-b0c7-4d82-bc78-b3f8ea60bd20'::uuid) AND (customer_id = ANY (array_prepend('019a013a-c86c-7ad6-8791-d91ad2f76e69'::uuid, COALESCE($2, '{}'::uuid[])))))
                Filter: (((state)::text = 'REDEEMED'::text) OR (expires_at > now()))
                Buffers: shared hit=7
  InitPlan 5 (returns $4)
    ->  Index Scan using pk_customers on customers customers_1 (actual time=0.001..0.001 rows=1 loops=1)
          Index Cond: (id = '019a013a-c86c-7ad6-8791-d91ad2f76e69'::uuid)
          Buffers: shared hit=4
Planning:
  Buffers: shared hit=2
Planning Time: 0.137 ms
Execution Time: 0.046 ms
```

