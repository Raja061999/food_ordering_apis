# Indexes

> **Status:** skeleton. Filled in during Phase 12 (evidence), with entries added by every phase that creates an index.

Every index gets one entry. The EXPLAIN evidence is captured on the bulk dataset (`scripts/seed_bulk.py`).

| Table | Columns | Type | Query it serves | Before (EXPLAIN ANALYZE, BUFFERS) | After |
|---|---|---|---|---|---|
| customers | phone | unique partial `WHERE deleted_at IS NULL` | login / registration by phone | Phase 12 | |
| customers | email | unique partial `WHERE email IS NOT NULL AND deleted_at IS NULL` | login by email | Phase 12 | |
| admin_users | email | unique partial `WHERE deleted_at IS NULL` | admin login | Phase 12 | |
| auth_sessions | id (= JWT sid) | PK | **admin guard on every request** (JOIN admin_users PK); revoke one session | Phase 12 | |
| auth_sessions | (audience, subject_id) | partial `WHERE revoked_at IS NULL` | my sessions list; revoke-all (password change, force logout, deactivate) | Phase 12 | |
| refresh_tokens | token_hash | unique | refresh lookup + atomic claim `UPDATE ... WHERE token_hash = :h AND used_at IS NULL` | Phase 12 | |
| refresh_tokens | session_id | b-tree (FK) | cascade delete; tokens of a session | Phase 12 | |
| refresh_tokens | replaced_by | partial `WHERE replaced_by IS NOT NULL` (FK) | ON DELETE SET NULL of the self-reference | Phase 12 | |
| otp_codes | (destination_hash, purpose, created_at DESC) | partial `WHERE consumed_at IS NULL` | latest active code (`destination_hash IN (one per pepper key)`) | Phase 12 | |
| role_permissions | (role_id, permission_code) | PK | permissions of a role (permission load, role detail) | Phase 12 | |
| role_permissions | permission_code | b-tree (FK) | which roles grant X | Phase 12 | |
| roles | name | unique | role by name (seed upsert, create conflicts) | Phase 12 | |
| user_roles | (admin_user_id, role_id, outlet_id) | unique NULLS NOT DISTINCT | no duplicate grant; leading column = permission load / user's roles | Phase 12 | |
| user_roles | role_id | b-tree (FK) | role holders: delete guard, last-SUPER_ADMIN count, `GET /users?role_id=` EXISTS | Phase 12 | |
| user_permission_overrides | (admin_user_id, permission_code, outlet_id) | unique NULLS NOT DISTINCT | one override per scope; leading column = permission load | Phase 12 | |
| user_permission_overrides | permission_code | b-tree (FK) | FK maintenance | Phase 12 | |
| audit_logs | created_at | BRIN | time-range scans of an append-only table | Phase 12 | |
| audit_logs | (entity_type, entity_id, created_at DESC) | b-tree | history of one entity | Phase 12 | |
| audit_logs | (actor_id, created_at DESC) | b-tree | what one admin did | Phase 12 | |

## Phase 3a: outlets and catalog (migrations 0008-0010)

Measured on 5,000 products / 15,000 variants / 15,000 overrides / 20 outlets (`scripts/seed_bulk.py --preset catalog`);
plans in [`docs/explain/phase3a_catalog.md`](explain/phase3a_catalog.md), regenerate with `scripts/explain_catalog.py`.

| Table | Columns | Type | Query it serves | Before | After |
|---|---|---|---|---|---|
| products | (name, id) | b-tree partial `WHERE status='PUBLISHED' AND deleted_at IS NULL` | customer list sorted by name + keyset `(name, id) > (:k, :id)` | **31.6 ms**, Seq Scan + sort | **0.21 ms**, Index Scan, stops after 21 rows |
| products | name `gin_trgm_ops` | GIN partial (same predicate) | search: `name ILIKE '%q%' OR name % q` (BitmapOr) | **7.0 ms**, Seq Scan evaluating `%` per row | **1.15 ms**, Bitmap Index Scan |
| product_variants | product_id INCLUDE (price_paise, is_active) | b-tree covering | LATERAL effective price per product; page variants batch (`product_id IN (...)`); FK | **0.69 ms**, Seq Scan | **0.07 ms**, Index Scan |
| delivery_zones | area | GiST partial `WHERE is_active` | serviceability: `ST_Covers(area, point)` | **0.64 ms**, Seq Scan (5,020 zones) | **0.08 ms**, Index Scan |
| products | (published_at DESC, id DESC) | b-tree partial (visible) | list sort=newest + keyset | | 0.09 ms first page |
| products | category_id | b-tree partial `WHERE deleted_at IS NULL` | category filter (subtree `IN (CTE)`), category "is it empty?", FK | | |
| products | slug | unique partial `WHERE deleted_at IS NULL` | product detail by slug | | |
| products | allergens / tags | GIN | array filters (`@>`, `&&`), Phase 11 facets | | |
| product_variants | sku | unique | SKU lookup (POS, imports) | | |
| outlet_variant_overrides | (outlet_id, variant_id) | unique | one override per pair; the effective-price LEFT JOIN probe (every list/detail) | | |
| outlet_variant_overrides | variant_id | b-tree (FK) | cascade from variants | | |
| combo_items | (combo_product_id, variant_id) / variant_id | PK / b-tree (FK) | components of a combo; "is this variant in a combo?" (RESTRICT) | | |
| categories | (parent_id, sort_order) | b-tree | children of a node: recursive CTEs (subtree, tree), emptiness check, FK | | |
| categories | slug | unique | category by slug | | |
| outlets | location | GiST partial `WHERE status='ACTIVE' AND deleted_at IS NULL` | nearby: `ST_DWithin` prune + KNN `ORDER BY location <-> point` | | |
| outlets | code | unique partial `WHERE deleted_at IS NULL` | outlet by code | | |
| outlet_timings / outlet_holidays | (outlet_id, weekday, opens_at) / (outlet_id, day) | unique | schedule of an outlet; "holiday today?"; FK | | |
| delivery_zones | outlet_id | b-tree (FK) | zones of an outlet | | |

Planner findings (both fixed and covered):
1. **Partial-index predicates must be SQL literals, not bind parameters.** asyncpg reuses prepared statements and
   Postgres may switch them to a GENERIC plan, where `status = $1` cannot prove `WHERE status = 'PUBLISHED'`, so
   every partial index silently stops matching (observed: search seq-scanned even with `enable_seqscan=off`, choosing
   `uq_products_slug` whose predicate needs no parameter). Read queries now render these predicates with
   `literal_column` (`modules/catalog/read_repository.py`, `modules/outlets/repository.py`); test
   `test_partial_index_predicates_are_literals`.
2. **pg_trgm prices `%` at COST 1**, so at 5k rows the planner preferred a Seq Scan (~8 ms) over the GIN BitmapOr
   (~0.25 ms). Migration `0010` sets `similarity_op` / `similarity` to COST 20 (10 was enough to flip the plan). Not
   preserved by `pg_dump` (extension member): re-apply after a restore (FAILURE_MODES.md).
3. Zone containment used `is_active IS true`, which does not imply the partial predicate `is_active`; now a plain
   boolean column reference.
Price sorts (`price_asc` / `price_desc`) order by the per-outlet LATERAL minimum, which no index can serve: they
sort the visible set (measured: 25.9 ms for the first page on a cache miss, vs 0.09 ms for `newest`, which walks `ix_products_visible_newest`). Accepted: cached, and Phase 11 search moves facets/sorts
to OpenSearch.

## Phase 3b-1: uploads (migration 0011)

| Table | Columns | Type | Query it serves | Before | After |
|---|---|---|---|---|---|
| file_uploads | (bucket, object_key) | unique | one row per S3 object | | |
| file_uploads | (owner_audience, owner_id, created_at) | b-tree | "my uploads", newest first | | |
| file_uploads | created_at | partial `WHERE state = 'INITIATED'` | cleanup: stale unfinished uploads (`FOR UPDATE SKIP LOCKED`); stays tiny because finished uploads leave it | | |

## Phase 3b-2: outbox + post-processing (migration 0012)

| Table | Columns | Type | Query it serves | Before | After |
|---|---|---|---|---|---|
| outbox_events | seq | b-tree partial `WHERE published_at IS NULL` | publisher scan oldest-first; backlog count + oldest age (every 2 s) | | |
| outbox_events | (aggregate_id, seq) | b-tree partial `WHERE published_at IS NULL` | "is this row the oldest unpublished event of its aggregate?" (per-aggregate ordering) | | |
| outbox_events | seq | unique (identity) | publish order assigned by the database | | |
| processed_events | (consumer, event_id) | PK | consumer dedupe check + insert in the side-effect transaction | | |
| file_uploads | processing_started_at | partial `WHERE state = 'PROCESSING'` (CONCURRENTLY) | reaper: uploads stuck in PROCESSING | | |
Published rows (almost all) are outside both partial indexes, so the publisher's cost does not grow with history.

## Phase 3c-1: coupons (migration 0013)

| Table | Columns | Type | Query it serves | Before | After |
|---|---|---|---|---|---|
| coupons | lower(code) | unique partial `WHERE deleted_at IS NULL` | validate pipeline statement 4 (codes, case-insensitive, one probe per code); admin code-taken check; a deleted coupon frees its code | | |
| coupons | (outlet_id, priority) | partial `WHERE status = 'ACTIVE' AND deleted_at IS NULL` | coupons available at outlet X (`outlet_id = X OR NULL`), highest priority first; tiny: drafts / inactive / deleted are outside it | | |
| coupons | id | PK | `SELECT ... FOR UPDATE` row lock: the single serialization point of reserve / redeem / release | | |
| coupon_scopes | (coupon_id, scope_type, target_id) | unique | scopes aggregated into the coupon fetch (correlated subquery per hit); no duplicate scope rows | | |
| coupon_customers | (coupon_id, customer_id) | PK | validate statement 5: is this customer allowlisted (EXISTS per matched coupon) | | |
| coupon_customers | customer_id | b-tree | "my coupons" (targeted offers of one customer); FK cascade | | |
| coupon_redemptions | (coupon_id, idempotency_key) | unique | idempotent reserve: replay lookup before and after the lock; refuses duplicates | | |
| coupon_redemptions | (coupon_id, expires_at) | partial `WHERE state = 'RESERVED'` | lazy release of expired holds under the coupon lock; expiry sweep script. Redeemed / released history is outside it | | |
| coupon_redemptions | (coupon_id, customer_id) | partial `WHERE state IN ('RESERVED', 'REDEEMED')` | per-user limit (validate statement 5; reserve under the lock) | | |
| coupon_redemptions | redeemed_at | partial `WHERE state = 'REDEEMED'` | usage report by day / top coupons over a period | | |

Validate is a fixed pipeline of **5 statements** on every outcome (blocking test
`test_validate_runs_identical_query_count_for_every_outcome`): outlet + `now()`, priced lines, category ancestry
(recursive CTE), coupon fetch (rows + aggregated scopes + counters), customer usage (`unnest(ids)` with the nil UUID
when no code matched). The usage counters live on the coupon row, so the limit check needs no `COUNT(*)`.

## Phase 3c-2: feature flags (migration 0014) and migration_undo_log (0013)

| Table | Columns | Type | Query it serves | Before | After |
|---|---|---|---|---|---|
| feature_flags | key | unique | admin lookups by key; one row per flag | | |
| feature_flags | id | PK | | | |
| flag_changes | id | PK | | | |
| migration_undo_log | id | PK | | | |

**No other index, deliberately.** `feature_flags` holds one row per REGISTERED flag (a handful) and is read WHOLE by
each process's snapshot load; `flag_changes` grows by a few rows per day and is read per flag (latest 20 / latest 1
for revert): a sequential scan of a tiny table is cheaper than maintaining an index. Revisit if history grows past
~10^5 rows (add `(flag_key, created_at DESC)`). `migration_undo_log` has one row per data-migration step, is read only
by downgrades, and is excluded from partitioning and retention.

## Phase 4a: messaging bookkeeping (migration 0015)

| Table | Columns | Type | Query it serves | Before | After |
|---|---|---|---|---|---|
| consumer_offsets_by_aggregate | (consumer, aggregate_type, aggregate_id) | PK | the atomic high-water `INSERT ... ON CONFLICT DO UPDATE ... WHERE stored < new RETURNING` | | |
| dead_letters | (dlq_topic, kafka_partition, kafka_offset) | unique | idempotent ledger upsert by the tracker AND the replay script; replay status lookups | | |
| dead_letters | (dlq_topic, arrived_at) | partial `WHERE status = 'ARRIVED'` | DLQ depth gauge (count per topic) + replay selection; resolved rows leave it | | |
| dlq_replays | id | PK | one row per run (tiny) | | |

Columns added: `outbox_events.aggregate_version` (nullable, no index: read with the row), `file_uploads.event_version`
(NOT NULL DEFAULT 0: metadata-only on PostgreSQL >= 11). The three tables are pruned by the 4b retention job, with the
invariant `DEDUPE_RETENTION_DAYS >= max(topic retention, DLQ replay window)`.

## Phase 4b: scheduler + retention (migration 0016)

| Table | Columns | Type | Query it serves | Before | After |
|---|---|---|---|---|---|
| scheduler_runs | (job_name, scheduled_for) | unique | THE run fence (`INSERT ... ON CONFLICT DO NOTHING`); previous slot of a job; consecutive-failure streak (newest first) | | |
| scheduler_runs | epoch | partial `WHERE status = 'RUNNING'` | takeover: mark earlier-epoch RUNNING rows ABANDONED (only in-flight rows are in it) | | |
| scheduler_leader | name | PK | epoch bump on acquisition; `epoch_is_current` before every batch | | |

**No index was added for retention.** Each prune batch uses an access path that already exists (plans asserted in
`tests/integration/test_retention.py::test_batch_statements_never_seq_scan_the_table`):

| Table | Batch access path | Why not an index on the time column |
|---|---|---|
| outbox_events | PK range (UUIDv7) `id > :after AND id < uuid7_floor(cutoff + 1 h)`, filter `published_at < cutoff` | an index on `published_at` = one more index write per publish (HOT is already 0 %: the partial indexes reference `published_at`, measured) |
| processed_events | PK `(consumer, event_id)` range per consumer (loose index scan lists consumers), filter `processed_at < cutoff` | insert-heavy; event_id is UUIDv7 |
| consumer_offsets_by_aggregate | TID range scan, 64 pages per batch, filter `updated_at < cutoff` | `updated_at` changes on every high-water upsert: an index on it would make each upsert non-HOT |
| dead_letters, dlq_replays, scheduler_runs, otp_codes, action_tokens, auth_sessions | PK range (UUIDv7) | small / time-ordered ids |
| refresh_tokens | `ix_refresh_tokens_session_id` (existing FK index) for the tokens of a chunk of dead sessions | |

Deletes use `= ANY(ARRAY(subquery))`: `id IN (subquery)` planned a hash semi-join over a SEQ SCAN of the whole outbox
(measured on 1M rows: 46 ms -> 4.5-6 ms per 5k batch, PK index scan on both sides). Autovacuum per table: ADR 0017.

## Phase 5a-1: customers, addresses, carts (migration 0017)
EXPLAIN on seeded volume (100k customers, 200k addresses, 55k carts, 135k lines): `docs/explain/phase5a1_customers_cart.md`.

| Table | Columns | Type | Query it serves | Plan / time (seeded) |
|---|---|---|---|---|
| customer_addresses | (customer_id, created_at DESC) | partial `WHERE deleted_at IS NULL` | my addresses (default first, newest first); live count for the cap; "promote the newest remaining" | Index Scan + 3-row sort 0.056 ms; count Index Only Scan 0.022 ms; promote = this index + PK, 0.077 ms |
| customer_addresses | (customer_id) | UNIQUE partial `WHERE is_default AND deleted_at IS NULL` | RULE: one default per customer (checked row by row: default changes are 2 statements); also "my default address" | used by the zone lookup's InitPlan |
| customer_identity_tombstones | identifier_hash | btree | 5b: "was this phone / email used by a deleted account?" (hashes under every key) | (5b) |
| carts | (customer_id) | UNIQUE partial `WHERE status = 'ACTIVE' AND customer_id IS NOT NULL` | "my cart" on every customer cart request; one ACTIVE cart per customer; the race-free create (`ON CONFLICT DO NOTHING`) | Index Scan 0.019 ms |
| carts | (guest_token_hash) | UNIQUE partial `WHERE guest_token_hash IS NOT NULL` | guest lookup on every guest request and the merge (also for MERGED rows: replay) | Index Scan 0.049 ms |
| carts | (merged_into_cart_id) | partial `WHERE merged_into_cart_id IS NOT NULL` | FK `ON DELETE SET NULL` when a merge target cart is deleted / pruned (only MERGED rows) | tiny |
| cart_items | (cart_id, variant_id) | PK | the atomic add's conflict arbiter; lines of a cart (PK range) | upsert: `Conflict Arbiter Indexes: pk_cart_items`, 0.089 ms; lines view (5 lines, 5 joins) 0.640 ms, all index scans |

**Deliberately NOT indexed:**
* `customer_addresses.location`: no GiST. A zone lookup probes the ZONES' GiST index (`ix_delivery_zones_area_active`)
  with ONE point; the address side is a PK / default lookup (plan: InitPlan on `uq_customer_addresses_default`, then
  `Index Scan using ix_delivery_zones_area_active ... Index Cond: (area && $0)`, 0.216 ms).
* `carts.expires_at`: it slides on every cart change; an index would make each change a non-HOT update. The
  `retention.carts` prune walks the heap by TID range instead (ADR 0017's pattern).
* `carts.customer_id` for non-ACTIVE rows, `carts.applied_coupon_id`, `cart_items.variant_id`: the FK targets
  (customers, coupons, variants) are only ever SOFT-deleted, so no FK action scans these columns.

## Phase 5a-2: priced cart (no migration, no new index)
EXPLAIN (ANALYZE, BUFFERS) of the 4 statements `CartPricingLoader` sends, captured from the REAL loader
(`scripts/explain_cart_pricing.py`) on seeded volume (100k customers, 200k addresses, 55k carts, 135k lines, 15k
variants + 15k overrides, 503 coupons with 999 scopes, 200k redemptions, 294 windows, 525 holidays: `seed_bulk.py
--preset pricing`): `docs/explain/phase5a2_cart_pricing.md`. The query COUNT (fixed for 1 and 30 lines, 9 paths) is
tested in `tests/integration/test_cart_pricing_queries.py`; this section is about each statement's plan.

| Statement | Indexes used | Time (seeded) |
|---|---|---|
| (1) cart + items + coupon + DB clock | `uq_carts_active_customer` (or `uq_carts_guest_token_hash`), `pk_cart_items` range, `pk_coupons` | 0.035 ms |
| (2) all lines: price, availability, tax class, combo components, ancestry | `pk_product_variants` (`= ANY`), `pk_products`, `pk_categories`, `uq_outlet_variant_overrides_outlet_variant`; combos: `pk_combo_items` (not executed for non-combos) | 0.297 ms (8 lines) |
| (3) outlet + windows + holidays + address + zone | `uq_customer_addresses_default` (or PK + owner for `address_id`), `ix_delivery_zones_area_active` (`area && location`, then `ST_Covers`), `uq_outlet_holidays_day` (Index Only, local yesterday..today) | 0.083 ms |
| (4) coupon scopes + allowlist + usage (linked ids) | `uq_coupon_scopes_target`, `pk_coupon_customers` (Index Only), `ix_coupon_redemptions_customer_active` (`customer_id = ANY(self + linked)`), `pk_customers` | 0.046 ms on 200k redemptions |

**Sequential scans in the plans, and why they are fine:**
* `outlets` (21 rows) and `outlet_timings` (294 rows): the planner reads a page or two instead of the PK /
  `uq_outlet_timings_window` (outlet_id leading), which it switches to as the tables grow.
* `categories` (105 rows) in the recursive ancestry walk: a hash join over the whole (small) tree. The walk is
  bounded at depth 32 and starts only from the cart's categories.
* **No new index in 5a-2:** every lookup reuses a 3a / 3c / 5a-1 index. Pricing adds statements, not access paths.

## Phase 5b-1: orders, checkout sagas, idempotency keys (migration 0019)
EXPLAIN (ANALYZE, BUFFERS) of the statements the REAL code sends (`scripts/explain_orders.py`) on seeded volume
(300,000 orders, 750,120 lines, 597,000 status-log rows, 308,966 sagas, 826 live idempotency keys, 100k customers:
`seed_bulk.py --preset orders`): `docs/explain/phase5b_orders_checkout.md`. All new tables: plain CREATE INDEX.

| Table | Columns | Type | Query it serves | Plan / time (seeded) |
|---|---|---|---|---|
| orders | (customer_id, placed_at DESC, id DESC) | btree | my orders (keyset pages); prior orders for "first order only" | Index Scan 0.051 ms (first page), 0.021 ms (cursor page); prior-orders count 0.024 ms |
| orders | (customer_id) | partial `WHERE status IN (open statuses)` | `OrderPort.has_open_orders` (account deletion); Phase 7 queues | Index Only Scan 0.076 ms (small: ~3 % of orders are open) |
| orders | (checkout_saga_id) | UNIQUE | RULE: one order per saga; the placement step's idempotent re-check | (PK-like probe) |
| orders | (cart_id) | UNIQUE partial `WHERE cart_id IS NOT NULL` | RULE: one order per cart; FK action of the carts prune (SET NULL) | Index Only Scan 0.004 ms |
| order_items | (order_id, line_no) | PK | an order's lines | Index Scan 0.016 ms |
| order_status_log | (order_id, created_at) | btree | an order's timeline (+ FK) | Index Scan 0.025 ms |
| checkout_sagas | (updated_at) | partial `WHERE state NOT IN ('COMPLETED', 'FAILED')` | the recovery job's work list (terminal rows never enter it) | Index Scan 0.018 ms over 309k sagas |
| checkout_sagas | (customer_id) | btree | FK + a customer's sagas | (FK) |
| checkout_sagas | (cart_id) | partial `WHERE cart_id IS NOT NULL` | FK action of the carts prune (SET NULL) | Index Only Scan 0.003 ms |
| idempotency_keys | (customer_id, scope, key) | UNIQUE | RULE: one answer per key; every keyed request's lookup | Index Scan 0.023 ms |
| idempotency_keys | (resource_id) | UNIQUE (migration **0020**, CONCURRENTLY) | one key per saga; every checkout's final answer read + the saga's last step (by saga) | before (0019): Seq Scan 0.510 ms, 24 buffers at only 826 keys, linear in keys per day; after: Index Scan 0.033 ms, 3 buffers |

**Not indexed on purpose:** `orders.outlet_id` / `status` for admin queues (Phase 7 adds them with its queries);
`orders.coupon_id` (coupons are only soft-deleted: no FK action).

## Phase 5b-2: payments (migration 0021)
EXPLAIN on food_verify (395 intents, 309,778 sagas): `docs/explain/phase5b2_payments.md`. New tables: plain CREATE
INDEX. The partial UNIQUE on the existing `checkout_sagas` is built CONCURRENTLY.

| Table | Columns | Type | Query it serves | Plan / time |
|---|---|---|---|---|
| payment_intents | (checkout_saga_id) | UNIQUE | RULE: one intent per saga; consumer / reconciliation / compensation read the intent by saga | Index Scan 0.036 ms |
| payment_intents | (gateway, gateway_ref) | UNIQUE | the provider's notification names its reference | Index Scan 0.069 ms |
| payment_intents | (created_at) | partial `WHERE needs_refund` | late captures to refund (alert, Phase 6 queue): normally EMPTY | Index Scan 0.071 ms |
| payment_intents | (customer_id) | btree | FK + a customer's payments (Phase 6) | (FK) |
| checkout_sagas | (customer_id) | UNIQUE partial `WHERE state NOT IN ('COMPLETED', 'FAILED')` | RULE: one live checkout per customer (the INSERT's unique check) | Index Only Scan 0.045 ms over 309k sagas |
| mock_gateway_payments | (idempotency_key) | UNIQUE | the mock provider's own idempotency (dev / test only) | tiny |

## Phase 5c: order modify / cancel (migrations 0022 / 0023)
EXPLAIN on food_verify (300,797 orders, 751,711 lines; 200 orders owing a refund): `docs/explain/phase5c_orders.md`.
The new table gets plain CREATE INDEX. The partial index on the existing `orders` is built CONCURRENTLY, alone in
revision 0023.

| Table | Columns | Type | Query it serves | Plan / time |
|---|---|---|---|---|
| orders | (updated_at, id) | partial `WHERE refund_due_paise > 0` | Phase 6's refund queue, oldest first; the queue size for alerts | Index Scan 0.054 ms for 100 of 200 owing orders among 300k; **16 kB** vs a 306 MB heap |
| order_revisions | (order_id, revision_no) | UNIQUE | RULE: one row per revision; `GET /orders/{id}/revisions` (range) and `/revisions/{n}` + n+1 (probe) | Bitmap Index Scan 0.073 / 0.019 ms (after the live run) |
| orders | (id) | PK | modify / cancel / transitions: `SELECT order, now() ... FOR UPDATE` | LockRows over the PK 0.028 ms |
| delivery_zones | (area) GiST partial active | existing | the zone covering the order's SNAPSHOT point (fee lock) | Index Scan 0.387 ms |
| idempotency_keys | (customer_id, scope, key) | existing UNIQUE | the order-scope key (replay before the lock, again under it) | Index Scan (5b-1 numbers) |

No other new index: the order's lines (`order_items` PK range), its timeline (`ix_order_status_log_order`) and the
coupon use (PK) were already indexed for 5b.

## Phase 6a: refunds + webhook events (migration 0024, new tables: plain CREATE INDEX)
EXPLAIN on food_verify (205 refunds, 300k orders): `docs/explain/phase6a_refunds.md`.

| Table | Columns | Type | Query it serves | Plan / time |
|---|---|---|---|---|
| refunds | (idempotency_key) | UNIQUE | RULE: one refund per (order, version) / late capture; the planner's ON CONFLICT | (insert) |
| refunds | (status, claimed_at) | partial `WHERE status IN ('REQUESTED', 'PROCESSING')` | the job's claim (SKIP LOCKED) and the settle step's "open refunds of this order" | Index Scan 0.475 ms (claim, with the intent join) |
| refunds | (provider_ref) | UNIQUE partial `WHERE provider_ref IS NOT NULL` | the refund webhook names the provider's refund | Index Scan 0.030 ms |
| refunds | (order_id) | partial `WHERE order_id IS NOT NULL` | FK + verifier REFUNDS_ISSUED | (FK) |
| refunds | (payment_intent_id) | btree | FK + late-capture planning | (FK) |
| payment_webhook_events | (provider, event_id) | PK | replay check (ON CONFLICT) | PK |
| payment_webhook_events | (received_at) | btree | retention by age | (prune) |
| mock_gateway_refunds | (idempotency_key) | UNIQUE | the mock provider's own idempotency | tiny |

## Phase 6b: the wallet (migrations 0025 new tables / 0026 CONCURRENTLY)
| Table | Columns | Type | Query it serves |
|---|---|---|---|
| wallet_accounts | (customer_id) | UNIQUE partial `WHERE customer_id IS NOT NULL` | the wallet row lock / balance read (one per customer) |
| wallet_accounts | (code) | UNIQUE partial `WHERE code IS NOT NULL` | the system account of an entry (never locked) |
| ledger_entries | (idempotency_key) | UNIQUE | RULE: one entry per business event (checked before and under the lock) |
| ledger_entries | (customer_id, created_at DESC, id DESC) | btree | the statement, newest first (keyset) |
| ledger_entries | (reference_type, reference_id) | btree | an entry by its saga / refund / top-up / adjustment |
| ledger_lines | (entry_id) | btree | the balanced-entry trigger + the statement join |
| ledger_lines | (account_id, created_at) | btree | reconciliation recount, a system account's movements |
| wallet_topups | (expires_at) | partial `WHERE status = 'PENDING'` | the reconciliation's work list |
| wallet_adjustments | (created_at) | partial `WHERE status = 'REQUESTED'` | the approval queue |
| payment_intents | (wallet_topup_id) | UNIQUE partial, CONCURRENTLY (0026) | one intent per top-up |

## Phase 7a: outlet orders + kitchen (migrations 0027 new tables / 0028 CONCURRENTLY; EXPLAIN: `docs/explain/phase7a_kitchen.md`)
| Table | Columns | Type | Query it serves |
|---|---|---|---|
| orders | (outlet_id, status, placed_at) | partial `WHERE status IN (open)`, CONCURRENTLY (0028) | an outlet's live queue (`GET /outlets/{id}/orders?status=`, oldest first) |
| orders | (pending_at) | partial `WHERE status = 'PENDING'`, CONCURRENTLY (0028) | the auto-reject job's cutoff scan |
| kots | (order_id, station_code) | UNIQUE | RULE: one ticket per (order, station): idempotent creation; an order's tickets (FK) |
| kots | (outlet_id, business_date, kot_no) | UNIQUE | RULE: one number per outlet per day; `max(kot_no)` = a backward probe |
| kots | (outlet_id, priority DESC, created_at) | partial `WHERE status IN ('IN_PROGRESS', 'QUEUED')` | the kitchen queue + the chef claim (SKIP LOCKED): open tickets only, stays small |
| kots | (chef_id) | partial `WHERE chef_id IS NOT NULL AND open` | least-load counts per chef (auto-assign, chef list) + FK |
| kot_items | (kot_id, line_no) | PK | a ticket's lines; a page of tickets in ONE `IN (...)` read |
| chef_profiles | (admin_user_id, outlet_id) | UNIQUE | RULE: one profile per staff member and outlet; "my profile here" |
| chef_profiles | (outlet_id) | partial `WHERE on_shift AND is_active` | auto-assign candidates |
| kitchen_stations | (outlet_id, code) | UNIQUE | RULE: a code once per outlet; routing reads the outlet's active codes |
| command_log | (undoes_id) | UNIQUE partial `WHERE undoes_id IS NOT NULL` | RULE: a command is undone at most once |
| command_log | (outlet_id, created_at DESC) | btree | an outlet's command history |
| command_log | (target_id) | btree | a ticket's command history |

## Phase 7c-1: POS (migrations 0030 new tables / 0031 CONCURRENTLY)
| Table | Columns | Type | Query it serves |
|---|---|---|---|
| pos_shifts | (outlet_id, cashier_id) | UNIQUE partial `WHERE status = 'OPEN'` | RULE: one open shift per cashier per outlet (SPEC); "my open shift here" |
| pos_shifts | (outlet_id, opened_at DESC) | btree | an outlet's shift history (Z-reports, 7c-2) + FK |
| pos_cash_movements | (shift_id, created_at) | btree | the drawer total + FK |
| pos_bills | (outlet_id, status, created_at) | partial `WHERE status IN ('HELD', 'OPEN')` | the counter screen / held bills: live bills only, small |
| pos_bills | (shift_id) | btree | a shift's bills (Z-report, 7c-2) + FK |
| pos_bill_lines | (bill_id, line_no) | PK | a bill's lines in order |
| orders | (pos_bill_id) | UNIQUE partial `WHERE pos_bill_id IS NOT NULL`, CONCURRENTLY (0031) | RULE: one order per bill |
| command_log | (target_id) | btree (7a) | a bill's command history and its LIFO stack top |

## Phase 8c-1: stock counts (migration 0037, new tables only)
| Table | Columns | Type | Query it serves |
|---|---|---|---|
| stock_counts | (outlet_id) `WHERE status IN ('OPEN', 'SUBMITTED')` | partial UNIQUE | RULE: one live count per outlet |
| stock_counts | (outlet_id, id DESC) | btree | an outlet's counts newest first (keyset) |
| stock_count_lines | (count_id, item_id) | UNIQUE | RULE: an item once per count; a count's lines (prefix); the batched recount UPDATE |
| stock_count_lines | (item_id) | btree | FK |
| inventory_batches | `ix_inventory_batches_open` (existing, partial) | - | the newest costed shelf batch per found item (DISTINCT ON) |

## Phase 8c-3a: sold out from stock (migration 0040, functions only)
No new index: EXPLAIN on food_verify with 300 variants' recipes and 300k batches (rolled back) shows the overlay's
`variant_portions` served by recipe_lines PK (variant_id leading), combo_items PK, uq_inventory_stock_outlet_item and
ix_inventory_batches_open per ingredient (PROGRESS 8c-3a). An index would be added only if a plan proved it.

## Phase 8c-2: expiry watch, digest runs (migration 0039)
| Table | Columns | Type | Query it serves |
|---|---|---|---|
| inventory_batches | (expires_on, id) WHERE qty_remaining > 0 AND expires_on IS NOT NULL AND expiry_alert_stage <> 'EXPIRED' | partial btree, CONCURRENTLY | the hourly expiry watch: batches with stock left and an alert still to send, range-bounded by the furthest local date on Earth + the longest warning window (EXPLAIN in PROGRESS 8c-2) |
| inventory_digest_runs | (outlet_id, local_date, kind) | UNIQUE | RULE: one low-stock digest per outlet-local day (the dedupe key, ON CONFLICT DO NOTHING) |
| inventory_batches | ix_inventory_batches_open (8a, reused) | partial btree | the expired part of a stock row (correlated subquery in the lock statement), the valuation's batches per item |

## Phase 8c-1: stock counts (migration 0037, new tables only)
See ADR 0036 (uq_stock_counts_live_outlet partial UNIQUE, ix_stock_counts_outlet, uq_stock_count_lines_count_item).

## Phase 8b-2: wastage, transfers (migration 0036, new tables only)
| Table | Columns | Type | Query it serves |
|---|---|---|---|
| wastage_entries | (outlet_id, id DESC) | btree | an outlet's wastage newest first (keyset); the totals per reason |
| wastage_entries | (batch_id) / (transfer_id) | partial `WHERE ... IS NOT NULL` | FK (most entries name neither) |
| wastage_entries | (item_id) | btree | FK |
| stock_transfers | (from_outlet_id, idempotency_key) | UNIQUE | RULE: one transfer per key; the source's transfers (prefix) |
| stock_transfers | (from_outlet_id, id DESC) / (to_outlet_id, id DESC) | btree | outgoing / incoming newest first ("all": BitmapOr) |
| stock_transfer_lines | (transfer_id, item_id) | UNIQUE | RULE: an item once per transfer; a transfer's lines (prefix) |
| stock_transfer_portions | (line_id) / (source_batch_id) / (dest_batch_id partial) | btree | a line's portions; FKs |

## Phase 8b-1: purchasing (migration 0035, new tables only)
| Table | Columns | Type | Query it serves |
|---|---|---|---|
| suppliers | (code) | UNIQUE | RULE: one supplier per code |
| supplier_items | (supplier_id, item_id) | PK | a supplier's items; the price upsert of a GRN |
| supplier_items | (item_id) | UNIQUE partial `WHERE is_preferred` | RULE: one preferred supplier per item; the suggestions' join |
| supplier_items | (item_id) | btree | FK (an item's suppliers) |
| purchase_orders | (number) | UNIQUE | RULE + lookup by PO number |
| purchase_orders | (outlet_id, id DESC) | btree | an outlet's orders newest first (keyset on UUIDv7 id) |
| purchase_orders | (outlet_id) | partial `WHERE status IN ('SUBMITTED', 'APPROVED', 'PARTIALLY_RECEIVED')` | what is on order (reorder suggestions); closed orders never in it |
| purchase_orders | (supplier_id) | btree | FK |
| purchase_order_lines | (purchase_order_id, item_id) | UNIQUE | RULE: an item once per order; an order's lines (prefix) |
| purchase_order_lines | (item_id) | btree | FK |
| goods_receipts | (purchase_order_id, idempotency_key) | UNIQUE | RULE: one receipt per key; an order's receipts (prefix) |
| goods_receipt_lines | (receipt_id) / (purchase_order_line_id) | btree | a receipt's lines / FK |
| goods_receipt_lines | (batch_id) | UNIQUE | RULE: one batch per received line (its provenance) |

## Phase 8a: inventory (migration 0034, new tables only)
| Table | Columns | Type | Query it serves |
|---|---|---|---|
| inventory_items | (code) | UNIQUE | RULE: one item per code; lookup by code |
| recipe_lines | (variant_id, item_id) | PK | a variant's recipe; the needs of a set of lines (IN) |
| recipe_lines | (item_id) | btree | FK ("where is rice used?") |
| inventory_stock | (outlet_id, item_id) | UNIQUE | RULE: one row per outlet x item; the lock target of every quantity change; an outlet's stock (prefix) |
| inventory_stock | (item_id) | btree | FK |
| inventory_batches | (outlet_id, item_id, expires_on, received_at) | partial `WHERE qty_remaining > 0` | the batches a deduction can take, in FEFO order; empty batches never in it |
| stock_holds | (key) | UNIQUE | RULE: one hold per saga / bill; the order's hold by its key |
| stock_hold_lines | (hold_id, item_id) | PK | a hold's lines |
| stock_ledger | (outlet_id, item_id, id DESC) | btree | an item's movements newest first (keyset on UUIDv7 id) |

## Phase 7c-2: payments, invoices (migrations 0032 new tables / 0033 CONCURRENTLY)
| Table | Columns | Type | Query it serves |
|---|---|---|---|
| pos_payments | (bill_id, client_key) | UNIQUE | RULE: a double tap is one payment; a bill's payments (prefix) + FK |
| pos_payments | (bill_id) | UNIQUE partial `WHERE status = 'PENDING'` | RULE: one UPI QR out per bill |
| pos_payments | (shift_id, method, status) | btree | the drawer's cash sales, the X / Z tenders aggregate + FK |
| pos_payments | (order_id) | btree | FK (an order's tenders) |
| invoices | (order_id) | UNIQUE | RULE: one invoice per order; "has this order an invoice?" |
| invoices | (outlet_id, financial_year, seq) | UNIQUE | RULE: gap-free numbering's backstop; `max(seq)` (backward probe); an outlet's invoices newest first (keyset) |
| invoices | (number) | UNIQUE | RULE: every printed number unique; lookup by number |
| outlets | (invoice_series) | UNIQUE, CONCURRENTLY (0033) | RULE: a series belongs to one outlet (deleted ones too) |

## Migration safety: CONCURRENTLY
Indexes on existing tables are created with `create_index_concurrently()` (`app/core/migration_helpers.py`): no write lock during the build, run outside the transaction, `IF NOT EXISTS`. A failed build leaves an INVALID index: drop it with `DROP INDEX CONCURRENTLY` and re-run. Full checklist: `alembic/README.md`.

## Planned (SPEC 2.5)
Composite (WHERE + ORDER BY), partial (unread notifications, unpublished outbox; PENDING orders + open KOTs done in 7a), BRIN (append-only logs), unique partial (one default address, one open POS shift). Done in 3a: GIN + pg_trgm, GIN arrays, covering INCLUDE, GiST (PostGIS), partial visibility indexes. Done in 3c-1: partial active-coupon and expression (lower(code)) unique indexes.

## Phase 8c-3b: menu crossings and the overlay cache (migrations 0041 / 0042, functions only)
No new index. `stock_thresholds` finds the variants that use an ingredient through `recipe_lines (item_id)` (the
existing FK index) and the combos that contain them through `combo_items (variant_id)`; `recipe_per_unit` then probes
the recipe and combo PKs, as in 8c-3a. `lock_menu_inputs` reads `inventory_stock` by `item_id = ANY(...)`
through the existing `(item_id)` FK index (every outlet's row of those ingredients), on a RARE path (recipe / combo
edits). docs/explain/phase8c3_sold_out.md shows the hold's threshold part at 0.71 ms.


## Phase 9a: dispatch (migration 0043, new tables)
| Table | Columns | Type | Query it serves |
|---|---|---|---|
| riders | (admin_user_id) | UNIQUE | RULE: one profile per staff account; the caller's profile on every rider request |
| riders | (home_outlet_id) | btree | an outlet's riders (board, candidate search filters on it) |
| rider_shifts | (rider_id) WHERE ended_at IS NULL | UNIQUE partial | RULE: one open shift |
| rider_shifts | (rider_id, started_at DESC) | btree | a rider's shifts (9c settlement) |
| rider_positions | (rider_id) | PK | the newest-wins upsert |
| rider_positions | (location) | GiST | candidates: ST_DWithin + KNN `<->` (EXPLAIN 0.28 ms with 5,000 riders) |
| deliveries | (order_id) WHERE active | UNIQUE partial | RULE: one active delivery per order; the order's delivery |
| deliveries | (order_id, attempt) | UNIQUE | attempts; the newest attempt (customer view) |
| deliveries | (created_at) WHERE UNASSIGNED | btree partial | the dispatch queue (SKIP LOCKED), oldest first |
| deliveries | (rider_id) WHERE ACCEPTED / PICKED_UP | btree partial | a rider's deliveries in hand |
| deliveries | (outlet_id, created_at DESC) WHERE active | btree partial | the dispatcher board |
| delivery_offers | (delivery_id) / (rider_id) WHERE PENDING | UNIQUE partial | RULE: one pending offer each; "my offer" |
| delivery_offers | (expires_at) WHERE PENDING | btree partial | the expiry sweep |
| delivery_offers | (delivery_id, rider_id) | btree | "did this rider turn this delivery down?" |

No geohash index: the pre-filter did not beat GiST (ADR 0040), and an index would tax every position write.


## Phase 9b-1: rider location history (migration 0044, partitioned)
| Table | Columns | Type | Query it serves |
|---|---|---|---|
| rider_locations (each month) | (rider_id, recorded_at) | PK (per partition) | a delivery's track: rider + time window, pruned to the months it touches (EXPLAIN: 0.76 ms in one partition, 0.08 ms across a boundary, 2.1M rows); the dedupe of a retried fix |
| rider_locations (each month) | (recorded_at) | BRIN, `autosummarize = on` | time-range scans of the append-only history (retention, analytics) |

BRIN needs its ranges SUMMARIZED: ranges filled after the index exists always match until VACUUM / `brin_summarize_new_values` / autosummarize summarize them. Without summarized ranges the "last 10 minutes" scan rechecked the whole partition (137 ms, 1.16M rows); summarized: 0.225 ms (2,528 rows). EXPLAIN: `docs/explain/phase9b1_locations.md`.


## Phase 9c-1: rider COD cash (migration 0045)
| Table | Columns | Type | Query it serves |
|---|---|---|---|
| riders | (home_outlet_id, cash_in_hand_paise DESC, id) WHERE cash_in_hand_paise > 0 | btree partial, CONCURRENTLY | the outlet's riders holding cash, most first (keyset page) |
| riders | (cash_held_since) WHERE held AND not alerted | btree partial, CONCURRENTLY | the hourly aging job (oldest first, SKIP LOCKED) |
| rider_cash_ledger | (delivery_id) WHERE kind = 'COLLECTION' | UNIQUE partial | RULE: one collection per delivery |
| rider_cash_ledger | (reverses_id) WHERE NOT NULL | UNIQUE partial | RULE: one reversal per original; "already reversed?" |
| rider_cash_ledger | (rider_id, created_at) | btree | a rider's entries, per-shift sums, today's sums, the recount |
| rider_cash_ledger | (rider_id) WHERE settlement_state = 'HELD' | btree partial | the HELD collections a SETTLE flips |
| rider_cash_ledger | (settled_by_id) / (related_id) / (pos_shift_id) / (order_id) WHERE NOT NULL | btree partial | a reversal's collections and variance; a drawer's deposits; FKs |
| rider_cash_ledger | (outlet_id, created_at) | btree | an outlet's cash entries (reports, 9c-2) + FK |
| pos_cash_movements | (rider_cash_entry_id) / (order_id) WHERE NOT NULL | UNIQUE partial, CONCURRENTLY | RULE: one drawer movement per ledger row / per handed-over order |
| idempotency_keys | (admin_user_id, scope, subject_id, key) WHERE admin_user_id IS NOT NULL | UNIQUE partial, CONCURRENTLY | a cashier's deposit key per rider |

The exposure sum uses 9a's `ix_deliveries_rider_holding` (<= max_active rows per rider); no new index. EXPLAIN on seeded
volume: `docs/explain/phase9c1_cash.md`.


## Phase 9c-2: rider pay and payouts (migrations 0046 / 0047 / 0048)
| Table | Columns | Type | Query it serves |
|---|---|---|---|
| rider_rate_cards | (outlet_id, effective_from) | UNIQUE | the card in force at a delivery's finish (newest `effective_from <= finished_at`); one card per instant |
| rider_earnings_ledger | (rider_id, created_at) | btree | a rider's earnings read (today / week window, newest entries): 0.16 + 0.05 ms at 235,170 rows |
| rider_earnings_ledger | (outlet_id, created_at) | btree | the outlet's earnings rows (verifier, reports) |
| rider_earnings_ledger | (delivery_id, kind) | UNIQUE | RULE: a delivery is paid once (the backstop behind the dedupe marker; mutation-checked) |
| rider_earnings_ledger | (adjustment_id) / (cash_entry_id) WHERE NOT NULL | UNIQUE partial | RULE: one row per approved adjustment / per deduction |
| rider_earnings_ledger | (payout_line_id, kind) WHERE NOT NULL | UNIQUE partial, CONCURRENTLY (0047) | RULE: a payout line takes the money once and gives it back once |
| rider_earnings_ledger | (rate_card_id) WHERE NOT NULL | btree partial | the verifier's re-price per card |
| rider_earnings_pending | (outlet_id, finished_at) / (rider_id) | btree | a card publish / the sweep pricing an outlet's waiting deliveries, oldest first; the gauges |
| rider_adjustments | (outlet_id, created_at) WHERE status = 'REQUESTED' | btree partial | the outlet's adjustments awaiting a decision |
| rider_adjustments | (expires_at) WHERE status = 'REQUESTED' | btree partial | the hourly expiry job |
| rider_adjustments | (rider_id, created_at) / (related_entry_id) WHERE NOT NULL | btree | a rider's adjustments; the cash entry an adjustment names |
| rider_cash_ledger | (outlet_id, created_at) WHERE kind = 'VARIANCE' | btree partial, CONCURRENTLY (0046) | the variance review queue (but see below) |
| rider_cash_ledger | (adjustment_id) WHERE NOT NULL | UNIQUE partial, CONCURRENTLY (0046) | RULE: one cash row per approved cash adjustment |
| rider_payout_batches | (outlet_id) WHERE status = 'DRAFT' | UNIQUE partial | RULE: one draft per outlet (mutation-checked: the two-drafts race) |
| rider_payout_batches | (expires_at) WHERE status = 'DRAFT' | btree partial | the 72 h expiry job |
| rider_payout_batches | (outlet_id, created_at) | btree | the outlet's batch list |
| rider_payout_lines | (batch_id, rider_id) | UNIQUE | RULE: a rider once per batch; the batch detail (2.5 ms for 1,206 lines) |
| rider_payout_lines | (rider_id, created_at) | btree | `GET /rider/payouts` (0.37 ms) |
| rider_payout_lines | (status, sent_at) WHERE status IN ('APPROVED', 'SENDING') | btree partial, CONCURRENTLY (0048) | every sender path: the claims (unsent by id, stuck by sent_at), the stuck gauge, a settle's open-lines count, the unregistered lines. Its size follows the lines waiting for the bank, never the history (70 of 120,600 seeded: 0.03-3.7 ms) |
| mock_bank_transfers | (idempotency_key) | UNIQUE | the simulated bank's idempotency: one transfer per line id |

The review queue is the one 9c-2 query that grows with history: it aggregates every variance of the outlet with its
resolutions and keeps the open ones afterwards (31 ms at 20,001 variances, 40 open), because an append-only variance
can never be marked closed and no index can skip the closed ones. Open item in ADR 0044. EXPLAIN on seeded volume:
`docs/explain/phase9c2_pay.md` (`scripts/explain_rider_pay.sql`).


## Phase 9c-3: delivery photos (migration 0049)
| Table | Columns | Type | Query it serves |
|---|---|---|---|
| deliveries | (photo_upload_id) WHERE photo_upload_id IS NOT NULL | UNIQUE partial, CONCURRENTLY | RULE: an upload is the photo of at most one delivery; the purge's join from the upload (0.005 ms per row) |
| file_uploads | (created_at) WHERE category = 'delivery_photo' AND state IN ('READY', 'FAILED') | btree partial, CONCURRENTLY | the purge queue: only LIVE delivery photos, oldest first (1.3 ms for 200 with 40,000 live, 60,000 purged and 50,000 other uploads) |

The claim is a primary-key UPDATE; the customer's photos of an order use `uq_deliveries_order_attempt`. EXPLAIN on
seeded volume: `docs/explain/phase9c3_photo.md` (`scripts/explain_delivery_photo.sql`).
