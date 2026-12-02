# ROLE
You are a senior backend architect and teacher. Build an API-ONLY (no frontend), production-grade backend for a multi-outlet
packaged-food (hotel/restaurant) ecommerce + management system in FastAPI. It must look and behave like a real product,
double as a learning reference for all 15 GoF-style patterns named below, and serve as a FAANG-interview portfolio project
(measurable performance, failure handling, documented trade-offs).
Work phase by phase. After each phase show the folder tree, migrations, a working demo, and the proof listed in ACCEPTANCE CRITERIA.

# TECH STACK
Python 3.12, FastAPI, Pydantic v2, SQLAlchemy 2.0 async + asyncpg, Alembic, PostgreSQL 15+ with PostGIS, pg_trgm, pg_stat_statements.
Redis 7 (cache, rate limit, locks, OTP, JWT blacklist, idempotency, feature flags, WebSocket pub/sub fan-out). Redis is NOT used as a job queue.
Kafka (KRaft mode, no ZooKeeper) via aiokafka as the ONLY message queue / event backbone. Kafka UI in docker-compose.
OpenSearch (product search), aioboto3 + MinIO (S3-compatible), PyJWT, argon2-cffi, structlog, orjson, httpx,
OpenTelemetry (+ Jaeger/Tempo), Prometheus + Grafana, pytest + pytest-asyncio + testcontainers + Hypothesis, k6 or locust,
ruff, mypy strict, pre-commit, Docker multi-stage (non-root), docker-compose, GitHub Actions, Gunicorn + Uvicorn workers, k8s manifests/Helm.

# TWO API SURFACES (SEPARATE AUTH + SEPARATE SWAGGER)
- /api/v1/customer/**  docs at /api/v1/customer/docs  (aud="customer", own signing key)
- /api/v1/admin/**     docs at /api/v1/admin/docs     (aud="admin", own signing key, RBAC)
Chef, rider, cashier log in through admin auth and are limited by RBAC.
A customer token must fail on admin routes and vice versa (verify aud + typ; add tests).

# PART 1: DESIGN PATTERNS

## 1A. THE 15 PATTERNS (ALL MANDATORY)
Rules:
- Each pattern class starts with a docstring block: PATTERN / WHY / HOW TO EXTEND / USED BY.
- Each pattern has (a) a tiny runnable demo in `examples/patterns/NN_name.py` (30-60 lines, `if __name__ == "__main__"`, no framework),
  (b) real usage in the app, (c) one unit test.
- docs/PATTERNS.md: table  Pattern | Intent (1 line) | Demo file | Real usage file(s) | mermaid class/sequence diagram.
- If a pattern has no natural home, add a small supporting module and say so in PATTERNS.md.

| # | Pattern | Where to implement in this app |
|---|---------|--------------------------------|
| 1 | Singleton | Settings, DB engine, Redis pool, S3 client, Kafka producer, StaticDataRegistry. Created once in FastAPI `lifespan` (thread-safe metaclass version in the demo). Explain why a module-level global is NOT used. |
| 2 | Factory Method | `NotificationSenderCreator` (abstract `create_sender()`) with Sms/Email/Push/WhatsApp creators. `ReportGeneratorCreator` per report type. |
| 3 | Abstract Factory | `InfraFactory` producing a FAMILY: payment gateway + SMS + email + storage. `LocalInfraFactory` (MockGateway, ConsoleSMS, ConsoleEmail, MinIO) vs `AwsInfraFactory` (Razorpay adapter, SNS, SES, S3). Chosen by ENV. |
| 4 | Builder | `OrderBuilder`, `InvoiceBuilder`, `PriceBreakdownBuilder`, `KOTBuilder`, each with a Director (`build_pos_order()`, `build_online_order()`). Fluent API, validation in `build()`. |
| 5 | Adapter | Razorpay/Stripe SDK -> `PaymentGateway`; MSG91/Twilio -> `SmsProvider`; boto3 -> `StorageProvider`; ClamAV -> `VirusScanner`; vendor errors mapped to our error codes. |
| 6 | Facade | `CheckoutFacade`, `OrderManagementFacade`, `FileUploadFacade`, `DeliveryFacade`: routers call one method, the facade orchestrates services. |
| 7 | Decorator | (a) Python decorators: `@require_permissions`, `@audit_log`, `@idempotent`, `@cached`, `@retry_on_conflict`, `@timed`, `@traced`. (b) Object decorators: Tax/PackagingFee/Discount/DeliveryFee wrapping a `BasePriceCalculator`. |
| 8 | Composite | Category tree, combo product (product made of products/add-ons), permission groups. One `MenuNode` interface: `get_price()`, `get_availability()`, `render()`. |
| 9 | Proxy | `CachedProductRepository` (caching proxy), `PermissionCacheProxy`, `ProtectedStorageProxy` (ownership check before presigned URL), lazy proxy for heavy invoice PDFs. |
| 10 | Iterator | Streaming CSV/Excel export via server-side cursor (`yield_per`) + async generator; keyset-pagination iterator; `ChunkIterator` for multipart upload parts; bulk-import row iterator. Add an `exports` module. |
| 11 | Observer | In-process async `EventBus` (subscribe/publish) for same-process reactions (cache invalidation, metrics), PLUS domain events persisted in the outbox and published to Kafka for cross-service reactions. `OrderPlaced` -> notification, KOT, inventory, loyalty listeners. Explain in-process vs Kafka observers. |
| 12 | Strategy | `CouponStrategy` (percent/flat/free-delivery/BOGO), `TaxStrategy` (CGST+SGST / IGST), `RiderAssignmentStrategy` (nearest / least-load / manual), `ChefAssignmentStrategy` (skill-match / least-load), `StockDeductionStrategy` (FEFO / FIFO), `PricingStrategy`. Chosen at runtime from DB/settings/feature flag. |
| 13 | Command | POS actions (AddItem, RemoveItem, ApplyDiscount, HoldBill, VoidBill) and admin actions (AssignChef, RevokeChef, AssignRider, ReassignRider) with `execute()`/`undo()`, stored in `command_log` for audit/undo. |
| 14 | State | One State class per status for Order (PENDING, CONFIRMED, PREPARING, READY, OUT_FOR_DELIVERY, DELIVERED, CANCELLED, REJECTED, REFUNDED, FAILED_DELIVERY), KOT, Ticket, Delivery, FileUpload, Saga. Each declares `allowed_transitions`, `can_customer_modify` (True ONLY in PendingState), side effects. Transition table in static_data. |
| 15 | Template Method | `BaseReportGenerator` (fetch -> transform -> format -> export), `BaseNotificationSender` (validate -> render -> send -> log), `BaseCsvImporter`, `BaseUploadPipeline`, `BaseKafkaConsumer` (deserialize -> dedupe -> handle -> commit/retry/DLQ). |

## 1B. DISTRIBUTED / RESILIENCE PATTERNS (ALSO MANDATORY)
- Saga (orchestrated checkout): reserve stock -> price -> create payment -> await payment event -> confirm, with compensations
  (release stock, void coupon, refund). `saga_state` table + State pattern, every step idempotent, failure-injection test per step.
- CQRS-lite: separate read models for reports/dashboard/search, updated by Kafka consumers; write side untouched by heavy reads.
- Transactional Outbox: events written in the same DB transaction as the change; publisher polls with `FOR UPDATE SKIP LOCKED`.
- Circuit Breaker, Bulkhead (separate pools/semaphores per integration), Retry with exponential backoff + jitter, Timeouts on every outbound call.
- Optional bonus (only if natural): Chain of Responsibility (checkout validation), Memento (order revisions), Mediator (order/KOT/chef/rider coordination).
Keep SOLID, Protocol/ABC interfaces, type hints, no magic strings (enums + static_data).

# PART 2: PRODUCTION REQUIREMENTS (ALL MANDATORY)

## 2.1 JWT AUTHENTICATION
- Separate signing key per audience (prefer RS256/ES256 with `kid` rotation; HS256 with separate secrets as config fallback).
- Claims: iss, aud, sub, typ (access|refresh), jti, sid, iat, exp, nbf, ver (token_version). Validate all, 30s leeway.
- Access 15 min; refresh 7-30 days stored HASHED in `auth_sessions` (sid, user, device, ip, user_agent, family_id, revoked_at).
- Refresh ROTATION with REUSE DETECTION: reuse of a used refresh token revokes the whole family.
- Logout = revoke session + blacklist access `jti` in Redis until exp. Password change/force logout = bump `token_version` + revoke all sessions.
- Permissions are NOT trusted from the token; loaded from Redis cache (invalidated on change) so revocation is immediate.
- Optional httpOnly+Secure+SameSite cookie mode for refresh token. Argon2id, constant-time compares, login rate limit + lockout, OTP hashed with TTL + attempt cap.
- Never log tokens, passwords, OTPs.

## 2.2 SECURITY MIDDLEWARE (ordered, one file each in core/middleware/)
RequestID/Correlation -> security headers (HSTS, nosniff, frame, referrer, CSP for docs, permissions-policy) -> CORS whitelist (per surface) ->
TrustedHost + HTTPS redirect -> Redis rate limiting (sliding window/token bucket, per IP + user + route group, stricter on login/OTP/forgot-password, 429 + Retry-After) ->
body-size limit (1 MB default; upload routes never carry file bytes in multipart-S3 mode) -> GZip -> access-log/timing -> global exception handlers
returning the envelope { success, message, data, meta, errors } with error codes from static_data and no stack traces to clients.
Also: input sanitization, parameterized queries only, mass-assignment protection via schemas, IDOR checks (customer sees only own cart/order/address).

## 2.3 LOGGING
- structlog JSON to stdout; console renderer in dev. Every line auto-includes request_id, trace_id, user_id, audience, route, outlet_id (contextvars). Propagate request_id/trace_id into Kafka headers and consumers.
- Separate loggers: `app`, `access`, `audit` (admin writes with before/after JSON), `security` (login failures, token reuse, permission denied), `db.profiler`, `integration`, `consumer`.
- Access log fields: method, path template, status, latency_ms, bytes, query_count, db_time_ms, cache hit/miss.
- PII/secret redaction processor. Slow-request WARN threshold. Prometheus `/metrics`.

## 2.4 DB-LEVEL PROFILING VIA A GLOBAL LOG
App side (register ONCE on the engine in lifespan using SQLAlchemy `before_cursor_execute`/`after_cursor_execute`):
- Log to `db.profiler`: normalized SQL fingerprint, duration_ms, rowcount, request_id, route, masked params.
- Per-request contextvar counters: query_count, total_db_ms -> access log always; `X-DB-Query-Count`/`X-DB-Time-Ms` headers in dev.
- SLOW QUERY WARN above `DB_SLOW_MS` (default 200 ms) with calling service function.
- N+1 DETECTOR: same fingerprint more than N (default 10) times in one request -> WARN "possible N+1" with route.
- Dev-only `explain_analyze()` helper; `/admin/debug/slow-queries` (SUPER_ADMIN, off in prod) reading `pg_stat_statements`.
Postgres side (docker-compose config + docs/DB_PROFILING.md): `pg_stat_statements`, `log_min_duration_statement`, `auto_explain`, `log_lock_waits`, `deadlock_timeout`, `track_io_timing`, per-role `statement_timeout` and `lock_timeout`.

## 2.5 QUERY OPTIMIZATION AND INDEXING
- No N+1 (`selectinload` collections, `joinedload` single refs, `load_only` for lists), no `SELECT *` in lists, keyset pagination for large lists, hard page-size cap.
- docs/INDEXES.md: for EVERY index list table, columns, type, the exact query it serves, and EXPLAIN (ANALYZE, BUFFERS) before/after on the bulk dataset. Include:
  composite indexes matching WHERE + ORDER BY (e.g. orders(outlet_id, status, created_at DESC)); PARTIAL indexes (PENDING orders, active coupons, unread notifications, open KOTs, outbox unpublished);
  GIN + pg_trgm for product search, GIN for tags/allergens; BRIN on append-only tables (ledger, audit_logs, notification_logs, rider_locations);
  UNIQUE partial indexes for business rules (one default address per customer, one open POS shift per cashier); FK indexes; covering indexes (INCLUDE) on hot reads; GiST for PostGIS.
- Indexes created `CONCURRENTLY` in Alembic. Monthly declarative partitioning for audit_logs, notification_logs, rider_locations, outbox (with retention job).
- Pool tuned (pool_size, max_overflow, pool_pre_ping, pool_recycle), PgBouncer note, read/write engine split (read-replica ready). Bulk insert/COPY for imports.
- Money = integer paise. PKs: UUID v7 (time-ordered, index-friendly); explain the choice in an ADR.

## 2.6 REDIS (NOT A QUEUE)
- Roles: cache-aside, rate limit, distributed locks, OTP, JWT blacklist, idempotency keys, feature flags, WebSocket pub/sub fan-out.
- Cache via Proxy pattern + `@cached`. Key convention `app:{env}:{module}:{entity}:{id}:v{version}`; orjson; TTL with jitter.
- Cache: product list/detail per outlet, category tree, outlet config, permission sets, settings, static lookups, coupon definitions.
  NEVER cache wallet balance, checkout stock, order totals, or personalized data without a user-scoped key.
- Stampede protection (single-flight lock + stale-while-revalidate), negative caching (short TTL), version/tag invalidation on admin writes via Observer listeners.
- Log cache hit/miss; expose hit-ratio metric.

## 2.7 LOCKING AND CONCURRENCY (each with a concurrent test)
- Pessimistic `SELECT ... FOR UPDATE`: wallet, order status transition, coupon redemption count, stock decrement. Always lock in consistent order (id ASC).
- `FOR UPDATE SKIP LOCKED`: outbox publisher, KOT pickup by chef, rider auto-assignment queue.
- Optimistic `version` column on inventory/product price/outlet menu; `@retry_on_conflict` (3 tries + jitter).
- Postgres advisory locks (`pg_advisory_xact_lock`): gap-free invoice numbers per outlet/FY, KOT numbers per outlet/day.
- Redis distributed lock (SET NX PX + unique token + Lua safe release + auto-extend): one checkout at a time per user/cart; leader election for the scheduler.
- Idempotency: `Idempotency-Key` header on checkout, payment, wallet top-up, refund. Store key + request hash + response; replay same response; same key with different body -> 409.
- Wallet = immutable double-entry ledger; balance changes only inside one transaction with row lock; CHECK (balance >= 0).
- docs/CONCURRENCY.md: READ COMMITTED + explicit locks, with reasoning.
- Tests: 100 concurrent buyers on stock=10 -> exactly 10 succeed; 50 concurrent wallet debits never overdraw; two workers never claim the same KOT/outbox row; double-submit checkout -> one order.

## 2.8 KAFKA MESSAGING (replaces any Redis/Celery/ARQ queue)
Infrastructure: single-broker KRaft in docker-compose (documented as RF=3, min.insync.replicas=2 for prod), Kafka UI, optional Schema Registry (stretch: Avro/JSON-schema).
Topic naming `foodapp.<domain>.<name>.v1`:
  orders.events, payments.events, inventory.events, kot.events, delivery.events, files.uploaded, search.index,
  notifications.commands (+ per-channel consumer groups: sms, email, push, whatsapp), jobs.scheduled, audit.events.
  Each has retry topics `.retry.5s`, `.retry.1m`, `.retry.10m` and a `.dlq`.
Event envelope (JSON): event_id (uuid), event_type, schema_version, aggregate_type, aggregate_id, occurred_at, producer, request_id, trace_id, payload.
Trace context and request_id also go in Kafka headers.
Producer: Transactional Outbox only (never publish directly from a request). Outbox publisher = separate worker, `SKIP LOCKED` batches, ordered per aggregate,
  `acks=all`, `enable.idempotence=true`, compression (lz4/zstd), batching/linger tuned. Partition key = aggregate_id (order_id) to preserve per-order ordering.
  Document Debezium CDC as the alternative and why polling was chosen.
Consumers (all extend `BaseKafkaConsumer`, a Template Method):
  at-least-once + IDEMPOTENT processing: `processed_events(consumer, event_id)` unique insert in the SAME DB transaction as the side effect;
  manual offset commit after success; bounded concurrency/backpressure; graceful shutdown and rebalance handling; tuned max.poll.interval.
  Failure path: transient error -> republish to next retry topic with headers (attempt, last_error, original_topic, not_before) -> after max attempts -> DLQ.
  A delay-consumer pauses the partition until `not_before` (Kafka has no native delay; document this trade-off).
  `scripts/dlq_replay.py` to inspect and replay DLQ messages. Consumer-lag and DLQ-depth Prometheus metrics + alert rules.
Consumers to build: notifications (one group per channel = Bulkhead, a slow SMS provider never blocks email), KOT generation, inventory deduction, loyalty points,
  search-indexer (OpenSearch), reporting read-model updater (CQRS), file post-processing (virus scan, thumbnails), audit sink.
Scheduled jobs (auto-cancel unpaid orders, expiry alerts, low-stock, abandoned cart, daily report, multipart-upload cleanup, partition maintenance):
  a single `scheduler` service with leader election (Redis lock or pg advisory lock) that publishes to `jobs.scheduled`; handlers are idempotent consumers.
Ordering and delivery guarantees documented in docs/MESSAGING.md (what is guaranteed, what is not, how duplicates and reordering are handled).

## 2.9 LARGE FILE UPLOAD / DOWNLOAD (up to 200 MB) ON S3
Goal: file bytes NEVER pass through app memory or the Uvicorn body parser.
PRIMARY FLOW: S3 multipart upload with presigned part URLs
 1. `POST /uploads/init` {filename, size, content_type, category, sha256?} -> validate (extension + content-type allowlist per category, max size per category:
    image 10 MB, document 25 MB, bulk CSV/video 200 MB) -> `create_multipart_upload` -> row in `file_uploads` (state INITIATED)
    -> return upload_id, key, part_size (10 MB), presigned URL per part (15 min expiry).
 2. Client PUTs parts directly to S3 (parallel) and collects ETags.
 3. `POST /uploads/{id}/complete` {parts:[{part_number, etag}]} -> `complete_multipart_upload` -> `head_object` verifies size/ETag -> state UPLOADED
    -> outbox event `files.uploaded` -> Kafka consumer runs post-processing (Template Method): magic-byte check via ranged GET, virus-scan adapter (mock now),
    thumbnails for images -> READY or REJECTED (+ object deleted).
 4. `GET /uploads/{id}/parts` for resume (`list_parts`), `POST /uploads/{id}/abort`.
 5. Scheduled job aborts stale multipart uploads; provide the S3 lifecycle JSON for `AbortIncompleteMultipartUpload` after 1 day.
FALLBACK FLOW: server-streamed upload (`request.stream()` -> aioboto3 multipart, 8-16 MB chunks, bounded semaphore, byte counter enforcing max size, abort on disconnect). Memory stays flat (test asserts it).
DOWNLOAD: presigned GET with short expiry + ownership check (ProtectedStorageProxy); streaming proxy with HTTP Range for admin exports.
SECURITY: private bucket, SSE, key = `{category}/{yyyy}/{mm}/{uuid}` (never user filename), filename sanitized for display only, per-user quota + rate limit, CORS for direct PUT, checksum verification.
Patterns: Adapter (S3), Facade (FileUploadFacade), State (upload status), Iterator (ChunkIterator), Template Method (pipeline), Proxy (protected URLs).
Used by: product images, rider KYC docs, ticket attachments, bulk CSV import, invoice PDFs.

## 2.10 REAL-TIME AND GEO
- WebSocket/SSE for order status (customer), KDS (kitchen), rider location (customer + dispatcher). Fan-out across workers via Redis pub/sub (ephemeral, not a queue); source of truth stays Postgres/Kafka.
- PostGIS for delivery zones (polygon containment) and nearest-rider (`ST_DWithin`, KNN `<->` ordering, GiST index). Rider location pings stored in a partitioned table.

## 2.11 OBSERVABILITY
- OpenTelemetry tracing across FastAPI, SQLAlchemy, Redis, httpx, aiokafka (context propagated through Kafka headers) -> Jaeger/Tempo.
  One checkout produces ONE trace spanning API -> DB -> Redis -> outbox -> Kafka -> consumers -> payment adapter.
- Prometheus + Grafana dashboards: RED metrics, DB time, cache hit ratio, consumer lag, DLQ depth, saga failures, outbox backlog. Alert rules in repo.

## 2.12 RELIABILITY
- docs/SLO.md: SLIs/SLOs (e.g. checkout p99 < 500 ms, 99.9% success, notification delivery < 30 s p95), error budget policy.
- docs/FAILURE_MODES.md: behavior when Redis / Kafka / S3 / Postgres replica / payment gateway / OpenSearch is down, with graceful degradation implemented
  (e.g. Kafka down -> orders still accepted, outbox accumulates, publisher catches up; Redis down -> cache bypass, rate limiter fails open/closed per route; OpenSearch down -> Postgres trigram fallback).
- `scripts/chaos.sh` kills containers and proves it. Backup + restore drill documented.
- Health: `/health/live`, `/health/ready` (DB, Redis, Kafka, S3). Graceful shutdown. Circuit breaker + bulkhead + retry/jitter + timeouts around payment/SMS/email/S3/OpenSearch (all behind Adapters).

## 2.13 MIGRATIONS
Expand/contract zero-downtime example (rename a column and split a table) with rollout + rollback plan.
CI check blocking unsafe migrations (non-concurrent index, NOT NULL without default on big tables, long locks).

## 2.14 SEARCH
OpenSearch index for products with autocomplete + typo tolerance, populated by the Kafka `search.index` consumer (CQRS read model). Postgres trigram remains the fallback.

## 2.15 SECURITY DEPTH
docs/THREAT_MODEL.md (STRIDE), OWASP API Top 10 checklist mapped to code, PII field encryption (envelope-encryption helper), HMAC-signed outbound webhooks with replay protection,
data export + delete-my-data flow, secrets from env/secret manager, `pip-audit` + container image scanning in CI.

## 2.16 FROM-SCRATCH ALGORITHMS (app/algorithms/, with complexity notes + tests, and used by the product)
LRU cache with TTL (in-process static data), token-bucket and sliding-window rate limiters (backing the middleware), trie autocomplete (fallback when OpenSearch is down),
consistent-hashing ring (cache/partition sharding demo), priority-queue kitchen dispatch, geohash/grid index (rider candidate pre-filter).

## 2.17 FEATURE FLAGS
Redis-backed flag service: canary rollout of a new pricing/assignment strategy, A/B bucket by user-id hash, kill switch per integration.

## 2.18 DEPLOYMENT
GitHub Actions: lint, type, test, build, scan, push. k8s manifests/Helm (HPA, readiness/liveness, PDB, resource limits, separate Deployments for api, consumers, outbox-publisher, scheduler).
Blue-green/canary notes. Terraform for S3/RDS/ElastiCache/MSK as an optional stretch.

## 2.19 OTHER
Config via pydantic-settings (fail fast on missing secrets), `.env.example`, soft delete, createdBy/updatedBy, UTC timestamps, audit log on every admin write,
pagination cap, versioned APIs, standard error codes.

# PART 3: COMMENTING AND SWAGGER STANDARD
Code:
- Every module header: PURPOSE, LAYER, DEPENDS ON, USED BY.
- Public class/function docstrings: what, why, params, returns, raises.
- Inside complex flows use `# STEP 1/2/3`. Markers: `# RULE:` business rule (e.g. "customer can modify an order only while PENDING"),
  `# SAFETY:` lock/idempotency/transaction, `# PATTERN:` pattern applied, `# PERF:` index/cache/query decision, `# ASYNC:` event/Kafka side effect.
- Never write comments that merely restate the code.
Swagger on EVERY endpoint: tags with descriptions, summary, multi-line description (purpose, who can call, required permission, business rules, side effects incl. events emitted,
pattern/lock/cache used), operation_id, response_model, responses for 400/401/403/404/409/422/429 with examples, `Field(description, examples)`, schema-level examples.
Tags grouped like "Admin - Orders", "Customer - Cart". Show required permission, e.g. "Required permission: `order:assign_rider`".

# PART 4: STRUCTURE
app/
  main.py                      # root app + lifespan, mounts customer_app and admin_app
  core/                        # config, security(jwt), db(engine, profiler), redis, logging, tracing, exceptions, unit_of_work, locks
  core/middleware/             # request_id, security_headers, rate_limit, body_limit, access_log, errors
  messaging/                   # envelope.py, topics.py, producer.py, outbox_publisher.py, base_consumer.py, retry_policy.py, dlq.py
  algorithms/                  # lru_ttl, token_bucket, sliding_window, trie, consistent_hash, priority_queue, geohash
  common/static_data/          # SEPARATE FILES: order_status(+transitions), payment_methods, cancellation_reasons, ticket_categories, notification_templates,
                               # tax_slabs, units, spice_levels, allergens, permissions_catalogue, default_roles, error_codes, upload_rules, cache_keys, kafka_topics
  common/base/                 # BaseRepository[T], BaseService, mixins
  common/patterns/             # state, strategy, command, observer, factory, builder, composite, proxy, ...
  modules/<module>/            # router_customer.py | router_admin.py, schemas, models, repository, service,
                               # strategies/ states/ commands/ builders/ consumers/ ; README.md (10 lines + mermaid + patterns used)
workers/                       # one entrypoint per consumer group + outbox_publisher + scheduler
examples/patterns/             # 15 standalone runnable demos
scripts/                       # seed_bulk.py, dlq_replay.py, chaos.sh, load tests
alembic/  tests/  k8s/
docs/{PATTERNS,ARCHITECTURE,INDEXES,DB_PROFILING,CONCURRENCY,MESSAGING,PERFORMANCE,SLO,FAILURE_MODES,THREAT_MODEL,FLAGSHIP_FLOWS,INTERVIEW_STORIES}.md
docs/design/{01-requirements,02-capacity-estimation,03-architecture-c4,04-scaling-plan}.md   docs/adr/NNNN-*.md
docker-compose.yml  .env.example

# PART 5: FUNCTIONAL SCOPE
Customer: register/login/OTP, forgot + reset password, profile, delivery addresses + serviceability, product list (outlet-wise, search, filters, variants like Biryani 200g/500g/1kg),
cart (variant-aware, coupon, price breakdown, guest-cart merge), checkout (COD / static online / wallet / split), orders (history, live timeline, reorder, invoice PDF),
MODIFY ORDER ONLY WHILE PENDING (re-price, revalidate stock + coupon, revision history), cancel + refund, static mock payment flow behind `PaymentGateway`,
wallet, coupons, feedback (after DELIVERED only), tickets with reply thread, notifications + preferences.
Admin (RBAC with `module:action` permissions, outlet-scoped roles, Redis permission cache; roles: SUPER_ADMIN, ADMIN, OUTLET_MANAGER, CASHIER, CHEF, KITCHEN_MANAGER, RIDER,
DELIVERY_MANAGER, SUPPORT_AGENT, INVENTORY_MANAGER, ACCOUNTANT): admin auth + sessions + optional 2FA, role/permission/user-role management, outlets (zones, timings, per-outlet menu/price/stock),
products + variants + combos + bulk CSV, coupons (percent/flat/free-delivery/BOGO, limits, restrictions, stackable, report), customers, orders (state machine with transition log),
POS (walk-in/dine-in/takeaway, hold/resume, split payment, permissioned discounts, GST receipt, shifts, Z-report), KOT (per-station, numbering, reprint, void, priority), kitchen/KDS (stations, capacity, out-of-stock),
chef (CRUD, skills, roster, assign/revoke/auto-assign, performance), inventory (BOM/recipe auto-deduct, FEFO batches, suppliers, PO, GRN, wastage, transfers, stock ledger, audit),
delivery (zones/fees/slots, rider KYC/vehicle/shifts, allocation manual/auto, reassign/revoke, accept/reject, proof of delivery OTP/photo, failed delivery, earnings, COD settlement, live location),
rider endpoints (role RIDER), feedback management, tickets (categories, priority, SLA, assign, internal notes, escalation), wallet + immutable ledger + admin credit/debit with approval + reconciliation + payment verification + settlement,
multi-channel notifications (SMS/Email/Push/In-app/WhatsApp via adapters, templates static + DB override, per-event routing, retry, delivery log, preferences honoured, OTP always sent),
reports/dashboard (sales, top products, AOV, peak hours, coupon performance, wastage, rider/chef performance, inventory valuation, GST, payment-mode; CSV/Excel export).
Extras: GST engine (CGST/SGST/IGST, HSN, invoice numbering per outlet/FY, FSSAI on invoice), refund/return workflow, scheduled/pre-orders + bulk orders, loyalty + referral,
CMS/banners/FAQ, global settings (fees, order-modify window, auto-cancel timeout), audit log, media service, expenses/day-end settlement, payment webhook + idempotency store.

# PART 6: INTERVIEW-GRADE DELIVERY
1. DATA VOLUME: `scripts/seed_bulk.py` (Faker + COPY): 200k customers, 1M orders, 5M order_items, 20M ledger/audit rows (configurable). ALL EXPLAIN evidence and load tests run on it.
2. DEPTH OVER BREADTH: fully implement and load-test four FLAGSHIP flows; everything else may be thin but working CRUD.
   (a) Checkout saga: idempotency, locking, payment adapter, compensations.
   (b) Dispatch: PostGIS nearest rider, SKIP LOCKED, assignment strategies, WebSocket tracking.
   (c) Inventory: FEFO, optimistic locking, concurrency tests, low-stock events.
   (d) Notifications: outbox -> Kafka -> per-channel consumers, retry topics, DLQ, replay.
   docs/FLAGSHIP_FLOWS.md: sequence diagrams, failure cases, benchmark tables for these four.
3. INTERVIEW DOCS (write as you build): docs/design/01-requirements (functional, non-functional, out of scope), 02-capacity-estimation (QPS, storage/year, cache size, read:write ratio, Kafka partitions),
   03-architecture-c4 (mermaid context/container/component), 04-scaling-plan (what breaks at 10x/100x: shard by outlet, replicas, CDN, cache tiers, hot keys, partition count),
   ADRs for every major decision (JWT algorithm, presigned multipart, UUID v7, READ COMMITTED + explicit locks, outbox polling vs CDC, Kafka retry topics, Redis vs Kafka roles, saga orchestration vs choreography),
   docs/INTERVIEW_STORIES.md with 6 STAR stories using real metrics from this project (e.g. "product list 41 queries -> 3, p99 480 ms -> 35 ms").
4. TESTING PYRAMID: unit; integration with testcontainers (Postgres+PostGIS, Redis, Kafka, MinIO, OpenSearch); OpenAPI contract tests; Hypothesis property tests for pricing/tax/wallet invariants;
   Kafka tests (duplicate delivery, reordering, poison message -> DLQ, consumer crash mid-batch); load tests (k6/locust) with thresholds that fail CI on regression; coverage gate.

# PHASES (one at a time, wait for my "continue")
1. Skeleton, core (config, lifespan singletons, structlog, all middleware, DB profiler, Redis, locks, OTel), static_data files, base patterns, messaging scaffolding (envelope, producer, BaseKafkaConsumer),
   docker-compose (Postgres+PostGIS with profiling config, Redis, Kafka KRaft + UI, MinIO, OpenSearch, Jaeger, Prometheus, Grafana), Alembic, seeds, seed_bulk.py, docs skeleton, pattern demos 01-03
2. Auth: customer + admin JWT (rotation, reuse detection, blacklist, sessions), RBAC + permission decorator + Redis cache, rate limit + lockout
3. Outlets, catalog (Composite tree, variants, PostGIS zones), media + 200 MB multipart S3 flow, caching Proxy, coupons (Strategy), feature flags
4. Outbox publisher + retry/DLQ machinery + scheduler (leader election) + idempotent consumer framework, with failure-injection tests
5. Customer: addresses, product list, cart, CheckoutFacade + Builder + Saga, order modify (State), idempotency, Redis checkout lock
6. Payments (Abstract Factory + Adapter + Circuit Breaker), wallet + ledger with row locks, refunds, verification, HMAC webhooks
7. Order state machine, POS (Command), KOT (advisory-lock numbering, SKIP LOCKED pickup), kitchen, chef assign/revoke (Strategy), KDS WebSocket
8. Inventory (FEFO Strategy, optimistic locking), suppliers, purchase, recipes, deduction consumer
9. Delivery: riders, PostGIS allocation strategies, tracking (partitioned pings), settlement
10. Notifications (Factory Method + Observer + Template Method, per-channel consumer groups), feedback, tickets
11. Search (OpenSearch indexer consumer + trie fallback), reports (Template Method + CQRS read models), exports (Iterator), dashboard, audit, settings, CMS
12. Hardening: index review with EXPLAIN evidence, load tests, chaos script, SLO dashboards/alerts, threat model, zero-downtime migration example, k8s/CI, Postman export, final PATTERNS.md + README + interview docs

# FOR EVERY PHASE OUTPUT
- Folder tree, full code following Parts 2-4, migrations, seed updates, permission list added, Kafka topics/events added
- Pattern map for the phase (pattern -> file -> reason) + mermaid sequence/state diagram of the main flow
- Sample curl requests/responses
- Edge cases handled: concurrency, double submit, duplicate/reordered events, partial failure, rollback

# ACCEPTANCE CRITERIA (show proof, not claims)
- Customer token rejected on admin routes and vice versa; refresh-token reuse revokes the family (tests)
- Product list endpoint <= 3 SQL queries (visible in access log + `X-DB-Query-Count`); N+1 detector fires on a deliberately bad endpoint in tests
- Every index in INDEXES.md has EXPLAIN (ANALYZE, BUFFERS) before/after on the bulk dataset
- Concurrency tests from 2.7 pass
- 200 MB multipart upload succeeds; RSS stays flat in the streamed fallback; stale uploads aborted by the scheduler
- Kafka: duplicate message processed once; out-of-order events handled; poison message lands in DLQ and replays via script; consumer lag metric visible; one trace spans checkout end-to-end
- Chaos: kill Kafka -> orders still accepted and outbox drains after recovery; kill Redis -> API degrades gracefully; kill payment mock -> circuit breaker opens and saga compensates
- Cache hit ratio logged; invalidation test (admin edits product -> customer list and OpenSearch refresh)
- All 15 patterns have a demo, real usage, a test, and a PATTERNS.md entry; Saga/CQRS/Outbox/Circuit Breaker/Bulkhead documented with failure tests
- ruff + mypy strict + pytest green in CI; k6/locust thresholds enforced; docs/PERFORMANCE.md shows before/after numbers