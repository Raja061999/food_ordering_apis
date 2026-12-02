# Phase 5a-1 EXPLAIN evidence (customers, addresses, carts)

Seeded volume (food_verify, `scripts/seed_bulk.py --preset catalog` then `--preset customers --customers 100000`):
100,001 customers, 200,291 addresses, 55,037 carts (30k customer + 25k guest), 134,909 cart lines; 20 outlets,
15,000 variants. `EXPLAIN (ANALYZE, BUFFERS, COSTS OFF, TIMING OFF)`, PostgreSQL 15. Script: the queries below.

```
=== 1. my addresses (default first, newest first)
                                                QUERY PLAN                                                
 Sort (actual rows=3 loops=1)
   Sort Key: is_default DESC, created_at DESC
   Sort Method: quicksort  Memory: 25kB
   ->  Index Scan using ix_customer_addresses_customer_live on customer_addresses (actual rows=3 loops=1)
         Index Cond: (customer_id = '0199fff3-90ec-7167-8c3c-af6ae1153e91'::uuid)
 Planning Time: 0.110 ms
 Execution Time: 0.056 ms
(11 rows)
=== 2. live count (cap check)
                                                  QUERY PLAN                                                   
 Aggregate (actual rows=1 loops=1)
   ->  Index Only Scan using ix_customer_addresses_customer_live on customer_addresses (actual rows=3 loops=1)
         Index Cond: (customer_id = '0199fff3-90ec-7167-8c3c-af6ae1153e91'::uuid)
         Heap Fetches: 3
 Planning Time: 0.031 ms
 Execution Time: 0.022 ms
(8 rows)
=== 3. promote the newest remaining address
ERROR:  duplicate key value violates unique constraint "uq_customer_addresses_default"
DETAIL:  Key (customer_id)=(0199fff3-90ec-7167-8c3c-af6ae1153e91) already exists.
=== 4. zone lookup for an address point (ST_Covers on the ZONES GiST index)
                                               QUERY PLAN                                               
 Sort (actual rows=1 loops=1)
   Sort Key: z.eta_minutes, z.fee_paise
   Sort Method: quicksort  Memory: 25kB
   InitPlan 1 (returns $0)
     ->  Index Scan using uq_customer_addresses_default on customer_addresses (actual rows=1 loops=1)
           Index Cond: (customer_id = '0199fff3-90ec-7167-8c3c-af6ae1153e91'::uuid)
   ->  Nested Loop (actual rows=1 loops=1)
         Join Filter: (z.outlet_id = o.id)
         Rows Removed by Join Filter: 8
         ->  Index Scan using ix_delivery_zones_area_active on delivery_zones z (actual rows=1 loops=1)
               Index Cond: (area && $0)
               Filter: st_covers(area, $0)
         ->  Seq Scan on outlets o (actual rows=9 loops=1)
               Filter: ((deleted_at IS NULL) AND ((status)::text = 'ACTIVE'::text))
   Buffers: shared hit=222 read=9 dirtied=2
   I/O Timings: shared read=2.220
 Planning Time: 10.457 ms
 Execution Time: 0.216 ms
(24 rows)
=== 5. my cart
                                 QUERY PLAN                                 
 Index Scan using uq_carts_active_customer on carts (actual rows=1 loops=1)
   Index Cond: (customer_id = '019b221e-974c-7cd0-8083-1b85fb6f7725'::uuid)
 Planning Time: 0.030 ms
 Execution Time: 0.019 ms
(7 rows)
=== 6. guest cart by token hash
                                             QUERY PLAN                                              
 Index Scan using uq_carts_guest_token_hash on carts (actual rows=1 loops=1)
   Index Cond: ((guest_token_hash)::text = 'seed000000000778e07413354875be01a996dc560274708e'::text)
 Planning Time: 0.013 ms
 Execution Time: 0.049 ms
(7 rows)
=== 7. cart lines + availability (one statement for any number of lines)
                                                          QUERY PLAN                                                           
 Sort (actual rows=5 loops=1)
   Sort Key: ci.created_at, ci.variant_id
   Sort Method: quicksort  Memory: 25kB
   ->  Nested Loop Left Join (actual rows=5 loops=1)
         ->  Nested Loop (actual rows=5 loops=1)
               ->  Nested Loop (actual rows=5 loops=1)
                     ->  Nested Loop (actual rows=5 loops=1)
                           ->  Index Scan using pk_cart_items on cart_items ci (actual rows=5 loops=1)
                                 Index Cond: (cart_id = '01a15787-ddac-7fff-8f9f-27e94ca514b9'::uuid)
                           ->  Index Scan using pk_product_variants on product_variants pv (actual rows=1 loops=5)
                                 Index Cond: (id = ci.variant_id)
                     ->  Index Scan using pk_products on products p (actual rows=1 loops=5)
                           Index Cond: (id = pv.product_id)
               ->  Index Scan using pk_categories on categories c (actual rows=1 loops=5)
                     Index Cond: (id = p.category_id)
         ->  Index Scan using uq_outlet_variant_overrides_outlet_variant on outlet_variant_overrides o (actual rows=0 loops=5)
               Index Cond: ((outlet_id = '01a15787-dac7-7622-93ea-02945137cbc0'::uuid) AND (variant_id = ci.variant_id))
 Planning Time: 1.364 ms
 Execution Time: 0.640 ms
(31 rows)
=== 8. atomic add (upsert on the PK)
                                                QUERY PLAN                                                
 Insert on cart_items (actual rows=1 loops=1)
   Conflict Resolution: UPDATE
   Conflict Arbiter Indexes: pk_cart_items
   Tuples Inserted: 0
   Conflicting Tuples: 1
   ->  Subquery Scan on "*SELECT*" (actual rows=1 loops=1)
         ->  Limit (actual rows=1 loops=1)
               ->  Index Only Scan using pk_cart_items on cart_items cart_items_1 (actual rows=1 loops=1)
                     Index Cond: (cart_id = '01a15787-ddac-7fff-8f9f-27e94ca514b9'::uuid)
                     Heap Fetches: 1
 Planning Time: 0.043 ms
 Execution Time: 0.089 ms
(18 rows)
                                                              QUERY PLAN                                                               
 Update on customer_addresses (actual rows=0 loops=1)
   Buffers: shared hit=26
   InitPlan 1 (returns $0)
     ->  Limit (actual rows=1 loops=1)
           Buffers: shared hit=4
           ->  Index Scan using ix_customer_addresses_customer_live on customer_addresses customer_addresses_1 (actual rows=1 loops=1)
                 Index Cond: (customer_id = '0199fff3-90ec-7167-8c3c-af6ae1153e91'::uuid)
                 Buffers: shared hit=4
   ->  Index Scan using pk_customer_addresses on customer_addresses (actual rows=1 loops=1)
         Index Cond: (id = $0)
         Buffers: shared hit=10
 Planning:
   Buffers: shared hit=26
 Planning Time: 0.085 ms
 Execution Time: 0.077 ms
(15 rows)
```
