# Progress

## Status

| Phase | Scope | Status |
|---|---|---|
| **1a** | Skeleton, config, lifespan singletons, structlog, SPEC 2.2 middleware, DB profiler, two surfaces + Swagger, health, static_data, demo 01, minimal compose (Postgres + Redis) | **Done (2026-10-01)** |
| **1b** | Full compose with profiles, async Alembic + extensions, UoW, locks, OpenTelemetry, messaging scaffolding + demo, static_data content, base classes, seed_bulk skeleton, docs skeleton, demos 02-03 | **Done (2026-10-01)** |
| **2a** | Authentication for both surfaces (SPEC 2.1): accounts, sessions, JWT key rings, rotation + reuse detection, OTP, lockout, per-user rate limit, degraded modes | **Done (2026-10-02)** |
| **2a patch** | Session split (PK sid), admin per-request Postgres check, customer mirror retries + metric, `/metrics`, OTP HMAC binding + key rotation, seed refuses prod | **Done (2026-10-02)** |
| **2b** | RBAC: catalogue + roles + outlet-scoped assignments + overrides, `@require_permissions`, `PermissionCacheProxy`, no-escalation / super-admin rules, `@audit_log` + `audit_logs`, staff accounts | **Done (2026-10-02)** |
| **2b patch** | Admin invites (48 h single-use link + resend), race-safe last SUPER_ADMIN, self-modification ban, admin route-coverage test in CI | **Done (2026-10-02)** |
| **3a** | Outlets (PostGIS), category tree (Composite), products/variants/combos, per-outlet overrides (optimistic lock), admin + customer endpoints, CachedProductRepository (Proxy) + EventBus (Observer), indexes with EXPLAIN evidence | **Done (2026-10-02)** |
| **3b-1** | Media: S3 adapter, `file_uploads` + State machine, FileUploadFacade (presigned multipart init / resume / complete / abort, streamed fallback), ProtectedStorageProxy downloads + ranged proxy, product images via public bucket, stale-upload cleanup, ADR 0008 | **Done (2026-10-03)** |
| **3b-1 patch** | S3 lifecycle verified, bucket CORS from config (wildcards refused), public bucket hygiene (no listing, per-image prefix deleted on replace/remove), Kafka in CI with REQUIRE_KAFKA=1, `kyc:read` for sensitive uploads (audited) | **Done (2026-10-03)** |
| **3b-2** | Transactional outbox + publisher worker, `processed_events`, PROCESSING/FAILED states, media worker (BaseUploadPipeline: hash + signature + scan + image derivatives), ClamAV adapter + circuit breaker, READY-only product images with thumbnails, files.processed listener, reaper, metrics, ADRs 0009/0012 | **Done (2026-10-03)** |
| **3c Part 0** | Kafka retry hard cap + jittered in-consumer wait (no hot spin), uploaders see their own reject code, shared VirusScanner contract (mock + real ClamAV, nightly job), CI provably runs the Kafka tests | **Done (2026-10-17)** |
| **3c-1** | Coupons: pure CouponEngine (Strategy + Chain of Responsibility, basis points, largest-remainder allocation, BOGO, stacking), race-safe reserve / redeem / release under one row lock, validate (fixed 5-statement pipeline, uniform answers, throttle), admin CRUD / scopes / allowlist / report (outlet-scoped, audited, cached list), `coupon:manage` split, demo 12, ADR 0013 | **Done (2026-10-17)** |
| **3c-2 Part 0** | `migration_undo_log` (0013 edited in place; dev-DB reset documented), self-healing permission cache (startup fingerprint + 600 s TTL), validate lockout fallback when Redis is down (LRU+TTL, from scratch), scoped admin -> 404 on global coupons (every route), no permanently skipped tests | **Done (2026-10-17)** |
| **3c-2** | Feature flags: code registry + public aliases, fixed evaluation order with reason codes, sha256 bucketing, in-process snapshot (0 I/O) refreshed by pub/sub + poll + resync, last-known-good, admin API (kill ON-only vs unkill/update, explain, revert, history), customer endpoint, metrics, `coupon.rounding_v2` (half-even vs half-up, evaluated once per cart), ADR 0014 | **Done (2026-10-17)** |
| **4a** | Messaging: delay consumer (per-tier groups, pause / seek / resume, jittered x-not-before), forward-failure pause, rebalance listener, topic-config validation, IdempotentDbConsumer (prepare / apply) + explicit ordering (LAST_WRITE_WINS high-water / COMMUTATIVE), aggregate_version, DLQ ledger + replay script, lag exporter (outside), transient DB retry + 503 mapping, kill -9 / broker-restart tests, ADR 0015 | **Done (2026-10-18)** |
| **4b** | Scheduler: leader election (session advisory lock on a direct connection, idle_session_timeout + heartbeat), fenced runs (UNIQUE slot + lock epoch), deterministic schedules (DB clock, jitter, misfire policy), per-job locks shared with the manual scripts, SET LOCAL timeouts; the cron scripts as jobs; retention of 9 tables guarded by the broker's real record lifetime; alert rules; ADRs 0016 / 0017 | **Done (2026-10-19)** |
| **5a-1** | Part 0 (refresh-token pruning by own expiry, CI test-count gap + required-tests guard, INTERVIEW_STORIES, 8 pattern demos) + profile (contact change via OTP to the new contact, re-authenticated deletion with ports + tombstones) + addresses (cap, one default, IDOR) + cart (one outlet, atomic upsert, optimistic PATCH, guest tokens, merge, coupon reference, prune job, customer route coverage); GET /cart with availability, NO prices | **Done (2026-10-20)** |
| **5a-2** | Part 0 (verified-only silent linking, Mac/Linux gap explained, tombstone retention 24 months, linked/unlinked query parity, 2 stories) + pure pricing engine (decorated pipeline + Builder/Director, integer GST per line, place-of-supply setting, fee lines, thresholds, pricing_hash) + priced GET /cart and guest cart (<= 6 statements on 9 paths, 1 = 30 lines) + coupon re-evaluation with parity to validate + combo component availability; ADR 0018 / 0019; demos 04 / 07 | **Done (2026-10-20)** |
| **5b-1** | Part 0 (one combo rule on every path, real OrderPort + OrderHistory, order snapshot survives deletion) + checkout: Postgres idempotency keys, Redis lock (fail-open), validation chain, orchestrated saga (State pattern, one step per transaction, resumable, transient retries), COD coupon redeem, order snapshot (Builder) + OrderPlaced outbox, recovery job, order reads; ADR 0011 / 0021 | **Done (2026-10-23)** |
| **5b-2** | ONLINE payment inside checkout: PaymentGateway port + mock provider (own ledger / pool) + circuit breaker, PAYMENT_PENDING (parked) / PAYMENT_CAPTURED states, payments consumer (exactly once, capture wins, needs_refund), payment-timeout reconciliation, one live checkout per customer, one trace across Kafka, benchmark; ADR 0022 + 0011 addendum | **Done (2026-10-24)** |
| **5c** | Part 0 (Mac / Linux test lists diffed: identical, every test runs in a workflow; `scripts/ci_replay.py`; clock-skew preflight + teardown that never masks results; ONE cancel path) + order modify while PENDING (preview / modify with the price lock, post-redemption coupon mode, derived refund due, revisions as Memento) + cancel through OrderStateMachine (State) + order idempotency scope; ADR 0024 / 0025 | **Done (2026-10-25)** |
| **6a** | Part 0 (bulk seed sets coupon counters; verifier clean) + InfraFactory (Abstract Factory: local / cloud families, Settings refuse mismatches, Razorpay TEST keys only locally) + Razorpay adapter (idempotent orders and refunds, error mapping, breaker ignores refusals) + signed webhooks (2 secrets, replay, age) + payment verification (customer Checkout, admin audited) + refunds (plan under the order lock, issue outside any transaction, exactly once at the provider, the provider that took the money, REFUNDED via the state machine, cap + alerts); ADR 0026 / 0027 | **Done (2026-10-25)** |
| **6b** | Wallet: immutable double-entry ledger (append-only + balanced enforced by DB triggers, CHECK balance >= 0, one row lock, no hot system rows), top-ups on the mock (capture wins, reconciliation asks first), WALLET / wallet-first split checkout (saga step + reversal), refunds by destination (gateway first, then wallet; refund_to_wallet), maker-checker adjustments (audited, four eyes in the DB), daily ledger verification + alert, real deletion port; ADR 0028 | **Done (2026-10-26)** |
| **7a** | Outlet order flow (queue, accept / reject, hand moves, staff cancel, auto-reject job; ONE closing path shared with the customer cancel) + kitchen: KOTs per station from OrderConfirmed (consumer, COMMUTATIVE + DB-state gate), routing product -> category -> MAIN, gap-free numbers per outlet per day (advisory lock), KOT State machine, order follows its tickets, chef claim (SKIP LOCKED), auto-assign (Strategy), assign / revoke / undo (Command + command_log), everything audited; ADR 0029 | **Done (2026-10-26)** |
| **7b** | Live streams: KDS (`WS .../kitchen/stream`) + customer order status (`WS .../orders/{id}/stream`), fanned out across API processes by a `live-relay` consumer -> Redis pub/sub (ephemeral) -> one PSUBSCRIBE per process; first-frame auth, Origin check, re-auth / expiry, caps, bounded buffers, versioned frames + snapshots (degraded mode); station capacity (station row lock); sold out from the kitchen (the menu's own availability); the auto-reject cutoff; ADR 0030 | **Done (2026-10-26)** |
| **7c-1** | POS: cashier shifts (one open per cashier: partial UNIQUE, cash in / out), counter bills edited by undoable Commands (add / merge / change / remove, discount within the cap, hold / resume across cashiers, void) with LIFO undo in command_log, priced by the online engine (counter context, the discount as a one-off rule), sent to the kitchen as a POS order born CONFIRMED (OrderDirector.build_pos_order -> 7a KOTs); orders gain channel-conditional columns; ADR 0031 | **Done (2026-10-27)** |
| **7c-2** | POS payment (split: cash with change, card reference, UPI on the mock gateway with check / cancel, wallet with the customer's OTP bound to bill + amount; idempotent taps; no void after payment) + GST invoices (append-only, gap-free per outlet per FY by advisory lock, `SERIES/2627/000123`, Builder + Director, counter at full payment, online at DELIVERED by the `invoicing` consumer) + shift close (counted cash, variance reason, frozen Z-report, X-report, shift FOR SHARE vs close); ADR 0032 | **Done (2026-10-28)** |
| **8a** | Inventory: ingredients (whole base units) + recipes (BOM; combos via components; no recipe = untracked), the real StockPort (holds at checkout / counter send under stock row locks in item-id order: 100 buyers / stock 10 -> exactly 10), consumption FEFO / FIFO (Strategy, per item) by the `inventory-deduct` consumer when cooking starts (a cancel after cooking consumes, before releases), the append-only stock ledger (books replay), StockLow once per crossing, adjustments never below holds, the optimistic reorder level; ADR 0033 | **Done (2026-11-06)** |
| **8b-1** | Purchasing: suppliers + what they supply (head office; one preferred per item), purchase orders priced per pack (PoLifecycle State machine; four eyes: never the creator / submitter, API + DB CHECK), goods received against them (order row lock -> stock rows in item-id order; never over-received; Idempotency-Key = the receipt row) as costed, dated batches (batch total cost, valuation rounded once), GRN ledger rows, StockLow re-arm, GoodsReceived, reorder suggestions (a read); ADR 0034 | **Done (2026-11-09)** |
| **8b-2** | Wastage (by rule or a named batch, valued at batch cost without rounding drift, never below holds, append-only, list + totals per reason) + transfers between outlets (dispatch with Idempotency-Key -> IN_TRANSIT -> receive at the destination: batches keep use-by date, arrival and cost share; short = the source's TRANSIT_LOSS; or cancel back into the original batches; value conserved; a state machine, not a saga); ADR 0035 | **Done (2026-11-09)** |
| **8c-1** | Stock counts: full or cycle, BLIND while OPEN, nothing frozen (each line keeps the system quantity when counted; posting applies counted - system to today's stock), one live count per outlet (partial UNIQUE), CountLifecycle (OPEN -> SUBMITTED -> POSTED / CANCELLED), losses at batch cost by the item's rule, gains as COUNT batches at the newest shelf cost, never below holds, four eyes above Rs 2,000 or on unknown cost (not the opener / counters / submitter; API + DB CHECK), StockCounted; ADR 0036 | **Done (2026-11-10)** |
| **8c-2** | Part 0 (expired stock is not usable: ONE SQL predicate, outlet-local, DB clock, use-by inclusive, in holds / cooking / transfers / receiving; Mac-Linux gap explained, Kafka floor 4 -> 25) + par level (CHECK >= reorder, 422 PAR_BELOW_REORDER, target_source PAR / HEURISTIC, covered items not re-suggested), alert-only expiry watch (monotonic stage, UPDATE ... RETURNING + outbox in one transaction, SKIP LOCKED), morning low-stock digest (one per outlet-local day, UNIQUE dedupe), BATCH_COST valuation behind inventory:valuation_read (+ head-office summary), verify_inventory + drift gauge; ADR 0037 | **Done (2026-11-12)** |
| **8c-3a** | Part 0 (one ingredient resolution + one free-stock rule in SQL, shared by menu / add-to-cart / cart / hold; the hold's free read moved AFTER the lock: it oversold a waited-for change; holds = HELD only, no time expiry) + sold out from stock: a fresh per-page overlay on the cached menu (availability {available, reason}), add-to-cart / raise checks the requested quantity (409 OUT_OF_STOCK + capped max_available_qty), cart lines flagged, checkout answers the same 409; ADR 0038 | **Done (2026-11-12)** |
| **8c-3b** | Part 0 (fresh-overlay baseline under load: found + fixed variant_portions reading free stock per recipe row, 0041; every free-stock / recipe writer mapped to ONE choke point + architecture test; Mac / Linux gap; 8c-3a evidence into docs/explain) + the 8c-3a decisions patch (reason precedence documented, max_line_qty / current_line_qty, preview = modify on the NET per-ingredient increase, BLOCKING_PRIORITY + caused_by) + the menu overlay cache behind `menu.stock_overlay_cache` (default OFF): ids only, read-version-first + single flight, after-commit bumps, threshold-crossing detection in the hold's own statement (0042), recipe / combo edits lock the ingredients' stock rows, drift checker job + alert; ADR 0039 | **Done (2026-11-14)** |
| **9a** | Dispatch (flagship b): riders (profile, KYC, shifts, capacity), latest positions (newest wins, GiST), deliveries (State machine, one active per order, created at PREPARING by the `delivery-dispatch` consumer), a dispatch loop (FOR UPDATE SKIP LOCKED, one offer at a time, 30 s, DB clock), RiderAssignmentStrategy (NEAREST / LEAST_LOAD / MANUAL), accept / reject / pickup / deliver with a derived 4-digit code / fail / reattempt, dispatcher AssignRider / ReassignRider / RevokeRider (Commands, undo), DeliveryFacade, from-scratch geohash (measured, pre-filter off); ADR 0040 | **Done (2026-11-14)** |
| **9b-1** | Rider location history: the first partitioned table (monthly RANGE on recorded_at, UTC, no DEFAULT partition; BRIN with autosummarize; PK = rider + device time), the partition lifecycle as SECURITY DEFINER SQL functions (ensure ahead / drop past 90 days) run by a 6-hourly job + gauge + alert, batched ingest (one statement per batch, newest wins, too-old skipped, duplicates harmless), the dispatcher's pruned delivery track; ADR 0041 | **Done (2026-11-17)** |
| **9b-2** | Live delivery tracking: pings fanned out to Redis pub/sub after the commit (one Lua round trip: per-rider throttle across processes + publishes; still 5 statements), the dispatcher's map, the customer's delivery stream (ETA before pickup, a rounded position only after, never the rider's id), the rider's offer push through the live relay (DB-clock expiry, withdrawals told), a Strategy ETA, one serialization per frame in the hub; ADR 0042 | **Done (2026-11-19)** |
| **9c-1** | COD cash: collection at DELIVERED through the one payment-capture path, an append-only rider cash ledger (collection / deposit / variance / reversal) with stored balances + drift check, exposure-based COD cash limit at offer / assign, deposits at the owning outlet into the cashier's open POS shift (SETTLE / PARTIAL, stale-balance 409, Idempotency-Key), tracked shortfall, cash-held-too-long job; ADR 0043 | **Done (2026-11-20)** |
| **9c-2a** | Rider pay: earnings from versioned rate cards (the `rider-earnings` consumer, exactly once), pay facts measured once at the finish, a waiting room for deliveries with no card, failed-attempt pay only with proof at the door, the variance review (DEDUCT capped per pay period with the remainder carried / WAIVE / CONFIRM; four eyes in a trigger), maker-checker adjustments (expiry, large-amount permission, Idempotency-Key), verifier + pending sweep + expiry jobs; ADR 0044 | **Done (2026-12-01)** (written blind 2026-11-23; verified 2026-11-27..12-01: one 500 bug fixed) |
| **9c-2b-1** | Rider payouts, part 1: payout accounts (IFSC + last 4 only; never set by the rider; a 24 h hold after any change), maker-checker payout batches (the whole balance taken at the draft, one draft per outlet, four eyes in a CHECK, never approved by a rider it pays, large batches need head office, cancel / 72 h expiry give the money back, Idempotency-Key), numbered pay periods stamped on every ledger row by a trigger (a draft closes the period and resets the deduction cap), verifier + expiry job, `GET /rider/payouts`; ADR 0045 | **Done (2026-12-01)** (written blind 2026-11-25; verified with 9c-2a) |
| **9c-2b-2** | Rider payouts, part 2: the PayoutBank port + a simulated bank (own pool; outage / slow / refusal / pending / lost-answer switches) behind a circuit breaker and a timeout; accounts registered with the bank at the PUT (503 / 422, nothing saved); the `rider-payouts` Kafka consumer sending approved lines (claim -> call with no transaction -> settle; the line id is the transfer key); the `delivery.payouts_send` job (unsent, stuck: asked first, same key); a refused line FAILED and given back, the account flagged; COMPLETED batches with counts; verifier checks, alerts; ADR 0046 | **Done (2026-12-01)** (written blind 2026-11-26; verified with 9c-2a / 9c-2b-1; live run) |
| **9c-3** | Photo proof of delivery: an optional handover photo on DELIVERED / FAILED deliveries (the rider's own routes, from pickup until 30 min after the end, one per delivery claimed by ONE conditional UPDATE with no S3 call under the lock), scanned and re-encoded by the media pipeline and served ONLY as that clean copy on every route (EXIF / GPS never served), `delivery:photo_read` explicit-only + audited, the customer sees their own, PURGED after 30 days (`delivery.photos_purge`); pay never reads it; ADR 0047 | **Done (2026-12-01)** |
| 10-12 | SPEC "PHASES" (10 notifications, 11 search / reports, 12 hardening); Phase 9 (delivery) is complete with 9c-3 | Not started |

Checks at the end of 5b-2: `ruff check` / `ruff format --check` clean · `mypy --strict` clean (467 files) · **macOS: `REQUIRE_DB=1 REQUIRE_KAFKA=1 REQUIRE_CLAMAV=1 pytest -m "not nightly"` 853 passed, 2 skipped** (the 2 Linux-only memory tests) + 1 teardown ERROR of the S3 session fixture: `RequestTimeTooSkewed` from SeaweedFS after the Docker VM clock drifted (the laptop slept); the clocks re-synced, and the S3 tests + `test_uow` re-run green (22 passed), environment only · **Linux (CI image, `ci.yml` selection): 831 passed, 0 skipped** (the same 24-test gap: 21 `scan` + 3 Docker-only) · checkout / payment / saga / trace / query-count / concurrency / property tests (147 tests) **20/20 runs, 147/147 each** · 9 mutation checks (capture wins, ask-before-void, void on compensation, breaker counting, trace carrier, paid placement, failure column width, one-live-saga, mock pool) -> all KILLED (one first SURVIVED: story 25) · migration 0021 round-tripped on a fresh DB, no drift · promtool check + test (5 checkout rules) · EXPLAIN (payments) · live run with API + publisher + Kafka + payments worker + Jaeger (below) · benchmark (docs/PERFORMANCE.md).

Checks at the end of 5b-1: `ruff check` / `ruff format --check` clean · `mypy --strict` clean (453 files) · **macOS: `REQUIRE_DB=1 REQUIRE_KAFKA=1 REQUIRE_CLAMAV=1 pytest -m "not nightly"` 828 passed, 2 skipped** (the 2 Linux-only memory tests) · **Linux (CI image, `ci.yml` selection): 806 passed, 0 skipped** (the same 24-test gap: 21 `scan` + 3 Docker-only) · checkout, saga, query-count, concurrency and property tests (123 tests) **20/20 runs, 123/123 each** (run before migration 0020, an index-only change covered by both final full runs) · mutation checks: redeem after the order insert (deadlock: 44 deadlocks, caught by the zero-deadlock assertion) / no cart status-version check / compensation keeps the coupon / no stored 201 / combo rule removed at add time or in validate -> tests fail · migrations 0019 (fresh DB) and 0020 (food_verify) round-tripped, no drift · promtool check + test for the new checkout rules · EXPLAIN on 300k orders / 750k lines / 309k sagas (+ 0020 before / after) · live verification on food_verify (below).

Checks at the end of 5a-2: `ruff check` / `ruff format --check` clean · `mypy --strict` clean (419 files) · **macOS: `REQUIRE_DB=1 REQUIRE_KAFKA=1 REQUIRE_CLAMAV=1 pytest -m "not nightly"` 776 passed, 2 skipped** (the 2 Linux-only memory tests) · **Linux (CI image, `ci.yml` selection): 754 passed, 0 skipped** (the 24-test gap is the same 21 `scan` + 3 Docker-only tests as in Part 0) · property, query-count and concurrency tests (80: pricing + coupon Hypothesis, 18 statement-count cases, validate's 18 parity cases, cart + coupon races) **20/20 runs, 80/80 each** · mutation checks: float literal / forbidden import / rate-split CGST / unavailable lines priced / qty missing from the hash / linked uses not counted by the cart loader / combo rule removed -> tests fail · no migration · EXPLAIN of the 4 loader statements on 100k customers, 200k redemptions · live verification on food_verify (below).

Checks at the end of 5a-1: `ruff check` / `ruff format --check` clean · `mypy --strict` clean (376 files) · **macOS: `REQUIRE_DB=1 REQUIRE_KAFKA=1 REQUIRE_CLAMAV=1 pytest -m "not nightly"` 672 passed, 2 skipped** (the 2 Linux-only memory tests) · **Linux (CI image, `ci.yml` selection): 650 passed, 0 skipped** (the 3 Docker-needing tests deselected; `scripts/ci_required_tests.py` flags exactly those 3 there, as designed) · concurrency tests (8, incl. apply vs add in both orders) **20/20 runs** · migration 0018 round-tripped, no drift · mutation checks: no customer lock / no atomic upsert / no lock-session serialization -> tests fail · migration 0017 round-tripped (with a seeded GSTIN mismatch: LISTED, constraint left NOT VALID), no drift · EXPLAIN on 100k customers / 200k addresses / 55k carts · live verification on food_verify (below).

Checks at the end of 4b: `ruff check` / `ruff format --check` clean · `mypy --strict` clean (335 files) · **macOS: `REQUIRE_DB=1 REQUIRE_KAFKA=1 REQUIRE_CLAMAV=1 pytest -m "not nightly"` 606 passed, 2 skipped** (the 2 Linux-only memory tests) · **Linux (CI image, `ci.yml` selection, Kafka guard live): 584 passed, 0 skipped** (deselected: the broker-restart test and the promtool test, both need a Docker CLI the replay image lacks; both run on macOS and on GitHub runners) · every 4b test (44) **20/20 runs, 0 failures** after the fix of bug 1 below · mutation checks: no slot fence / no epoch fence / no lock-session serialization -> tests fail · migration 0016 round-tripped, no drift · promtool `check rules` + `test rules` · live verification on food_verify (two schedulers, kill -9, SIGSTOP, prune dry-run then real).

Checks at the end of 4a: `ruff check` / `ruff format --check` clean (336 files) · `mypy --strict` clean (331 files) · **macOS: `REQUIRE_DB=1 REQUIRE_KAFKA=1 REQUIRE_CLAMAV=1 pytest -m "not nightly"` 559 passed, 2 skipped** (the 2 Linux-only memory tests) · **Linux (CI image, `ci.yml` selection, Kafka guard live): 539 passed, 0 skipped** (the broker-restart test needs a Docker CLI the replay image lacks; it runs on macOS and on GitHub runners) · every Kafka test file (25 tests) **20/20 runs, 0 failures** after the two flaky tests were fixed · two-publisher ordering 20/20 · mutation checks: no head-of-aggregate rule -> reordering detected · migration 0015 round-tripped, no drift · live verification (ladder, pause, kill -9, DLQ replay script).

Checks at the end of 3c-2: `ruff check` / `ruff format --check` clean (318 files) · `mypy --strict` clean (313 files) · **macOS: `REQUIRE_DB=1 REQUIRE_KAFKA=1 REQUIRE_CLAMAV=1 pytest -m "not nightly"` 521 passed, 2 skipped** (the 2 Linux-only memory tests) · **Linux (CI image, `ci.yml` selection `-m "not nightly and not scan"`, Kafka guard live): 502 passed, 0 skipped** · `-m scan` (real ClamAV) 21 passed · concurrency-sensitive files (coupon races, flag refresh, flag optimistic lock, permission fingerprint, rounding ramp) 20/20 runs x 33 tests · mutation checks: no local apply / no `restore_from` / internal key in the customer response -> tests fail · migrations 0013 (edited) and 0014 round-tripped from a fresh DB, no drift · live run with two API processes.

Checks at the end of 3c-1: `ruff check` / `ruff format --check` clean (291 files) · `mypy --strict` clean (286 files) · **macOS: `REQUIRE_DB=1 REQUIRE_KAFKA=1 pytest -m "not nightly"` 447 passed, 4 skipped** (2 Linux-only memory tests, 2 by-design contract cases) · **Linux (CI image, host network, `GITHUB_ACTIONS=true` so the Kafka-count guard is live): 449 passed, 2 skipped, exit 0** · coupon concurrency file 20/20 runs (11 tests each) · mutation check (no row lock -> 50/50 reserved, tests fail) · nightly timing test passes locally · migration 0013 upgrade -> downgrade -> upgrade on test data and on the dev DB, no autogenerate drift · pytest-timeout 60 s per test · live curl walkthrough.

Checks at the end of 3b-2: `ruff check` / `ruff format --check` clean · `mypy --strict` clean (256 files) · **macOS: `REQUIRE_DB=1 REQUIRE_KAFKA=1 pytest` 347 passed, 2 skipped** (Linux-only memory tests) · **Linux (CI image, host network): 349 passed, 0 skipped, 0 warnings** incl. both memory tests, real Kafka and real ClamAV · migration 0012 round-tripped (twice), no autogenerate drift · live walkthrough with API + outbox publisher + media worker + Kafka + Jaeger + ClamAV.

Checks at the end of 3b-1: `ruff check` / `ruff format --check` clean · `mypy --strict` clean (235 files) · **`REQUIRE_DB=1 pytest`: macOS 312 passed, 2 skipped** (Kafka profile; Linux-only memory test) · **Linux (CI image, `--network host`): 313 passed, 1 skipped (Kafka)** incl. the 200 MB upload and the memory-flat streaming test · migration 0011 round-tripped, no autogenerate drift · SeaweedFS capability probe · live walkthrough on port 8001.

Checks at the end of 3a: `ruff check` / `ruff format --check` clean · `mypy --strict` clean (214 files) · **`REQUIRE_DB=1 pytest`: 270 passed, 1 skipped** (Kafka profile not running) · concurrent override test 20/20 runs · super-admin deactivation races 25/25 runs (125 crossed rounds) after the lock-order fix · migrations 0007-0010 round-tripped, autogenerate shows no drift · EXPLAIN on 5k products · live curl walkthrough on port 8001.

Checks at the end of 2b: `ruff check` / `ruff format --check` clean · `mypy --strict` clean (172 files) · **`REQUIRE_DB=1 pytest`: 207 passed, 1 skipped** (Kafka profile not running) · concurrent-refresh test 20/20 consecutive runs · migrations 0003-0006 round-tripped on dev data, autogenerate shows no drift · live curl walkthrough on Postgres + Redis.

Checks at the end of 2a: `ruff check` / `ruff format --check` clean · `mypy --strict` clean (140 files) · **`REQUIRE_DB=1 pytest`: 158 passed, 1 skipped** (Kafka profile not running), 31 of them `db` tests on a throwaway Postgres · live curl walkthrough on real Postgres + Redis with RS256 keys.

Checks at the end of 1b: `ruff check` and `ruff format --check` clean · `mypy --strict` clean (95 files) · **pytest 92 passed** (89 unit/integration + 3 infra against compose: migrations, advisory lock, Kafka) · all four profiles brought up healthy · Kafka produce/consume/retry/DLQ verified · traces verified in Jaeger.

---

## Phase 4a Part 0: outbox order with two publishers

Two publishers with `FOR UPDATE SKIP LOCKED` keep per-aggregate order. A round claims only each aggregate's head (the
lowest unpublished `seq`). The next event becomes the head only after the previous one was acked AND committed, so
event n+1 is never sent before event n was acked. Tested: `tests/integration/test_outbox_ordering.py` (2 publishers,
20 x 15 events, random ack delays, 15 % failed sends re-claimed; real Kafka per-key order; 20/20 runs). Mutation check:
without the head rule, "seq 161 sent before seq 141 was acked".

**Found: a producer-side rule.** `seq` is assigned at INSERT, so two transactions emitting events for the same aggregate
WITHOUT serializing on it can commit in the opposite order and be published inverted (the probe got seq 2 before 1).
Rule: emit an aggregate's events in the transaction that holds its row lock. Every producer today complies
(`file_uploads FOR UPDATE`); `aggregate_version` (read from the row in that transaction) makes it structural. ADR 0009.

## Phase 4a: what was built

### Data (migration `0015`, reversible, no drift)
* `consumer_offsets_by_aggregate (consumer, aggregate_type, aggregate_id) -> version`: the LAST_WRITE_WINS high-water.
* `dead_letters`: the DLQ ledger; unique position, partial ARRIVED index.
* `dlq_replays`: one row per run (actor, note, filters, offsets).
* `outbox_events.aggregate_version` and `file_uploads.event_version` (metadata-only default).

### Code
| Area | Files |
|---|---|
| Delay consumer | `messaging/consumer_loop.py`: base group + `{group}.retry.5s/1m/10m` delay groups as tasks of ONE process; a not-due head pauses its partition, seeks back, resumes at x-not-before; polling continues while paused; commits only fully processed offsets; rebalance listener waits for the in-flight record; RoundRobin assignor; deferred commit on a transient broker error. |
| Retry policy | x-not-before = delay x (1 +- 20 %) computed once by the forwarder; `KAFKA_RETRY_DELAY_SCALE` for tests (refused in prod); hard cap 4 attempts. |
| Template | `messaging/base_consumer.py`: mandatory `ordering` (class creation fails without it), unsupported schema_version -> DLQ, forwarding keeps original bytes + headers (only `x-*` added; `x-original-traceparent`), `ForwardFailedError` -> pause + no commit + `kafka_consumer_forward_failures_total`. |
| Framework | `messaging/idempotent.py`: `IdempotentDbConsumer` (dedupe -> prepare with NO transaction -> one short transaction: marker -> atomic high-water -> apply -> after_commit). Media pipeline split into prepare / apply_in / after_commit (no transaction across scan + thumbnails). |
| Envelope | write strict / read lenient (unknown fields ignored on decode); optional `aggregate_version`; `next_aggregate_version()`. |
| Topics | `messaging/topic_check.py`: retention minimums per kind, cleanup.policy, retry partitions; `kafka_create_topics.py` validates (`--fix`); every consumer loop refuses a misconfigured topic. |
| DLQ | `messaging/dlq_tracker.py` (ledger, arrivals metric), `messaging/dlq_replay.py` + `scripts/dlq_replay.py` (filters, actor + note required, dry run / acknowledge, original key + bytes + order, --rate, crash-safe, replay-count cap, retention guard, --confirm-prod). |
| Lag | `messaging/lag_exporter.py` + `workers/kafka_monitor.py`: lag and oldest-unprocessed age per group / partition measured from OUTSIDE; DLQ depth = ARRIVED rows. |
| DB transients | `core/db_errors.py` (40P01 / 40001 / 55P03 / 57014), `@retry_on_transient_db` (flag + coupon admin writes, version-guarded), 503 + Retry-After mapping instead of 500, consumers retry through the tiers. |

### Your amendments, as built
1. Separate group per tier, `{base_group}.retry.{tier}`, run as tasks in ONE worker process. Retry retention 3 days
   (minimum 1 day enforced), DLQ 14 days; validated in the creation script and at consumer startup.
2. `ordering = LAST_WRITE_WINS | COMMUTATIVE` is required on every consumer class (TypeError otherwise). The
   high-water is ONE atomic statement; no row means STALE. `aggregate_version` comes from the aggregate's own column,
   in the outbox transaction. Classification table in ADR 0015.
3. Delay consumer: polling continues while paused (6 s paused against a 3 s max.poll.interval: 15 polls, 0 rebalances);
   +-20 % jitter computed once; clock-skew tolerance documented. The rebalance listener commits only fully processed
   offsets. Forwarding keeps the original bytes and headers (tested with an unknown JSON field and a custom header).
   A failed forward means no commit, a paused partition, an alert. Poison and unsupported schema go to the DLQ with
   no retry loop.
4. DLQ replay: `--error-reason`, `--actor` and `--note` required, `--confirm-prod`, original key, order per partition,
   `--rate`, replayed offsets recorded (a re-run after a crash replays nothing twice), the `x-replay-count` cap
   unless `--force`, and the replay window bounded by the dedupe retention (enforced).
5. Two phases; external side effects only via outbox command + provider idempotency key (ADR 0015 rule);
   processed_events keyed by (consumer_name, event_id); `idle_in_transaction_session_timeout` asserted for the app
   role; envelope read-lenient.
6. Lag from a SEPARATE exporter (admin client) + oldest-unprocessed age; DLQ depth = arrived minus
   acknowledged-or-replayed (DB) + arrival-rate metric.
7. Deadlocks: whole-transaction retry 3x with jitter for safe-to-repeat writes, then 503 + Retry-After; 55P03 and
   57014 mapped too; consumers raise into the retry tiers.
8. Tests: real `kill -9` subprocess after the side effect and before the commit, poison bytes, DLQ publish failure,
   broker restart mid-consume, two-publisher ordering; no fixed sleeps (polling with timeouts); 20 runs.

### Bugs found and fixed while verifying
1. **Fresh test groups replayed shared topic history** (hundreds of old records, slow, wrong counts). Every Kafka test
   now gets a private topic family. The old infra test was the flaky one in the first 20x run (3/8 timeouts as the
   demo topic's poison history grew): now isolated, 0.4 s instead of up to 30 s.
2. **`partitions_for_topic()` is empty for unsubscribed topics** and **`seek_to_beginning()` reported the END
   position** right after (aiokafka 0.14). Both made the DLQ replay read nothing. Partitions now come from the admin
   client, plus an explicit seek to the beginning offsets.
3. **`offset` is a reserved word in SQL**: `dead_letters` columns renamed `kafka_partition` / `kafka_offset` (0015 is
   unshared; regenerated).
4. A commit failing during a broker restart would have crashed the loop task. It is now deferred to the next batch.
6. **The topic-guard test raced the broker**: `alter_configs` propagates asynchronously, so the consumer sometimes started
   before the short retention was visible and never raised. The test now polls until the change is visible and bounds
   the run (10/10 alone, then part of the 20/20).
5. A replayed message from a retry tier went back to the tier: replays now target `base_topic()`.

### Decisions (please review)
- The DLQ tracker is a raw loop, not a BaseKafkaConsumer: DLQ records are often undecodable on purpose, and the
  template would dead-letter them again.
- LAST_WRITE_WINS events without `aggregate_version` (pre-0015 events, unversioned aggregates) are applied with
  idempotency only.
- The pipeline's `claim` keeps its own short commit inside `prepare` (UPLOADED -> PROCESSING is safe to repeat: PROCESSING
  means resume).
- `@retry_on_transient_db` is applied only to version-guarded admin writes; Phase 5 adds it to Idempotency-Key writes.

### Live verification (2026-10-18, real Kafka, database food_verify)
- Ladder (scale 0.01): attempt 1 at 06:04:47.187 -> 5 s tier at 47.704 (not-before 47.230) -> 1 m tier at 48.735
  (48.416) -> 10 m tier at 55.808 (55.620) -> DLQ; nothing ran early.
- Paused 6 s with max.poll.interval 3 s: 14 polls during the pause, 0 rebalances.
- `kill -9` after the side effect committed, before the offset commit: effects=1, redelivery DUPLICATE.
- `scripts/dlq_replay.py`, 3 seeded dead letters: dry run (3 matched, 0 done) -> real run (3 replayed) -> re-run
  (0 done, 3 skipped "already replayed"); ledger REPLAYED x3 by verify@example.com; `dlq_replays` rows
  (dry_run t / 0), (f / 3 offsets), (f / 0 replayed, 3 skipped).

## Phase 5a-1: what was built

### Part 0
| Item | Result |
|---|---|
| Refresh-token pruning by own expiry | New `retention.refresh_tokens` policy: ROTATED tokens with `expires_at` + `REFRESH_TOKEN_PRUNE_GRACE_HOURS` (24) in the past, whatever the session state (PK range on the UUIDv7 jti). Unexpired used tokens stay. Tests: reuse of an unexpired rotated token still revokes the family; an expired rotated token of a LIVE session is pruned and its replay is a clean 401 `TOKEN_INVALID` (never 500); within the grace it is kept. |
| Mac vs Linux test count | Collected 611 (Mac, `-m "not nightly"`) vs 590 (Linux, `ci.yml` `-m "not nightly and not scan"`): the difference is EXACTLY the 21 `scan` tests (real-ClamAV contract cases + 1 media test), which run in `clamav.yml`. No Linux-only tests. **CI log: this folder is not a git repository, so there is no GitHub Actions run to read.** Added instead: `ci.yml` writes `junit.xml`, `scripts/ci_required_tests.py` FAILS the job if any of 6 required tests (broker restart, kill -9, 2 x promtool, 2 x SIGSTOP) is missing / skipped / failed, and the report is uploaded as an artifact. Verified locally (all 6 passed -> exit 0) and in the Linux image (the 3 Docker-needing ones deselected -> it reports exactly those 3). **Push and check the first run.** |
| INTERVIEW_STORIES.md | 11 stories (the 6 requested + the frozen-leader one, the consumer-shutdown cancellation found in Part 0, and the 5a-1 bugs below). |
| Pattern demos | 05 Adapter, 06 Facade, 08 Composite, 09 Proxy, 10 Iterator, 11 Observer, 14 State, 15 Template Method: 49-60 lines each, stdlib only, one test each (`tests/unit/test_pattern_demos_core.py`); PATTERNS demo column updated. 04 Builder / 07 Decorator: 5a-2; 13 Command: Phase 7. |
| Found while doing Part 0 | **Consumer shutdown during a broker restart leaked aiokafka's own CancelledError** (story 7): `ConsumerLoop._stop_kafka()` now re-raises only a cancellation of its own task; the broker-restart test now asserts the restart lands mid-consume and waits for the broker before teardown (5/5). |

### Data (migration `0017`, reversible, no drift)
`customers.diet_preference` / `allergens`; `customer_addresses`; `customer_identity_tombstones`; `carts`; `cart_items`
(no price columns). CHECKs added NOT VALID then VALIDATED in an autocommit block: `otp_codes.purpose` (+ CHANGE_CONTACT,
REAUTH), `customers.diet_preference`, `customers.allergens`. `outlets`: `left(gstin, 2) = state_code` NOT VALID; existing
mismatches are LISTED as warnings and the constraint is validated only when there are none (tested with a seeded
mismatch). Indexes and EXPLAIN: `docs/INDEXES.md` (5a-1 section), `docs/explain/phase5a1_customers_cart.md`.

### Code
| Area | Files |
|---|---|
| Static data | `gst_states.py` (current codes; 25 / 28 / 97 / 99 excluded), `diet.py`, `cart.py` (statuses, line reasons) |
| Profile | `customers/profile_service.py`, `ports.py` (OrderPort / WalletPort, "none" until 5b / 6), `repository.py` (`lock_customer`, addresses), `schemas.py`, `router.py` |
| Addresses | `customers/address_service.py` (cap, default as 2 statements, promote on delete, serviceability) |
| Cart | `cart/models.py`, `repository.py` (race-free create, atomic `LEAST` upsert, lines view in ONE statement, id-ordered locks), `service.py` (rules, merge, coupon reference), `guest.py` (token + per-IP minute / day limits with an in-process fallback), `schemas.py`, `router.py` |
| Cross-cutting | `NoStoreMiddleware` (customer app: `/cart`, `/guest-cart`, `/profile`, `/addresses`, errors included); log redaction of address keys + guest token; DB profiler masks floats; outlet create / update validate the GST state and GSTIN prefix |
| Retention | `retention.carts` (TID walk: expired ACTIVE, MERGED / CHECKED_OUT after the grace), `retention.refresh_tokens` |
| Seed | `scripts/seed_bulk.py --preset customers` (`scripts/seed_customers.py`, server-side generate_series) |

### Your amendments, as built
1. **Default address:** two statements (unset, set) in one transaction under the customer-row lock. 20 concurrent
   set-default -> 20 x 200, exactly one default. Deleting the default promotes the newest remaining address (same
   transaction).
2. **No GiST on `customer_addresses.location`:** the zone lookup probes the zones' GiST index (EXPLAIN in
   INDEXES.md). Cap race: 20 concurrent inserts at count 9 -> exactly 1.
3. **Lock order** customer -> carts (id order) -> addresses, documented in CONCURRENCY.md and followed by merge,
   address writes and account deletion.
4. **GSTIN prefix == state code:** validated on write (schema + service + DB CHECK). The migration LISTS existing
   mismatches and does not fix them.
5. **Contact change:**
   - identical 202 body whether or not the contact is taken;
   - uniqueness decided at confirm (IntegrityError -> 409);
   - the OTP goes to the NEW contact, HMAC-bound to purpose + destination, and checked against the requesting
     customer (another account's code -> OTP_INVALID);
   - throttled per destination AND per customer;
   - success revokes every other session and writes `security.contact_changed` (masked);
   - CHECK swapped NOT VALID then VALIDATE.
6. **Deletion:**
   - re-auth in the request (password, or a fresh REAUTH OTP);
   - 409 when the OrderPort / WalletPort answer "open" / "balance" (test proves both are consulted);
   - keyed-HMAC tombstones with key id;
   - carts deleted, addresses soft-deleted, tokens revoked, phone / email freed (re-register tested).
7. **Coupon apply:** the SAME validate pipeline (same throttle counters, same `public_rejection` masking). Tests:
   - four masked reasons give byte-identical rejections on both endpoints;
   - 3 failures through the cart lock out validate AND the cart (429).
8. **Merge idempotency:** `merged_into_cart_id` + stored report; the same customer replays it, anyone else 404.
   Coupon: the customer's is kept; the guest's is adopted only if the customer has none.
9. **Guest token:** in the `X-Guest-Cart` header only (route test: no guest route accepts a token query parameter;
   the redaction test covers the header).
   - Missing token -> 401; unknown, malformed or merged -> 404.
   - Per-IP minute AND daily caps.
   - `no-store` on cart, profile and address responses, errors included.
10. **IDOR:** `address_id` on GET /cart (another customer's -> 404); carts per customer; every address route 404 for
    another customer.

### Bugs found and fixed while verifying (5a-1)
1. **Merge race loser answered 500:** after `rollback()` the code read the expired guest cart (async lazy load =
   MissingGreenlet). It now re-reads the row explicitly (story 8).
2. **Address coordinates in the SQL parameter log:** the DB profiler logged float parameters as-is. Floats are now
   masked (story 9).
3. **`no-store` missing on error responses:** it was set by a router dependency. It moved to middleware (story 10).
4. **Consumer shutdown cancellation leak** (Part 0, story 7).
5. **Test design:** the HTTP client staggered one token's requests, so the cap race never overlapped (mutation check
   caught it). The race tests now run at the service level (story 11).

### Second round of amendments (as built)
1. **Guest coupons:**
   - The "adopt the guest's coupon on merge" branch is REMOVED; merge keeps the customer's coupon only. Re-add it
     only if guest coupons are ever allowed.
   - `PUT /cart/coupon` without a customer token, and `PUT /guest-cart/coupon`, answer a fixed 401
     `LOGIN_REQUIRED` before the body is read: no lookup, no throttle counter.
   - Test: a real and an unknown code give identical status, body and `X-DB-Query-Count: 0` on both routes, and no
     `cpnfail` key appears in Redis.
2. **Apply rule:**
   - Evaluate + attach in ONE transaction holding the cart row FOR UPDATE.
   - A success replaces the attached coupon (one per cart; the engine's stacking is not exposed through the cart;
     ADR 0013 addendum) and bumps the version.
   - The same coupon again is idempotent (version unchanged); a rejection leaves the attached coupon untouched.
   - Only CODE failures count toward the throttle; `MIN_ORDER` comes back with `shortfall_paise` and does not
     count (4 x MIN_ORDER at limit 2, then a valid code applies).
   - Attach is advisory: 5b's reserve is authoritative.
   - Concurrent add + apply: 10 races per run, both orders exercised, version always = before + add + (1 if
     attached), 20/20 runs.
3. **Erasure in the deletion transaction** (ADR 0020):
   - Tombstones are written first.
   - The row is scrubbed: name "Deleted user"; phone, email, password hash, phone_verified_at, diet and allergens
     cleared (migration 0018: `phone` nullable, CHECK `phone_present`).
   - Addresses are HARD-deleted (soft-deleted ones too) and carts deleted.
   - Live sessions lose ip / user agent / device name, then every session is revoked.
   - `auth_sessions` of older (already revoked) logins: covered by `retention.auth_sessions` (pruned 30 d after
     expiry / revocation).
   - Tests:
     - after deletion, a scan of EVERY text-like column of EVERY table finds none of the old phone, email, name or
       address text (mutation: not scrubbing the name -> the scan fails);
     - re-registering with the same phone links the new account to the deleted one (`linked_customer_ids`), so
       per-user limits hit (validate: PER_USER_LIMIT; reserve: limit reached) and the first-order hook receives
       [new, old] (FIRST_ORDER_ONLY).
   - No avatar column exists yet (nothing to clear).

### Bugs found and fixed in the second round
- **Reserve's per-user check:** `customer_id = ANY (SELECT linked_customer_ids ...)` compares the uuid with each ROW
  (an array): `uuid = uuid[]` failed at runtime. Caught by the existing 50-attempt coupon race test; fixed with
  `unnest`, plus a reserve-level linked-identity test.

### Decisions (please review)
- **Guests cannot apply coupons** (accepted); guest routes answer a fixed `LOGIN_REQUIRED`.
- **Strict at attach, lenient later** (accepted, amended as above).
- **Linking happens when a phone is VERIFIED** (registration) or a contact change is CONFIRMED, not at lookup time:
  validate keeps its fixed statement count (the identity is read inside the existing usage statement). An optional,
  unverified registration email that matches a tombstone also links (it can only make the new account MORE
  limited).
- **`replace_cart=true` drops the coupon;** an emptied cart is unbound from its outlet (the coupon reference stays).
- **Every cart mutation bumps `version` and slides `expires_at`;** GET does not touch the cart.
- **Guest token errors:** missing -> 401, malformed / unknown / merged -> 404.

### Live verification (2026-10-20, food_verify, real uvicorn)
- **Register + address:** register (OTP) -> address inside a zone (state 29, default) -> serviceable (fee 3000,
  min order 19900, ETA 32 min).
- **Guest cart:** token of 43 chars, stored as sha256 only (1 row); 2 lines added via `X-Guest-Cart`.
- **Merge:** `{adopted: true, added_lines: 2, ...}`. A repeat gives the same report; the merged token's GET -> 404.
- **Coupon:** `LIVE5A...` -> `applied: true` (reference only); `NOSUCHCODE` -> masked `COUPON_INVALID` with empty
  detail.
- **`GET /cart?address_id`:** lines + coupon ref + `serviceable: true`, `priced: false`, `Cache-Control: no-store`,
  5 queries.
- **Unavailable line:** an outlet override made one line unavailable -> HTTP 200 with `UNAVAILABLE_AT_OUTLET` on that
  line.
- **Query count:** GET /cart with 1 line vs 30 lines (different products / categories): **2 queries both**
  (`X-DB-Query-Count` and the access log `query_count: 2`, db 0.54 / 1.12 ms).
  - 5a-1 has no address and no coupon on this path.
  - With an address and a coupon it was 5. The <= 6 budget on every path is 5a-2's test.
- **50 concurrent adds of qty 1 (real server):**
  - 50 x 200, qty 50, ONE cart row;
  - 50 more -> qty 60 (the cap configured for the run);
  - the read-back after 100+ requests from one IP in a minute hit the rate limiter (429).
- **Not shown (5a-2):** the priced breakdown, and the same cart priced for intra- vs inter-state addresses.
- **Second round, live:**
  - A guest's `PUT /cart/coupon` and `PUT /guest-cart/coupon`, real code and unknown code: 4 x `401 LOGIN_REQUIRED`,
    queries=0.
  - Customer apply -> version 3; the same again -> version 3 (idempotent); `HUGEMIN5A` -> `MIN_ORDER` with
    shortfall, version 3, the old coupon still attached.
  - Deletion -> the row reads `{"name": "Deleted user", "phone": null, "email": null, "password_hash": null}`;
    0 addresses; tombstones `PHONE/p1/...`, `EMAIL/p1/...`; the session revoked with ip / ua NULL.
  - Re-registering the same phone -> new account `01a157dd-2b1f`, `linked_customer_ids = 01a157dc-728a` (the
    deleted one).

## Phase 9c-3: photo proof of delivery (migration 0049; ADR 0047) - DONE (2026-12-01)

**Status: done (2026-12-01).** Built and verified the same day. Decisions taken with you
(all recommendations accepted, "ok"): DELIVERED and FAILED, optional, pay never reads it; the rider's own routes and a
feature-only category; from pickup until 30 minutes after the end, one per delivery; only the re-encoded copy,
`delivery:photo_read` for outlet / delivery managers and support agents (audited) + the customer + the rider; 30 days'
retention, not shortened by a customer's account deletion.

### What was built
* Migration 0049: `file_uploads` category + `delivery_photo`, state + `PURGED` (CHECK swaps NOT VALID -> VALIDATE);
  `deliveries.photo_upload_id` (nullable FK added NOT VALID -> VALIDATE) + CHECK `photo_has_rider`; CONCURRENTLY
  `uq_deliveries_photo_upload`, `ix_file_uploads_delivery_photo_live`; permission `delivery:photo_read`.
* Routes: rider `POST /rider/deliveries/{id}/photo` (start, 201 + one presigned URL), `.../photo/complete`,
  `GET .../photo`; staff `GET /outlets/{o}/deliveries/{d}/photo` (`delivery:photo_read`, outlet-scoped, audited);
  customer `GET /orders/{id}/delivery/photos`. `has_photo` on DeliveryOut and on the customer's delivery block
  (0 extra statements).
* Media: `served_object` (derivative-only rule for every route, the generic download-url / content proxy included),
  `allowed` on `init` (feature-only categories), delivery photos re-encoded like product images; the PURGED state
  (`TERMINAL_STATES` = "only a purge can move it": a READY upload is still never re-processed).
* Job `delivery.photos_purge` (hourly, SKIP LOCKED, 200 at a time). Settings: DELIVERY_PHOTO_WINDOW_MINUTES (30),
  DELIVERY_PHOTO_RETENTION_DAYS (30), DELIVERY_PHOTO_ORPHAN_HOURS (24).
* Tests: `test_delivery_photo.py` (6), `_concurrency.py` (3), `_db_guards.py` (2, app role),
  `test_delivery_photo_units.py` (11), `test_worker_model_metadata.py` (12: every worker in a fresh interpreter).

### Verification (2026-12-01)
* ruff / format clean (786 files), mypy strict clean (781), unit 647 passed, 1,506 collected.
* Migration 0049 up / down / up on a fresh DB: the downgraded schema and rows = 0048; `alembic check`: no drift.
* Integration 11 / 11; regression (media, catalog, delivery, RBAC, Swagger, rider pay / payouts) 123 / 123;
  concurrency x 20: 20 / 20.
* Mutation checks, all 6 caught (ADR 0047).
* EXPLAIN (`docs/explain/phase9c3_photo.md`, 100,000 deliveries with photos): claim 3.0 ms, purge queue 1.3 ms,
  customer photos 0.03 ms.
* **Found and fixed:**
  * a 500 when two starts raced: the loser read the upload's id after a rollback had expired the ORM row (a lazy load
    outside the async context); the id is now captured first (the concurrency test found it);
  * **the delivery worker could not create deliveries** with the new FK (`NoReferencedTableError`: that process never
    imported the media models; the API and the tests import everything). Found by the live run, fixed by importing
    the FK target in `delivery/models.py`; the new `test_worker_model_metadata.py` then found the same latent gap in
    the kitchen worker (`orders -> carts / coupons`, `checkout_sagas -> carts`), fixed the same way.
* **Live run** (real API, outbox publisher, delivery worker, MEDIA worker, scheduler, real Kafka, throwaway database
  `food_live9c3`, dropped): offered 1.6 s after PREPARING; a photo before pickup 409; the upload (GPS in the
  original) READY 1.1 s later through the media worker; a second photo 409; the rider, the manager and the customer
  each got a WebP with **no GPS**; a cashier 403; one audit row; 415 log lines: 0 errors, no presigned URL, filename,
  GPS, phone, password or code.
* food_verify migrated to 0049 (the EXPLAIN seed rolled back); dev `food` untouched at 0013.
* **Linux (`scripts/ci_replay.py`, the `ci.yml` selection): 1,482 passed, 2 failed, 22 deselected, required tests
  6/6.** Both failures are timing-sensitive tests of earlier phases, outside 9c-3, that failed under the full-suite
  load and passed 5 / 5 alone in the same Linux image:
  * `test_singleton.py::test_container_created_once_per_lifespan_and_closed` (a live S3 probe within 1 s; already an
    open item);
  * `test_pos_payments_concurrency.py::test_a_payment_waits_for_the_bill_lock` (7c-2): the test holds the bill lock
    for 0.5 s plus two checks; under load that passed the app role's 2 s `lock_timeout`, so the payment answered 503
    after 2,072 ms. The code is right (a waiting payment either gets the lock or a clean 503); the test's timing
    budget is too tight for a loaded machine.

### Open items
* Using the photo as attempt proof for pay (needs a person to review it): a product decision.
* Flaky under load (outside 9c-3): `test_a_payment_waits_for_the_bill_lock` should hold the lock for less than half
  of `lock_timeout` (release it right after the "blocked" check), like `test_singleton`'s S3 probe needs a looser
  timeout. Recorded, not changed in this phase.

---

## Phase 9c-2b-2: rider payouts, part 2: the bank (migration 0048; ADR 0046) - DONE (2026-12-01)

**Status: done (2026-12-01).** Written while Docker was down (2026-11-26) as the third unverified layer, then verified
bottom-up with 9c-2a and 9c-2b-1 (2026-11-27 .. 12-01). No fix touched migrations 0046-0048.

### Verification of 9c-2a, 9c-2b-1 and 9c-2b-2 (2026-11-27 .. 12-01)
Checks at the end: `ruff check` / `ruff format --check` clean (778 files) · `mypy --strict` clean (773 files) · unit
624 passed · 1,472 tests collected · **Linux (`scripts/ci_replay.py`, the `ci.yml` selection): 1,449 passed, 1 failed,
22 deselected, required tests 6/6.** The failure, `test_singleton.py::test_container_created_once_per_lifespan_and_closed`,
is outside 9c-2: its `/health/ready` probes the real S3 with a 1 s timeout and one probe was slow during the 21-minute
run; alone in the same Linux image it passed 5/5 (Mac 3/3). A pre-existing flaky test (open item below).

| Check | 9c-2a | 9c-2b-1 | 9c-2b-2 |
|---|---|---|---|
| migration up / down / up (fresh DB) | 0046: clean; downgraded schema = fresh 0045, seeded rows equal | 0047: clean; one CHECK printed differently after the downgrade (same three kinds) | 0048: clean; `alembic check` at head: no drift; no invalid index / unvalidated constraint |
| integration | 21 / 21 | 16 / 16 | 15 / 15 |
| concurrency, 20 runs in a row | 6 tests: 20 / 20 | 5 tests: 20 / 20 | 5 tests: 20 / 20 |
| mutation checks | 3 / 3 caught (one only after a new guard test) | 4 / 4 caught | 4 / 4 caught (the batch-lock one in 3 of 5 runs: a race) |
| real Kafka + `kill -9` of a real worker | earning committed, killed before the offset commit: DUPLICATE on redelivery, paid once (3/3) | - | killed mid-batch (1 PAID, 5 SENDING): redelivery sends nothing, the job asks then pays, one transfer per line, one COMPLETED (3/3) |
| alert rules (promtool) | - | - | passed (8 rules in delivery.yml) |

* **Found and fixed (code):** every rider adjustment request answered **500** (orjson refuses asyncpg's UUID class after
  `session.refresh`); `default=str` in `settlement.adjustment_data` and the same shape in `payouts._native`.
* **Found and fixed (tests):** the distance check vs the helper's flat-earth 4 km (3,975 m is right), a jsonb read as
  text, an untyped `ST_Project` parameter, a two-rider tie, the pay invariant's row-vs-subquery comparison (Postgres
  refuses it), a concurrency test that never consumed its second delivery, my first Kafka-kill test assuming lines
  stay APPROVED (a run claims 20 before calling the bank; rewritten around SENDING lines).
* **Added:** `test_a_riders_pay_figures_never_go_below_zero` (the mutation that dropped `CHECK earnings >= 0` broke no
  test); `test_rider_earnings_kafka.py` (2) + `earnings_crash_worker.py`; `test_rider_payouts_kafka.py` (1) +
  `payout_crash_worker.py` (the workers take the DSN from the environment, never argv); `publish_delivery_events`
  moved into `rider_pay_support`.
* **Statement counts** (tests and live agree): deliver 15 (unchanged), an earning 10 in the consumer, `GET
  /rider/earnings` 4, DEDUCT 11-13, adjustment request 8 / approve 13-14, draft 15 (1 or 4 riders), approve 12, cancel
  15, `GET /rider/payouts` 4, account PUT 7, settle PAID 6 / FAILED 10 / +3 to complete. Numbers in ADRs 0044-0046.
* **EXPLAIN** (`docs/explain/phase9c2_pay.md`, `scripts/explain_rider_pay.sql`, seeded in one transaction on food_verify
  and rolled back): every payout path reads only the open lines through ix_rider_payout_lines_open (70 of 120,600:
  0.03-3.7 ms); the earnings read 0.16 + 0.05 ms at 235,170 rows; **the variance review queue 31 ms at 20,001
  variances: it reads the outlet's whole history** (open item in ADR 0044).
* **Live run** (2026-12-01): the real API (:8011), outbox publisher, delivery worker and scheduler, real Kafka, on a
  fresh throwaway database `food_live9c` at 0048 (the test helpers assume an empty database; re-running them on
  food_verify collided on fixed SKUs / staff emails, so the run moved after a first attempt, see below). Through the
  real processes only (the driver used HTTP and read the DB; it consumed nothing and ran no job):
  * a card; a COD delivery offered 0.5 s after PREPARING (worker: delivery creation + dispatch loop); its EARNING
    10,000 recorded 0.5 s after DELIVERED (worker: `rider-earnings`);
  * the cash counted 2,000 short at the counter -> the variance in the review queue -> DEDUCT 2,000 by a manager
    (not capped) -> balance 8,000; a draft then correctly answered 409 RIDER_PAYOUT_NOTHING_TO_PAY (below the
    Rs 100 minimum);
  * a +5,000 earnings adjustment: the requester approving their own -> 403, a second manager -> APPROVED, 13,000;
  * the account PUT registered with the simulated bank (reference kept, last 4 only); draft 13,000 (1 line) ->
    approved -> **paid by the worker's `rider-payouts` consumer 0.6 s later**: PAID, 1 attempt, 1 transfer, batch
    COMPLETED, the rider sees PAID and a balance of 0; RiderPayoutCompleted published;
  * the scheduler ran the new jobs (`payouts_send`, `earnings_pending`, `adjustments_expire`, `payouts_expire`):
    SUCCEEDED, nothing left to do;
  * `verify_rider_earnings.py` and `verify_rider_cash.py`: 0 problems;
  * the four logs (352 lines): 0 errors / warnings / tracebacks; **no** account number, holder name, IFSC, bank
    reference, password, customer phone, OTP / delivery code or rider position (searched; a positive control found
    the payout events, which carry ids and counts only).
* **Side effects on food_verify** (the verification database; dev `food` untouched at 0013):
  * migrated 0045 -> 0048;
  * the first live attempt's scheduler ran `orders.auto_reject` (200 stale PENDING orders from earlier runs rejected)
    and `coupons.release_expired` (20,000 released);
  * that attempt left one outlet (`01a230c9-ccef...`) with an order at PREPARING and its delivery UNASSIGNED; its
    rider was set off duty.
* Throwaway databases `food_mig9c`, `food_mig9c_ref`, `food_live9c` dropped; the DSN files deleted.

Decisions taken with you before the build (all recommendations accepted, 2026-11-26): the full number goes to the
bank once at the account PUT (bank down -> 503, nothing saved; 9c-2b-1 accounts skipped as ACCOUNT_NOT_REGISTERED
until entered again); a refused transfer -> FAILED, the money back, the account flagged (ACCOUNT_FAILED) until entered
again, no automatic retry; a batch COMPLETED when every line is PAID or FAILED (with counts); one sub-phase.

What passes without a database: `ruff check` / `ruff format --check` (774 files), `mypy --strict` (769 files), all
unit tests (624 passed; 17 new in `test_rider_payout_bank_units.py`), 1468 tests collected, `alembic heads` = 0048,
the app builds with the `/debug/mock-bank/*` routes (dev / test, local family) and the admin OpenAPI.

### What was built (unverified)
* Migration 0048:
  * accounts: `beneficiary_ref`, `failed_at` / `failure_code`;
  * batches: COMPLETED, paid / failed counts and sums, `completed_at`; decided_shape / four_eyes cover COMPLETED,
    new CHECK settled_shape;
  * lines: SENDING / PAID / FAILED, `beneficiary_ref`, `attempts`, `sent_at`, `bank_ref`, `failure_code`,
    `settled_at` + shape CHECKs; `ix_rider_payout_lines_open` (CONCURRENTLY);
  * the simulated bank's tables (`mock_bank_beneficiaries` keeps IFSC + last 4 only, `mock_bank_transfers`,
    `mock_bank_control`).
* Code, consumer, job, alerts: see ADR 0046.
* Changed in 9c-2b-1 code:
  * `set_account` calls the bank first; the audit snapshot gains `registered`;
  * the draft's two new skip reasons and the line's `beneficiary_ref` snapshot;
  * `BATCH_LINE_STATUS` maps a batch status to a SET of line statuses (the verifier's SQL is generated from it);
  * the 9c-2b-1 unit tests (plan reasons, 0048's status sets, the verifier map) and `pay_invariant` (line statuses
    by batch, FAILED given back, counts, one PROCESSED transfer per PAID line);
  * the test DB truncation now also empties the simulated bank's tables.
* Tests:
  * `test_rider_payout_bank.py` (12);
  * `test_rider_payout_bank_concurrency.py` (5);
  * `test_rider_payout_bank_db_guards.py` (3, as the app role);
  * `test_rider_payout_bank_units.py` (17);
  * `tests/infra/test_alert_rules.py`: delivery.yml now 8 rules (+ 2 promtool unit tests), needs Docker.

### Open items
* A real bank adapter and its webhook, when payments stop being simulated (the cloud family answers 503 to account
  PUTs and holds approved payouts until then: `RiderPayoutStuck`).
* TDS on payouts (gross today); telling riders they were paid (Phase 10, from `RiderPayoutCompleted`).
* The batch-lock mutation is caught only when the race happens (3 of 5 runs): a deterministic barrier in that test
  would make it certain.
* Pre-existing, outside 9c-2: `test_singleton.py` depends on a live S3 answering within 1 s (flaky under load).

---

## Phase 9c-2b-1: rider payouts, part 1 (migration 0047; ADR 0045) - DONE (2026-12-01)

**Status: done (2026-12-01).** Written while Docker was down (2026-11-25), verified with 9c-2a and 9c-2b-2: results in
the 9c-2b-2 section above and ADR 0045. Found: `payouts._native` had 9c-2a's orjson pattern (fixed before its tests
ran, so never observed failing).

Decisions taken with you before the build: split 9c-2b in two (this, then the bank); the money leaves the balance at
the DRAFT; a manager sets accounts by hand with a 24 h hold (no second approver for account changes); manual batches
only; minimum payout Rs 100.

What passes without a database: `ruff check` / `ruff format --check` (765 files), `mypy --strict` (760 files), all
unit tests (607 passed; 19 new in `test_rider_payout_units.py`), 1431 tests collected, `alembic heads` = 0047, the
admin app builds and its OpenAPI lists the 7 new operations.

### What was built (unverified)
* Migration 0047:
  * `riders.pay_period`;
  * `rider_payout_accounts`, `rider_payout_batches` (CHECK four_eyes, one DRAFT per outlet), `rider_payout_lines`;
  * the ledger: kinds PAYOUT / PAYOUT_REVERSAL (kind widened to 16), `payout_line_id` + CHECKs, `pay_period` +
    the stamping trigger, `uq_rider_earnings_ledger_payout_line` (CONCURRENTLY);
  * four permissions.
* Code, routes, job: see ADR 0045.
* Changed in 9c-2a code:
  * `GET .../earnings` `period` now has `number`;
  * the verifier's `balance` check is period-aware;
  * `pay_invariant` in the test support is period- and payout-aware;
  * a 9c-2a test's expected `period` dict got `number: 1`;
  * the 0046 kinds test checks 0046's three kinds (0047's five are checked in the new unit file).
* Tests:
  * `test_rider_payouts.py` (12);
  * `test_rider_payouts_concurrency.py` (5);
  * `test_rider_payouts_db_guards.py` (4, as the app role);
  * `test_rider_payout_units.py` (19).

### Open items
* CA / HR: TDS on payouts (gross today), the payout schedule.
* Accounts entered before 9c-2b-2 must be re-entered then (no number is kept to register with the bank). 9c-2b-2:
  done by design: such accounts are skipped as ACCOUNT_NOT_REGISTERED (ADR 0046).

---

## Phase 9c-2a: rider pay (migration 0046; ADR 0044) - DONE (2026-12-01)

**Status: done (2026-12-01).** Written while Docker was down (2026-11-23), verified 2026-11-27 .. 12-01 with 9c-2b-1 and
9c-2b-2: results in the 9c-2b-2 section above and ADR 0044. Found: every adjustment request answered 500 (fixed);
`CHECK earnings >= 0` was untested (a guard test added); the review queue reads the outlet's whole variance history
(31 ms at 20,000: open item).

Before Docker came back, what passed without a database: `ruff check` / `ruff format --check` (758 files), `mypy --strict` (753 files),
all unit tests (incl. the 400-case pay parity property test, Python-side, and the compiled SQL of the pay facts).
`tests/infra/test_alert_rules.py` needs promtool in Docker: not run.

### The design questions (answered in ADR 0044; "changed" = the code was changed for the answer)
| # | Question | Answer |
|---|---|---|
| 1 | Earning idempotency | `UNIQUE (delivery_id, kind)` on `rider_earnings_ledger` (was a partial unique index on delivery_id; **changed**). With the dedupe marker and an existence check under the rider lock, an at-least-once redelivery cannot pay twice even without `processed_events`. The consumer declares `ConsumerOrdering.COMMUTATIVE` (+ a DB-state gate). |
| 2 | Which card | By the delivery's **`finished_at`** (the DELIVERED / FAILED instant), never the consumer's clock or `accepted_at`: the outlet's newest card with `effective_from <= finished_at`. The EARNING stores `rate_card_id`, `straight_m` and every input in `breakdown` (base, per-km, included m, road factor, road m, outcome, attempt proof, finished_at, rule). Cards are append-only; a publish takes the outlet's rate-card advisory lock EXCLUSIVE and reads the clock after the wait, pricing takes it SHARED, so a new card can never start before a delivery already priced. Test: `test_a_new_card_never_changes_a_past_earning` (also moves the outlet 5 km). |
| 3 | No rate card | **Changed.** The first version wrote an EARNING of 0 (`{"unpriced": "NO_RATE_CARD"}`) into the append-only ledger, fixed later by an adjustment (a complete ledger, one table fewer). Now the delivery waits in the mutable `rider_earnings_pending` (metric `rider_earnings_total{outcome="pending"}`, gauges, alert `RiderEarningsWaitingForCard`) and is priced automatically: the card publish prices up to 500 in its transaction, the `delivery.earnings_pending` job (10 min) the rest; both idempotent, the row deleted with the earning's write. A back-dated card is allowed only BEFORE the outlet's earliest card, so it can only cover waiting deliveries. |
| 4 | Distance, failed attempt | "Road km" = the straight line outlet -> drop-off x the card's road factor (an estimate; the GPS path is never used). **Changed:** the straight line is now measured ONCE in the finishing UPDATE (`deliveries.straight_m`, PostGIS geodesic, 0 extra statements) instead of at consume time. Failed-attempt pay needs proof captured at the fail: a door reason (unreachable / wrong address / refused / unsafe) AND a fix received by the server within 300 s and within 150 m of the drop-off (`attempt_m`, `attempt_proven`); otherwise 0 (an adjustment can grant it). Only a distance is stored, never a position. |
| 5 | Deduction | The cap's base is the **pay period** (RIDER_DEDUCTION_MAX_PCT of `earned_period_paise` minus `deducted_period_paise`, never above the balance). The DEDUCTION row is negative; CHECK `earnings_balance_paise >= 0`. **Changed:** a DEDUCT above the cap now deducts the cap and the REMAINDER stays open on the variance (carried forward, `capped: true`) instead of a 409; only the amount deducted lowers `shortfall_open_paise`; same transaction, rider lock first. A cap of 0 is 409. |
| 6 | Lock order | Written in CONCURRENCY.md: rate-card advisory -> order -> delivery -> offer -> adjustment -> rider -> variance row -> POS shift. Resolve = rider -> variance row (it never takes a POS shift); deposit = rider -> POS shift; both take the rider first, **no code change needed**. New test: a deposit and a resolve of one rider at once (20 runs: 20 / 20, 2026-11-30). |
| 7 | Maker-checker | Requester != approver and not the rider: CHECKs `four_eyes` / `not_the_rider` in the DB (a CHECK, not a trigger: nothing to bypass), plus the API. Decided once: row lock + version + status. **Added:** expiry (`expires_at` = request + 7 days, fixed on the row; 409 RIDER_ADJUSTMENT_EXPIRED; hourly job marks EXPIRED), large amounts (> Rs 2,000 needs `rider_pay:adjust_approve_large`: ADMIN, ACCOUNTANT), Idempotency-Key on request / approve / reject (staff keys, scope `rider_pay`; same key replays, a new key on a decided adjustment -> 409). |
| 8 | Tool versions | ruff 0.16.9, mypy 2.3.1, pytest 9.1.1, pytest-asyncio 1.4.0, pytest-timeout 2.4.0, hypothesis 6.168.3 pinned with `==` in `pyproject.toml` (uv.lock re-resolved offline, no version changed; CI already uses `uv sync --frozen`). |

**Unrelated to this phase:** `alembic/env.py` got a one-line typing fix (`include_object`'s `name` typed) because
mypy 2.3.1 flagged it; behaviour unchanged.

### What was built (unverified)
* Migration 0046 (edited in place: unshared, never applied): riders' earnings columns + CHECKs; deliveries'
  `straight_m`, `attempt_m`, `attempt_proven` (nullable, metadata-only) + CHECKs; `rider_rate_cards`,
  `rider_earnings_ledger` (append-only triggers; UNIQUE (delivery_id, kind)), `rider_earnings_pending`,
  `rider_adjustments` (expires_at, EXPIRED); cash ledger RESOLUTION / ADJUSTMENT kinds and the resolution trigger;
  idempotency scope `rider_pay`; six permissions; two concurrent indexes.
* Code, routes, jobs, alerts: see ADR 0044. Tests: `test_rider_pay.py` (15), `test_rider_pay_concurrency.py` (6),
  `test_rider_pay_db_guards.py` (4, as the app role), `test_rider_pay_parity.py` (1: 407 cases executed by Postgres),
  `test_rider_pay_units.py` (9).

### Open items
* The variance review queue reads the outlet's whole history (31 ms at 20,001 variances, ~10 years of one outlet):
  a mutable open-variances table or a bounded window when it matters (ADR 0044).
* HR / legal: deducting shortfalls from earnings, and the 50 % cap (a placeholder).
* CA: the accounting treatment of a waived shortfall and of a deduction.
* Ops: failed-attempt pay for VEHICLE_BREAKDOWN; stronger attempt proof (call log; the 9c-3 photo is not read by pay).

---

## Phase 9c-1: COD cash (migration 0045; ADR 0043)

### Scope of the three 9c sub-phases
* **9c-1, COD cash:** collection at DELIVERED, the rider cash ledger, the cash limit, deposits into the POS drawer,
  the tracked shortfall, the cash-held-too-long job.
* **9c-2, earnings, shortfall deduction and payouts:** earnings per delivery, the variance review, shortfall
  deduction or resolution, payouts on a mock bank adapter, adjustments after a shift closes.
* **9c-3, photo proof:** an optional handover photo. (KYC documents were dropped on 2026-11-25: KYC stays static.)

### Part 0 results
| Item | Finding |
|---|---|
| a) COD payment status | **It never changes today.** An ONLINE / WALLET order is BUILT as CAPTURED (`orders/builder.py` INITIAL_PAYMENT_STATUS); a COD order is built PENDING with `captured_paise` = the wallet part only, and nothing moves it at DELIVERED. The only writers of `orders.payment_status` after creation: `pos/payments.py` `_settle` (counter, PENDING -> CAPTURED, direct assignment) and `payments/refunds.py` `_settle_order` (-> PARTIALLY_REFUNDED / REFUNDED). There is no shared capture function, and no single payment-transaction table: online money is `payment_intents`, counter money `pos_payments`, wallet money `ledger_entries`; invoices snapshot the tenders (`InvoiceDirector.online_order` already writes COD = payable). |
| a) Confirmed handover | `handover.confirm_delivered`: a dispatcher (`delivery:manage` at the outlet) with a free-text note (3-300 chars) when the code is locked or unusable. Recorded: `deliveries.note`, the order status log reason "confirmed by dispatcher: ...", the actor in the status log, and an `audit_log` row (`delivery.confirm`). No reason code and no proof beyond the note. |
| a) cod_due | Set once at delivery creation: `order.payable_paise` for COD (payable already excludes the wallet part), copied to reattempts. Modify is only possible while PENDING, so it cannot drift before dispatch. |
| b) ADR number | No 9b-2a phase and no ADR 0043 exist (the last is 0042, 9b-2, which holds the location-privacy rules). **0043 is free** and is used for 9c-1; no cross-reference needed fixing. |
| c) POS cash movements | `CashMovementKind` = CASH_IN, CASH_OUT; `pos_cash_movements.kind` is VARCHAR(8) with CHECK `amount_paise > 0` and no link to a source row. The Z-report (`pos/shifts.py`) runs four aggregates (bills x orders x invoices; tenders by method / status; movements by kind); expected cash = float + cash sales + CASH_IN - CASH_OUT. |
| d) Mac vs Linux | `pytest --collect-only` on both (macOS and the CI Linux image), 2026-11-20: **1329 = 1329, identical node ids.** The CI selection (`not nightly and not scan`) is 1307, the Linux replay's passed count; the 22 deselected run in `clamav.yml` / `nightly.yml`; the Mac's 2 skipped are the Linux-only memory tests. First explained in 5c Part 0; still holds. |
| e) Riders and outlets | **One rider works for exactly one outlet:** `riders.home_outlet_id` NOT NULL, one profile per staff account (`uq_riders_admin_user`), created only under that outlet's route, candidates and manual assignment filtered on it, and no endpoint changes it. Cash is therefore owned by the rider's home outlet, and deposits are accepted only there. A future "move a rider" endpoint must refuse while cash or a shortfall is open (recorded in ADR 0043). |
| Also found | `idempotency_keys` is customer-only (`customer_id` NOT NULL FK customers, scope VARCHAR(16)), not generalized; staff requests cannot use it yet. Riders have no deactivation of their own: `is_active` is never set false; the real path is staff-account deactivation (`admin_users.deactivate`). |

### Decisions (the six accepted, with the amendments; Part 0's eight points accepted with "ok")
1. Split 9c into 9c-1 / 9c-2 / 9c-3 (scope above).
2. CAPTURED at DELIVERED through the ONE capture path (`payments/capture.py`); each COLLECTION row is HELD, then
   DEPOSITED. No cross-channel payment table: COD's record is its collection row (as `pos_payments` is the counter's).
3. The cash limit is on EXPOSURE (cash in hand + COD in flight + this one), per outlet (typed settings), checked under
   the rider row lock at accept / assign / reassign / undo and pre-filtered in the candidate search; a dispatcher
   override needs `dispatch:override_cash_limit` + a reason (in the command's params and its audit row).
4. Deposits go into the cashier's open POS drawer as RIDER_CASH_DEPOSIT: their own Z-report line, in expected cash,
   not sales; one transaction; lock order rider -> POS shift.
5. Shortfalls are tracked (`shortfall_open_paise`), resolved / deducted in 9c-2.
6. A shift may end with cash (the response warns); `cash_held_since` + the hourly aging alert; deactivation is
   refused while cash / a shortfall is open unless `rider_cash:override` + a reason.
* From Part 0: the counter COD handover (no rider leg) goes into the staff member's drawer (COD_HANDOVER); reversals
  are their own drawer kind (amounts stay positive); `idempotency_keys` gained a staff owner; a confirmed handover
  needs a reason code.

### What was built
See ADR 0043 and FLAGSHIP_FLOWS 2b. In short:
* **Migration 0045:** rider balance columns + CHECKs (NOT VALID then VALIDATE); `rider_cash_ledger` with its
  append-only trigger (UPDATE only for the settlement flip or blanking the note; DELETE refused; TRUNCATE only by the
  owner); the POS movement kinds + source links; staff idempotency keys; 5 permissions + default grants; 5 indexes
  CONCURRENTLY.
* **Code:** `payments/capture.py`, `pos/drawer.py`, `delivery/cash.py`, `delivery/cash_jobs.py`,
  `delivery/router_cash.py`, `scripts/verify_rider_cash.py`; changes in handover, dispatch, strategies, commands,
  orders/outlet, pos (service, shifts, payments, schemas), admin_users, the scheduler registry.
* **Routes:** `GET /admin/rider/cash`; `GET /admin/outlets/{o}/rider-cash`, `.../riders/{r}/cash/entries`,
  `.../riders/{r}/cash/shifts`; `POST .../riders/{r}/cash/deposits` (Idempotency-Key required);
  `POST .../rider-cash/entries/{e}/reverse`. Changed: confirm-delivered needs `reason`; assign / reassign take
  `cash_limit_override_reason`; deactivate takes an optional `cash_override_reason`; shift end returns the cash.
* **Jobs:** `delivery.cash_aging` (hourly), `delivery.cash_verify` (daily 04:15 UTC).
* **Metrics:** `rider_cash_deposits_total{mode}`, `rider_cash_variance_total{direction}` (+ `_paise_total`),
  `riders_holding_cash`, `riders_cash_held_too_long`, `rider_cash_held_too_long_alerts_total`,
  `rider_cash_limit_blocks_total{at}`, `rider_cash_drift`. **Alerts:** RiderCashVarianceSpike, RiderCashHeldTooLong,
  RiderCashDrift (promtool tests).

### Checks
* **Lint / types:** ruff + format clean (742 files); mypy clean (677 source files: app, tests, scripts, workers).
* **Migration 0045:** round-tripped (up -> down -> up) on food_verify; `alembic check` clean.
* **macOS** (REQUIRE_DB=1 REQUIRE_KAFKA=1): **1353 passed, 2 skipped** (the Linux-only memory tests), 1 deselected (nightly), **0 failed**, on the final code.
  * The first full run had 2 failures, both the agreed behaviour changes, now fixed in the tests: the alert-rule
    count pin (delivery.yml 1 -> 4 rules) and a kitchen test that hand-moves a COD order to DELIVERED (it now opens a
    POS shift first). Earlier in the build: the delivery statement pins (COD accept 12 -> 13, deliver 14 -> 15) and
    the invoicing test's COD hand move (now: 409 POS_SHIFT_REQUIRED without a drawer, then the COD_HANDOVER).
* **Linux replay** (`scripts/ci_replay.py`): **1334 passed, 22 deselected**, required tests 6/6, first run (1356 total, the same as macOS).
* **20 runs in a row** (the cash concurrency tests, the 9a dispatch concurrency tests, the cash integration tests):
  **20/20, 27/27 each** (failing test names recorded per run this time; none failed).
* **Mutation checks: 21/21 killed** (the first run: 20/21). Among them, the one asked for: **without the rider row lock
  in the deposit, both concurrency tests fail** (two deposits + a delivery; twenty same-key taps). The survivor was
  dead code: the aging UPDATE re-checked `cash_hold_alerted_at IS NULL`, which `FOR UPDATE` already re-evaluates in
  the CTE; removed, and the CTE's own filter mutated instead (killed).
* **Statement counts** (pinned in `test_rider_cash.py`):

  | Route | Before 9c-1 | 9c-1 |
  |---|---|---|
  | accept, prepaid / COD | 12 / 12 | 12 / **13** (+ the in-flight COD sum under the rider lock) |
  | deliver, prepaid / COD | 14 / 14 | 14 / **15** (+ the COLLECTION INSERT; the capture rides the order's UPDATE) |
  | deposit PARTIAL / SETTLE / SETTLE with a variance | - | 12 / 13 / 14 |
  | a replay of a deposit key | - | 3 (no audit row) |
  | GET /rider/cash, GET /outlets/{o}/rider-cash | - | 4, 3 |
  * Found while measuring: the deposit read the rider row twice (the lock, then a get); it now reuses the locked row
    (-1 statement).
* **EXPLAIN** (`docs/explain/phase9c1_cash.md`, 21,204 seeded riders, 2,042 holding cash; seed deleted): the outlet page
  0.15 ms on ix_riders_holding_cash; after a cursor the first OR predicate gave a BitmapOr of two ranges, reshaped
  to one range (0.097 ms); the totals 0.53 ms; an aging chunk of 500 riders 41 ms (the UPDATE itself); the exposure
  sub-query 0.06 ms for 50 candidates on ix_deliveries_rider_holding.
* **Live on food_verify** (API :8011 with RIDER_COD_CASH_LIMIT_PAISE=150000 + outbox publisher + delivery worker +
  payments worker, real Kafka; riders at 400 m / 2,500 m):
  * COD 1 (96,800 paise) -> the near rider: accept 13, deliver 15 statements; the order CAPTURED, captured = payable;
    a COLLECTION row (CODE, HELD); GET /rider/cash showed it in hand and collected today;
  * COD 2 -> offered to the FAR rider (near exposure 96,800 + 96,800 >= 150,000); a prepaid order -> the near rider
    (never limited; accept 12, deliver 14; no ledger row);
  * at the counter: a stale balance -> 409 RIDER_CASH_BALANCE_CHANGED with `{cash_in_hand_paise: 96800}`; PARTIAL
    50,000 (12 statements) -> 46,800 left; SETTLE short by 2,500 with CHANGE_GIVEN (14) -> 0 in hand, shortfall
    2,500, not flagged; the far rider's exact SETTLE (13); both collections DEPOSITED;
  * X-report: float 100,000, cash sales 0, rider cash 191,100 on its own line, expected 291,100, sales total 0,
    collected 0; the close with that count -> variance 0;
  * events: RiderCashDeposited x3, RiderCashVariance x1; `verify_rider_cash.py` -> 0 problems (with
    RIDER_CASH_VERIFY_FROM = the run's start). **Without the cutoff it reports the 9a live COD delivery of
    2026-11-14 as uncollected** (it predates the ledger): set RIDER_CASH_VERIFY_FROM at deploy;
  * the four logs: 0 errors, 0 tracebacks, no phone / address / code / password; secrets deleted; dev `food` at 0013.
  * Setup found: two leftover on-duty riders and two stale queued deliveries from earlier verification runs at the
    outlet; set off duty / cancelled on food_verify before the run.
* **Deploy order:**
  1. migrate 0045 (the CHECK validations scan riders / pos_cash_movements / idempotency_keys with SHARE UPDATE
     EXCLUSIVE; the indexes CONCURRENTLY);
  2. `scripts/seed_rbac.py` (the permission cache; the startup fingerprint is the backstop);
  3. set `RIDER_CASH_VERIFY_FROM` to the deploy time (and `RIDER_COD_CASH_LIMIT_PAISE` / per-outlet overrides);
  4. deploy the API, the delivery worker and the scheduler together (the confirm-delivered body now needs `reason`:
     dispatcher clients must send it).
  Until riders deliver COD orders, nothing changes for prepaid flows. COD orders delivered before the deploy keep
  payment PENDING (no backfill: a decision for the accountant).

### Bugs / surprises found while building
* The POS drawer formula existed twice (the live drawer and the Z-report); merged into `pos.drawer.drawer_lines`
  before adding the rider lines, so the two cannot drift.
* `rider_cash_ledger.created_at` is a server default: without `eager_defaults` the returned rows needed a lazy load
  (an async error); the INSERT now RETURNs it.
* The permission wrapper rejects a required header after the injected parameters (signature order); the
  Idempotency-Key parameter moved before them.

### Open items
* **Accounting:** the treatment of COD cash held by riders and of bank deposits from the drawer (confirm with a CA).
* **COD refunds** go to the wallet (REFUND_DESTINATION), never cash; now possible after delivery since COD cash counts
  in `captured_paise`.
* **Rider shortfall policy** (deduct from earnings? cap? dispute?): legal / HR, for 9c-2.
* The variance review / approval workflow, adjustments after a shift closes, and earnings are 9c-2.
* A single cross-channel `payment_transactions` table: not built (would rework 5b / 6b / 7c); its own step if wanted.
* COD orders delivered before 9c-1 stay PENDING (no backfill).
* A future "move a rider to another outlet" must refuse while cash or a shortfall is open.

## Phase 9b-2: live delivery tracking (no migration; ADR 0042)

### Decisions (the plan's defaults, confirmed with "ok")
1. The customer sees the rider's position **only after pickup** (before: the status and an ETA).
2. Throttle: one live frame per rider every **3 s** (`LIVE_LOCATION_MIN_INTERVAL_S`), across all API processes.
3. ETA: **straight line x 1.35 / speed**, with no routing service (`EtaStrategy`).

### What was built
See ADR 0042.
* WebSockets:
  * `WS /admin/outlets/{o}/riders/stream` (`delivery:read`);
  * `WS /customer/orders/{id}/delivery/stream` (the order's customer);
  * `WS /admin/rider/stream` (`rider:self`).
  * The plan said `/rider/stream` for the customer route; it is `/delivery/stream`, because it shows the delivery,
    not the rider.
* `delivery/live.py`: `LocationFanout`, after the commit (an after-commit hook of the ping's UoW), plus the three feeds.
  `delivery/eta.py`.
* The live relay also reads `foodapp.delivery.events.v1`. `DeliveryOffered` carries `offer_id` + `expires_at`, and
  Assigned / Cancelled carry `withdrawn_rider_id`.
* Settings `LIVE_LOCATION_MIN_INTERVAL_S` (3), `DELIVERY_ETA_ROAD_FACTOR` (1.35). Metric
  `live_location_fanout_total{outcome}`. Key purpose `livethr`.
* Script `scripts/bench_live_locations.py`.

### Found while building
1. **SQLAlchemy `eager_defaults` does not fetch a column assigned a SQL expression.** The offer's
   `expires_at = now() + 30 s` stayed expired, and reading it raised in async. The offer is now one explicit
   `INSERT ... RETURNING id, expires_at`, so the push carries the DB clock's expiry with no second read (story 69).
2. **The hub serialized every frame once per socket.** It decoded each Redis message, then each socket re-dumped it:
   200 dumps per map frame. It now queues the published bytes. Server p50 124 to 22 ms, p95 906 to 488 ms
   (single-process client).
3. **The benchmark client was itself the bottleneck.** One Python process could not decode about 6,600 frames/s,
   and its loop lag looked like server latency. The final numbers use split client processes (PERFORMANCE.md).
4. **A reassignment is only possible before pickup** (9a's rule), so "the customer follows the new rider" is proven on
   the ETA frames, not on positions.
5. **One mutation survivor showed dead code:** the "an offer goes only to its rider" guard. A DeliveryOffered never
   names another rider, so the line was removed.

### Checks
* **Lint / types:** clean (616 files incl. tests).
* **macOS:** 1327 passed, 2 skipped, 0 failed (final code; 1326 before the hub change).
* **Linux replay:** 1307 passed, 22 deselected, required 6/6, first run, on the final code (1306 before the hub
  change).
* **20 runs in a row** (live delivery, 7b live, delivery concurrency, location history, the live units):
  * before the hub change: 20/20 (26/26 each);
  * on the final code, first loop: 19/20. Run 20 failed ONE test, and its name was lost (the loop's filter kept only
    the counts).
  * a second loop with full logs: **20/20 (37/37 each)**.
  * Suspects, all timing asserts in the new tests: the throttle test's "second ping within 0.5 s", the offer push's
    "< 1 s", and `quiet()` windows of 0.25 to 1 s under load. On the watch list; widen them if one shows up again.
* **Mutation checks:** 12/13 killed, plus the survivor, which was dead code and has been removed (item 5). Killed:
  - the customer sees the rider before pickup; the position is unrounded; no throttle;
  - an ignored older ping is pushed; off-duty riders are on the map;
  - any dispatcher sees any outlet; a customer watches another's delivery; finished deliveries still get pings;
  - the customer's status frame names the rider; a withdrawn rider is not told; the ETA ignores the road factor;
  - the hub re-serializes per socket (the shared-bytes unit test).
* **Statement counts:** a ping is still 5, also with 2 deliveries in hand (pinned); dispatch pins unchanged (the
  offer insert is still one statement).
* **Privacy:** tests assert that no customer frame or snapshot carries the rider's id, the code, or (before pickup)
  coordinates. The API log of the live run held no position.
* **Live run** (food_verify, one uvicorn, PERFORMANCE.md 9b-2):
  * 100 riders and 200 map sockets: ping-to-screen p50 13 ms / p95 875 ms / p99 1.8 s;
  * server ping p50 7.0 ms, p95 89-269 ms (9b-1 without sockets, the same day: 7.1 / 15.7 ms);
  * 0 errors.
  * Docker's clock drifted more than 60 s during one run (pings refused with 422); resynced.
  * The secret files are deleted; dev `food` is untouched (0013).
* **Deploy order** (no migration):
  1. deploy the API (the new routes and the fan-out);
  2. restart `live-relay` (the new topic; its consumer group starts at earliest, so it relays old delivery events once,
     which is harmless: frames are versioned and sockets drop stale ones);
  3. riders' and customers' apps opt in to the streams; polling keeps working.

### Open items
* The customer's stream does not close itself at the end (it goes quiet; the snapshot says DELIVERED).
* A rider going off duty leaves the map at the next snapshot (60 s).
* The ETA ignores traffic and the wait at the outlet.
* Redis Cluster would need sharded pub/sub for PUBLISH inside the script.
* The map's tail latency is ONE process's send rate (see PERFORMANCE); per-channel subscriptions are the next step.

## Phase 9b-1: rider location history (migration 0044; ADR 0041)

### Decisions taken by default ("start" without answers to the 9b plan)
* 9b split into 9b-1 (this) and 9b-2 (live streams, ETA, offer push).
* 90-day retention.
* Ping fan-out: Redis pub/sub directly after commit (that is 9b-2).

### What was built
See ADR 0041.
* `POST /rider/locations` (batched); `PUT /rider/position` is now a batch of one.
* `GET /outlets/{o}/deliveries/{d}/track`.
* Job `delivery.location_partitions`; alert file `docker/prometheus/alerts/delivery.yml`.
* `alembic/env.py` ignores partition children.
* Scripts: `scripts/bench_rider_pings.py`, `scripts/explain_rider_locations.sql`.

### Found while building (each by a test or an EXPLAIN)
1. **The app role could not run the partition DDL** ("must be owner": it is DML-only). The functions are now
   SECURITY DEFINER with a pinned search_path, EXECUTE only for food_app (story 68).
2. **BRIN did nothing on fresh data:** ranges filled after the index exists stay unsummarized. The "last 10 minutes"
   scan rechecked the whole partition (137 ms, 1.16M rows) until `autosummarize = on` (0.225 ms, 2,528 rows).
3. **An active delivery's track hid fixes** from a device clock slightly ahead (capped at now()). It is open-ended
   now.
4. **Month arithmetic in the session's TimeZone** could shift the partition bounds in a DST zone. It is computed on
   zone-less UTC timestamps, checked from an America/New_York session.

0044 was edited twice before any shared deployment (items 1, 2), each time with a documented food_verify reset.

### Checks
* **Lint / types:** clean (660 files).
* **Migration:** 0044 round-tripped on food_verify; `alembic check` clean; the partitions (previous, current, next 2)
  carry the PK, BRIN (autosummarize) and FK.
* **macOS:** 1316 passed, 2 skipped (Linux-only memory tests), 0 failed.
* **Linux replay:** **1296 passed, 0 failed, 22 deselected**, required tests 6/6.
  * The first replay failed one required test, `test_frozen_scheduler_leader...` (a 10 s timing condition under
    full-suite load, seen before in 8c-3b; it uses its own tick job, untouched by 9b-1). It passed on the rerun.
    Still on the watch list.
* **20 runs in a row** (location history, delivery concurrency, statement pins): **14/14 every run, 20/20.**
  * The first loop failed 9/20 in the track test. The test, not the code: it compared a host-clock fix with the DB
    clock's `assigned_at`, and the Docker VM clock drifts by about a second. It now asserts the delivery's fixes are
    in the track and the 20-minutes-earlier ones are not.
* **Mutation checks:** 10/10 killed (dedupe, max age, newest-wins, future refusal, batch cap, track window both ends,
  retention, SECURITY DEFINER, months ahead).
* **Statement counts:** a batch of 1 and of 50 both cost 5; PUT /position 5 (was 4, + the history row).
* **EXPLAIN** (`docs/explain/phase9b1_locations.md`, 2.1M fixes, rolled back): a track 0.76 ms (1 partition, 3
  pruned); across the month boundary 0.08 ms (2); BRIN "last 10 minutes" 0.225 ms.
* **Benchmark** (PERFORMANCE.md): 100 riders x a batch per second, 98 req/s, 292 fixes/s, p50 7.7 / p95 25.9 / p99
  270.6 ms, 0 errors.
* **Live:** the job ran through the scheduler's manual runner as the app role: SUCCEEDED, 2 months ahead.
* **Deploy order:**
  1. migrate 0044 (new partitioned table + functions + grants);
  2. deploy the API and the scheduler (it runs the job);
  3. reload `docker/prometheus/alerts/delivery.yml`.

  Riders' apps can keep using PUT /position and switch to the batch endpoint at will.

### Open items
* No live streams yet (9b-2).
* Old tracks are not downsampled (dropped whole months at 90 days).
* The job's DETACH is not CONCURRENTLY (a short parent lock, fail-fast with lock_timeout).

## Phase 9a: dispatch (migration 0043; ADR 0040)

### Decisions taken by default ("continue" without answers to the 9a plan)
1. Phase 9 split into 9a dispatch / 9b tracking / 9c settlement.
2. Dispatch starts at PREPARING (READY too, for a late event).
3. The geohash pre-filter was built and measured; it did not win (0.285 vs 0.279 ms with 5,000 riders), so the flag
   stays off and its index was removed.
4. One offer at a time, 30 s (DB clock).
5. Proof by a derived 4-digit code (photo in 9c).
6. **Changed from the plan:** staff may still hand-move to DELIVERED, but NOT while a rider leg is active (409
   DELIVERY_IN_PROGRESS). Forbidding it for every DELIVERY order would break own-fleet / counter handovers and every
   existing flow that delivers without riders.

### What was built
See ADR 0040 and FLAGSHIP_FLOWS section 2. New process: `workers.delivery_worker` (the consumer + the dispatch loop).

### Checks
* **Lint / types:** ruff and format clean; mypy clean (app, tests, scripts, workers).
* **Migration:** 0043 round-tripped on food_verify; edited once before any shared deploy (geohash index removed), with
  a documented reset; `alembic check` clean.
* **macOS** (REQUIRE_DB=1 REQUIRE_KAFKA=1): 1308 passed, 2 skipped (the Linux-only memory tests), 0 failed.
* **Linux replay** (`scripts/ci_replay.py`): **1289 passed, 0 failed, 22 deselected**, required tests 6/6 (1311 total = the
  macOS 1310 + the expiry-sweep test added after it).
* **20 runs in a row** (delivery flows, concurrency, statement counts): 19/19 every run, 20/20.
  * A first loop had 1 failure in 20, which was too strict an assertion in the accept-vs-expiry race: a SKIP-LOCKED
    sweep can leave an overdue offer PENDING (unacceptable) for one more pass. The test now asserts exactly that.
* **Mutation checks: 17/17 killed.** The first run had 15/17; two real test gaps were closed:
  * the "off duty" rider had no position, so it was excluded for the wrong reason;
  * the sweep's re-check under the lock: a fresh offer must never be expired.
* **Statement counts** (pinned, fixed for 1 and 6 riders): position 4, offers 3, accept 12, pickup 12, deliver 14,
  board 2, riders 2, customer order 4 (+1).
  * The delivery lookup on cancel only runs from PREPARING, so the reject / early-cancel pins are unchanged.
* **EXPLAIN:** `docs/explain/phase9a_dispatch.md` (candidates 0.28 ms with 5,000 riders on GiST + KNN).
* **Live on food_verify** (API :8011 + outbox publisher + `workers.delivery_worker`, real Kafka):
  * two riders on duty at 2.5 km and 400 m;
  * a COD order; PREPARING -> delivery UNASSIGNED via outbox, Kafka and the consumer in 0.24 s;
  * offered to the 400 m rider 1.65 s after PREPARING (the loop, NEAREST); accept 200 (12 statements);
  * pickup before READY -> 409 ORDER_NOT_READY; pickup 200 (12) -> order OUT_FOR_DELIVERY;
  * the customer saw the rider's name and a 4-digit code; a wrong code -> 422 (counted);
  * deliver 200 (14) -> order and delivery DELIVERED, the rider's slot back (0 in use);
  * 5 delivery events published, 0 errors in the three logs, no secrets in them;
  * env and password files deleted; dev `food` still at 0013.
  * **Found live:** the new consumer group starts at the topic's EARLIEST offset, so orders already PREPARING / READY
    at first start get deliveries (3 old food_verify orders did). Right for real in-flight orders at deploy;
    stale test orders show up on the board (cancel them, or let dispatchers ignore them).
* **Deploy order:**
  1. migrate 0043 (new tables + a command_log CHECK swap, NOT VALID then VALIDATE);
  2. deploy the API;
  3. start `workers.delivery_worker` (1+ replicas; metrics :59110).

  Until a rider profile exists and is VERIFIED, nothing changes: deliveries wait UNASSIGNED, and staff hand-moves
  still work without a rider leg.

### Bugs found while building
* **Withdrawn offers excluded riders forever** (story 66): only REJECTED / EXPIRED exclude now.
* **Timestamps:** the offer expiry compared a Python datetime against a naive bound parameter. Every expiry check now
  runs in SQL on the column, using the DB clock.
* **Drop-off coordinates:** read in SQL (`ST_Y` / `ST_X`); shapely is not a dependency.
* **The consumer test** never reached the DB gate (redeliveries are deduped by event id). It now sends a NEW event
  for the same order.

### Open items
* Riders poll for offers; there is no push yet (9b's live stream).
* No ETA.
* A rider whose phone dies keeps the delivery until a dispatcher reassigns it.
* COD cash and KYC documents are 9c.
* The dispatch loop is not leader-elected on purpose (SKIP LOCKED shares the queue); its passes are not recorded
  (logs and metrics only).

## Phase 8c-3b: the menu overlay cache (migrations 0041, 0042; ADR 0039, ADR 0038 addendum)

### Part 0 (before any cache code)
* **a) Baseline** (docs/PERFORMANCE.md; `scripts/bench_menu_overlay.py`): 200 tracked variants, 50 readers, sales at
  2/s, a restock every 5 s, one uvicorn process. As built: overlay 37.3 ms, menu p50 231 / p99 1362 ms, 154 rps,
  99.6 % of DB time. **Found:** `variant_portions` read free stock once per (variant, ingredient) row. Fixed forward in
  **0041** (MATERIALIZED distinct ingredients; same results): overlay 10.7 ms, p50 174 / p99 1007 ms, 200 rps. That is
  the number the cache had to beat.
* **b) One choke point:** every quantity change goes `Movements.lock` -> writes -> `watch_levels` (or `hold_check` for
  holds). Covered paths:
  * checkout hold, modify, cancel / reject / void, release (saga compensation, recovery job);
  * cooking (consume);
  * GRN, adjustment, wastage, stock count, transfer dispatch / receive / cancel;
  * recipe edits and combo edits (`lock_menu_inputs`);
  * the manual switch, outlet overrides and outlet edits (catalog versions, part of the overlay key);
  * the batch expiry job (bumps EXPIRED).

  There is no unit edit (units never change) and no tracked flag (no recipe = untracked), and holds have no time
  expiry. All commits go through `UnitOfWork.commit` (no stray session commits outside seeds). Nothing bypassed it.
  `tests/unit/test_stock_write_choke_point.py` fails on any direct write elsewhere, and its self-test plants one.
* **c) Mac / Linux:** both 1253 collected. Linux (the CI selection) deselects 22: 20 virus-scanner contract tests and
  1 media pipeline test (`scan`, run by clamav.yml), and 1 coupon timing test (`nightly`, run by nightly.yml). macOS
  skips 2 Linux-only RSS memory tests, which run in the Linux replay. Kafka: 25 Kafka tests in the CI selection; the
  replay sets GITHUB_ACTIONS=true, so the MIN_KAFKA_TESTS_IN_CI = 25 guard applies, and it passed. Caveat: the project
  is not a git repository; the proof is the local replay of ci.yml, not a GitHub run.
* **d) 8c-3a evidence:** parity matrix, race and property test (`test_sold_out_parity.py`), pinned counts
  (`test_sold_out_queries.py`): present. The EXPLAIN plans and loop logs were only in a scratch folder; the plans and
  their SQL are now `docs/explain/phase8c3_sold_out.md`, `scripts/explain_sold_out.sql` and
  `scripts/explain_hold_crossings.sql`.

### The 8c-3a decisions, as answered (ADR 0038 addendum)
1. Precedence OUTLET_CLOSED > MANUAL > OUT_OF_STOCK in the Swagger description and `AvailabilityOut`. A closed outlet
   still stops checkout (422, OUTLET_CLOSED listed before OUT_OF_STOCK). **Note:** add-to-cart refuses a non-ACTIVE
   outlet (404) but, as since 5a, accepts adds while the outlet is only closed by its hours or switch. Pinned by a
   test, not changed.
2. `max_line_qty` + `current_line_qty`: schema, tests and docs in one change set (no git repository: not a commit).
3. The ADR states add-to-cart is a per-LINE courtesy check.
4. The modify preview runs `StockPort.replace_shortage` (read-only, the same branches and the same
   `net_increases` rule as the hold under its locks): preview flags OUT_OF_STOCK exactly when modify answers 409.
   Shared-ingredient test: each +1 fits alone, both do not. A line that does not grow is never refused. Preview cost
   +1 statement (untracked lines) / +4 (tracked).
5. The menu tree's category flags ignore stock without `include_products` (API description).
6. The overlay stays fresh unless the flag is on (below).
7. `BLOCKING_PRIORITY` (static_data.pricing) orders GET /cart and checkout's `errors`. OUT_OF_STOCK is its own blocking
   issue. A MIN_ORDER the stock-excluded lines would have covered carries `caused_by: OUT_OF_STOCK`. 409 OUT_OF_STOCK
   is returned only when stock is the sole root cause; otherwise 422 CHECKOUT_BLOCKED, everything listed. Tested,
   mutation-checked 5/5.

### What was built (the cache)
See ADR 0039. Statement counts:
* checkout 41 (unchanged; the hold's crossing check is its existing statement);
* release / cancel +1;
* adjustment, wastage, GRN, transfer receive / cancel, count post +2; dispatch +1;
* menu hit with the flag on: 0 (was 1).

### Checks
* **Lint / types:** `ruff check` + `ruff format --check` clean; `mypy app tests scripts` clean (619 files).
* **Migrations:** 0041 and 0042 round-tripped on food_verify (upgrade -> downgrade -> upgrade; 0041's downgrade restores
  0040's function exactly, md5 checked); `alembic check` clean. Dev `food` untouched (0013).
* **macOS** (REQUIRE_DB=1 REQUIRE_KAFKA=1): 1274 passed, 2 skipped (Linux-only RSS), 3 failed. All three were fixed and
  rerun green:
  * a test-helper bug in the property test (a refused count post has `data: null`);
  * the alert-rule count pin (inventory.yml 4 -> 5, the new MenuOverlayDrift);
  * `test_frozen_scheduler_leader...` timed out under full-suite load and passed alone (timing; watch it).
* **Linux replay** (`scripts/ci_replay.py`, after the fixes): **1257 passed, 0 failed, 22 deselected**, required tests
  6/6. Both lists total 1279.
* **20 runs in a row** (overlay cache, crossings, 50 readers during sales, the last-portion race, the decision tests,
  inventory concurrency): **26/26 every run, 20/20.**
* **Property:** Hypothesis over random writer sequences (sale, cancel, adjust, GRN, wastage, transfer receive /
  cancel, count, recipe edit, manual switch, a batch expiring + the expiry job): 25 examples, 138 steps, **0 false
  negatives**. 71 bumps, 62 of them false positives (a bump where the sold-out set did not change: the allowed cost of
  judging per threshold, not per menu).
* **Mutation checks: 14/14 killed** (crossings ignored on holds / other moves, downward-only crossings, thresholds
  without combos, hooks before commit, store under post-compute versions, recipe edit without the lock or the bump,
  expiry job without a bump, release without deltas, flag ignored, Redis-down raising, drift never reported). The
  first run had 13/14: "hooks before commit" survived. That was a real gap, closed by
  `test_the_bump_runs_only_once_the_write_is_visible_to_others`. The decision patch: 5/5.
* **Statement counts:** checkout 41 (unchanged); menu hit with the flag on 0; modify preview 5 / 7; admin moves +2
  (pinned).
* **EXPLAIN:** `docs/explain/phase8c3_sold_out.md`: the hold statement +0.6 ms; `variant_portions` 46 -> 3.3 ms.
* **Live on food_verify:**
  * baseline and cached load runs (PERFORMANCE.md);
  * the hold A/B: no p99 regression;
  * `scripts/verify_menu_overlay.py`: 21 outlets, 1 cached, drift 0;
  * the API log: 0 errors, no secrets.

  The bench data (ingredients `BENCH3B*`, recipes on 200 variants of Seed Kitchen 1) stays in food_verify for later
  load work. The env and password files were deleted.
* **Deploy order:**
  1. migrate 0041 + 0042 (functions only, no lock on tables);
  2. deploy the API, workers and scheduler (they all bump: the code must be everywhere BEFORE the flag is turned on);
  3. reload `docker/prometheus/alerts/inventory.yml`;
  4. canary `menu.stock_overlay_cache` with an allowlist of outlets.

### Decisions (please review)
1. **The flag stays OFF by default.** The load test shows the cache wins on DB load (-91 % statements/s) and
   throughput (+31 %, p50 -33 %), but p99 only -8 % (one process's queueing). Recommendation: a canary on a few outlets;
   watch `overlay_drift`, `overlay_bump_failures_total` and the Redis pool.
2. Thresholds are computed fresh inside the hold's statement, not cached by recipe version (as agreed): +0.6 ms per
   hold, no p99 change.
3. The overlay cache key also carries the catalog's two versions, so combo edits, the manual switch, overrides and
   outlet edits need no second bump.
4. Opening hours are computed at read time from cached inputs (holidays from local yesterday to tomorrow), so they are
   never stale; only writes with no bump rely on the 30 s TTL.
5. The expiry job bumps every outlet where a batch with stock reached EXPIRED (hourly), shortening the
   midnight-to-TTL window.
6. The 8c-3a hold check `stock_shortage` is replaced in the hold path by `stock_moves` (same predicate on the net
   increase); `stock_shortage` stays for transfers and the cart.

## Phase 8c-3a: sold out from stock

8c-3 split into 8c-3a (the shared rule, the menu overlay, add-to-cart, the cart, checkout) and 8c-3b (precise cache
invalidation). Approved with amendments: Q1 exactly one portion (scarcest ingredient; integer base units; a combo
sums a shared ingredient); Q2 409 OUT_OF_STOCK checking the REQUESTED quantity (+ PATCH raises), a courtesy check
with a capped max_available_qty; Q3 the split; D1/D2 one batched overlay, never in the cached payload; D4 tests.

### Part 0 results
* **a) One resolution, one free-stock rule, one predicate:** checkout's hold already resolved ingredients as "own
  recipe, else a combo's components x their qty, summed per ingredient" (`_per_unit_sql`); the combo availability
  rule (`combo_blocked`) is manual / publish state only. Units: whole base units, no conversions, no yield / waste
  factors. Now migration 0040: `recipe_per_unit`, `stock_expired_qty` (8c-2's `inventory_batch_expired`),
  `stock_free_qty`, and on them `stock_shortage` (the hold, transfers), `variant_portions` (menu, add-to-cart),
  `cart_shortage` (cart lines, priced cart). Every path calls them: parity by construction (and tested).
* **Bug found (8c-2 code), proven by a test:** the hold read the expired quantity in a subquery of its `FOR UPDATE`
  statement. A waiting statement re-reads the LOCKED row but keeps its old snapshot for subqueries: a checkout that
  waited behind "the only batch's use-by corrected to yesterday" placed 400 g against 0 g usable (201). Fixed: the
  free read (`stock_shortage`) is the next statement, after the lock (story 63); +1 statement on checkout (40 -> 41),
  modify, POS send, transfers (dispatch 24 -> 25).
* **b) Held:** `inventory_stock.reserved` = the HELD holds' lines (RELEASED / CONSUMED excluded; verify_inventory
  checks it). Holds have NO time-based expiry, so no "expired but unreleased" hold can keep a dish sold out: a hold
  ends when its saga completes or is compensated (recovery job every minute; saga deadline 10 min; an online payment
  waits up to PAYMENT_TIMEOUT_S) or its order is cancelled / rejected / cooked. Holds use no clock; "expired" stock
  uses the DB clock in the outlet's local date.
* **c) Recipes:** PK (variant, item): an ingredient appears once per recipe; a combo with two components sharing an
  ingredient needs the sum. No recipe and no tracked component = never sold out from stock.
* **d) Gap:** none: macOS 1230 + 2 skipped = Linux 1210 + 22 deselected = 1232 (8c-2).
* **Before (pinned, 5 = 200 variants):** product list miss 3 / hit 0, detail hit 0, add-to-cart 9, GET /cart 3,
  tracked checkout 40.

### What was built
* **Migration `0040`** (functions only). Edited once before any shared deployment (stock_expired_qty: the constant
  outlet so the local date bounds the index range, found by EXPLAIN); food_verify reset to 0039 and upgraded again.
* **Code:** `inventory/availability.py`; `stock.py` (lock, then `short` / `free`), `recipes.py`, `transfers.py`,
  `expiry.py`; `catalog/stock_overlay.py` + the 3 customer routes; `cart/repository.py` (`Orderable`, `cart_short`),
  `cart/service.py` (`_stock_check`), `cart/pricing_loader.py` (stock folded into the line statement; off for an
  order modify); `checkout/validation.py` (a stock-only block = 409 OUT_OF_STOCK); `LineUnavailableReason.
  OUT_OF_STOCK`, `StockReason`, `AvailabilityOut`; setting `CART_STOCK_DISPLAY_MAX` (10); metric
  `add_to_cart_rejected_total{reason}`.
* **Tests:** `test_sold_out.py` (7), `test_sold_out_parity.py` (3: matrix 6 x {1, 3}, race, Hypothesis 60 examples +
  an explicit shared-ingredient example), `test_sold_out_queries.py` (1, before / after pinned),
  `test_expired_stock.py` (+1: the lock-snapshot race), `tests/unit/test_stock_overlay_units.py` (9); 4 older tests
  adapted (a cart filled while stock is free; catalog counts + 1 overlay; tracked checkout 41; dispatch 25).
* **Docs:** ADR 0038; FLAGSHIP_FLOWS 3f, FAILURE_MODES (3 rows), INDEXES (no new index, EXPLAIN-backed),
  INTERVIEW_STORIES 63.

### Decisions and deviations (please review)
1. **`is_available` keeps "manual AND stock"**; the outlet's hours appear only in `availability.reason =
   OUTLET_CLOSED` (it never included them; changing it would hide every dish of a closed outlet from browsing).
2. **`max_available_qty` is what the LINE may hold** (makeable now, capped at 10), not "how many more".
3. **Add-to-cart checks one line**; two lines sharing an ingredient are judged together by the cart view and checkout.
4. **A modify does not judge stock in its repricing** (its own hold counts as reserved); the hold's replace does.
5. **The menu tree without `include_products` keeps manual-only category flags** (no product ids to overlay).
6. **The overlay is computed fresh, not cached** (<= 30 s was allowed): one statement, ~1 ms at real batch counts,
   40 ms at an extreme 5,000 batches per ingredient; 8c-3b's invalidation makes a cached overlay safe.
7. **MIN_ORDER caused by excluded out-of-stock lines does not hide OUT_OF_STOCK** (found live, below).

### Bugs found and fixed while verifying
* Part 0's lock-snapshot oversell (story 63).
* EXPLAIN: `stock_expired_qty` called `outlet_local_date(b.outlet_id)` per batch (the column, not the constant): the
  overlay took 943 ms for 50 variants on 300k batches; with the constant outlet the local date bounds the index:
  40 ms (and one item's free quantity 8.5 ms -> 0.25 ms).
* Live: a cart whose only line went out of stock answered 422 MIN_ORDER (the excluded line dropped the subtotal under
  the minimum); checkout now reports the cause, 409 OUT_OF_STOCK (test added).
* Tests (not code): the property test missed "fine alone, short together" in 60 random examples (a mutant survived):
  an explicit `@example` now; one mutant was invalid (it removed a bound parameter) and was rewritten; a count test
  measured later pages' misses as hits.

### Checks at the end of 8c-3a
* `ruff check` / `ruff format --check` clean; `mypy --strict` clean (676 files).
* **macOS** (`REQUIRE_DB=1 REQUIRE_KAFKA=1 REQUIRE_CLAMAV=1 pytest`): **1251 passed, 2 skipped, 0 failed** (1232 + 21).
* **Linux** (`scripts/ci_replay.py`): **1231 passed, 0 failed, 22 deselected**, required tests 6/6 (1231 + 22 = 1253
  = 1251 + 2: no gap).
* **20x in a row** (sold-out tests, parity / race / property, statement counts, the expired-stock lock race, overlay
  units, and the 8a / 8b-1 / 8b-2 / 8c-1 / 8c-2 concurrency + count files): **53/53 every run, 20/20**. An earlier
  loop was disturbed by the Docker VM clock drifting 92 s (7 runs stopped by the skew preflight; resynced) and showed
  one real flake: the "no stock numbers" test matched the digits 250 inside a random UUID (it now compares numbers).
* **Mutation checks: 15 mutants, 15 KILLED**, no marker left: the free read before the lock, holds / expired ignored,
  a combo's shared ingredient not summed, free == need sold out, the most plentiful ingredient deciding, the hold
  refusing free == need, the cart judging lines one by one (survived the random search once: explicit example now),
  no overlay, stock before the manual switch, add ignoring the cart, a raise unchecked, max not capped, the priced
  cart ignoring stock (first written invalid: rewritten), checkout answering CHECKOUT_BLOCKED.
* **Statement counts (pinned, 5 = 200 variants), before -> after:** list miss 3 -> 4, hit 0 -> 1, detail hit 0 -> 1
  (the overlay); add-to-cart 9 -> 9; GET /cart 3 -> 3 (folded); tracked checkout 40 -> 41 (free read after the lock);
  transfer dispatch 24 -> 25.
* **Migration 0040** round-tripped on food_verify (down to 0039, up, `alembic check` clean); edited once (EXPLAIN) and
  food_verify reset to 0039 and upgraded again.
* **EXPLAIN on food_verify + 300 variants with recipes, 60 ingredients x 5,000 batches (300k), ROLLED BACK:** the
  overlay for a 50-variant page: variants by `pk_product_variants`, the function scan **943 ms** with
  `outlet_local_date(b.outlet_id)` evaluated per batch -> **40 ms** with the constant outlet; one item's free quantity
  8.5 ms -> 0.25 ms (`ix_inventory_batches_open` with the local date as the range bound). No new index.

### Live verification (2026-11-12, food_verify at 0040; API :8011 + publisher, real Kafka + Redis)
* A dish (100 g chicken), 200 g: available, X-Cache HIT, 1 statement. Order 1 holds 100 g: still available. 50 g
  wasted (50 g free): **OUT_OF_STOCK at once, X-Cache still HIT** (the cached payload untouched, the overlay fresh).
  Buyer 2's cart kept the line (available false, OUT_OF_STOCK); order 1 cancelled -> available again.
* 300 g: add 5 -> **409 OUT_OF_STOCK {max_available_qty: 3}** (4 statements); add 3 -> 200 (9); 15 portions, add 16
  -> 409 {max_available_qty: 10} (capped); GET /cart 3 statements.
* A combo of a 100 g and a 200 g chicken dish: at 299 g both components available, the **combo OUT_OF_STOCK**; at
  300 g available; added and checked out (201), then the combo OUT_OF_STOCK.
* **Bug found live:** a cart of 4 whose stock fell to 3 portions answered 422 MIN_ORDER (the excluded line dropped
  the subtotal under food_verify's minimum); fixed, the API restarted: **409 OUT_OF_STOCK**.
* No on_hand / reserved / portions / free keys in the product list. Logs: 741 lines, no password / token / email /
  phone, 0 error lines. Processes stopped; env / password / DSN files deleted; dev `food` still at 0013.

### Deploy order
1. `alembic upgrade head` (0040: functions only, no lock beyond the catalog).
2. Deploy the API and the inventory worker together (the hold's free read and the menu overlay call the functions).
   Optional: `CART_STOCK_DISPLAY_MAX`.

## Phase 8c-2: expired stock (Part 0), par level, expiry watch, low-stock digest, valuation

Approved with amendments: Part 0 (blocking) a-c; Q1 alert-only expiry; Q2 the 2x fallback labelled HEURISTIC, nothing
suggested once covered; Q3 2 days by default + a per-item override; D1-D4 as amended; D5 out of scope (as-of
valuation, exports, auto write-off, consumers / notifications).

### Part 0 results
* **a) Expired batches were sold and cooked FIRST.** `_check_available` used on_hand - reserved (expired included);
  `Movements.take` read every non-empty batch and FEFO ordered by use-by date, so an expired batch (earliest date)
  went first; transfers did the same; receiving judged "past its use-by" on the APP clock. An 8a test even asserted
  that cooking took a 9-Nov batch first (it rotted into asserting the bug on 12 Nov; story 60).
  **Now:** ONE definition in the database (migration 0038): `inventory_batch_expired(expires_on, outlet)` =
  `expires_on < outlet_local_date(outlet)`, `outlet_local_date` = `(now() AT TIME ZONE outlets.timezone)::date` (DB
  clock; one transaction sees one date). **Use-by is INCLUSIVE**: usable all of its day, expired from the next local
  midnight. Every reader builds on `inventory.expiry`: holds need on_hand - expired - reserved (the expired part is a
  correlated subquery in the statement that already locks the stock rows: no extra statement, every pinned count
  unchanged); cooking LAST_RESORT, transfers EXCLUDE, wastage / counts / adjust BY_RULE; receiving, the expiry job,
  valuation and suggestions too. Tests: a sale never consumes an expired batch, only-expired = OUT_OF_STOCK, a hold
  that outlived its usable stock takes usable first then the expired batch (metric), a transfer never sends it,
  receiving in the outlet's date, two outlets' dates differ (`test_expired_stock.py`, 5).
* **b) Already right:** `need = target - available - on order` since 8b-1 (`test_purchasing.py:282`: chicken on order
  6000 -> need 4000). Added in D1: an item whose target is covered is not listed at all.
* **c) The gap:** macOS 1202 + 2 skipped = Linux 1182 + 22 deselected = 1204 (8c-1). macOS skips the 2 Linux-only
  memory tests; the CI selection `-m "not nightly and not scan"` deselects 20 ClamAV contract cases + 1 media scan + 1
  nightly timing test. **Kafka:** 25 kafka-marked tests in the CI selection, 0 skipped in the Linux replay
  (`REQUIRE_KAFKA=1`: they fail instead of skipping). The conftest floor `MIN_KAFKA_TESTS_IN_CI` was a stale 4; now 25.
  Caveat: "CI" here is `scripts/ci_replay.py` (the same image and command as `ci.yml`); this directory is not a git
  repository, so GitHub Actions has never run it.

### What was built
* **Migrations:** `0038` (the two SQL functions); `0039`: `inventory_items.expiry_warn_days`,
  `inventory_stock.par_level` + CHECK (NOT VALID, VALIDATE), `inventory_batches.expiry_alert_stage` (constant default,
  no rewrite) + CHECK + trigger (forward only; an `expires_on` change resets it to NONE), `inventory_digest_runs`
  (UNIQUE outlet, local_date, kind), the permission `inventory:valuation_read` granted to the system roles ADMIN /
  ACCOUNTANT / INVENTORY_MANAGER / OUTLET_MANAGER (idempotent), `ix_inventory_batches_expiry_watch` CONCURRENTLY.
  Round-tripped (down to 0037 and 0038, up), `alembic check` clean; applied to food_verify (0039).
* **Code:** `inventory/expiry.py`, `expiry_watch.py`, `valuation_report.py`, `verification.py`; `purchasing/digest.py`;
  `suggestions.py` reworked (par / heuristic, usable stock, covered items dropped; the single source for the route and
  the digest); par level on the reorder-level route (+ `expiry_warn_days` on the item PATCH); 2 valuation routes;
  batch costs gated; jobs `inventory.expiry_watch` / `inventory.low_stock_digest` (hourly) / `inventory.verify`
  (daily) + `retention.inventory_digest_runs`; `scripts/verify_inventory.py`, `scripts/run_inventory_job.py`; events
  `BatchesExpiring`, `LowStockDigest`; error PAR_BELOW_REORDER (422); 5 metrics; 4 alert rules (+ promtool tests).
* **Tests:** `test_expired_stock.py` (5), `test_expiry_watch.py` (6), `test_expiry_watch_concurrency.py` (4),
  `test_par_and_digest.py` (4), `test_valuation.py` (4), `test_valuation_queries.py` (1, pinned),
  `tests/unit/test_expiry_par_units.py` (4); `expiry_support.py`; the 8a FEFO test now uses relative dates.
* **Docs:** ADR 0037; FAILURE_MODES (4 rows), INDEXES, CONCURRENCY, PATTERNS, MESSAGING, THREAT_MODEL (2 rows),
  FLAGSHIP_FLOWS 3e, README section, INTERVIEW_STORIES 60-62.

### Decisions and deviations (please review)
1. **A hold that outlives its usable stock is still cooked**, from the expired batch, LAST (after every usable one),
   counted in `inventory_expired_consumed_total` + alert. The order was sold while the stock was usable and cooking
   has started; refusing would strand it in the kitchen (the consumer would dead-letter). Strictly "never" would need
   re-checking holds at midnight (8c-3's sold-out work).
2. **Suggestions subtract USABLE available (on hand - expired - held), not on_hand** (you wrote target - on_hand -
   open PO): held stock is already sold and expired stock will not be cooked, so on_hand would under-order. 8b-1
   already used available.
3. **`expires_on` is not edited by any code path**; rather than freeze it, a trigger resets the stage to NONE when it
   changes (an ops correction re-alerts), and refuses any step back otherwise.
4. **Wastage, count losses and adjust-down still take by the item's rule** (expired first under FEFO: what is binned).
5. **An adjustment may still record a batch with a past use-by date** (opening stock found expired); only receiving
   refuses it. Such a batch is unusable at once and alerted EXPIRED.
6. **The stock list's `available` and StockLow keep on_hand - reserved** (StockLow unchanged as asked); holds,
   suggestions, the digest and valuation use usable stock. Open item: expired_qty on the stock read (8c-3).
7. **Value exposure:** batch costs on `GET .../stock/{item}` are now null without inventory:valuation_read. Still
   visible with inventory:read: wastage / transfer / count values and the supplier's last price on suggestions (open
   item: gate or accept).
8. **One BatchesExpiring per (outlet, stage) per chunk** of 500 batches: an outlet with more than 500 due at once gets
   more than one event in a run (each batch still exactly once).

### Bugs found and fixed while verifying
* Part 0 a (above); the receiving date check used the app clock.
* Migration 0039's downgrade: `drop_constraint` doubled the naming convention, and the `DROP INDEX CONCURRENTLY` before
  it had already committed, leaving 0039 without its index (story 62). Explicit constraint names + the project's
  concurrent-index helpers; the two migration round-trip tests that downgrade from head failed in the first full run
  because of it.
* Tests (not code): the retention test back-dated created_at but not the UUIDv7 id (story 61); a concurrency
  assertion counted batches emptied after their alert.

### Checks at the end of 8c-2
* `ruff check` / `ruff format --check` clean; `mypy --strict` clean (669 files).
* **macOS** (`REQUIRE_DB=1 REQUIRE_KAFKA=1 REQUIRE_CLAMAV=1 pytest`): **1230 passed, 2 skipped, 0 failed** (1204 + 28 new; the 2 Linux-only memory tests). An earlier full run had 3 failures, the migration round-trip tests hitting story 62's downgrade bug; fixed and re-run green.
* **Linux** (`scripts/ci_replay.py`): **1210 passed, 0 failed, 22 deselected**, required tests 6/6, Docker clock in sync (1210 + 22 = 1232 = 1230 + 2; Kafka tests ran, the floor is now 25).
* **20x in a row:** the 8c-2 tests (expired stock, expiry watch + its concurrency, par / digest, valuation + its
  statement counts, units) and, because the stock lock statement changed, the 8a / 8b-1 / 8b-2 / 8c-1 concurrency
  files and the 8a / 8b-1 statement-count files: **51/51 every run, 20/20**.
* **Mutation checks: 22 mutants, 22 KILLED**, no marker left: holds / cooking / transfers taking expired stock, no last
  resort, use-by exclusive, UTC instead of the outlet's date, SOON required before EXPIRED, no SKIP LOCKED (the job
  hangs behind the row lock), the stage not checked (re-alerts), an empty batch alerted, the item's window ignored, a
  use-by edit keeping the stage, the digest not deduped, covered items re-suggested, suggestions counting expired, the
  par ignored, no par validation (500), expired counted as usable value, totals over the page, head office seeing
  every outlet, batch costs not gated, valuation rounding down.
* **promtool:** `check rules` 4 rules + `test rules` (inventory.yml) SUCCESS.
* **Migrations:** 0038 + 0039 round-tripped on a throwaway DB (down to 0037 and to 0038, up; `alembic check` clean;
  the first attempt found story 62), applied to food_verify (0037 -> 0039, no drift); `seed_rbac.py` synced 86
  permissions; the migration had already granted inventory:valuation_read to ACCOUNTANT, ADMIN, INVENTORY_MANAGER,
  OUTLET_MANAGER on the existing roles.
* **Statement counts (pinned):** valuation 4 for 1 item and for 500 items; head-office summary 2 for 1 or 2 outlets;
  set reorder + par level 9; suggestions 2. Every 8a-8c-1 pin unchanged (the expired quantity rides in the locking
  statement).
* **EXPLAIN on food_verify + 300k seeded batches (one transaction, ROLLED BACK: food_verify kept its 33 batches):**
  the watch's candidate scan = `Index Scan using ix_inventory_batches_expiry_watch` (Index Cond expires_on <= the
  Kiritimati-date bound), LockRows + LIMIT 500, **3.1 ms**, 3,892 buffers (180k of the 300k rows in the partial
  index); a hold's lock statement with the expired quantity = `Bitmap Index Scan on ix_inventory_batches_open` per
  item, ~1 ms per item at an artificial 415 open batches per item (real items have a handful).

### Live verification (2026-11-12, food_verify at 0039; API :8011 + publisher, real Kafka + Redis; jobs through
`scripts/run_inventory_job.py`, i.e. the scheduler's own job runner, lock and timeouts)
* Staff seeded with a generated password (mode-600 file, deleted): head office, Seed Kitchen 1's outlet / inventory /
  kitchen managers, a global accountant, Seed Kitchen 2's outlet manager.
* **Par level:** rice reorder 5000 + par 20000 -> 200 (16 statements); reorder 25000 above the kept par -> 422
  PAR_BELOW_REORDER; par 4000 < 5000 -> 422; a stale version -> 409 STALE_VERSION.
* **Part 0:** chicken 5 kg expired yesterday + 2 kg usable; a dish needing 3 kg: on_hand - reserved = 7000, checkout
  -> **409 OUT_OF_STOCK** (before Part 0 it would have been sold).
* **Suggestions** (2 statements): chicken available 2000, expired 5000, target 8000 HEURISTIC, need 6000; rice target
  20000 PAR, need 20000, 4 packs of 5 kg.
* **Expiry job, two runs:** Seed Kitchen 1 moved to Pacific/Pago_Pago (local date 11 Nov) with milk due 11 Nov: run 1
  SUCCEEDED soon=2 -> milk SOON; back to Asia/Kolkata (12 Nov): run 2 expired=4, backlog 0 -> milk EXPIRED; run 3
  emitted nothing. Two BatchesExpiring for the outlet (SOON with local_date 11 Nov, EXPIRED with 12 Nov), key = the
  outlet, value null for the uncosted batches, published to Kafka. (An earlier attempt of the live script crashed on
  its own output parser after run 1; the outlet's time zone was restored, and its items appear in the counts.)
* **Digest:** run 1 sent=1 (Seed Kitchen 1), empty=20 (the other ACTIVE outlets: run rows, no events); the rerun sent
  0, empty 0 (all done today). Its entries matched the suggestions route (chicken 2000 / expired 5000 / 8000
  HEURISTIC / need 6000; rice PAR 20000 / 4 packs); published.
* **Valuation** (5 statements): rice 15 kg from a GRN = Rs 900.00 usable; chicken 2 kg usable uncosted + 5 kg EXPIRED
  apart; milk 3 L EXPIRED; unbatched 0 everywhere; totals over all 22 items; `Cache-Control: no-store`; a page of 2
  had the same totals. Kitchen manager -> 403, and its rice batch cost null (inventory manager: 90000).
* **Head office:** the accountant saw 21 outlets; each outlet manager saw only their own (Seed Kitchen 2's manager:
  Seed Kitchen 1 absent from the list, its report 403); Seed Kitchen 1's row = the report's totals (Rs 4,990.00).
* `inventory.verify`: 0 problems. Logs: 128 lines, no password / token / email / phone, 0 error lines. Processes
  stopped; env / password / DSN files deleted; the throwaway DB food_mig8c2 dropped; dev `food` still at 0013.

### Deploy order
1. `alembic upgrade head` (0038 functions; 0039 columns with constant defaults, CHECKs NOT VALID + VALIDATE, the
   trigger, the new table, the grants; the partial index CONCURRENTLY outside the transaction).
2. `uv run python scripts/seed_rbac.py` (bumps the permission cache; the startup fingerprint does it otherwise).
3. Deploy the API and the scheduler (the new jobs register themselves). Optional settings:
   `INVENTORY_EXPIRY_WARN_DAYS`, `INVENTORY_DIGEST_LOCAL_HOUR`, `INVENTORY_JOB_BATCH`, `INVENTORY_JOB_MAX_RUNTIME_S`,
   `INVENTORY_DIGEST_RUN_RETENTION_DAYS`. Load `docker/prometheus/alerts/inventory.yml`.

## Phase 8c-1: stock counts

Phase 8c split into 8c-1 (stock counts), 8c-2 (expiry and low-stock jobs, par level, valuation report) and 8c-3 (menu
sold-out from stock: catalog cache, add-to-cart, checkout statement counts). Approved plan for 8c-1: D1 a count
session, one live per outlet; D2 blind, no freezing (counted - system-when-counted applied to today's stock); D3 a
table-driven state machine; D4 posting (losses at cost, gains as batches, never below holds, four eyes above Rs 2,000);
D5 events + reads; D6 out of scope (sheets, schedules, scanning).

### What was built
* **Migration `0037`** (new tables): stock_counts (+ partial UNIQUE: one live count per outlet; CHECKs: submitter /
  poster / canceller with their status, four_eyes on a reviewed post, values), stock_count_lines (UNIQUE (count,
  item); CHECKs: counted together with its system quantity and counter, applied = counted - system); the ledger-kind /
  batch-source CHECKs gain COUNT_IN / COUNT_OUT / COUNT (NOT VALID, then VALIDATE). Round-tripped on a throwaway DB,
  applied to food_verify (now 0037); `alembic check` clean.
* **`app/modules/inventory/counts.py`:** `CountLifecycle` (PATTERN docstring), `CountService` (open / record / submit /
  post / cancel / reads), `needs_review`; `valuation.value_at_rate` (found stock's cost); `events.stock_counted`;
  schemas (`CountDetailOut` hides the system quantity while OPEN); 7 routes under `/outlets/{id}/inventory/counts`.
* **Elsewhere:** static data (ledger kinds, batch source, CountStatus + COUNT_TRANSITIONS, MAX_COUNT_LINES); error codes
  COUNT_INVALID (422), COUNT_ALREADY_OPEN (409), COUNT_SELF_APPROVAL (403); setting `INVENTORY_COUNT_REVIEW_PAISE`
  (default 200000).
* **Tests:** `test_stock_counts.py` (3), `test_stock_counts_concurrency.py` (4), `test_stock_counts_queries.py` (1,
  pinned), `tests/unit/test_stock_counts_units.py` (24, Hypothesis); `stock_counts_support.py`.
* **Docs:** ADR 0036; PATTERNS, CONCURRENCY, INDEXES, MESSAGING, FAILURE_MODES (2 rows), THREAT_MODEL (1 row),
  FLAGSHIP_FLOWS 3d (sequence diagram), README section, INTERVIEW_STORIES 58-59.

### Decisions and deviations (please review)
1. **Found stock is costed at the newest costed batch still on the shelf**; with none, it has no cost (unvalued).
   Shelf batches only, so the existing partial index serves it (an emptied newer batch is ignored).
2. **Any difference of unknown cost needs four eyes**, whatever its size (its value is unbounded). So a count that
   moves uncosted opening stock always needs a second person.
3. **The counters are excluded from posting too**, not only the opener and submitter (checked in the API; the DB
   CHECK covers opener / submitter, since counters live on the lines).
4. **A found batch has no use-by date** (FEFO takes it last).
5. **`counted_at` / `submitted_at` use `clock_timestamp()`** (when written, not when the transaction began), so "no
   line changed after submit" is checkable (story 59).
6. **No RECOUNT step**: a reviewer who disagrees cancels and a new count starts (an extension point).

### Bugs found and fixed while verifying
* `dict(result)` over a SQLAlchemy Result: it has `.keys()`, so `dict()` indexed it like a mapping (500); a
  comprehension now.
* The CHECK on the submitter refused cancelling a SUBMITTED count (it encoded the status, not the history); 0037 was
  edited (never applied to a shared database) (story 58).
* Recording counted lines was one UPDATE per line (a 500-line full count = 500 statements); now ONE `UPDATE ... FROM
  (VALUES ...)` with the system quantity folded in (record: 8 statements whatever the size). Post's line results too.
* The recount-vs-submit race test could not see a missing FOR SHARE; it now asserts no line was counted after the
  submit (story 59). One mutant was invalid (its marker split a line) and was rewritten.
* Unit property compared money as a float (imprecise above 2^53); exact `Fraction` now.

### Checks at the end of 8c-1
* `ruff check` / `ruff format --check` clean; `mypy --strict` clean (652 files).
* **macOS** (`REQUIRE_DB=1 REQUIRE_KAFKA=1 REQUIRE_CLAMAV=1 pytest`): **1202 passed, 2 skipped, 0 failed** (1170 + 32).
* **Linux** (`scripts/ci_replay.py`, Docker clock resynced first and in sync after): **1182 passed, 0 failed, 22
  deselected**, required tests 6/6 (1182 + 22 = 1204 = 1202 + 2). A first attempt never ran the tests: `uv sync` in the
  container hit a network timeout downloading pillow; the retry was clean (`test_singleton` passed this time).
* **20x in a row:** counts API + concurrency + statement counts + units, and the 8a / 8b-1 / 8b-2 concurrency files:
  **47/47 every run**.
* **Mutation checks: 17 mutants, 17 KILLED** (one first ran as invalid Python and was rewritten), no marker left.
* **Statement counts:** open 12, record 8 (any number of lines), submit 10, cancel 9; post 19 / 25 (1 losing item;
  lose + find + lose); reads: a count 3, the list 2.

### Live verification (2026-11-10, food_verify at 0037; API :8011 + publisher + inventory worker, real Kafka + Redis)
* Staff seeded with a generated password (mode-600 file, deleted): head office, outlet manager, two inventory
  managers and a kitchen manager at Seed Kitchen 1. Goods in: chicken 6 kg + 4 kg at Rs 250 / kg through a PO.
* **Full count:** 16 lines (every stocked item, 12 statements); a second count -> 409 COUNT_ALREADY_OPEN; the outlet
  manager (read only) -> 403; cancelled.
* **Cycle count, blind:** chicken counted 9500 (OPEN shows system / variance null; 8 statements); the kitchen wasted
  1000 g AFTER it was counted; the second manager counted 300 g of never-stocked salt. Submit showed (10000, 9500,
  -500) and (0, 300, +300). Post by the opener -> 403, by the salt counter -> 403, by head office -> 200 (22
  statements): loss Rs 125.00, salt unvalued, needs_review true. Books: chicken 8500 (the waste kept), salt 300; row =
  ledger = batches.
* **Blocked by a hold:** an online order held 6000 g; posting a count of 200 g -> 409 STOCK_BELOW_RESERVED naming the
  item; the order rejected (hold released).
* **Double tap:** the same post twice at once -> [200, 409 STALE_VERSION]; applied once (two COUNT_OUT rows = the two
  batches it took from); loss Rs 2,075.00 > Rs 2,000 -> needs_review, posted by the second manager; books agree.
* StockCounted x2 and WastageRecorded published; audit open 3, record 3, submit 2, post 2, cancel 1.
* Logs: 152 lines, no password / token / email / phone; 0 error-level lines. Processes stopped, secrets deleted, the
  throwaway DB food_mig8c1 dropped; dev `food` still at 0013.

### Deploy order
1. `alembic upgrade head` (0037: new tables; two CHECK swaps NOT VALID + VALIDATE under `lock_timeout = 5s`).
2. Deploy the API (no worker change). Optionally set `INVENTORY_COUNT_REVIEW_PAISE` per environment.

## Phase 8b-2: wastage, transfers between outlets

Approved plan: D1 wastage valued at batch cost; D2 transfers dispatch -> receive / cancel, value conserved; D3 a state
machine (not a saga); D4 events; D5 reads; D6 tests.

### What was built
* **Migration `0036`** (new tables): wastage_entries (+ append-only trigger), stock_transfers (+ UNIQUE (source,
  Idempotency-Key), CHECKs: two outlets, receiver / canceller with their status, value bounds), stock_transfer_lines,
  stock_transfer_portions; the ledger-kind / batch-source CHECKs gain WASTAGE / TRANSFER_OUT / TRANSFER_IN (NOT VALID,
  then VALIDATE). Round-tripped on a fresh DB, applied to food_verify; `alembic check` clean.
* **`app/modules/inventory/`:**
  * `wastage.py` (record; list + totals per reason), `transfers.py` (`TransferLifecycle`; dispatch / receive / cancel;
    `split()`: what is short is what would have gone last);
  * `stock.py`: `Movements.take` returns what it took and its value (before minus after); `take_batch`, `give_back`;
    `add_batch(received_at=)`;
  * models, events (WastageRecorded, TransferDispatched / Received / Cancelled), schemas, 7 routes.
* **Elsewhere:** static data (ledger kinds, batch source, WasteReason, TransferStatus + transitions); error codes
  WASTAGE_INVALID, TRANSFER_INVALID.
* **Tests:** `test_stock_moves.py` (5), `test_stock_moves_concurrency.py` (5), `test_stock_moves_queries.py` (2,
  pinned), `tests/unit/test_stock_moves_units.py` (14, Hypothesis); `stock_moves_support.py` with the conservation
  check (value out = value in + transit loss) next to the books at both outlets.
* **Docs:** ADR 0035; PATTERNS, CONCURRENCY, INDEXES, MESSAGING, FAILURE_MODES (3 rows), THREAT_MODEL (1 row),
  FLAGSHIP_FLOWS 3c, README section, INTERVIEW_STORIES 56-57.

### Decisions and deviations (please review)
1. **Transit loss is charged to the SOURCE** outlet (the goods left its books and never reached the destination's).
2. **Transferred batches keep their ORIGINAL arrival time** at the destination, so FIFO order carries on.
3. **A short receipt loses the stock that would have gone last** (latest use-by), not a share of every batch.
4. **`TransferCancelled` added** to the planned events (the transfer's event stream is complete).
5. **Wastage totals show value and count per reason, not quantity** (items differ in unit).
6. **Wastage grows by one statement per batch touched** (the ORM's per-row version check); a set-based UPDATE is a
   Phase 12 option.

### Bugs found and fixed while verifying
* Receive set RECEIVED before its receiver; an intermediate flush wrote that row and the CHECK refused it (story 56).
* A duplicate dispatch would have checked stock before its key; fixed while writing; the mutation check then showed
  the test could not see it, so the test now sends 6 kg of 10 (story 57).
* Test fixes: wastage's batch-size check moved before the hold; separate items per loop in the statement test; one
  mutant rewritten (it was not valid Python, so it never ran); mypy typing of a helper.

### Checks at the end of 8b-2
* `ruff check` / `ruff format --check` clean; `mypy --strict` clean (594 files).
* **macOS** (`REQUIRE_DB=1 REQUIRE_KAFKA=1 REQUIRE_CLAMAV=1 pytest`): **1170 passed, 2 skipped, 0 failed**.
* **Linux** (`scripts/ci_replay.py`): first run **1149 passed, 1 failed, 22 deselected**, required tests 6/6. The
  failure was `tests/unit/test_singleton.py::test_container_created_once_per_lifespan_and_closed` (`/health/ready`
  503 after 1052 ms: a readiness probe past its 1 s timeout under load; not 8b-2 code); 20/20 on macOS. Three more
  runs, every failure traced to the Docker VM (clock drift or starvation):
  * run 2: 1147 passed, 3 failed: the singleton probe + 2 x TOKEN_EXPIRED (search, payment reconciliation; the VM
    clock was 25 s behind; resynced);
  * run 3: 1147 passed, 3 failed: the singleton probe + two checkout-racing tests (8b-1's delivery race:
    CHECKOUT_FAILED; 8b-2's dispatch race: 503 from `query_canceled`, a statement timeout); the VM clock was 927 s
    behind afterwards (the VM was suspended / starved overnight; resynced);
  * run 4 (clock in sync before and after): **1148 passed, 2 failed**, required tests 6/6: the singleton probe
    (1114 ms) and one TOKEN_EXPIRED in `test_cart_coupon_matches_validate[linked-expired-EXPIRED]` (a cart test).
  * Every 8b-2 test passed in runs 1, 2 and 4, including the dispatch race that timed out in the starved run 3 (and
    20/20 on macOS); every other failing test passes on macOS.
  * **Open item:** the singleton readiness probe has failed in the Linux container in every replay of this phase
    (also 7c-2): give the probe's timeout headroom in that test, or a CI-only budget.
* **20x in a row:** wastage / transfer API + concurrency + statement counts + units, and the purchasing and 8a
  inventory concurrency files: **36/36 every run**.
* **Mutation checks: 17 mutants, 17 KILLED** (15 on the first pass; one mutant was invalid and rewritten, one exposed
  a test that could not see a missing check: story 57), no marker left.
* **Statement counts:** wastage 13 + 1 per batch; dispatch 24 / 34 (1 / 3 items of 3 batches), replay 5; receive 22 /
  23; cancel 18 / 22; reads: a transfer 4, the list 2, wastage + totals 3.

### Live verification (2026-11-09, food_verify at 0036; API :8011 + publisher + inventory worker, real Kafka + Redis)
* Staff seeded with a generated password (mode-600 file, deleted): head office, Seed Kitchen 1's outlet / inventory /
  kitchen managers, Seed Kitchen 2's inventory manager.
* **Goods in at Kitchen 1:** a PO approved by the outlet manager, two receipts: chicken 6 kg (use-by 11-12, Rs 1,500)
  and 4 kg (11-18, Rs 1,000).
* **Wastage:** 500 g SPOILED by the rule -> Rs 125 (15 statements); 1 kg EXPIRED from the second batch -> Rs 250; an
  online order holding 8 kg, then wasting 1 g more than free -> 409 STOCK_BELOW_RESERVED; the order rejected (hold
  released); books agree.
* **Transfer to Kitchen 2:** 7 kg sent twice at once with ONE key -> [201, 201], replayed [False, True], one transfer
  (23 / 11 statements); portions (11-12, 5500 g, Rs 1,375) + (11-18, 1500 g, Rs 375); the source trying to receive
  -> 404; Kitchen 2 received 6 kg (23 statements): batches keep their use-by dates, the latest-expiring kilo is the
  one missing; Kitchen 1's TRANSIT_LOSS 1 kg = Rs 250; **conserved: sent 175000 = arrived 150000 + lost 25000**.
* **Cancel:** a second 500 g transfer cancelled (18 statements): Kitchen 1 back from 1000 to 1500 g; Kitchen 2
  receiving it afterwards -> 409. Books agree at both outlets.
* Events published: WastageRecorded x3, TransferDispatched x2, TransferReceived, TransferCancelled. Audit rows for
  every step.
* **Logs** (139 lines over 3 files): no password, token, e-mail or phone.
* **Cleanup:** processes stopped; env / password / DSN files deleted; throwaway DB `food_mig8b2` dropped; dev DB
  `food` untouched (0013).

### Deploy order
1. `alembic upgrade head` (0036: new tables; two CHECK swaps NOT VALID + VALIDATE under `lock_timeout = 5s`).
2. Deploy the API (no worker changes).

## Phase 8b-1: purchasing: suppliers, purchase orders, goods received

Approved plan (8b split into 8b-1 / 8b-2): D1 suppliers are head office's; D2 purchase orders with four eyes; D3 prices
per pack, a batch's total cost; D4 GRN against an approved order (Idempotency-Key, never over-received, FEFO needs a
use-by date); D5 permission at the order's outlet; D6 GoodsReceived; D7 reorder suggestions as a read; D8 tests.

### What was built
* **Migration `0035`:**
  * new tables suppliers, supplier_items, purchase_orders (+ its number sequence, OWNED BY the column),
    purchase_order_lines, goods_receipts, goods_receipt_lines (+ the append-only trigger on both);
  * inventory_batches: `unit_cost_paise` (always NULL) -> `cost_paise` BIGINT;
  * the stock_ledger.kind / inventory_batches.source CHECKs gain GRN (NOT VALID, then VALIDATE).
  * Round-tripped on a fresh DB (up / down / up) and applied to food_verify; `alembic check` clean.
* **`app/modules/purchasing/`:**
  * `suppliers.py`; `orders.py` (`PoLifecycle`: the table-driven State machine + the order lock;
    `PurchaseOrderService`);
  * `receiving.py` (GRN), `suggestions.py`, `events.py` (GoodsReceived), schemas, router (18 routes, tag "Admin -
    Purchasing").
* **Elsewhere:**
  * `inventory/valuation.py` (`batch_value`), `Movements.add_batch(cost_paise=)`, batches show cost and value;
  * `static_data/purchasing.py`; LedgerKind / BatchSource GRN;
  * error codes PURCHASE_ORDER_INVALID, PURCHASE_SELF_APPROVAL, GRN_INVALID, GRN_OVER_RECEIPT.
* **Tests:**
  * `test_purchasing.py` (6), `test_purchasing_concurrency.py` (5), `test_purchasing_queries.py` (2, pinned);
  * `tests/unit/test_purchasing_units.py` (71, Hypothesis + the transition table);
  * `purchasing_support.py` with the valuation check (batch costs = receipt lines, one GRN ledger row per batch) next
    to the 8a books check.
* **Docs:** ADR 0034 (and a note in ADR 0033); PATTERNS, CONCURRENCY, INDEXES, MESSAGING, FAILURE_MODES (3 rows),
  THREAT_MODEL (1 row), FLAGSHIP_FLOWS 3b, README section, INTERVIEW_STORIES 53-55.

### Decisions and deviations (please review)
1. **No "existing Idempotency-Key middleware" (D4 deviation):** the store is keyed by customer (FK), so the receipt
   row is its own key record: UNIQUE (order, key) + the body hash, in the goods' transaction (story 54).
2. **Four eyes covers the creator AND the submitter, with no SUPER_ADMIN exception** (as for wallet adjustments): head
   office cannot approve an order it raised.
3. **Receiving needs `purchase:manage`** (the buyer side), not `inventory:adjust`; closing a short order too. Approve /
   reject need `purchase:approve`.
4. **Goods already past their use-by date are refused**, in the outlet's local date; FEFO items must carry one.
5. **Reorder suggestions use a heuristic** until 8c adds a par level: top up to TWICE the reorder level, counting
   submitted / approved / part-received orders as on order.
6. **A PO number is a sequence** (`PO-000001`), gaps allowed: it is not a tax document.

### Bugs found and fixed while verifying
* The receipt was inserted with a zero total and then updated: the append-only trigger refused our own UPDATE (story
  53). It is now written complete.
* The receiving endpoint's Idempotency-Key parameter came after defaulted ones (app import failed); reordered.
* Test expectations corrected (not code): after the fifth of eight one-pack deliveries the order is RECEIVED, so the
  losers get INVALID_STATE_TRANSITION, not only GRN_OVER_RECEIPT; the over-receipt race now uses 3-pack deliveries.
* mypy found two test typing slips (an Optional comparison, a reused variable name).

### Checks at the end of 8b-1
* `ruff check` / `ruff format --check` clean; `mypy --strict` clean (587 files).
* **macOS** (`REQUIRE_DB=1 REQUIRE_KAFKA=1 REQUIRE_CLAMAV=1 pytest`): **1142 passed, 2 skipped, 2 failed**, both
  outside 8b-1 and green when re-run alone (20 passed):
  * `test_cart_concurrency::test_fifty_concurrent_adds_sum_exactly`: a statement timeout under full-suite load;
  * `test_media::test_200mb_multipart_upload`: an httpx ReadError from the local S3; Docker clock in sync.
* **Linux** (`scripts/ci_replay.py`): **1124 passed, 22 deselected**, required tests 6/6 (1146 collected, the same as
  macOS: 1142 + 2 + 2).
* **20x in a row:** purchasing concurrency + statement counts + units and the 8a inventory concurrency file: **83/83
  every run**.
* **Mutation checks: 22 mutants, 21 KILLED, 1 equivalent** (no marker left):
  * killed: the order lock, the key re-check, over-receipt, FEFO without a date, expired goods, self-approval, the
    creator approving, the actual price, never fully received, StockLow re-arm, the supplier's price, GoodsReceived,
    suggestions (on order / rounding), valuation rounding, skipping approval, cancel after goods, stale versions,
    another outlet's order, the preferred switch, contact details in the audit;
  * equivalent: removing the early "approved orders only" check (the transition table refuses the same move with the
    same 409; story 55).
* **Statement counts:** a receipt 23 for one line, +1 per extra item, a replay 3; an order 3, the list 2, the
  suggestions 2.

### Live verification (2026-11-09, food_verify at 0035; API :8011 + publisher + inventory worker, real Kafka + Redis)
* Staff seeded with a generated password (mode-600 file, deleted): head-office ADMIN, outlet manager, inventory
  manager.
* **Head office:** supplier 201 (5 statements); the outlet's inventory manager -> 403. Suggestions before ordering:
  chicken need 6000 g (no preferred supplier: no packs), rice 4 packs of 5 kg.
* **The order:** `PO-000001` DRAFT Rs 3,700 (14 statements); the inventory manager approving -> 403
  PERMISSION_DENIED; head office approving its own -> 403 PURCHASE_SELF_APPROVAL; the outlet manager -> APPROVED (12
  statements). Suggestions then count it as on order (need 0).
* **Goods in:**
  * a part delivery sent twice at once with ONE key -> [201, 201] in 34 ms, replayed [False, True], one receipt (26 /
    8 statements);
  * rice charged Rs 310 instead of 300 a pack -> cost Rs 1,240, variance +Rs 40; the supplier's last price 31000;
  * 7 packs with 6 outstanding -> 409 GRN_OVER_RECEIPT; FEFO chicken without a date -> 422 GRN_INVALID;
  * the rest (earlier use-by date) -> RECEIVED, Rs 3,740 received (23 statements); batches in FEFO order with cost and
    value; books and valuation agree; StockLow re-armed.
* **An online order** of the dish using the chicken: deducted **269 ms** after PREPARING, from the GRN batch expiring
  first (6000 -> 5700 g, value 150000 -> 142500).
* GoodsReceived x2 **published**. Audit rows for every step; the supplier's phone in no audit row.
* **Logs** (151 lines over 3 files): no password, token, e-mail or phone.
* **Cleanup:** processes stopped; env / password / DSN files deleted; throwaway DB `food_mig8b` dropped; dev DB `food`
  untouched (0013).

### Deploy order
1. `alembic upgrade head` (0035: new tables; two CHECK swaps NOT VALID + VALIDATE under `lock_timeout = 5s`).
2. Deploy the API (the existing workers need no change).
3. Head office adds suppliers and what they supply; outlets raise orders.

## Phase 8a: inventory: ingredients, recipes, holds, FEFO deduction

Approved plan (8 split into 8a / 8b / 8c): D1 ingredients + recipes, a dish without a recipe untracked; D2 hold when
the order is taken, consume when cooking starts (cancel before: release; after: nothing back); D3 pessimistic stock
row locks in item-id order for quantities, optimistic for settings; D4 FEFO / FIFO Strategy; D5 never negative; D6 the
ledger + StockLow once per crossing; D7 existing permissions; D8 no menu change in 8a.

### What was built
* **Migration `0034`** (new tables only): inventory_items, recipe_lines, inventory_stock, inventory_batches,
  stock_holds, stock_hold_lines, stock_ledger (+ the append-only trigger). Round-tripped on a fresh DB and on
  food_verify; `alembic check` clean.
* **`app/modules/inventory/`:**
  * `recipes.py` (ONE statement for any number of lines, combos included), `strategies.py` (FEFO / FIFO);
  * `stock.py` (InventoryStockPort: reserve / release / replace / consume; `Movements`: locks, ledger, batches,
    StockLow);
  * `consumer.py` (`inventory-deduct`), `events.py` (StockLow), `service.py`, schemas, router (10 routes:
    `/inventory/...` head office, `/outlets/{id}/inventory/...`).
* **Elsewhere:**
  * `checkout.stock.stock_port()` returns the real adapter; POS send holds the bill's ingredients (409 OUT_OF_STOCK);
  * `workers/inventory_worker.py` (:59109, Prometheus target);
  * error codes STOCK_BELOW_RESERVED, RECIPE_INVALID; setting `INVENTORY_WORKER_METRICS_PORT`.
* **Tests:**
  * `test_inventory.py` (6), `test_inventory_concurrency.py` (5), `test_inventory_queries.py` (2, pinned);
  * `tests/unit/test_inventory_units.py` (4, Hypothesis);
  * `inventory_support.py` with the books check (ledger replays to the stock row, batches = on_hand, held lines =
    reserved) after every scenario.
* **Docs:** ADR 0033; PATTERNS (Port + Adapter stock, FEFO / FIFO Strategy), CONCURRENCY, INDEXES, MESSAGING,
  FAILURE_MODES (3 rows), THREAT_MODEL (1 row), FLAGSHIP_FLOWS 3, README section, INTERVIEW_STORIES 50-52.

### Decisions and deviations (please review)
1. **Deduction is pessimistic, not optimistic (D3 deviation):** it updates `reserved` on the row every checkout
   locks, so it takes the same lock; batch versions are a backstop. Optimistic + retry is used where it fits: the
   reorder level (and item edits with `expected_version`).
2. **The FEFO / FIFO rule is per ITEM, not per outlet (D4 deviation):** chicken FEFO and rice FIFO in one kitchen.
3. **A cancel after cooking started consumes the hold** even if the consumer has not run yet (story 51).
4. **The optimistic reorder level can answer 409 STALE_VERSION** under heavy contention (story 52): 200 or 409, never
   a 500; quantity changes are never blocked by it.
5. **Recipes and the ingredient catalogue are head office's** (`recipe:manage` held globally); outlet staff manage
   stock only.
6. **Pinned statement counts moved** in 4 older tests (checkout +1, modify +2, cancel / reject +1, counter send +1:
   the recipe lookup / the hold probe). A tracked checkout is 40 statements for 1 or 8 lines, +1 per distinct
   ingredient.

### Bugs found and fixed while verifying
* The StockLow re-arm was set after the last flush and discarded by the admin path's `refresh()` (story 50).
* Test expectations corrected (not code):
  * six concurrent reorder-level writers may get 409 (story 52);
  * `pg_stat_database.deadlocks` is cumulative per database, so the test measures the change across its own race.
* Mutation checks found one gap: no test reserved the same key twice at once (the saga's lock usually prevents it); a
  port-level test now does.
* **Environment:**
  * Docker was not running at the start of this session (after a restart); the containers were started and the VM
    clock resynced;
  * the OS had cleared the scratch directory, so the mutation runner and live script were rewritten;
  * food_verify's seed had TODAY as an outlet holiday (checkout OUTLET_CLOSED); that one row was deleted for the live
    run.

### Checks at the end of 8a
* `ruff check` / `ruff format --check` clean; `mypy --strict` clean (619 files).
* **macOS** (`REQUIRE_DB=1 REQUIRE_KAFKA=1 REQUIRE_CLAMAV=1 pytest -m "not nightly"`): **1058 passed, 2 skipped**; the
  same-key test was added after it (1059 + 2).
  * The first full run had 2 failures:
    * my deadlock assertion (fixed, above);
    * `test_checkout_online::test_provider_down_compensates_and_the_breaker_opens`: a post-breaker call took 0.306 s
      against its 0.3 s limit under full-suite load. It passed 10/10 alone and in the final run.
* **Linux** (`scripts/ci_replay.py`): **1039 passed, 22 deselected**, required tests 6/6 (1039 + 21 scan = 1060 =
  1058 + 2).
* **20x in a row:**
  * inventory API + concurrency + statement counts + units, the 7c-2 concurrency file, the checkout / order statement
    counts: **28/28 every run**;
  * after the same-key test was added, the inventory concurrency file again: **5/5 every run**.
* **Mutation checks: 18 mutants, 18 KILLED** (17 on the first pass, 1 after the same-key test), no marker left.
  * the stock lock, available ignoring holds, the key re-check, reserved not released on consume, the HELD gate;
  * release-after-cooking, a hold not following modify, FEFO by receipt, FIFO by expiry, adjust below holds;
  * StockLow every drop / never re-armed, the counter holding nothing, combos (components ignored / own recipe not
    winning), no optimistic retry, the consumer ignoring cooking statuses, inactive items in recipes.
* **Statement counts:**
  * tracked COD checkout 40 for 1 / 8 lines, +1 per extra ingredient;
  * stock list 3, item + batches 4, ledger 2 whatever the size.

### Live verification (2026-11-06, food_verify at 0034; API :8011 + publisher + inventory worker, real Kafka + Redis)
* **Catalogue and opening stock:**
  * staff seeded with a generated password (mode-600 file, deleted): head-office ADMIN, outlet manager, inventory
    manager, cashier;
  * items created by head office; the outlet's inventory manager -> 403;
  * opening stock: chicken in two batches, FEFO order `[(11-08, 300), (11-25, 1000)]`.
* **An online order:**
  * checkout of 2 dishes + a side -> 201 (40 statements, 81 ms): chicken reserved 240;
  * accept, then PREPARING -> the inventory worker deducted **492 ms** later: on_hand 1060, reserved 0, the 11-08
    batch down to 60 (FEFO);
  * ledger: OPENING, ADJUST_IN, HOLD 240, CONSUME -240; books agree for chicken and rice.
* **Burst:** 15 buyers at once for 10 portions of paneer -> **10 x 201, 5 OUT_OF_STOCK** in 468 ms; reserved = 1000 =
  on_hand. StockLow (available 200 < 300) written once and **published**.
* **Counter:** a bill needing paneer with none left -> 409 OUT_OF_STOCK; a bill that fits -> sent (29 statements),
  chicken reserved 120; manager void -> reserved 0.
* **Adjustment:** paneer down by 1 with everything held -> 409 STOCK_BELOW_RESERVED.
* **Holds:** 1 CONSUMED, 10 HELD, 1 RELEASED. Audit rows written for item / recipe / adjust / reorder (the counts
  include two aborted attempts before the holiday fix).
* **Logs** (484 lines over 3 files): no password, token, e-mail or phone.
* **Cleanup:** processes stopped; env / password / DSN files deleted; drift DB dropped; dev DB `food` untouched
  (0013).

### Deploy order
1. `alembic upgrade head` (0034: new tables only).
2. Deploy the API: untracked dishes behave exactly as before.
3. Start `workers.inventory_worker`. Its first start reads old order events harmlessly: no holds, so no-ops.
4. Reload Prometheus (:59109).
5. Then add ingredients, recipes and opening stock outlet by outlet.

## Phase 7c-2: POS payment, GST invoices, shift close + Z-report

Approved plan (one sub-phase): D1 payment after send, PAID final, method = the tender or SPLIT; D2 `pos_payments`, one
row per tender, client key per tap; D3 CASH (change) / CARD (reference only) / UPI (mock gateway) / WALLET (customer's
OTP); D4 no reversal, no void once money is in; D5 invoices gap-free per outlet per FY, format `SERIES/2627/000123`,
counter at full payment, online at DELIVERED; D6 close with counted cash + frozen Z-report, X-report; D7 permissions.

### What was built
* **Migrations:**
  * `0032`: tables pos_payments (+ UNIQUE client key per bill, partial UNIQUE one PENDING per bill) and invoices
    (+ UNIQUE order / (outlet, FY, seq) / number, append-only trigger);
  * outlets.invoice_series (sequence, backfill, default, NOT NULL through a validated CHECK, format CHECK);
  * pos_bills.paid_at + PAID; pos_shifts close columns + z_report;
  * CHECK swaps: orders.payment_method + SPLIT, otp_codes.purpose + POS_WALLET, bill status, shift closed_data.
    Every CHECK NOT VALID -> VALIDATE.
  * `0033`: uq_outlets_invoice_series, CONCURRENTLY.
  * Round-tripped on a fresh DB and on food_verify (300k orders; 21 outlets -> 21 series); `alembic check` clean.
* **`app/modules/pos/`:**
  * `payments.py`: the tender Strategy + PosPayments (pay, wallet code, check, cancel, settle);
  * `shifts.py`: PosShifts (close, report) + the pure `report()` / `blockers()`;
  * VoidBill refuses a bill with payments; shift FOR SHARE for writers; the drawer counts cash sales;
  * 8 new routes (payments x5, close, shifts list, report).
* **`app/modules/invoices/`** (new): models, numbering, builder (InvoiceBuilder + InvoiceDirector), service, consumer
  (`invoicing`), admin + customer routers, schemas. **`workers/billing_worker.py`** (metrics :59108, Prometheus target
  added).
* **Elsewhere:**
  * `auth/otp.py`: an optional `binding` in the code's HMAC + a per-purpose message (`POS_WALLET_OTP` template);
  * outlets: `invoice_series` on create / PATCH (locked after the first invoice);
  * `db_models.py` registers invoices.
  * **Settings:** `POS_MAX_TENDER_PAISE`, `POS_VARIANCE_REASON_PAISE`, `BILLING_WORKER_METRICS_PORT`.
  * **Error codes:** POS_BILL_NOT_PAYABLE, POS_OVERPAYMENT, POS_PAYMENT_PENDING, POS_BILL_HAS_PAYMENTS,
    POS_SHIFT_NOT_CLEAR, POS_VARIANCE_REASON_REQUIRED, INVOICE_NOT_ISSUED, INVOICE_SERIES_LOCKED.
* **Tests:**
  * `test_pos_payments.py` (8), `test_pos_payments_concurrency.py` (6), `test_pos_payments_queries.py` (1, pinned);
  * `tests/unit/test_pos_payments_units.py` (Hypothesis properties: split tenders, drawer arithmetic);
  * `pos_support.py` helpers; conftest grants sequences to the app role (mirrors `docker/postgres/init`).
* **Docs:** ADR 0032; PATTERNS (Strategy tenders, InvoiceBuilder / Director, bill State), CONCURRENCY, INDEXES,
  MESSAGING, FAILURE_MODES (5 rows), THREAT_MODEL (4 rows), FLAGSHIP_FLOWS 1h, README section, INTERVIEW_STORIES 46-49.

### Decisions and deviations (please review)
1. **No new permission codes (D7 deviation):** the plan said `pos:pay` / `pos:close_shift` / `invoice:read`; the
   catalogue already had `pos:shift_manage` and `pos:z_report`. Paying and closing your own shift = `pos:operate`;
   someone else's shift = `pos:shift_manage`; reports = `pos:z_report`; invoices = `order:read`. No permission
   migration, no role re-grants.
2. **The wallet code is bound to bill + amount** (HMAC binding, and the SMS names the amount and outlet). The cashier
   asks for the code with the amount, so the amount must be known first.
3. **Invoice numbers use `max(seq)+1` under the advisory lock** (the KOT technique), not a counter table.
4. **Outlets without a chosen series get 4 digits** (`0001` ...); a custom series must start with a letter, so the two
   never collide. It cannot change once the outlet has invoices.
5. **No buyer name / address on invoices** (B2C), so account erasure never touches a tax record. B2B (buyer GSTIN) is
   not in 7c-2.
6. **Counter sales keep `orders.captured_paise = 0`:** the money is in pos_payments, so Phase 6's refund machinery
   never picks up a counter sale. Counter refunds / credit notes are a later phase.
7. **Attribution in the Z-report:** sales by the bill's shift, money by the drawer that took it.
8. **Billing worker's first start backfills** online orders delivered inside Kafka retention (seen live: 3 old
   orders). The ADR gives the "reset to latest" step for a deploy that does not want that.
9. **Invoices are JSON only;** the PDF (lazy Proxy) waits for the reporting / media phase.

### Bugs found and fixed while verifying
* The app role had no USAGE on the new sequence in test databases: the test fixture mirrored the init's table grants
  but not its sequence grants (outlet creation 500 in the full run). Fixed in conftest; Docker init and food_verify
  were already right (checked `has_sequence_privilege`).
* `alembic check` flagged the invoices table as drift: the model registry (`db_models.py`) did not import it.
* `move()` had no entry values for PAID (the first settling payment returned 500).
* A custom series in lower case was refused: Pydantic checks `pattern` before `to_upper`; the pattern now accepts
  either case.
* **4 mutants survived the first pass, each a test gap** (story 49 for the subtle one):
  * no bill lock on payment: the FK check's KEY SHARE lock and the settle UPDATE hid it; the new test holds FOR NO
    KEY UPDATE and makes a part payment;
  * the consumer's status gate: now called directly on an undelivered order;
  * `build()` without `check()`: a mismatching numbered build;
  * the drawer counting the tendered cash: asserted where change is given.

### Checks at the end of 7c-2
* `ruff check` / `ruff format --check` clean; `mypy --strict` clean (600 files).
* **macOS** (`REQUIRE_DB=1 REQUIRE_KAFKA=1 REQUIRE_CLAMAV=1 pytest -m "not nightly"`): **1041 passed, 2 skipped**;
  the bill-lock test was added after it (1042 + 2).
* **Linux** (`scripts/ci_replay.py`): **1023 passed, 22 deselected**, required tests 6/6 (1023 + 21 scan = 1044 =
  1042 + 2).
  * The first replay had 1 failure: `tests/unit/test_singleton.py`, `/health/ready` 503 after 2.27 s inside the
    container (a dependency probe timing out). Not 7c-2 code; the re-run passed.
* **20x in a row:** POS 7c-1 + 7c-2 API, concurrency, statement counts, units / properties: **35/35 every run except
  one** (run 10: 1 failed, 34 passed, 48 s instead of ~28 s; the failing test's name was not captured).
  * 40 further runs (10 of the set, 30 of the integration files with failure output) were all clean.
  * Postgres logged no deadlock or lock timeout in that window. **Open item:** one unexplained failure in 60 runs.
* **Mutation checks: 19 mutants, 19 KILLED** (15 on the first pass, 4 after the test fixes above), no marker left.
* **Statement counts** (the same for a 1-line and an 8-line bill / a 1-bill and an 8-bill shift): payments view 5,
  part payment 18, settling payment 28, report 6, close 13.

### Live verification (2026-10-28, food_verify at 0033; API :8011 + publisher + kitchen worker + billing worker, real Kafka + Redis, mock gateway)
* **Bill 1:**
  * Paying an OPEN bill -> 409 POS_BILL_NOT_PAYABLE. Sent; total 1,239.41.
  * Card 100.00 double-tapped at once -> 200 / 200, one payment (18 statements). A card number as reference -> 422.
  * Wallet code: SMS "<code> approves a wallet payment of Rs 150.00 at Seed Kitchen 1 ...". The same code for 150.01
    -> 400 OTP_INVALID; for 150.00 -> captured, balance 0.
  * UPI for the rest -> PENDING with the QR; manager void -> 409 POS_BILL_HAS_PAYMENTS; check -> still PENDING.
  * The customer paid at the provider; check -> **PAID, SPLIT, invoice `0002/2627/000004`** (25 statements, 23 ms).
  * The invoice: FY 2026-27, INTRA_STATE, taxable 1,180.39 + CGST 29.50 + SGST 29.52 = 1,239.41. Lines: 3 items
    (HSN 9963) + packaging (SAC 996331). Payments: CARD / WALLET / UPI.
  * `UPDATE invoices` as the migration role -> refused (trigger). The order is CAPTURED / SPLIT and linked to the
    wallet's customer.
* **Bill 2 and the close:**
  * Close with bill 2 unpaid -> 409 POS_SHIFT_NOT_CLEAR ("unpaid_sent_bills=1").
  * Cash: due 574.80, handed 600.00 -> change 25.20, PAID, invoice 000005.
  * X-report: 2 PAID; tenders CASH 574.80 / CARD 100.00 / UPI 989.41 / WALLET 150.00; expected cash 1,574.80.
  * Close Rs 200 short without a reason -> 422; another cashier -> 404; with a reason -> CLOSED, variance -200.00
    (13 statements).
  * Z: collected = sales total 1,814.21, invoices 000004 .. 000005. A new bill on the closed shift -> 409.
* **Eight tills at once:** 8 x 200 in 220 ms, invoices 000006 .. 000013, contiguous.
* **Online order:**
  * Invoice before delivery -> 404 INVOICE_NOT_ISSUED.
  * Accept -> PREPARING -> READY -> DELIVERED; the billing worker issued `0002/2627/000014` (ONLINE, COD 615.80),
    which the customer saw **59 ms** after the DELIVERED call. One invoice for the order.
  * On its first start the worker also invoiced 3 online orders delivered in earlier live runs (seq 1-3, decision 8).
* **Totals:** 14 invoices in food_verify, **0 gaps**.
  * Audit: pos.payment.take 13, pos.payment.check 2, pos.payment.wallet_code 1, pos.shift.close 1, pos.shift.open 2,
    pos.bill.* 32.
* **Logs** (1,699 lines over 4 files): no password, token, wallet code, phone or card number.
* **Cleanup:** processes stopped; env / password / DSN / secrets files deleted; the drift DB dropped; dev DB `food`
  untouched (0013).

### Deploy order
1. `alembic upgrade head`: 0032 (new tables; CHECK swaps NOT VALID + VALIDATE; the series backfill on outlets, which
   is small), then 0033 (CONCURRENTLY).
2. Deploy the API.
3. Create the `invoicing` group at the latest offset unless a backfill is wanted (ADR 0032).
4. Start `workers.billing_worker` (1+ replicas), and reload Prometheus (:59108 target).

## Phase 7c-1: POS: shifts, bills, Commands, send to kitchen

Approved plan: D0 split 7c into 7c-1 / 7c-2; D1 a bill is a draft edited by Commands and becomes an order (channel POS)
at "send"; D2 the kitchen gets it at send (dine-in pays later); D3 `pos:discount` up to POS_MAX_DISCOUNT_BPS (20 %);
D4 a void only before payment (a sent bill's order is cancelled, its open tickets voided); D5 / D6 are 7c-2 (online
invoices at DELIVERED, wallet at the counter with the customer's OTP).

### What was built
* **Migrations:**
  * `0030`: tables pos_shifts (+ partial UNIQUE one open per cashier per outlet), pos_cash_movements, pos_bills
    (+ partial index on live bills), pos_bill_lines;
  * orders: customer_id / address / delivery_location / checkout_saga_id / payment_method DROP NOT NULL
    (metadata-only), new fulfilment (constant default) / table_no / pos_bill_id, CHECKs fulfilment / online_fields /
    pos_fields;
  * command_log kind CHECK swap. Every CHECK NOT VALID -> VALIDATE.
  * `0031`: uq_orders_pos_bill, CONCURRENTLY.
  * Round-tripped on food_verify (300k orders), `alembic check` clean.
* **`app/modules/pos/`:** models, states (BILL_TRANSITIONS + `move`, the one writer), commands (7 PosCommands), service
  (invoker + LIFO undo + shifts + send), pricing (`price_bill` + pure `counter_snapshot` + the one-off discount rule),
  schemas, router (14 routes).
* **Orders:** the builder's POS branch + `OrderDirector.build_pos_order`; OrderConfirmed carries channel / fulfilment /
  table_no; OrderDetailOut shows channel / fulfilment / table_no; staff cancel refuses POS orders; five online-only
  paths guard the now-optional columns.
* **Shared:** `static_data/commands.py` (CommandKind for kitchen + POS), `static_data/pos.py`. **Settings:**
  `POS_MAX_DISCOUNT_BPS`, `POS_MAX_BILL_LINES`, `POS_MAX_QTY`, `POS_MAX_FLOAT_PAISE`. **Error codes:**
  POS_SHIFT_REQUIRED, POS_SHIFT_ALREADY_OPEN, POS_BILL_NOT_EDITABLE, POS_DISCOUNT_LIMIT, POS_BILL_EMPTY,
  POS_BILL_BLOCKED, POS_BILL_LIMIT. No new permissions (pos:operate / discount / void existed).
* **Tests:** `test_pos.py` (9), `test_pos_concurrency.py` (3), `test_pos_queries.py` (1, pinned), `tests/unit/
  test_pos_units.py` (4, incl. a Hypothesis property); `pos_support.py`.
* **Docs:** ADR 0031; PATTERNS (Command for the POS, the Director, bill State, a 7c-1 section), CONCURRENCY, INDEXES,
  MESSAGING, FAILURE_MODES (4 rows), THREAT_MODEL (2 rows), FLAGSHIP_FLOWS (1g), README section, INTERVIEW_STORIES 43-45.

### Decisions and deviations (please review)
1. **A sent bill is not edited** (the kitchen has it): a dine-in second round is a new bill for the same table.
2. **The counter is open while the outlet is ACTIVE**, whatever its online hours (staff at the counter decide).
3. **A held bill resumed by another cashier moves to their shift** (whoever finishes the sale owns it in the Z-report).
4. **Undo is LIFO over the bill's commands** and each undo re-checks its own precondition; a void is never undone.
5. **Every command bumps the bill's version** (story 43), so line-only changes are seen by `expected_version`.
6. **Payment fields stay empty until 7c-2:** a POS order is CONFIRMED with payment_status PENDING and payment_method NULL.

### Checks at the end of 7c-1
* `ruff check` / `ruff format --check` clean; `mypy --strict` clean (581 files).
* **macOS** (`REQUIRE_DB=1 REQUIRE_KAFKA=1 REQUIRE_CLAMAV=1 pytest -m "not nightly"`): **1015 passed, 2 skipped**
  (the 2 Linux-only memory tests).
* **Linux** (`scripts/ci_replay.py`): **996 passed, 22 deselected**, required tests 6/6 (996 + 21 scan = 1017 = 1015 + 2).
* **20x in a row:** POS API + concurrency + statement counts + units / property: **17/17 every run**.
* **Mutation checks: 15 mutants, 15 KILLED on the first run** (no marker left): no bill lock, shift never required,
  no merge, availability ignored, no discount cap, undo oldest-first, undo restores a new line number, a second send
  refused, line-only changes keep the version, a sent bill's order not cancelled, packaging on dine-in, 7a cancels a
  POS order, a POS order born PENDING, resume keeps the holder's shift, cash out beyond the drawer.
* **Statement counts:** bill view 5, add 18, send 20, the same for 1 and 8 lines.

### Live verification (2026-10-27, food_verify at 0031; API :8011 + publisher + kitchen worker + live relay, real Kafka + Redis)
* Staff seeded with a generated password (mode-600 scratch file, deleted): 2 cashiers, an outlet manager, a kitchen
  manager (watching the KDS over WebSocket).
* Bill without a shift -> 409 POS_SHIFT_REQUIRED; open shift 201 (7 statements), again 409.
* 3 adds -> lines `[(1, 3), (2, 1)]` (merged; 18 statements). 10 % discount -> subtotal 49,903, discount 4,990, total
  45,913, INTRA_STATE; 25 % -> 403 POS_DISCOUNT_LIMIT; undo -> discount 0, total 50,903; re-applied.
* Hold -> HELD; cashier 2 resumes -> OPEN on THEIR shift.
* **Send** -> 200 (20 statements); the live KDS got KotCreated MAIN #1 + TANDOOR #2 **834 ms** later (outbox ->
  Kafka -> kitchen worker -> outbox -> Kafka -> relay -> Redis -> WebSocket). Send again -> the same order. The
  order: CONFIRMED / POS / TAKEAWAY, "Ravi", payment_method NULL, discount 4,990.
* **Second bill** (DINE_IN, T7) sent; cashier void -> 403; manager void -> VOID, order CANCELLED, the KDS showed
  KotVoided.
* Audit: pos.shift.open 2, pos.bill.open 2, pos.bill.command 9, pos.bill.undo 1, pos.bill.send 3 (refused calls write
  none). The bill's history: 3 adds, 3 discounts (set, undo, set), hold, resume.
* **Logs** (184 lines over 4 files): no password, token or e-mail.
* **Cleanup:** processes stopped; env / password / DSN files deleted; dev DB `food` untouched (0013).

## Phase 7b: live streams (KDS + customer order status), station capacity, sold out

Approved plan: D1 the token in the first WebSocket frame (never the URL, no cookie); D2 capacity limits STARTING a
ticket (IN_PROGRESS per station), managers may override; D3 sold out = the existing per-outlet availability; D4 the
customer's live order status included; D5 an auto-reject cutoff (`ORDER_AUTO_REJECT_NOT_BEFORE`).

### What was built
* **`app/live/`:** `hub.py` (LiveHub: one PSUBSCRIBE per API process, per-socket mailboxes with version filter and a
  bounded buffer, caps, degraded broadcast, epoch), `session.py` (`serve_live` template: Origin, first-frame auth,
  feed authorize, snapshot, sender / receiver / ticker with re-auth, resync, expiry, pings, close codes;
  `LiveFeed` strategy), `relay.py` (`live-relay` consumer: KOT events -> the outlet's channel, order status events ->
  the order's channel; drops on a Redis error).
* **Feeds + routes:** `WS /api/v1/admin/outlets/{outlet_id}/kitchen/stream[?station=]` (KitchenFeed: `kot:read` at
  the outlet; snapshot = open tickets + lines + station load), `WS /api/v1/customer/orders/{order_id}/stream`
  (OrderStatusFeed: own orders only).
* **Kitchen:** `kitchen_stations.capacity` (migration `0029`, CHECK > 0 NOT VALID -> VALIDATE), the capacity check in
  start (station row lock after order -> ticket; 409 STATION_AT_CAPACITY; kitchen managers may), `GET .../kitchen/load`,
  `PUT .../kitchen/availability/{variant_id}` (CatalogService.set_override: audited, cache bump, price kept; answers
  the PENDING orders containing the dish).
* **Orders:** `ORDER_AUTO_REJECT_NOT_BEFORE` (scan + re-check under the lock).
* **Process:** `workers/live_relay.py` (metrics :59107, scrape list). The API lifespan starts / stops the hub.
* **Settings:** `LIVE_ENABLED`, `LIVE_AUTH_TIMEOUT_S`, `LIVE_REAUTH_S`, `LIVE_RESYNC_S`, `LIVE_DEGRADED_RESYNC_S`,
  `LIVE_PING_S`, `LIVE_SEND_BUFFER`, `LIVE_MAX_CONNECTIONS`, `LIVE_MAX_PER_SUBJECT`, `LIVE_RELAY_METRICS_PORT`,
  `ORDER_AUTO_REJECT_NOT_BEFORE`. **Error code:** STATION_AT_CAPACITY. **Redis key family:** `live` (pub/sub only).
  **Metrics:** live_connections, live_frames_total, live_closes_total, live_relay_total, live_hub_subscribed.
* **Tests:** `test_live.py` (8, real uvicorn + real WebSocket clients, two API processes on one Redis),
  `test_kitchen_7b.py` (3), 2 new concurrency tests (the last capacity slot: a race + a deterministic one), the KDS
  snapshot statement count, `tests/unit/test_live_units.py` (5). Test infra: `DbApp.asgi` / `DbApp.state`
  (`tests/conftest.py`), `tests/integration/live_support.py`; `websockets` declared as a dev dependency.
* **Docs:** ADR 0030; PATTERNS (cross-process Observer, Template Method + Strategy for feeds, a 7b section),
  CONCURRENCY, MESSAGING, FAILURE_MODES (7 rows), THREAT_MODEL (4 rows), FLAGSHIP_FLOWS (1f), README section,
  INTERVIEW_STORIES 40-42.

### Decisions and deviations (please review)
1. **Every API process receives every live frame** (one PSUBSCRIBE) and filters locally. Fine at hundreds of events
   per second; past that, per-channel subscriptions or sharded pub/sub (ADR 0030), with no protocol change.
2. **The relay drops a frame on a Redis error** instead of retrying through Kafka: a late frame is worse than the next
   snapshot. Screens are at most `LIVE_RESYNC_S` (60 s) stale after any failure, 5 s while Redis is down.
3. **A browser without a matching Origin is refused at the handshake;** a client with no Origin (a native app) is
   accepted and still needs a token.
4. **Customers get status events only** (confirmed / status changed / rejected / cancelled / modified), not refunds;
   they see refunds through the snapshot's payment / refund fields.
5. **Capacity only limits starts;** tickets still get created and claimed and wait QUEUED; a lower capacity never
   stops what is already cooking.

### Checks at the end of 7b
* `ruff check` / `ruff format --check` clean; `mypy --strict` clean (563 files).
* **macOS** (`REQUIRE_DB=1 REQUIRE_KAFKA=1 REQUIRE_CLAMAV=1 pytest -m "not nightly"`): **998 passed, 2 skipped**
  (the 2 Linux-only memory tests). Reconciles with Linux: 979 + 21 scan = 1000 = 998 + 2.
* **Linux** (`scripts/ci_replay.py`): **979 passed, 22 deselected**, required tests 6/6 (979 + 21 scan = 1000).
* **20x in a row:** live streams + kitchen concurrency + statement counts + 7b API + units: **37/37 every run**.
* **Mutation checks: 15 mutants, 15 KILLED** (no marker left): no stale filter, unbounded buffer, no Origin check, no
  re-auth, no resync after a gap, no degraded interval, no KDS permission, station filter ignored, anyone watches any
  order, kitchen frames on the wrong channel, no station row lock (first SURVIVED the race test: story 40; killed
  3/3 by the new deterministic test), capacity never enforced, no manager override, sold out not written, no cutoff.
* **Migration** 0029 round-tripped on food_verify (upgrade -> downgrade -> upgrade), `alembic check` clean.

### Live verification (2026-10-26, food_verify at 0029; TWO API processes :8011 / :8012 + publisher + kitchen worker + live relay, real Kafka + Redis, `LIVE_REAUTH_S=5`)
* Staff seeded with a generated password (mode-600 scratch file, deleted). The KDS screen connected to **:8012**, the
  customer's screen to **:8011**.
* **KDS snapshot** on :8012: 95 open tickets (the 7a EXPLAIN volume) + load per station.
* **Accept on :8011** -> the customer's screen got OrderConfirmed v2 after **179 ms**; the KDS on :8012 got KotCreated
  MAIN #11 + TANDOOR #12 after **701 ms** (outbox poll -> Kafka -> kitchen worker -> outbox -> Kafka -> relay -> Redis).
* **Chef start on :8011** -> KotStarted v2 on the :8012 screen after **517 ms**; the customer's screen ->
  OrderStatusChanged CONFIRMED -> PREPARING.
* **Capacity 1 on TANDOOR:** chef start #1 200, #2 409 STATION_AT_CAPACITY, kitchen manager 200; load
  `{capacity 1, queued 1, cooking 2}`.
* **Sold out:** 200, 45 PENDING orders listed (seeded orders contain the dish); a customer adding it -> 409
  PRODUCT_UNAVAILABLE; back on sale -> add 200.
* **Refusals:** a foreign Origin -> handshake 403; a manager on another outlet -> 4403; another customer on someone's
  order -> 4404; **logout on :8011 -> the KDS on :8012 closed 4001 after 5.0 s**.
* **Logs** (1,616 lines over 5 files): no password, token, phone, address, coordinate or idempotency key (one match of
  the pincode pattern was the microseconds of a timestamp, checked).
* **Cleanup:** processes stopped; env / password / DSN files deleted; dev DB `food` untouched (0013).

## Phase 7a: outlet order flow + kitchen

Approved plan: split Phase 7 into 7a / 7b / 7c; D2 KOTs when the outlet ACCEPTS (not at placement); D3 auto-reject
after `ORDER_ACCEPT_TIMEOUT_S` (default 600 s) with coupon release + refund through the 6a job; D4 least-load
auto-assign, skill-match alternative, manual assign / revoke as Commands; D5 station by category with a per-product
override. Payments stay on the mock simulation.

### What was built
* **Migrations:**
  * `0027`: tables `kitchen_stations`, `chef_profiles`, `kots` (+ partial open-queue and chef-load indexes),
    `kot_items`, `command_log`; `station_code` on categories / products; `rejected_at` / `reject_reason` on orders;
    the three CHECKs on existing tables NOT VALID -> VALIDATE.
  * `0028`: `ix_orders_outlet_open`, `ix_orders_pending_since` (partial), CONCURRENTLY.
  * Round-tripped (upgrade -> downgrade 0026 -> upgrade) on food_verify, `alembic check` clean.
* **Orders:**
  * `outlet.py`: OutletOrderService (queue with `accept_by`, accept, reject, hand moves PREPARING / READY /
    DELIVERED, staff cancel of CONFIRMED / PREPARING voiding open KOTs), all audited, optional `expected_version`;
    `auto_reject_stale` (job `orders.auto_reject`, every minute, + `scripts/auto_reject_orders.py`).
  * `closing.py`: ONE "close an unfulfilled order" (stock, refund due, CAS, event, coupon LAST), now also used by the
    5c customer cancel (statement counts unchanged).
  * `RejectedState` writes `rejected_at` / `reject_reason`; events OrderConfirmed / OrderRejected /
    OrderStatusChanged; `router_admin.py`; the customer sees `reject_reason`.
* **Kitchen (`app/modules/kitchen/`):** states (KOT State machine, the ONE writer), numbering (advisory lock + max + 1),
  routing, assignment (LeastLoad / SkillMatch), commands (AssignChef / RevokeChef + invoker + undo), tickets (create /
  void / advance_order + the pure `kitchen_targets`), service (claim SKIP LOCKED, start, done, void, reprint,
  priority, chefs, stations, routing), consumer `kitchen-kot`, events (kot.events), schemas, router (19 routes).
* **Process:** `workers/kitchen_worker.py` (metrics :59106, added to the Prometheus scrape list).
* **Settings:** `ORDER_ACCEPT_TIMEOUT_S`, `ORDER_AUTO_REJECT_BATCH`, `KITCHEN_AUTO_ASSIGN`, `KITCHEN_ASSIGN_STRATEGY`,
  `KITCHEN_QUEUE_LIMIT`, `KITCHEN_WORKER_METRICS_PORT`. **Error codes:** KOT_ASSIGNED_TO_OTHER,
  CHEF_PROFILE_REQUIRED, CHEF_NOT_ON_SHIFT, COMMAND_NOT_UNDOABLE. **Coupon release reason:** ORDER_REJECTED.
  No new permissions (the catalogue already had order / kot / kitchen / chef).
* **Tests:** `test_kitchen.py` (8), `test_kitchen_concurrency.py` (7), `test_kitchen_queries.py` (1, pinned counts),
  `tests/unit/test_kitchen_units.py` (10, incl. 2 Hypothesis properties); `kitchen_support.py`.
* **Docs:** ADR 0029; PATTERNS (Command filled, Strategy / State rows, a 7a section), CONCURRENCY, INDEXES +
  `docs/explain/phase7a_kitchen.md` (+ `scripts/explain_kitchen.py`), FLAGSHIP_FLOWS (1e), FAILURE_MODES (6 rows),
  MESSAGING, THREAT_MODEL (3 rows), README section, INTERVIEW_STORIES 36-39.

### Decisions and deviations (please review)
1. **KOTs at accept, not at placement** (D2, against SPEC's "OrderPlaced -> KOT" example): a PENDING order can still
   change. The consumer is COMMUTATIVE with a DB-state gate (no tickets for an order cancelled meanwhile).
2. **A rejected order stays REJECTED when refunded** (6a D4: only CANCELLED becomes REFUNDED); `payment_status`
   says REFUNDED.
3. **READY -> DELIVERED by staff** is the counter / own-fleet handover until riders exist (Phase 9).
4. **Every kitchen write is audited** (SPEC: "audit log on every admin write"), including claim / start / done: one
   audit row per kitchen action.
5. **Auto-assign is a hint**, not an invariant (no lock on chefs): two tickets at once may pick the same chef.
6. **Station routing is catalog-wide** (`kitchen:manage` GLOBAL); stations are per outlet; an outlet without the
   station sends the dish to MAIN.
7. **DEPLOYMENT NOTE (found in the live run):** the first `orders.auto_reject` run rejects EVERY PENDING order older
   than `ORDER_ACCEPT_TIMEOUT_S`, in batches of 100 per minute. food_verify holds 3,801 seeded PENDING orders (back to
   2025). In a real rollout, PENDING orders that predate the outlet queue would be rejected and refunded. Before
   enabling the job anywhere with old PENDING orders: accept / reject them, or start with a large timeout. Not
   automated in 7a; say if you want a "not before <deploy time>" cutoff.

### Checks at the end of 7a
* `ruff check` / `ruff format --check` clean; `mypy --strict` clean (550 files).
* **macOS** (`REQUIRE_DB=1 REQUIRE_KAFKA=1 REQUIRE_CLAMAV=1 pytest -m "not nightly"`): **979 passed, 2 skipped**
  (the 2 Linux-only memory tests). Reconciles with Linux: 960 + 21 scan = 981 = 979 + 2.
* **Linux** (`scripts/ci_replay.py`): **960 passed, 22 deselected**, required tests 6/6.
* **20x in a row:** kitchen concurrency + statement counts + units / properties: **17/17 every run** (the 7th
  concurrency test, added after the mutation run, ran 20/20 on its own and in both final full suites).
* **Regression:** the 5c customer cancel now goes through `orders.closing`; its pinned statement counts and every
  order / refund / wallet test pass unchanged (one fix: the stock-port failure mapping to 409 OUT_OF_STOCK, caught by
  `test_stock_port_gets_both_sides_once_and_a_failure_rolls_back_everything`).
* **Mutation checks: 17 mutants, 17 KILLED** (no marker left): no SKIP LOCKED (killed only by the new held-ticket test:
  story 36), no claim lock, skills ignored, no advisory lock, tickets for a cancelled order, no MAIN fallback, READY
  on the first cooked ticket, no PREPARING on start, no auto-reject cutoff, no refund due, staff cancel without void,
  undo without its check, another outlet's order accepted, anyone starts another chef's ticket, no OrderConfirmed,
  DONE voidable, never auto-assigns. The first run also hit a Docker VM clock skew of 442 s (conftest preflight
  stopped one mutant's tests); resynced with `docker run --rm --privileged alpine hwclock -s`, no restart.
* **EXPLAIN** on 300,817 orders / 200,010 KOTs (2,002 open): every 7a query on its new index, all < 0.11 ms.

### Live verification (2026-10-26, food_verify at 0028; API :8011 + publisher + Kafka + kitchen worker + payments worker, mock gateway)
* Staff seeded with a generated password (mode-600 scratch file, deleted): outlet manager, kitchen manager, 2 chefs
  (TANDOOR / any); an OUTLET kitchen manager routing a category -> 403 (needs a global grant).
* **COD order, 2 categories** -> accept 200 (13 statements) -> customer cancel 409 ORDER_NOT_CANCELLABLE -> the kitchen
  worker (which first consumed the 1,306-event backlog without a transaction) created MAIN #7 + TANDOOR #8 ->
  start / done (15-18 statements) -> PREPARING -> READY -> handover DELIVERED; timeline PENDING -> CONFIRMED ->
  PREPARING -> READY -> DELIVERED.
* **ONLINE order** -> reject OUTLET_BUSY: refund due 51,901 = captured -> `run_refunds` -> the customer sees
  REJECTED / REFUNDED, reason OUTLET_BUSY.
* **Commands:** revoke -> chef 2 claims the ticket -> undo of the revoke 409 COMMAND_NOT_UNDOABLE; a manager on
  another outlet's path -> 403.
* **Staff cancel** of a CONFIRMED order -> both KOTs VOID "order cancelled: ITEM_OUT_OF_STOCK".
* **Auto-reject:** our order made the oldest, the job run with batch 1 -> REJECTED ACCEPT_TIMEOUT; PENDING
  3,802 -> 3,801 (seed data untouched).
* KOT numbers of the day: 1..10, no gap (across the 4 script attempts: the first ones stopped on script bugs: the
  ONLINE checkout under the outlet's minimum order, a stale chef from an earlier attempt correctly winning
  KOT_ASSIGNED_TO_OTHER, the auth rate limit; waited 65 s between attempts).
* Audit rows for every action kind; `verify_orders` 0 problems.
* **Logs** (1,764 lines, per file; the control pattern matched 178 lines): no password, token, OTP, phone, address,
  coordinate or idempotency key.
* **Cleanup:** processes stopped; env / password / DSN files deleted; dev DB `food` untouched (0013). The 200k
  EXPLAIN KOTs stay in food_verify as volume.

## Phase 6b: the wallet

Approved plan: D1 split payment (wallet + COD / ONLINE) included; D2 refunds to the original method first, the
wallet when chosen or when the payment was the wallet; D3 no expiry; D4 every adjustment needs approval. Standing
decision (2026-10-26): payments stay a static simulation (mock gateway); Razorpay stays dormant.

### What was built
* **Migrations:**
  * `0025`:
    * tables `wallet_accounts` (4 system accounts seeded), `ledger_entries`, `ledger_lines`, `wallet_topups`,
      `wallet_adjustments`;
    * triggers: append-only on entries and lines; a DEFERRED constraint trigger for balanced entries;
    * CHECK swaps (saga state + WALLET_DEBITED, failure + INSUFFICIENT_WALLET_BALANCE, idempotency scope + wallet,
      intent purpose, refund destination), all NOT VALID + VALIDATE;
    * new columns on payment_intents / checkout_sagas / refunds / orders.
  * `0026`: `uq_payment_intents_topup`, CONCURRENTLY.
  * Both round-tripped with no drift; food_verify migrated in < 1 s.
* **`app/modules/wallet/`:**
  * `ledger.py` (`Ledger.post`: key before and under the lock, overdraft / limit refusals, entry + 2 lines + stored
    balance; statement keyset);
  * `topups.py` (create / outcome / reconcile; capture wins);
  * `adjustments.py` (maker-checker, audited);
  * `reconciliation.py` + `scripts/verify_wallet.py`;
  * `ports.py` (the real WalletPort for account deletion), `service.py`, schemas, routers.
* **Checkout:**
  * `payment_method=WALLET` and `use_wallet` (hashed only when set, so 5b keys keep replaying);
  * the wallet part is decided at pricing;
  * the WALLET_DEBITED step runs only when there is a wallet part (other checkouts: unchanged statement counts);
  * a reversal in compensation; the intent covers only the rest;
  * the COD cap counts the cash part; `WalletBusyError` is transient for the runner.
* **Orders:**
  * `captured_paise` = ONLINE capture + wallet part;
  * refund due derives from the GRAND total;
  * a modify keeps the wallet part (capped at the new total);
  * the paid cap also covers WALLET orders;
  * cancel takes `refund_to_wallet`.
* **Refunds** (6a): destination GATEWAY | WALLET. The gateway gets back what it holds first, the rest goes to the
  wallet (REFUND entry, settles at once). "Fully refunded" counts every destination.
* **Payments:** intent purpose CHECKOUT | TOPUP; the consumer credits top-ups in its dedupe transaction.
* **Jobs:** `wallet.reconcile_topups` (5 min, + `scripts/reconcile_topups.py`), `wallet.verify_ledger` (daily,
  gauge `wallet_ledger_drift`, alert WalletLedgerDrift).
* **Settings:** `WALLET_MAX_BALANCE_PAISE`, `WALLET_TOPUP_MIN/MAX_PAISE`, `WALLET_ADJUSTMENT_MAX_PAISE`,
  `WALLET_LOCK_TIMEOUT_MS`.
* **Tests:**
  * `test_wallet_ledger.py` (5, incl. 50 concurrent debits, 20 same-key posts, Hypothesis);
  * `test_wallet.py` (10);
  * `test_wallet_checkout.py` (9);
  * the enum-width guard extended;
  * test truncation reseeds the system accounts.
* **Docs:**
  * ADR 0028;
  * PATTERNS (double-entry ledger, maker-checker), CONCURRENCY, FAILURE_MODES (4 rows), FLAGSHIP_FLOWS (1d),
    MESSAGING, THREAT_MODEL, INDEXES;
  * README section, INTERVIEW_STORIES 34-35.

### Decisions and deviations (please review)
1. **System accounts store no balance and are never locked** (theirs = the sum of their lines, verified daily).
   Otherwise every wallet payment of every customer would wait on one SALES row.
2. **A WALLET payment is not "paid" like a capture:** a cart edited during a WALLET checkout still aborts
   (CART_CHANGED, compensated), because a wallet debit is reversible.
3. **Top-up credits ignore the wallet limit when the money arrives** (capture wins); the limit is enforced when the
   top-up is created.
4. **Top-up 202 answers are stored as the key's final answer:** a replay returns PENDING; `GET /wallet/topups/{id}`
   shows CREDITED.
5. **A paid order (ONLINE or WALLET) still cannot cost more after a modify** (409 ORDER_TOTAL_INCREASE): no top-up
   debit on modify in 6b.
6. **Admin live check:** the maker-checker flow was verified in tests only (two seeded staff accounts); the live run
   covers customers.

### Checks at the end of 6b
* `ruff check` / `ruff format --check` clean; `mypy --strict` clean (522 files).
* **macOS** (`REQUIRE_DB=1 REQUIRE_KAFKA=1 REQUIRE_CLAMAV=1 pytest -m "not nightly"`): **953 passed, 2 skipped**
  (the 2 Linux-only memory tests).
* **Linux** (`scripts/ci_replay.py`): **934 passed, 22 deselected**, required tests 6/6. Reconciles:
  934 + 21 scan = 955 = 953 + 2.
* **20x in a row:** wallet ledger / API / checkout + refunds + checkout saga + checkout queries + coupon races:
  **81/81 every run**.
* **Regression before the new tests:** the 510 checkout / order / refund / Razorpay / query-count / profile tests
  passed unchanged. Checkout statement counts are unchanged without a wallet.
* **Mutation checks: 11 mutants, 10 KILLED, 1 equivalent** (no marker left):

  | Mutant | Killed by |
  |---|---|
  | no overdraft check in code | the DB CHECK refuses: error type |
  | no wallet row lock | 50 debits |
  | key not re-checked under the lock | 20 same-key posts |
  | late capture not credited | declined-then-paid |
  | self-approval in code | the DB CHECK refuses: 500 instead of 403 |
  | no reversal | declined case |
  | gateway asked for the full amount | split amount |
  | WALLET insufficient not refused up front | saga written |
  | refunds all to the gateway | wallet destination |
  | modify drops the wallet part | COD + wallet |

  * **Equivalent:** "a resumed saga debits again". The debit and its state commit together (ADR 0028).
  * **Harness artifact:** the first run showed an empty summary for the reversal mutant. The anchor had cut a
    comment and left a syntax error (story 35); fixed and KILLED.
* **Migrations** 0025 / 0026 upgrade -> downgrade -> upgrade on a fresh DB, no drift; food_verify in < 1 s.
* **Alerts:** payments.yml 5 rules (+ WalletLedgerDrift), promtool tests.

### Live verification (2026-10-26, food_verify at 0026; API :8011 + publisher + Kafka + payments worker, mock gateway)
* **Top-up** 1,50,000 -> 202 PENDING (9 statements); the same key -> identical (1 statement); paid on the mock page
  -> credited through outbox -> Kafka -> worker; balance 150,000.
* **Checkout WALLET** -> 201, a WALLET order, payable 0, wallet 122,940 (44 statements: pricing + the WALLET step);
  balance 27,060.
* **WALLET without enough** -> 409 INSUFFICIENT_WALLET_BALANCE, 0 sagas written (6 statements).
* **Split** (`use_wallet` + ONLINE) -> 202, the gateway asked for 96,881 (wallet part 27,060), balance 0; paid ->
  placed ONLINE, wallet_applied 27,060, payable 96,881, captured 123,941.
* **Cancel both** -> run_refunds `{planned 2, succeeded 3}`:
  * split order -> GATEWAY 96,881 + WALLET 27,060;
  * WALLET order -> WALLET 122,940;
  * both REFUNDED / REFUNDED;
  * balance back to 150,000. The movements are exactly TOPUP, 2x ORDER_PAYMENT, 2x REFUND.
* **Verifiers:** `verify_wallet` 0 problems, `verify_orders` 0 problems.
* **Logs** (137 lines, per file; the control pattern matched): no token, password, OTP, address, coordinate, phone
  or idempotency key.
* **Cleanup:** env / DSN files deleted; processes stopped; scratch DB `food_drift6b` dropped; dev DB `food`
  untouched (0013).

## Phase 6a: real payments, webhooks, refunds

Approved plan: split Phase 6 into 6a (this) and 6b (wallet). D1 split; D2 Razorpay only; D3 refunds to the original
method; D4 REFUNDED only for a fully refunded cancelled order; D5 two webhook secrets.

### Part 0
| Item | Result |
|---|---|
| Seeded coupons drifting (500 `SEEDP*` on food_verify) | `scripts/seed_pricing.py` inserted 200k redemptions without setting the coupons' counters. It now sets them from the inserted rows, the verifier's own way; new `tests/integration/test_seed_pricing.py` (mutation: without the fix, it fails). food_verify reseeded: `coupons_with_drift=0`, `verify_orders` 0 problems. |

### What was built
* **Migration 0024** (new tables: plain indexes; CHECKs NOT VALID + VALIDATE):
  * `refunds`;
  * `payment_webhook_events`;
  * `mock_gateway_refunds` + `mock_gateway_control.refunds_fail`;
  * `payment_intents.refunded_paise` + CHECK `refunded_bounds`; the gateway CHECK gains `razorpay`.
  * Round-tripped on a fresh DB, no drift; applied on food_verify.
* **`app/infra/factory.py`:** InfraFactory (Abstract Factory). `LocalInfraFactory` / `CloudInfraFactory` build the
  gateway, SMS / email senders and storage. `INFRA_FAMILY` (unset: cloud in prod); `payments.dependencies` and the
  senders delegate to it.
* **Payments:**
  * `razorpay.py`: the adapter and both Razorpay signatures;
  * `gateway.py`: `refund` / `refund_status` on the port; `PaymentGatewayRejectedError`; mock refunds; the breaker
    counts outages, not refusals;
  * `webhooks.py`: `POST /webhooks/payments/razorpay`, on the root app;
  * `verification.py` + routers: `POST /customer/payments/razorpay/verify`, `POST /admin/payments/{id}/verify`
    (`payment:verify`, audited), `GET /admin/payments/refunds` (`payment:read`);
  * `refunds.py`: plan / issue / settle;
  * scheduler job `payments.refunds` (every minute) + `scripts/run_refunds.py`.
* **Orders:**
  * refund events (RefundRequested / Succeeded / Failed);
  * verifier check REFUNDS_ISSUED;
  * a fully refunded cancelled order -> REFUNDED through `OrderStateMachine`.
* **Platform:**
  * settings: `INFRA_FAMILY`, `RAZORPAY_*`, `WEBHOOK_MAX_AGE_S`, `WEBHOOK_EVENT_RETENTION_DAYS`, `REFUND_*`,
    `RATE_LIMIT_WEBHOOK`;
  * rate-limit group `webhook`; retention of `payment_webhook_events`;
  * metrics `refund_outcomes_total`, `payment_webhooks_total`;
  * alerts `payments.yml` (RefundsFailing, RefundsBlocked, RefundsWrongProvider, PaymentWebhookBadSignatures); the
    late-capture alert lowered to warning (refunded automatically now).
* **Tests:**
  * `tests/integration/razorpay_fake.py` (in-process via ASGITransport, or on a real port);
  * `test_payments_razorpay.py` (10), `test_refunds.py` (8), `tests/unit/test_razorpay_adapter.py` (11),
    `test_seed_pricing.py`;
  * test DB truncation covers the new tables;
  * 5c / 6a test session factories use the app's `build_session_factory`.
* **Docs:**
  * ADR 0026 (families, adapter, webhooks, verification) and ADR 0027 (refunds);
  * PATTERNS (Abstract Factory, Adapter), FAILURE_MODES (6 rows), MESSAGING, CONCURRENCY, INDEXES (+
    `docs/explain/phase6a_refunds.md`), FLAGSHIP_FLOWS (1c: 2 sequence diagrams + failure table), THREAT_MODEL;
  * README section, INTERVIEW_STORIES 31-33.

### Decisions and deviations (please review)
1. **Razorpay in the LOCAL family, test keys only** (`rzp_test_`). The plan had Razorpay in the cloud family only.
   End-to-end tests need the dev OTP mailbox, and real development uses Razorpay's sandbox. Live keys are refused
   locally, and prod still requires the cloud family.
2. **Cloud SMS / email senders** drop and log (masked) until the Phase 10 adapters exist. Same behaviour as before
   with a non-mock provider.
3. **Razorpay has no void:** `void` reports the status. A payment made on Checkout after we stopped waiting arrives
   by webhook as a late capture and is refunded automatically.
4. **Order creation idempotency** is a receipt lookup. Razorpay has no idempotency key for orders. The saga row lock
   serializes the step, so only one order is ever paid (ADR 0026, an honest gap).
5. **`refunds_issued_paise` counts requested refunds** (not only succeeded ones), so the 5c formula holds while a
   refund is in flight. A FAILED refund gives its amount back.
6. **A planned refund bumps the order version:** a modify-preview taken just before answers 409 STALE_VERSION.
7. **The admin verify** calls the provider inside its audited transaction (rare, admin-only, bounded by the timeout).

### Bugs found and fixed while building
1. **Production sessions do not autoflush; the tests' did** (story 32). A webhook-settled last refund left a
   cancelled order CANCELLED. Fixed with an explicit flush; all 5c / 6a tests now use the production session factory.
2. **A refund must go back through the provider that took the money** (story 33, found preparing the live run).
   Fixed with the `wrong_provider` path + a critical alert.
3. **`verify_checkout` read a detached ORM instance** (500 on the first try). The value is now read inside the
   session.
4. **Seed data the verifier rejected** (Part 0).

### Checks at the end of 6a
* `ruff check` / `ruff format --check` clean; `mypy --strict` clean (503 files).
* **macOS** (`REQUIRE_DB=1 REQUIRE_KAFKA=1 REQUIRE_CLAMAV=1 pytest -m "not nightly"`): **929 passed, 2 skipped**
  (the 2 Linux-only memory tests).
* **Linux** (`scripts/ci_replay.py`): **910 passed, 22 deselected**, required tests 6/6. Reconciles:
  910 + 21 scan = 931 = 929 + 2.
* **20x in a row:**
  * refunds + Razorpay end to end + adapter units: **29/29 every run** (on the final code, after the provider fix);
  * the wider set (+ 5c concurrency / crash, ONLINE checkout, seed): **49/49 every run** (before the provider fix).
* **Mutation checks: 12 / 12 KILLED, no marker left.** Each mutant and the test that killed it:

  | Mutant | Killed by |
  |---|---|
  | webhook signature not checked | the bad-signature case |
  | replay re-applied | duplicate count |
  | age not checked | too-old case |
  | Razorpay refund without the key lookup | adapter idempotency |
  | mock provider ignoring the refund key | crash after the provider's answer |
  | verify trusting the client | unpaid-signature case |
  | planner not moving the amount | partial-then-full |
  | failed refund not owed again | failure cap |
  | no failure cap | failure cap |
  | no flush before the open-refund count | refund webhook |
  | refunds sent to any configured provider | provider routing |
  | no PROCESSING at claim AND no provider key | 5 concurrent issuers |

* **Migration** 0024 upgrade -> downgrade -> upgrade on a fresh DB, `alembic check` no drift; applied on food_verify.
* **Alerts:** promtool check (payments.yml: 4 rules) + unit tests; checkout.yml's late-capture rule updated.
* **EXPLAIN** (`docs/explain/phase6a_refunds.md`): claim 0.475 ms (`ix_refunds_open`), webhook refund lookup
  0.030 ms, planner on the refund-due partial index 0.013 ms.

### Live verification (2026-10-25, food_verify at 0024)
* **Stage A** (`PAYMENT_GATEWAY=mock`, `scripts/run_refunds.py` x3):
  * the 203 owing orders (200 seeded + 3 from the 5c live run) -> **203 refunds SUCCEEDED, 368,021 paise, 203
    refunds at the mock provider**, 0 owing;
  * the 5c paid-then-cancelled order -> REFUNDED / REFUNDED;
  * `verify_orders` 0 problems, `verify_coupon_counters` 0 drift.
* **Stage B** (Razorpay TEST mode against the fake Razorpay process on :8012; API :8011 + publisher + payments
  worker):
  * **Checkout:** ONLINE checkout -> 202, `pay_url ...?order_id=order_fake...`, a Razorpay order with a digested
    receipt.
  * **Webhook:** signed webhook -> 200 accepted (4 statements); the same event -> 200 duplicate (1 statement); bad
    signature -> 401; previous secret -> accepted; a 3-day-old event -> 400 WEBHOOK_REJECTED; the order placed
    ONLINE / CAPTURED (122,940).
  * **Checkout verify:** wrong signature -> 400 PAYMENT_SIGNATURE_INVALID; right -> 200 `capture_recorded: true` (5
    statements); the order placed without any webhook.
  * **Modify down:** refund due 72,040 -> run_refunds `{planned 1, succeeded 1}`; at Razorpay `rfnd_...` 72,040
    processed, notes key `refund:<order>:v<version>`; the order PARTIALLY_REFUNDED.
  * **Cancel order 2** (fake set to answer `pending`): refund due 122,940 -> `{planned 1, pending 1}` ->
    `refund.processed` webhook -> accepted; order 2 REFUNDED / REFUNDED, timeline [PENDING, CANCELLED, REFUNDED];
    run again -> nothing to do.
  * `verify_orders` 0 problems.
* **Logs** (169 lines, scanned per file; the control pattern `payment.webhook` matched 3): no token, key secret,
  webhook secret, signature, OTP, address, coordinate, phone or idempotency key.
* **Cleanup:** env / DSN files (mode 600) deleted; processes stopped; scratch DB `food_drift6a` dropped; dev DB
  `food` untouched (0013).

## Phase 5c: order modify / cancel while PENDING

Approved with amendments: Part 0 first (blocking); D1 paid ONLINE orders (option a, never above what was paid,
refund due derived); D2 re-pricing with the price lock; D3 coupon post-redemption mode + drop; D4 window from
`pending_at` + modify limit; D5 cancel PENDING-only with reason + key; gaps G1-G10.

### Part 0
| Item | Result |
|---|---|
| 1. Mac vs Linux test lists | `pytest --collect-only` on both sides: **856 = 856, identical node ids** (no test exists on one side only). The reported gap was SELECTION, three things: (a) 21 `scan` tests (20 `test_virus_scanner_contract::test_verdict[clamav-...]` + `test_media_pipeline::test_marker_file_rejected_by_real_clamav`) run in `clamav.yml`, not `ci.yml`; the Mac local run includes them; (b) 1 `nightly` test (`test_coupon_timing::test_validate_median_latency_does_not_reveal_code_existence`) runs in `nightly.yml`; (c) 2 Linux-only memory tests SKIP on the Mac, and my old ad-hoc Linux replay deselected 3 Docker-needing tests that the real `ci.yml` runs. `ci.yml` ∪ `clamav.yml` ∪ `nightly.yml` covers all 856: **0 tests never run in CI**, nothing to delete. New `scripts/ci_replay.py` replays `ci.yml` exactly (CI image, Docker socket mounted, then the required-tests guard): **834 passed, 22 deselected (21 scan + 1 nightly), required tests 6/6**. |
| 2. Clock drift | `scripts/clock_skew.py` (Postgres `clock_timestamp()`, the S3 `Date` header, optional Docker VM) and a `pytest_sessionstart` preflight when `REQUIRE_DB=1`: more than 60 s off the host stops the run before any test with "restart Docker Desktop" (demonstrated with a faked 120 s skew; live: Postgres +0.02 s, S3 -0.8 s, Docker VM +13.8 s). The test-bucket teardown is in try/finally and a failed cleanup is a `BucketCleanupWarning` naming the bucket, never an ERROR (tests: the threshold, the warning, a clean teardown). README: restart Docker Desktop after sleep. |
| 3. ONE cancel path | **Correction of the premise:** 5b-2 has no order cancel and no OrderStateMachine. A PAYMENT_PENDING failure / timeout happens BEFORE the order exists (ONLINE orders are placed only after the capture), so it is a saga compensation (`payments.service.apply_outcome` / `reconcile` -> COMPENSATING), not an order cancel. 5c adds `OrderStateMachine` (State) as the ONLY writer of `orders.status` after placement; the customer cancel uses it, and Phase 7 (outlet accept / reject) will. An architecture test (`test_only_the_state_machine_writes_order_status_after_placement`) fails on any second writer (mutation: a cancel that sets the status itself -> killed). The id of an order whose payment is still pending answers 409, not 404. |

### What was built
* **Migrations:**
  * `0022`, columns, table and CHECK swaps:
    * orders `pending_at`, `captured_paise`, `refunds_issued_paise`, `refund_due_paise`, `modification_count`,
      `cancelled_at`, `cancel_reason`, `delivery_zone_id`, `zone_fee_paise`, `zone_min_order_paise` (constant
      defaults, backfill, CHECK `refund_bounds` NOT VALID + VALIDATE);
    * table `order_revisions`;
    * `idempotency_keys.scope` CHECK + `order`.
  * `0023`: `ix_orders_refund_due` (partial, CONCURRENTLY, alone in its revision).
  * Both round-tripped on a fresh DB with no drift (`alembic check`), and applied on food_verify.
* **`app/modules/orders/`:**
  * `states.py`: State, one class per status; `OrderStateMachine` (lock + DB clock, compare-and-set transition +
    history).
  * `changes.py`: `OrderChangeService`, a Facade for preview / modify / cancel in one transaction and one lock order.
  * `repricing.py`: the price lock.
  * `revisions.py`: Memento + caretaker + diff.
  * `money.py`: the derived refund due.
  * `maintenance.py` + `scripts/verify_orders.py`: the verifier.
  * `errors.py`, schemas, router (5 endpoints), events `OrderModified` / `OrderCancelled`
    (`aggregate_version = orders.version`).
* **Coupons:**
  * `EvaluationMode.POST_REDEMPTION` (`post_redemption_chain`: outlet, minimum order, scope);
  * `CouponRedemptionService.adjust` (amount in place, counters untouched);
  * release reasons `ORDER_CANCELLED` / `COUPON_DROPPED` (REDEEMED -> RELEASED decrements `redeemed_count`).
* **Checkout:**
  * the snapshot records the delivery zone; the builder fills `captured_paise` and the zone, and sets
    `version = event_version = 1` before the INSERT (bug 1);
  * new chain link `CodWithinLimit` (`COD_MAX_ORDER_PAISE`, the same rule as modify);
  * `StockPort.replace(session, order_id, old, new)` + `stock_delta`.
* **Platform:**
  * rate-limit route group `preview` (`RATE_LIMIT_PREVIEW`, per IP and per user);
  * `IdempotencyStore.insert_completed`;
  * `app/common/pii.py` (`ERASURE_ALLOWLIST`);
  * settings `ORDER_MODIFY_WINDOW_S`, `ORDER_MAX_MODIFICATIONS`, `ORDER_LOCK_TIMEOUT_MS`, `COD_MAX_ORDER_PAISE`,
    `RATE_LIMIT_PREVIEW`;
  * 9 error codes.
* **Docs:**
  * ADR 0024 (modify rules: price lock as a product policy, post-redemption mode, derived refund) and ADR 0025
    (revisions as Memento and their PII), ADR 0011 note;
  * PATTERNS (State, Memento, Facade, Chain), CONCURRENCY (5c lock order + table), INDEXES (+
    `docs/explain/phase5c_orders.md`);
  * FLAGSHIP_FLOWS (modify + cancel sequence diagrams, failure table), FAILURE_MODES (4 rows), MESSAGING (events +
    ordering contract);
  * README (section + settings), INTERVIEW_STORIES 27-30.

### Decisions and deviations (please review)
1. **G6 idempotency scope:** `order` for every order mutation, NOT "operation + order id". With the operation and
   the order in the scope, the same key on another operation or order would be a different row: a silent fresh
   operation instead of the 409 IDEMPOTENCY_KEY_REUSED you asked for. The request hash covers the operation and the
   order id instead; uniqueness stays `(customer_id, scope, key)`, in a new migration.
2. **COD cap:** no cap existed; `COD_MAX_ORDER_PAISE` (default 1,000,000 paise) now applies at checkout AND after a
   modify. One rule; otherwise a modify could reach a total that checkout refuses.
3. **Price lock also covers** the HSN / name / label of an untouched line (the invoice line stays the same line)
   and the packaging fee. Fee GST rates and thresholds come from current settings.
4. **Fee lock for orders placed before 5c** (no recorded zone): locked while the address is unchanged and still
   serviceable.
5. **Outlet hours are not re-checked** on a modify: the order is already accepted into the outlet's queue (Phase 7
   accepts or rejects it). Availability IS re-checked for every line, as asked.
6. **Modify writes no status-history row** (G3); a cancel does. **No-change modify** stores its answer on the key
   (a replay is still identical) but writes no revision, version or event.
7. **ONLINE "paid" cap** is `captured - refunds issued` (what we still hold), not `captured`; identical until Phase 6
   issues a refund.

### Bugs found and fixed while building
1. **Every order was born at version 2** (story 27): the placement UPDATEd the new row right after its INSERT to set
   `event_version`. Fixed before the INSERT; checkout 32 -> 31 statements (50 -> 49 with a coupon), pins updated
   with the reason.
2. **A modify body is client input:** the cart loader indexed rows by variant id, safe for cart lines (FK), a
   KeyError (500) for an unknown id in a modify. Now `UnknownVariantError` -> 422.
3. **A failing stock port** surfaced as a 500 (not an AppError): mapped to 409 OUT_OF_STOCK, with all writes rolled
   back (tested with a forced-failure fake).

### Checks at the end of 5c
* `ruff check` / `ruff format --check` clean; `mypy --strict` clean (488 files).
* **macOS** (`REQUIRE_DB=1 REQUIRE_KAFKA=1 REQUIRE_CLAMAV=1 pytest -m "not nightly"`): **899 passed, 2 skipped** (the
  2 Linux-only memory tests).
* **Linux** (`scripts/ci_replay.py`, the exact `ci.yml` selection in the CI image): **880 passed, 22 deselected**
  (21 scan + 1 nightly), required tests 6/6. Reconciles exactly: 880 + 21 scan = 901 = 899 + 2 on the Mac.
* **20x in a row:** order concurrency + SIGKILL + query counts + order units (Hypothesis), checkout queries / saga,
  coupon races: **70/70 every run**.
* **Mutation checks: 13 / 13 KILLED, no marker left.**
  * G7, no order row lock AND no compare-and-set: 4 of 7 race tests fail (modify vs modify, modify vs cancel,
    modify vs confirm, ...).
  * Lock only removed: 5 fail. Without the lock, two modifies both pass the guard and collide on the revision
    number. The CAS turns that into an error, but not the clean 409 the lock gives.
  * CAS only removed: 4 fail. Partly from switching off `version_id_col`, which also stops the version bumps.
  * Single-rule mutants, each killed:
    * key not re-checked under the lock;
    * coupon in CHECKOUT mode;
    * refund accumulated;
    * window from `placed_at`;
    * no price lock;
    * no fee lock;
    * adjust skipped;
    * drop not released;
    * a second status writer;
    * revision stored after the row change.
  * Harness bug: the first run reported "key re-check" as SURVIVED. The harness appended its `# MUTANT` marker to
    the end of the replacement text, which put it mid-line and also commented out the version guard. Fixed: the
    marker is now on its own line. Rerun: KILLED.
* **Migrations:** 0022 / 0023 upgrade -> downgrade -> upgrade on a fresh DB, `alembic check` no drift; applied on
  food_verify (backfill of 300k orders: ~9 s, one UPDATE).
* **Query counts** (access log, fixed for 1 and 10 lines):
  * preview 4 / 6 (no coupon / coupon);
  * modify 15 / 22;
  * cancel 11 / 18;
  * replay 1;
  * checkout 31 / 49 (was 32 / 50, bug 1).
* **EXPLAIN** (`docs/explain/phase5c_orders.md`): refund queue 0.054 ms via the 16 kB partial index over 300k orders;
  order lock 0.028 ms; zone at the snapshot point 0.387 ms; revisions 0.073 ms.

### Live verification (2026-10-25, food_verify at 0023; API :8011 + outbox publisher + Kafka + payments worker)
* **COD:**
  * placed (version 1, `modifiable_until` = pending_at + 300 s);
  * preview 200 (51,901 -> 170,841, 4 statements);
  * modify 200 (revision 1, version 2, 15 statements);
  * the same key again: identical body, 1 statement; the same key on cancel: 409 IDEMPOTENCY_KEY_REUSED;
  * revisions [(1, v1, 51,901, 2 lines)], diff = 1 line added + 1 changed (1 -> 2), payable +118,940;
  * cancel 200 (CANCELLED, history [PENDING, CANCELLED], version 3, 11 statements);
  * modify after cancel: 409 ORDER_NOT_MODIFIABLE.
* **Paid ONLINE** (captured 123,941):
  * modify down: refund_due 72,040 (= preview);
  * again: 73,041 = captured - payable, derived, not summed;
  * increase: preview lists ORDER_TOTAL_INCREASE, and modify answers 409 "The changed order costs 246,882 paise but
    123,941 were paid ... cancel and reorder";
  * cancel: refund_due 123,941.
* **Coupon** (10 %, min order 47,901):
  * modify below the minimum: 409 COUPON_NO_LONGER_APPLIES, `current.payable` 47,111 and
    `after_dropping_coupon.payable` 50,900;
  * resend with `drop_coupon=true`: 200, the use RELEASED / COUPON_DROPPED, counters (0, 0), 22 statements.
* **Window:** pending_at 301 s ago: preview 409 ORDER_MODIFY_WINDOW_CLOSED; cancel 200.
* **Outbox -> Kafka:** every OrderPlaced / OrderModified / OrderCancelled published, with aggregate_version 1, 2, 3
  (... 4) per order.
* **Verifiers:**
  * `verify_orders`: 0 problems (the 4 live orders; and all 300k).
  * `verify_coupon_counters`: exits 1 with 500 drifting coupons, ALL `SEEDP*` from the 2026-10-20 bulk seed
    (redemption rows inserted without counters). None of the live / 5c coupons drift. Seed data left untouched;
    `--fix` is a human decision.
* **Logs** (359 lines): no token, password, OTP, address text, pincode, coordinate, unmasked phone or idempotency
  key.
* **Cleanup:** DSN / env scratch files (mode 600) deleted; scratch DB `food_drift5c` dropped; dev DB `food`
  untouched (still at 0013).

## Phase 5b-2: online payment inside checkout

Approved plan answers: dev-only "simulate the provider" endpoint until Phase 6's signed webhooks; a late capture is
flagged `needs_refund` + alerted (refund: Phase 6); circuit breaker now; benchmark as a Python script now (k6 / locust:
Phase 12).

### What was built
* **Migration 0021:**
  * `payment_intents`: UNIQUE saga, UNIQUE (gateway, ref), partial `needs_refund` index, CHECKs.
  * `mock_gateway_payments` + `mock_gateway_control`: the mock provider's own ledger and outage switch.
  * `checkout_sagas`: state / failure CHECKs extended (NOT VALID + VALIDATE); `failure` varchar(24 -> 32); partial
    UNIQUE "one live checkout per customer" (CONCURRENTLY).
* **`app/modules/payments/`:**
  * `gateway.py`: the PaymentGateway port; `MockGateway` with its OWN pool; `GuardedGateway` = breaker + timeout.
  * `dependencies.py`: one gateway per process, closed at shutdown; `DisabledGateway` for prod.
  * `service.py`: record notification -> outbox; apply an outcome (capture wins); reconcile on timeout (ask first,
    then void).
  * `events.py`: `PaymentCaptured` / `PaymentFailed`, carrying the CHECKOUT's trace context.
  * `consumer.py`: `checkout-payments`, an IdempotentDbConsumer.
  * `dev_router.py`: the mock's hosted page, pay / decline, outage control (dev/test only).
* **Saga:**
  * new states PAYMENT_PENDING (parked) and PAYMENT_CAPTURED (forward-only);
  * intent creation on COUPON_RESERVED for ONLINE;
  * paid placement that never aborts on a cart edit (the edited cart is kept);
  * compensation voids the intent;
  * the runner stops at parked states; transient provider errors are retried during compensation;
  * recovery reconciles timed-out payments with the provider.
* **Facade:** COD + ONLINE (ONLINE only when a gateway is configured); 202 while pending (computed, never stored);
  409 CHECKOUT_IN_PROGRESS on the one-live-saga index; `GET /checkout/{id}` shows the payment.
* **Errors:** PAYMENT_TIMED_OUT (new); PAYMENT_FAILED, PAYMENT_GATEWAY_UNAVAILABLE (existing).
* **Settings:** `PAYMENT_GATEWAY` (prod must be `disabled` until Phase 6), `PAYMENT_GATEWAY_TIMEOUT_S`,
  `PAYMENT_BREAKER_*`, `MOCK_GATEWAY_PAY_URL`, `MOCK_GATEWAY_POOL_SIZE`, `PAYMENTS_WORKER_METRICS_PORT`.
* **Outbox:** `OutboxMessage.headers` (explicit trace context).
* **Metrics + alerts:** `payment_outcomes_total{outcome}` and `payment_late_captures_total`; alerts
  PaymentLateCaptureNeedsRefund (critical) and PaymentGatewayUnavailable, with promtool tests.
* **New process:** `workers.payments_worker`. **Script:** `scripts/bench_checkout.py`.
* **Docs:**
  * ADR 0022 (new), ADR 0011 addendum;
  * FLAGSHIP_FLOWS (ONLINE sequence, failure table, benchmark, live trace), PERFORMANCE (first real numbers);
  * MESSAGING (payments events + consumer), FAILURE_MODES (4 rows), CONCURRENCY, PATTERNS (Adapter, State, Circuit
    Breaker);
  * INDEXES (+ `docs/explain/phase5b2_payments.md`), README, INTERVIEW_STORIES 23-26.

### Tests
| File | What |
|---|---|
| `tests/integration/test_checkout_online.py` | pay -> placed (202, same-key 202, 201 after); decline -> compensated, intent voided, page refuses a retry; decline + retry reordered and duplicated (2 orders x twice); timeout never paid / paid with a late notification; strict provider (ask before void); provider down -> breaker opens + 503 stored; one live checkout per customer; paid order despite a cart edit; mock routes only with the mock gateway (11) |
| `tests/integration/test_checkout_saga.py` | + online crash matrix (intent creation and paid placement x before / after x retry / recovery, 8); provider pool starvation regression |
| `tests/integration/test_checkout_trace.py` | ONE trace through the real broker: checkout -> payment.create_intent -> notification publish -> Kafka send / receive -> consumer process -> OrderPlaced carries the trace |
| `tests/integration/test_checkout_queries.py` | COD 32 / 50, ONLINE 23 / 33, replays 1 / 7, the same for 1 and 10 lines |
| `tests/unit/test_checkout_units.py` | parked / forward-only states, failure map, every enum value fits its column |
| `tests/unit/test_config.py` + prod-settings tests | prod refuses the mock gateway; `disabled` is the valid prod value |

### Bugs found and fixed while building
1. **`checkout_sagas.failure` too short** for `PAYMENT_GATEWAY_UNAVAILABLE` (story 23): the compensation's own write
   failed. Migration 0021 + the enum-length guard.
2. **The mock shared the app's DB pool and starved itself** under load (story 24): 8 x 503 and an open breaker in
   the first benchmark. It now owns a pool; owned gateways are closed (shutdown, per recovery run).
3. **An equivalent mutant** (reconcile without asking) exposed a missing reason (story 25): strict-provider test.
4. **My zsh mutation harness never restored files** (story 26): 7 mutants restored by hand and verified; the harness
   is now Python.
5. **Prod config:** refusing the mock in prod would have made prod unable to start (no real provider yet): added
   `PAYMENT_GATEWAY=disabled` (COD only); 4 prod-settings tests updated.

### Live verification (2026-10-24, food_verify at 0021; API + outbox publisher + Kafka + payments worker + Jaeger)
* **Pay:** ONLINE -> 202 (36 statements at the time, mock still sharing the pool; 33 after the fix). The same key ->
  the identical 202. A second checkout meanwhile -> 409 CHECKOUT_IN_PROGRESS. Paid on the mock's page -> COMPLETED
  in 323 ms through the real publisher -> Kafka -> worker; the key -> 201; order ONLINE / CAPTURED; coupon REDEEMED.
* **Decline:** -> FAILED in 296 ms; the key -> 402 PAYMENT_FAILED; intent VOIDED; paying again on the page -> 409.
* **Timeout:** intent expired -> `scripts/resume_sagas.py` -> `reconciled: {timed_out: 1}`; the key -> 409
  PAYMENT_TIMED_OUT.
* **Kill the payment mock** (down + 400 ms latency): 449 / 451 / 472 ms, then 143 / 39 ms. All 503
  PAYMENT_GATEWAY_UNAVAILABLE: the breaker opened after 3.
* **Coupon** `LIVE5B2`: 1 REDEEMED (the paid order), 1 RELEASED (the decline).
* **Jaeger:** the ONLINE checkout is ONE trace of 91 spans over food-api, food-outbox-publisher and
  food-payments-worker.
* **Benchmark** (200 customers, c=20, one uvicorn process; docs/PERFORMANCE.md):
  * COD p50 237 / p95 432 / p99 494 ms, 76 /s;
  * ONLINE -> 202: p50 196 / p95 442 / p99 501 ms, 86 /s;
  * pay -> placed: p50 489 / p95 696 / p99 778 ms (mostly the publisher's 0.5 s idle poll);
  * before bug 2: p95 3254 ms, 8 x 503.
* **food_verify cleanup:** the 20 unpublishable outbox rows for topic `t` (left over from an earlier phase,
  2026-10-04) were deleted (with the publisher stopped) so they would not distort the latency; the 10,000 published
  ones were left.
* **Logs:** 8,262 lines scanned. No token, OTP code, address text, coordinate, unmasked phone, idempotency key or DB
  password. Launchers / env file (mode 700 / 600) deleted.

## Phase 5b-1: checkout saga (COD), orders, idempotency

Approved plan: 5b split into 5b-1 (this: COD checkout saga, idempotency, Redis lock, compensations, recovery, order
reads) and 5b-2 (mock online payment + payment events). Order modify / cancel = 5c, payments + wallet = 6, stock = 8.
Decisions taken in the plan: a placed COD order REDEEMS its coupon (cancellation in 5c releases it); stock is a
no-op port until Phase 8 (the "100 buyers on stock 10" test moves there).

### Part 0
| Item | Result |
|---|---|
| Combo components at add time and in validate | ONE rule (`catalog/availability.combo_blocked`, the menu's) used by the menu, add-to-cart (`orderable`, 409 `COMBO_COMPONENT_UNAVAILABLE`), the cart's line view and validate's pricer; the priced-cart loader (raw SQL) states the same rule. Parity test: 4 ways a component breaks x 5 paths (`test_combo_rule_is_the_same_on_every_path`); mutation-checked at add time and in validate. Query counts unchanged (an EXISTS in the existing statement). |
| Real `OrderPort` | `orders.ports.SqlOrderPort`: deletion blocked while an order is open (PENDING .. OUT_FOR_DELIVERY, FAILED_DELIVERY), allowed once DELIVERED (`test_a_real_open_order_blocks_deletion`, 3 cases, no substitute). |
| Real `OrderHistoryProvider` | `orders.ports.OrderHistory`: prior orders across the customer + its linked deleted accounts (not CANCELLED / REJECTED). The tombstone test now uses a REAL delivered order of the deleted account. Costs one statement: validate 5 -> 6 (still identical for every outcome, 18 cases), priced cart with a coupon 4 -> 5 (budget 6). |
| Order snapshot after deletion | `test_order_snapshot_still_renders_after_the_customer_is_deleted`: the customer row reads "Deleted user", the order still shows the name, address and lines it was placed with (ADR 0020 section 3 updated). |

### What was built
* **Migration 0020:** UNIQUE `idempotency_keys(resource_id)`, CONCURRENTLY. Every checkout reads its key by saga;
  without the index that read was a sequential scan (0.51 ms at 826 keys, linear in keys per day). With it: 0.033 ms.
* **Migration 0019** (new tables only):
  * `orders`: frozen snapshot, money CHECK, UNIQUE saga and cart.
  * `order_items`: line-math CHECK.
  * `order_status_log`.
  * `checkout_sagas`: state / failure CHECKs, partial "live" index, cart FK index.
  * `idempotency_keys`: UNIQUE (customer, scope, key).
  * Round-tripped on a fresh DB, no drift.
* **`app/modules/orders/`:**
  * models;
  * `builder.py` (`OrderBuilder`, Builder: refuses an incomplete order);
  * repository (keyset history, owner-checked detail, open / prior probes);
  * `events.py` (`OrderPlaced`, no PII);
  * `ports.py` (SqlOrderPort, OrderHistory);
  * read service, schemas, router (`GET /orders`, `GET /orders/{id}`).
* **`app/modules/checkout/`:**
  * `facade.py` (`CheckoutFacade`, Facade);
  * `validation.py` (Chain of Responsibility: has items -> checkout_ready -> hash unchanged -> COD);
  * `idempotency.py` (Postgres store, request hash, detached records);
  * `states.py` (State: one class per saga state, failure -> error map);
  * `saga.py` (runner: saga row FOR UPDATE, one step per transaction, transient retries with reasons, fault-injection
    seam);
  * `stock.py` (StockPort, no-op until Phase 8);
  * `recovery.py` (`checkout.resume_sagas` job, every minute);
  * router (`POST /checkout`, `GET /checkout/{saga_id}`), schemas.
* **Errors:**
  * new codes CHECKOUT_BLOCKED, PAYMENT_METHOD_UNAVAILABLE, CART_CHANGED, CHECKOUT_FAILED;
  * `AppError.data` carries `data.pricing` on PRICE_CHANGED / CHECKOUT_BLOCKED (generic, off by default).
* **Settings:** `CHECKOUT_LOCK_TTL_MS`, `CHECKOUT_STEP_STUCK_S`, `CHECKOUT_SAGA_DEADLINE_S`, `CHECKOUT_LOCK_TIMEOUT_MS`,
  `IDEMPOTENCY_KEY_TTL_HOURS`, `CHECKOUT_SAGA_RETENTION_DAYS`.
* **Retention:** `retention.idempotency_keys` (COMPLETED past expiry) and `retention.checkout_sagas` (terminal, 30 days).
* **Metrics:** `checkout_saga_outcomes_total{outcome,failure}`, `checkout_saga_step_retries_total{reason}`,
  `checkout_lock_unavailable_total`.
* **Alerts:** `docker/prometheus/alerts/checkout.yml` (CheckoutSagaDeadlocks, CheckoutSagaFailureRateHigh,
  CheckoutWithoutRedisLock) + promtool tests.
* **Scripts:** `scripts/resume_sagas.py` (manual run of the recovery job, same job lock), `seed_bulk.py --preset orders`
  (`scripts/seed_orders.py`), `scripts/explain_orders.py`.
* **Docs:** ADR 0011 (filled), ADR 0021 (new), ADR 0018 (statement table), ADR 0020 (OrderPort, order snapshot);
  FLAGSHIP_FLOWS (checkout: sequence + state diagrams, failure table, numbers), CONCURRENCY, FAILURE_MODES, MESSAGING
  (`OrderPlaced`), PATTERNS (Facade, Builder, State, Chain, Saga rows), INDEXES (5b section + EXPLAIN), README
  (checkout + curl + settings), INTERVIEW_STORIES 19-22.
* **No new admin permission:** admin order management is Phase 7. **New event:** `OrderPlaced` on
  `foodapp.orders.events.v1` (topic already existed).

### Tests
| File | What |
|---|---|
| `tests/integration/test_checkout.py` | happy path (snapshot = the breakdown, cart CHECKED_OUT, OrderPlaced without PII, history); replay byte for byte / other body 409 / bad key 422; 5 refusals that write nothing (no address, min order, empty, price changed + same key reusable, ONLINE); coupon reserved -> redeemed (counters 0 / 1); exhausted coupon = PRICE_CHANGED; history paging + IDOR + bad cursor; snapshot after deletion |
| `tests/integration/test_checkout_saga.py` | crash before / after EVERY step's commit x resume by retry / by the recovery job (16); compensation releasing the coupon, with crashes inside it (3); deadlines (compensate vs never undo a placed order); 50 buyers vs 10 uses (exactly 10, zero deadlocks); double submit with Redis up / down; same key 8x at once |
| `tests/integration/test_checkout_queries.py` | 32 statements (50 with a coupon), the same for 1 and 10 lines; replay = 1 |
| `tests/integration/test_checkout_kafka.py` | OrderPlaced reaches the real broker, keyed by order id, with the request id, no PII |
| `tests/integration/test_cart_pricing.py` | + combo parity matrix (5); `test_customer_profile.py` + real OrderPort (3), real history |
| `tests/unit/test_checkout_units.py` | transition table vs handlers, ORDER_PLACED never compensates, failure map, Builder refusal, request hash |

### Bugs found and fixed while building
1. **Deadlock: the order's FK took KEY SHARE on the coupon before the redeem's FOR UPDATE** (story 19). Redeem first.
2. **Retries masked that deadlock** (story 20): the mutation check passed until retries were logged with a reason and
   the race test asserted zero deadlocks.
3. **Detached ORM rows after the unit of work closed** (idempotency lookup, saga view): the store returns frozen
   records instead.
4. **`ck_checkout_sagas_failed_has_reason` was too strict** (failure must be recordable while COMPENSATING):
   relaxed before the migration was ever applied outside a throwaway database.
5. **The carts prune would have scanned `checkout_sagas` per deleted cart** (FK SET NULL without an index): partial
   index `ix_checkout_sagas_cart`.
6. **My mutation harness left a mutant in the tree once** (story 22): caught by contradictory results, restored by
   hand, harness hardened (trap restore + marker grep).
7. **Missing index on `idempotency_keys.resource_id`** (found while writing INDEXES: the first draft rationalized it
   away; it is read on EVERY checkout): migration 0020.
8. **Environment:** Docker was not running at the start of the session (restarted; all six containers healthy).

### Live verification
Real uvicorn on `food_verify` (migrated to 0020), port 8011, cash on delivery:
* **Checkout:** 2 lines -> 201 COMPLETED, payable 51,901, **32 queries** (access log). The same key again -> 201,
  identical body, **1 query**. The same key with another body -> 409 IDEMPOTENCY_KEY_REUSED.
* **Reads:** `GET /orders/{id}` PENDING, 2 lines, CGST 1,235 + SGST 1,237, timeline [PENDING]. `GET /checkout/{saga}`
  COMPLETED, same order. The cart is gone (the next add starts a new one).
* **Double submit:** 5 different keys at once -> {201: 1, CHECKOUT_IN_PROGRESS: 4}.
* **Hot coupon row:** another session held the coupon row `FOR UPDATE` for 12 s.
  * The checkout's coupon step retried in place 4 times, then answered 503 + `Retry-After: 2`. The saga stayed at
    STOCK_RESERVED (attempts 5, `last_error` CouponBusyError).
  * After the release, the SAME key -> 201 COMPLETED, coupon redemption REDEEMED.
* **Recovery job:** the same situation, then `scripts/resume_sagas.py` (the scheduler's job, same lock) ->
  `{examined: 1, finished: {COMPLETED: 1}}`. The client's retry then gets the stored 201.
* **Kafka:** the 4 live orders are on `foodapp.orders.events.v1` as `OrderPlaced`, key = order id, no PII.
  * `food_verify` also holds 20 unpublished rows for a topic `t`, left over from an earlier phase's verification. The
    publisher retries them forever, so it never reports "drained" on that DB. Harmless; it disappears with
    `food_verify`.
* **Logs:** no token, OTP code, address text, coordinate, unmasked phone or idempotency key. The launcher and env
  files holding the DSNs (mode 700 / 600) were deleted.
* **EXPLAIN:** `docs/explain/phase5b_orders_checkout.md` (12 statements, all index scans, <= 0.08 ms on 300k orders).

## Phase 5a-2: pricing engine, GST, priced cart

### Part 0
| Item | Result |
|---|---|
| Link by VERIFIED identifiers only | Registration links only the phone proven by the REGISTER OTP; the optional registration email never links (no email verification yet). A contact change links by the contact its OTP proved (phone or email). The link is silent (the contact-change answer is identical with and without a link: tested). ADR 0020 updated. |
| Mac vs Linux test count | Collected 685 (Mac, `-m "not nightly"`) vs 661 (Linux, `ci.yml` selection). The 24 Mac-only tests: 20 scanner contract cases + 1 ClamAV media test (`scan`, run by `clamav.yml`), and 3 Docker-only tests (2 promtool alert-rule tests + the broker restart; GitHub runners have Docker). No Linux-only tests. The Mac "2 skipped" are the Linux-only memory tests. |
| Tombstone retention | `IDENTITY_TOMBSTONE_RETENTION_MONTHS` = 24 (typed setting), pruned by `retention.customer_identity_tombstones` (PK range, batched, dry-run); links made before the prune stay (ids, not identity). Stated in ADR 0020 (confirm the window with the lawyer / CA question there). Test: the prune test. |
| Validate query count, linked vs unlinked | The anti-enumeration test is parametrized over 9 outcomes x linked / unlinked (18 cases): the SAME statement count everywhere. |
| INTERVIEW_STORIES | +2: `uuid = uuid[]` (12) and the erasure scan (13). 5a-2 adds 14-18 (below): 18 stories. |

### What was built
* **Pure package `app/pricing/`** (ADR 0018):
  * `snapshot.py` (frozen inputs) and `breakdown.py` (frozen output);
  * `calculators.py`: the Decorator steps LineSubtotals -> Coupon -> PackagingFee -> DeliveryFee -> Tax -> Totals;
  * `pipeline.py`: the ONLY place the order is written;
  * `builder.py`: `PriceBreakdownBuilder` + `PriceDirector`; `build()` refuses a missing step;
  * `tax.py`, `hashing.py`, `engine.py`.
  * No sqlalchemy / redis / httpx / aiokafka / asyncpg in its import closure (checked in a fresh interpreter). No
    float literal, `float()` or `/` (AST test).
* **GST** (ADR 0019, with a "confirm with a CA" note):
  * inclusive `amount x rate / (10000 + rate)` and exclusive `amount x rate / 10000`, half-up once per line after the
    discount;
  * intra-state CGST = tax // 2, SGST = the rest; inter-state IGST;
  * `PLACE_OF_SUPPLY_RULE` = DESTINATION | OUTLET;
  * each fee its own line with its own slab and SAC (`*_FEE_RATE_BPS` = 500, SAC 996331); `TAX_RULES`' 18 %
    PACKAGING / DELIVERY rows marked as not used for restaurant fees;
  * no grand-total round-off;
  * missing config -> TAX_CONFIG_MISSING (never 0 %), now also for a missing outlet GSTIN;
  * `HASH_SCHEMA_VERSION` = 1.
* **Priced cart:**
  * `CartPricingLoader` sends 4 statements: (1) cart + items + coupon + DB clock; (2) all lines with price,
    availability, tax class, combo components and ancestry; (3) outlet + windows + holidays + address + zone; (4)
    coupon scopes + usage incl. linked identities.
  * `CartCouponLoader` is a separate loader feeding the same `CouponEngine`; the rounding choice is shared with
    validate (`rounding_for`).
  * `CartService.view` prices every cart response. `pricing` holds lines, fees, totals, issues,
    `checkout_ready` / `totals_complete` and the hash. The coupon has `evaluated` / `applicable` / masked `reason` /
    `detail`.
  * `address_id` must be the caller's (404); otherwise the default address is used.
  * The guest GET dropped its separate existence query (statement 1 decides the 404).
* **Settings (typed):** `TAX_MODE`, `PLACE_OF_SUPPLY_RULE`, `PACKAGING_FEE_PAISE` / `_RATE_BPS` / `_SAC`,
  `DELIVERY_FEE_RATE_BPS` / `_SAC`, `FREE_DELIVERY_THRESHOLD_PAISE`, `MIN_ORDER_BASE`, `FREE_DELIVERY_BASE`. They move
  to the DB in Phase 11.
* **New:**
  * `LineUnavailableReason.COMBO_COMPONENT_UNAVAILABLE`;
  * `app/modules/coupons/masking.py` (pure; shared by validate, apply and the priced cart);
  * `scripts/seed_pricing.py` (`seed_bulk.py --preset pricing`; refuses prod);
  * `scripts/explain_cart_pricing.py`;
  * demos `04_builder.py` and `07_decorator.py`.
* **Docs:** ADR 0018, ADR 0019; PATTERNS (Builder row, Decorator row + section), INDEXES (5a-2 section +
  `docs/explain/phase5a2_cart_pricing.md`), README (priced cart + settings table), INTERVIEW_STORIES 14-18.

### Tests
| File | What |
|---|---|
| `tests/unit/test_pricing_golden.py` | Carts (a)-(h), arithmetic in comments: intra-state; inter-state (DESTINATION); OUTLET rule; exclusive; 10 % coupon with tax after discount; free-delivery threshold incl. pre- vs post-discount base; unavailable line + MIN_ORDER shortfall; no address |
| `tests/unit/test_pricing_rules.py` | half-up edges, split the amount not the rate, place-of-supply table, every tax class has a rule, TAX_CONFIG_MISSING (line / fee / outlet state / GSTIN), closed, not serviceable, empty cart, ineligible coupon stays attached (specific + 4 masked reasons), pipeline order, `build()` refuses an incomplete breakdown, misordered pipeline fails, hash golden value + what it tracks |
| `tests/unit/test_pricing_properties.py` | Hypothesis (400 examples): ints, determinism, per-line and per-fee identities, heads, unavailable lines, totals, issue flags |
| `tests/unit/test_pricing_architecture.py` | import closure, forbidden imports, integer money |
| `tests/integration/test_cart_pricing.py` | same cart intra / inter in both rules; unavailable item; ineligible coupon stays attached; overnight window from yesterday + holidays (DB clock, outlet timezone); zone inside / outside / no address / min order; IDOR; guest; parity with validate (8 outcomes x linked / unlinked) + per-user use by a linked deleted account; combo is one line and needs its components |
| `tests/integration/test_cart_pricing_queries.py` | 9 paths x 1 and 30 lines (30 products, 30 nested categories, 15 overrides): X-DB-Query-Count == access-log `query_count`; customer 3, coupon 4, coupon + address_id 4, guest 3, no address 3, ineligible coupon 4, closed outlet 3, unavailable item 3, empty 1 (budget 6) |
| `tests/unit/test_pattern_demos_core.py` | demo 04 Builder, demo 07 Decorator |

### Bugs found and fixed while building
1. **Empty cart charged delivery** (story 15): delivery now needs an available line, like packaging.
2. **Hash changed with the address state under the OUTLET rule:** the destination state is hashed only under
   DESTINATION (it does not decide the tax heads otherwise).
3. **Combo with a sold-out component stayed orderable in the cart** (story 18): the loader applies the catalog's
   rule.
4. **JWT test computed "now + 300 s" at import** (story 16): the suite now runs past 5 minutes, so it failed in full
   runs only. It is resolved when the test runs.
5. **Guest GET ran one statement more than needed:** the existence check is gone.
6. **Live verification safety:** `seed_bulk.py` takes `MIGRATION_DATABASE_URL` first, and `.env` points that at the dev
   `food` DB. The first seeding attempt, meant for `food_verify`, connected to `food`. It failed on its first statement
   (`food` is still on 0013: no `carts`) inside a transaction, so nothing changed (`food` verified still at 0013).
   Verification commands now set BOTH DSNs explicitly.

### Live verification (2026-10-20, food_verify, real uvicorn, port 8011)
* Outlet `01a15787-dab6` (state 29, zone fee 3000, minimum 19900); customer A has Home (29) and Office (27) at the
  same point inside the zone.
* **DESTINATION:**
  * Home: INTRA_STATE, CGST 142 + SGST 144 = 286, total 6002.
  * `address_id=Office`: INTER_STATE, IGST 286, the same 6002, a different hash.
  * Line: 2 x 1001 = 2002, 2002 x 500 / 10500 = 95.3 -> 95 = 47 + 48.
* **OUTLET** (server restarted): Home and Office both INTRA_STATE, CGST 142 + SGST 144, the SAME hash `82831a01075e`.
* **Query count (access log):** 1 line = 3, 30 lines (30 different categories, 29 with overrides) = 3. With a coupon:
  4. The 30-line cart (935,061) got free delivery (threshold 49,900).
* **Ineligible coupon:** `LIVE5A2` applied (discount 200), then min order raised -> still attached,
  `applicable=false`, `MIN_ORDER`, `shortfall_paise` shown. Set INACTIVE -> `COUPON_INVALID`, empty detail.
* **Unavailable item:** override set to unavailable -> line 2 `available=false`, `UNAVAILABLE_AT_OUTLET`, total 0,
  excluded from totals, `UNAVAILABLE_ITEM` listed.
* **Hygiene:** `Cache-Control: no-store` on every GET. Server logs contain no OTP code, token, address text or
  coordinate (grepped). The launcher holding the DB DSNs (mode 700) was deleted.
* **EXPLAIN:** `docs/explain/phase5a2_cart_pricing.md` (all 4 statements under 0.3 ms; see INDEXES).

### Decisions (recorded during 5a-1, all built as written)
1. **Fee GST:** 5 % default, configurable PER FEE. Each fee is its own breakdown line with its own SAC/HSN config field,
   rounded separately; fee amounts follow the same inclusive / exclusive mode as items. Mixed-slab carts are a known
   simplification (state it in ADR 0019). **Confirm the fee treatment with a CA** (not blocking).
2. **Place of supply:** setting `PLACE_OF_SUPPLY_RULE = DESTINATION | OUTLET` (default DESTINATION: delivery address
   state vs outlet state), included in `pricing_hash`, golden-tested in BOTH modes. Which rule applies to restaurant
   service vs goods is a CA question, not a code question.
3. **Thresholds:** min order compares the PRE-discount item subtotal (a coupon must not invalidate a cart; matches the
   coupon engine's min-order base). Free-delivery threshold compares the POST-discount, pre-fee subtotal (margin);
   the breakdown returns `free_delivery_shortfall_paise`. Both bases are settings in `pricing_hash`. Thresholds use the
   customer-visible item amount (tax-inclusive in inclusive mode). Unavailable lines are excluded first.
4. **Missing config blocks, never defaults:** no address -> `NO_ADDRESS`, fee 0, `totals_complete=false`,
   `place_of_supply_assumed=true` (outlet state); a line without a tax slab or an outlet without GSTIN / state ->
   `TAX_CONFIG_MISSING`. Never default to 0 % tax.
5. **Integer math only:** rates in basis points (2.5 % = 250), round half up with integer arithmetic. `pricing_hash`
   covers the CONTENT of fee and tax config, not a version number someone must bump.
6. **Combos:** one line with its own variant, price and tax slab; components are not split. One test.
7. **Coupon loader parity:** eligibility handlers are shared, only data loading differs. A parity test over a scenario
   matrix: the validate endpoint and the priced cart give the same discount and the same (masked) reason. Cart usage
   counters are advisory; 5b's reserve is authoritative (say so in ADR 0018).
8. **Query budget:** <= 6 on EVERY path (no address, no coupon, ineligible coupon, closed outlet, unavailable item),
   with 1 and 30 lines of DIFFERENT products, categories and overrides.
9. **Outlet open check:** outlet timezone + DB clock; tests for a window crossing midnight and a holiday.

Carried into 5b (from 5a-1 amendments):
- Identity tombstones are already enforced: validate and reserve count `linked_customer_ids`, and
  `OrderHistoryProvider.prior_orders(customer_ids)` receives [customer, *linked]. 5b's real provider MUST count
  orders across ALL those ids.
- **5b test:** after the customer is deleted (scrubbed), order reads and invoices still render from the order's
  snapshot (name, address).
- Orders must SNAPSHOT the delivery address and the customer name (never reference mutable address rows).
- Erasure of the live data happens AT deletion (ADR 0020). Phase 12 keeps only what is left: backups, logs, and
  later tables (tickets, notification logs). Erasure vs invoice / GST record retention for financial records: a
  lawyer / CA question (ADR 0020 section 3).

## Phase 4b: scheduler, scheduled jobs, retention

Approved plan, with your amendments (all built as asked):
- Schedules are intervals plus daily UTC times, computed from the DB clock. Interval jobs get ±10% jitter.
- Misfire policy: run once if within the grace period, else skip and count it.
- Fencing (mandatory):
  - `scheduler_runs UNIQUE (job_name, scheduled_for)`, with the run inserted ON CONFLICT DO NOTHING;
  - a lock epoch checked before the start and at the outcome;
  - ABANDONED for stale RUNNING rows;
  - per-job advisory locks shared with the manual scripts; `--dry-run` for prune scripts.
- Jobs use SET LOCAL statement_timeout and lock_timeout, with a pg_sleep timeout test.
- Retention:
  - the invariant reads the ACTUAL broker retention;
  - the outbox is pruned by PK range, published rows only;
  - high-water rows by `updated_at`;
  - unresolved dead letters are never pruned (alert on age);
  - also otp_codes, invite tokens, sessions and refresh tokens (reuse-detection rule), and `scheduler_runs` after 30 d;
  - never `flag_changes`, `audit_logs` or `migration_undo_log`;
  - 5k batches with a per-batch timeout, sleep and max runtime; autovacuum documented; insert latency measured
    during a prune.
- Metrics (job lag, missed runs, heartbeat failures, lock epoch) and an alert rules file.
- ADR 0016 records the in-process deviation from SPEC 2.8, and the Phase 10 fan-out rule.

### Part 0: leader lock (done)

| Item | Result |
|### Parts 1-6: what was built

**Data (migration `0016`, reversible, no drift):**
- `scheduler_leader (name PK, epoch, holder, acquired_at)`.
- `scheduler_runs`:
  - id is UUIDv7;
  - columns: job_name, scheduled_for, status (9 values), epoch, holder, started/finished, lag_ms, duration_ms,
    result jsonb, error;
  - **UNIQUE (job_name, scheduled_for)** and a partial index `(epoch) WHERE status = 'RUNNING'`.
- Per-table autovacuum settings for the 6 high-churn tables. No new index on any existing table.

**Code:**

| Area | Files |
|---|---|
| Leader lock | `app/scheduler/leader.py`: namespace + optional epoch (bumped ON the lock session right after acquiring), serialized session use, any check failure = step down, `holding()` for per-job locks (`LockLostError` cancels the job) |
| Fencing | `app/scheduler/runs.py` `RunStore`: start = `INSERT ... WHERE EXISTS(epoch = mine) ON CONFLICT DO NOTHING RETURNING`; finish = `UPDATE ... WHERE status = 'RUNNING' AND epoch = mine AND EXISTS(epoch = mine)`; `abandon_stale`; consecutive-failure streak |
| Schedules | `app/scheduler/schedules.py`: `Every` (epoch-anchored slots, deterministic +-10 % jitter from sha256(job, k)), `DailyAt` (UTC only, tz-aware rejected), `missed_between` |
| Scheduler | `app/scheduler/scheduler.py`: per tick, read the DB clock; per job and latest slot: already decided -> nothing; still running -> SKIPPED; beyond the grace -> MISSED (+ gap); else `ensure()` -> fenced start -> run under the job lock |
| Job contract | `app/scheduler/jobs.py`: `ScheduledJob`, `JobContext` (`session_factory` whose EVERY transaction runs `SET LOCAL statement_timeout / lock_timeout`, `still_leader`, `dry_run`), `execute_job`, `job_lock` |
| Registry | `app/scheduler/registry.py`: `media.cleanup_uploads` 15 min, `media.reap_processing` 5 min, `coupons.release_expired` 5 min, `coupons.verify_counters` daily 03:30 UTC (report-only + `coupon_counter_drift`), `ops.dedupe_invariant` 10 min, `retention.<table>` hourly x 9 |
| Runtime | `app/scheduler/runtime.py` (wiring, `run_manually`); worker `workers/scheduler.py` (metrics :59104) |
| Retention | `app/retention/`: `policies.py` (PkRange, ScopedPk, TidRange, AuthSessions), `pruner.py` (guard, DB-clock cutoff, batches, pause, max runtime, leadership check), `invariant.py` (broker `retention.ms + segment.ms + 5 min` per topic, fail closed) |
| Scripts | `cleanup_uploads.py`, `reap_processing.py`, `release_expired_coupons.py`, `verify_coupon_counters.py` take the job lock (exit 2 = skipped); new `scripts/prune.py --table X / --all [--dry-run] / --check-invariant` |
| Metrics | `scheduler_lock_epoch`, `scheduler_job_runs_total{job_name,outcome}`, `_duration_seconds`, `_lag_seconds`, `scheduler_missed_runs_total`, `scheduler_job_consecutive_failures`, `retention_rows_pruned_total{table}`, `retention_refused_total{table,reason}`, `retention_dedupe_invariant_ok`, `kafka_max_record_lifetime_seconds`, `kafka_dlq_oldest_unresolved_age_seconds{topic}` (lag exporter; it now also resets the depth gauge to 0 when a topic is fully resolved), `coupon_counter_drift` |
| Alerts | `docker/prometheus/alerts/scheduler-retention.yml` (11 rules) + `scheduler-retention.test.yml` (promtool unit tests: failover gap, a standby's default gauge, 3 failures in a row); mounted in the dev Prometheus, which now also scrapes the workers |
| Helpers | `uuid7_floor()` in `app/common/ids.py`; `AdvisoryNamespace.SCHEDULER_JOB = 8` |

**Tests (44, no fixed sleeps):**
- `tests/integration/test_scheduler_runs.py` (11):
  - two leaders on one slot -> 1 row, 1 execution;
  - a stale epoch inserts nothing and cannot finish;
  - takeover bumps the epoch and abandons older RUNNING rows;
  - overlap -> SKIPPED, max concurrency 1;
  - crash -> FAILED, then the next slot runs (streak gauge 1 -> 0);
  - misfire within the grace -> ONE run and missed += 4; beyond the grace -> MISSED, missed += 3;
  - statement_timeout 300 ms -> server-side 57014 (TIMED_OUT in < 5 s);
  - job timeout 0.7 s -> `pg_sleep(30)` leaves `pg_stat_activity` (server cancel);
  - job lock held -> SKIPPED; manual run while the job runs -> SKIPPED.
- `tests/integration/test_scheduler_leader.py` (5): the Part 0 tests, plus **SIGSTOP with the REAL Scheduler**:
  - the standby leads at epoch + 1 and runs the job;
  - the resumed zombie steps down;
  - 0 job effects and 0 run rows under its epoch after the freeze; nothing left RUNNING.
- `tests/integration/test_retention.py` (12):
  - every policy's window, including protected rows (unpublished outbox, ARRIVED dead letters, RUNNING runs, live and
    within-grace sessions with their tokens);
  - all 4 guarded tables refuse when the invariant fails;
  - dry run deletes nothing; max runtime stops early, then the next run completes;
  - no Seq Scan in any batch plan on 20k-row tables;
  - insert latency during a 200k-row prune.
- `tests/integration/test_retention_kafka.py` (3):
  - the real broker: retention 25 d + segment 7 d = 32 d -> REFUSED; altered to 14 d + 1 d -> OK;
  - Kafka unreachable -> refused;
  - the real registry on the dev broker -> OK (21 d).
- Unit: `test_scheduler_schedules.py` (Hypothesis: deterministic slots, jitter bounds; invariant decisions),
  `test_scheduler_leader_unit.py` (+ concurrency and unexpected-error cases).
- Infra: `tests/infra/test_alert_rules.py` (promtool).

**Measured (20 runs):**

| Measurement | p50 | max |
|---|---|---|
| kill -9 takeover | 0.018 s | 0.201 s |
| SIGSTOP takeover, lock only | 1.641 s | 1.646 s |
| SIGSTOP takeover, with the Scheduler | 1.620 s | 1.637 s |
| hung-heartbeat step-down | 0.502 s | 0.509 s |
| consumer insert p99 before a 200k-row prune | 0.79 ms | 2.04 ms |
| consumer insert p99 during it | 0.75 ms | 1.37 ms |

The SIGSTOP figures are at test timings (T = 1.5 s).

### Bugs found and fixed while verifying (4b)
1. **A resumed leader crashed.** After SIGCONT, the run loop's heartbeat and the scheduler's `ensure()` used the one
   lock connection at the same moment. asyncpg raised `InternalClientError` ("another operation is in progress"),
   which was not in the caught error list, so it escaped and killed the process.
   - Found by the 20x run: 3/20 failures.
   - Fixes: an `asyncio.Lock` around the lock session (the wait counts inside B); ANY exception in a lock check means
     step down, never crash.
   - A unit test reproduces it; mutation-checked.
2. **TID parameters.** asyncpg encodes a `tid` as a `(block, offset)` tuple, not the string `'(0,0)'`. The
   high-water prune failed on its first real run (caught by the plan test); fixed.
3. **Prometheus label clash.** The scheduler metrics used a `job` label, which Prometheus renames to `exported_job`
   (it owns `job`), so `max by (job)` would have grouped by scrape job. Renamed to `job_name`.
4. **Missing standby gauge.** A standby did not export `scheduler_is_leader` at all: the labelled child only appears
   on first set. Now 0 from the start. Per-job gauges are reset on step-down, and the alerts aggregate with
   `max`/`sum`.
5. **Test flakes.**
   - A freshly created topic is not visible for a few seconds after a broker restart (the invariant test followed the
     broker-restart test). The test now waits until `list_topics` shows it.
   - The two-process tests started the in-process standby before the worker had imported, so it won the lock first.
     The standby now starts after the worker reports LEADER.

### Decisions (please review)
- **Refresh tokens of LIVE sessions are never pruned** (your rule). Long-lived sliding sessions therefore keep every
  rotated token. Tokens past their OWN `expires_at` cannot reach reuse detection: the JWT `exp` check rejects them
  first (`sessions.py` step 1). Pruning them, plus a grace, would be safe. Not done: tell me if you want it.
- **No index for any prune.** PK range (UUIDv7) / per-consumer PK range / TID range walk. The high-water table is
  walked by TID range because an index on `updated_at` would make every upsert non-HOT.
- **The broker check adds `segment.ms`.** It uses `retention.ms + segment.ms + 5 min`, because Kafka deletes whole
  segments. `retention.ms` alone under-states the lifetime by up to 7 days at broker defaults.
- **First deployment of a job:** if its latest slot is already past the grace, it waits for the next slot (no MISSED
  row, no count).
- **ARRIVED dead letters are never pruned.** Alerts: unresolved > 1 day (warning) and > 10 days (critical, because
  Kafka drops the message at 14 d).
- **`ops.dedupe_invariant` runs every 10 minutes**, so the critical alert does not depend on a prune running.

### Live verification (2026-10-19, database food_verify, default timings)
- Two `workers.scheduler` processes: `:59104` leader (`scheduler_is_leader 1`), `:59105` standby (0).
  - First ticks: `ops.dedupe_invariant`, `coupons.release_expired`, `media.reap_processing` SUCCEEDED (catch-up
    within their grace, lag reported).
  - Invariant: "ok: dedupe 30 d >= longest lifetime 21.00 d (foodapp.audit.events.v1.dlq)".
- **kill -9 the leader:** the standby leads after **1.98 s** (bound 3 s); epoch 1 -> 2.
- **SIGSTOP the new leader:** the restarted process leads after **10.06 s** (T = 10 s, bound 13 s). After SIGCONT,
  the frozen one reports 0 and stepped down.
- **`scripts/prune.py` on seeded data, dry run then real:**

  | Table | Seeded | Dry run counted | Real run deleted |
  |---|---|---|---|
  | processed_events | 30k over 60 d | 15,000 | 15,000 (4 batches) |
  | outbox_events | 20k over 14 d, + 20 old UNPUBLISHED | 9,980 | 9,980 |
  | consumer_offsets_by_aggregate | 4k, half stale | 2,000 | 2,000 |

  Survivors: the oldest marker is exactly 30 d old, and the 20 unpublished outbox rows were kept.

---|---|
| Dedicated lock session | `app/scheduler/leader.py` `LeaderLock`: a plain asyncpg connection outside the pool, `application_name='scheduler-lock'`, `statement_timeout` = B, `idle_session_timeout` = T. DSN `SCHEDULER_DATABASE_URL` (prod refuses to start without it; dev/test fall back to DATABASE_URL). Acquisition and every heartbeat verify in `pg_locks` that THIS backend holds the lock, so a transaction-mode pooler is refused (`LockSessionError`, unit-tested). |
| Zombie leader | Heartbeat every H = 2 s under `asyncio.wait_for(B = 1 s)`; any failure means step down at once, cancel the `lead` task (jobs are its children) and `terminate()` the connection. Settings enforce T >= 3 x (H + B); defaults T = 10 s, R = 2 s. Bounds: crash R + B = 3 s, frozen T + R + B = 13 s. |
| Tests (20 runs in a row, 8/8 each, no fixed sleeps) | kill -9: takeover p50 0.017 s / max 0.197 s. SIGSTOP: Postgres ends the session; takeover p50 1.637 / max 1.651 s (T = 1.5 s); the resumed zombie steps down (`connection`) and started 0 jobs after the freeze. Stalled TCP proxy: step down p50 0.483 / max 0.510 s (H + B = 0.5 s), job cancelled, `pg_sleep(60)` cancelled server-side, takeover after T. |
| Outbox prune pre-check | UUIDv7 PKs are time-ordered: 1M rows inserted in time order gave 0 out-of-order pairs. **Finding: HOT is already 0% on publish**: the two partial indexes `WHERE published_at IS NULL` make `published_at` an indexed column for HOT (measured: PK only 11%, + partial 0%, + full index 0%). The PK range scan is still chosen (no extra index write on every publish). `id IN (subquery)` planned a SEQ SCAN of the whole table; fixed with `id = ANY(ARRAY(... ORDER BY id LIMIT 5000 FOR UPDATE SKIP LOCKED))` plus keyset `id > :last_id`: PK index scan on both sides, 5000 rows in 4.5-6 ms, about 160 buffers for the scan, the 50 old unpublished rows kept. |
| Phase 10 conflict found | A deterministic fan-out `event_id` made with uuid5 would break PK-range pruning. Rule in ADR 0016: deterministic UUIDv7 bits (timestamp = scheduled_for, rest = hash of job, entity and scheduled_for). |

---

## Phase 3c-2 Part 0 (patches before feature flags)

| Item | Result |
|---|---|
| Undo log in its own table | `migration_undo_log (id, revision, direction, payload jsonb, created_at)`; **0013 edited in place** (no deployment ran it): the table is created FIRST and dropped LAST; the rename writes undo rows there, the downgrade applies then deletes them BEFORE dropping it. No FK to audit_logs; excluded from partitioning / retention; mapped in SQLAlchemy (`app/core/migration_undo.py`), `alembic check` clean. Shared, FROZEN helpers: `app/core/permission_migrations.py`. Fresh-DB test truncates audit_logs before the downgrade: still green. Dev-DB reset commands in `alembic/README.md` (dry-run verified twice). Immutability rule added to the root `CLAUDE.md`. |
| Self-healing permission cache | `PERMISSION_CACHE_TTL_S` 3600 -> **600 s** backstop. At API startup (Redis lock, 5 s budget, never fails boot) sha256(catalogue + Alembic revision) vs Redis; mismatch -> one global bump; the fingerprint is stored ONLY after a successful bump (`bump_global` raises). Tests: a migration without seed_rbac is healed at the next boot; 5 concurrent boots -> exactly one bump; lock held -> skip; unchanged -> no bump; failed bump -> fingerprint not stored, retried. |
| Lockout when Redis is down | `app/algorithms/lru_ttl.py` (from-scratch LRU + TTL, O(1), Hypothesis model test; SPEC 2.16) backs a per-worker fallback counter (capacity 10k keys, window TTL): enumeration is still 429 after 10 failures (HTTP test with Redis down). Fails open ONLY if the fallback itself errors (ERROR log + `coupon_throttle_fallback_total{outcome="fail_open"}`; tested). |
| Global coupon, scoped admin | 404 identical to a missing id on ALL 10 coupon routes (GET, PATCH, activate, deactivate, DELETE, scopes x2, allowlist x3); the coupon is unchanged. |
| PROGRESS open items | Phase 5 must expose reserve's COUPON_BUSY as 503 + Retry-After; the hot-coupon throughput estimate needs a Phase 12 load test (both below). |
| No permanently skipped tests | Scanner contract generates only valid cases (41 run, 0 skipped). `ci.yml` deselects `scan`; `clamav.yml` now runs EVERY `scan` test (contract + media pipeline, with Postgres + SeaweedFS, `REQUIRE_CLAMAV=1`). Linux CI replay: 0 skipped. |

## Phase 3c-2: what was built

### Data (migration `0014`, reversible, no drift)
`feature_flags` (key unique, description, enabled, kill_switch, rollout_bps CHECK 0..10000, rules jsonb, client_visible,
optimistic version, audit columns) and `flag_changes` (append-only via a trigger for EVERY role: who, when, reason,
before/after, version_after). No extra index (tiny tables; docs/INDEXES.md). `feature_flag:manage` ->
read / update / kill (same helper as 0013; downgrade restores `manage` ONLY from `update`: a read + kill holder is
never escalated; tested + mutation-checked).

### Code
| Area | Files |
|---|---|
| Registry | `common/static_data/feature_flags.py`: `FlagDefinition(key, default, description, owner, subject, client_visible, public_name)`; `coupon.rounding_v2` (customer, internal), `checkout.promo_strip` (client-visible, alias `show_offers_banner`). |
| Rules | `modules/flags/rules.py`: discriminated union (allowlist, denylist, audience, outlet), data only, compiled to sets. |
| Evaluator (pure) | `modules/flags/evaluator.py`: kill -> disabled -> no subject -> denylist -> allowlist -> targeting -> percentage -> default; `FlagReason` on every result; `bucket = int(sha256(f"{key}:{subject}")) % 10000`. |
| Service | `modules/flags/service.py` (`FlagService`, Proxy + Observer): immutable snapshot, refresh via pub/sub nudge + version poll + Postgres resync, local apply after commit, last-known-good, never raises; API lifespan, `workers/runner.py`, `load_once` for scripts. |
| Admin | `modules/flags/admin_service.py` + `router_admin.py`: list, detail + history, explain, create, PATCH (`extra="forbid"`: `kill_switch` -> 422), `/kill` (feature_flag:kill, ON only, version optional), `/unkill` + `/revert` (feature_flag:update, version required); reason required everywhere; `@audit_log` + flag_changes in one transaction. |
| Customer | `modules/flags/router_customer.py`: `{public_name: bool}` sorted; customer id or `X-Device-Id`; default without a subject; `Cache-Control: private, max-age=60`. |
| Rounding flag | `coupons/engine.py`: `HalfEvenRounding`, `ROUNDINGS`, `rounding_named`; `coupons/validation.py`: flag evaluated ONCE per cart, the strategy name returned and stored by reserve. |
| Metrics | `feature_flag_evaluations_total{flag, reason}` (bounded), `feature_flag_snapshot_age_seconds`, `feature_flag_refresh_failures_total{source}`. |

### Your amendments, as built
1. ADMIN = read + kill; update only SUPER_ADMIN / explicit grant; no other role has any (all three EXPLICIT_ONLY so
   ACCOUNTANT's `read_only(ALL)` cannot pick up `read`); no-escalation tested (ADMIN cannot grant update, can grant
   kill). Kill turns ON only; clearing it or re-enabling needs update; reasons required.
2. 0013 edited in place with `migration_undo_log` (order, no FK, no retention, mapped, no IF NOT EXISTS); fresh-DB
   migration test; dev-DB reset commands; immutability rule in the root CLAUDE.md + pointer in alembic/README.md.
3. `public_name` separate, unique, validated (never derived from the key, contains no key part); bucketing on the
   internal key (alias rename test); response = booleans for client-visible flags only, sorted; leak scan over
   success + 401 / 422 / 429 + headers (mutation-checked); aliases documented as an API contract.
4. One path per kill direction; PATCH rejects `kill_switch` (422); kill-only cannot unkill, update-only can; ADMIN
   can kill but not raise a rollout; route coverage passes.
5. Kill version OPTIONAL (supplied stale -> 409); killing a killed flag -> 409 with no audit entry.
6. Propagation measured 20x across two processes, with pub/sub and poll-only; the handling process applies at once.

### Bugs found and fixed while verifying
1. **The 0014 downgrade escalated privileges** with the 0013 helper as-is: `feature_flag:manage` would come back for
   anyone holding read or kill (ADMIN). Fixed with `restore_from=("feature_flag:update",)`; test + mutation check.
2. **The first propagation probe was phase-locked** to the 2 s poll (every sample ~1.7 s: not the real bound). Re-run
   with a random 0-2 s phase per kill: p50 689 ms, max 1912 ms, consistent with "<= poll interval + reload".
3. Hypothesis "both strategies" first used the shared engine (both runs half-up): fixed to a per-strategy engine.

### Decisions (please review)
- Kill of a flag with no stored state stores it KILLED (on-call never hits "create it first" during an incident).
- Revert = back to the `before` of the latest change; a revert is itself a change (reverting twice re-applies).
- `client_visible` exists in the registry (eligibility, contract) AND in the row (ops can hide a visible flag; a
  hidden flag is OMITTED from the customer map, not sent as false).
- Pub/sub carries only a nudge (state always from Postgres); a lost message is covered by the poll / resync.
- No subject -> default (e.g. anonymous callers without a device id), never a random bucket.

## How to verify Phase 3c-2
```bash
REQUIRE_DB=1 REQUIRE_KAFKA=1 uv run pytest -m "not nightly"
uv run pytest -v tests/integration/test_coupon_rounding_flag.py      # ramp between validate and reserve
uv run pytest tests/unit/test_flag_evaluator.py                      # golden vectors, monotonic, 30 % +-1.5, independence
```
Live run (2026-10-17, database `food_verify`, two API processes :8001 / :8002, rate limiter off for the probe):
- split via the real `FlagService.load_once` over 1000 synthetic users: **0 % -> 0, 50 % -> 502, 100 % -> 1000**.
- kill on A, 20 runs, random phase: pub/sub ON: A p50 3.5 ms (max 6.8), **B p50 8.1 ms (max 12.7)**; pub/sub OFF
  (poll 2 s): A p50 2.6 ms (max 4.7), **B p50 689 ms (max 1912)**.
- customer endpoint: `{"flags":{"show_offers_banner":true}}` (device id or login), `false` without a subject, 422
  envelope for a bad device id; `Cache-Control: private, max-age=60`.
- access log: customer flags endpoint `query_count` 0 on 44/44 requests; validate (flag evaluated) 5, as before.

---

## Phase 3c Part 0 (patches before coupons)

| Item | Result |
|---|---|
| Poison message cannot spin hot | `KAFKA_MAX_ATTEMPTS` (default 4, hard upper bound 4) ends in `.dlq`; before re-running a retried record the consumer waits until its `x-not-before` (capped by `KAFKA_INLINE_RETRY_MAX_WAIT_S`, jitter 0.8-1.2x) so nothing loops faster than the retry tiers until the Phase 4 delay consumer exists. Test: 3 x RETRY then DEAD_LETTERED through `.retry.5s/.1m/.10m/.dlq`, elapsed time within the jitter bounds. |
| Uploaders see their reject code | `UploadOut.reject_code` (e.g. `SIGNATURE_MISMATCH`, `MALWARE`) on the uploader's own upload; another customer still gets 404. |
| VirusScanner contract | `tests/contract/test_virus_scanner_contract.py`: the SAME cases against MockScanner and real ClamAV (chunk sizes 1 / 7 / 64 KiB, EICAR, clean binaries up to 5 MB, unreachable -> `ScannerUnavailableError`). Real ClamAV in `.github/workflows/clamav.yml` (nightly + manual, `REQUIRE_CLAMAV=1`). **Found:** the clamd image's entrypoint waits for a Unix socket and exited after ~30 min without one: `docker/clamav/clamd.conf` now sets `LocalSocket`, compose restarts it. |
| CI really runs Kafka tests | `pytest_sessionfinish` hook: in CI with `REQUIRE_KAFKA=1`, fewer than 4 executed `kafka` tests FAILS the session (deselecting them is caught too). Verified by replay in the CI image. |

## Phase 3c-1: what was built

### Data (migration `0013`, reversible, no drift)
`coupons` (code unique case-insensitively among live rows, type-specific CHECKs: PERCENT 1..10000 bps, FLAT > 0
paise, FREE_DELIVERY / BOGO neither; `reserved_count` / `redeemed_count` counters, soft delete, optimistic
`version`, nullable `outlet_id` = global), `coupon_scopes` (category incl. sub-categories / product / variant),
`coupon_customers` (allowlist), `coupon_redemptions` (state RESERVED / REDEEMED / RELEASED, item + delivery parts
with `amount = item + delivery` CHECK, `engine_version`, `rounding_strategy`, DB-clock `expires_at`, `over_limit`).
Indexes and the query each serves: `docs/INDEXES.md`. Permission split `coupon:manage` -> create / read / update /
delete (roles, ALLOW and DENY overrides; DENY wins; idempotent; audited with an undo log; reversible).

### Code
| Area | Files |
|---|---|
| Engine (pure, no I/O) | `modules/coupons/engine.py`: `CartSnapshot` / `CouponRule` / `CustomerContext` in, `StackResult` out. Chain of Responsibility (`EligibilityHandler`, uniform checks first), Strategy (`PercentStrategy`, `FlatStrategy`, `FreeDeliveryStrategy`, `BogoStrategy`; `RoundingStrategy` = `HalfUpRounding`), largest-remainder `allocate`, stacking (priority, `created_at`, id; max per cart; remaining base per line), `OrderHistoryProvider` (`NoOrderHistory` until Phase 5). |
| Pricing | `modules/coupons/pricing.py`: server-side cart snapshot (outlet effective price, availability, category ancestry CTE, zone delivery fee, DB clock). The client sends only variant ids + quantities. |
| Validate | `modules/coupons/validation.py` + `router_customer.py`: fixed 5-statement pipeline, uniform `COUPON_INVALID`, same 200 shape for every outcome, failure throttle (Redis counters per customer and per IP, 429 `COUPON_VALIDATION_LOCKED`, fail-open), masked codes in the security log. |
| Reserve / redeem / release | `modules/coupons/redemption.py` (ADR 0013): coupon row lock with `SET LOCAL lock_timeout`, 55P03 -> 503 `COUPON_BUSY`, idempotency key checked before + after the lock, O(1) counter checks, lazy expiry release, re-acquire or honour over limit on redeem, idempotent release. No HTTP endpoint until the Phase 5 checkout saga. |
| Admin | `modules/coupons/admin_service.py` + `router_admin.py`: CRUD (generated or vanity code + short-code warning), optimistic version, activate / deactivate, soft delete, scopes replace, allowlist add / remove / list (masked phones), usage report (per day IST, top 10, total). Outlet scoping: 404 outside read scope, 403 without the write permission there, global coupons need a global grant. Every write `@audit_log` + `CouponsChanged` after commit. |
| Cache | `modules/coupons/cache.py`: `CachedCouponList` (public list per outlet, version bump on every coupon write; definitions only, never usage). |
| Ops | `scripts/verify_coupon_counters.py` (recount, exit 1 on drift, `--fix` under the lock), `scripts/release_expired_coupons.py` (cron). |
| Metrics | `coupon_validations_total{result}`, `coupon_redemption_ops_total{op,outcome}`, `coupon_over_limit_redemptions_total`, `coupon_lock_timeouts_total{op}`. |
| Demo 12 | `examples/patterns/12_strategy.py` (discounts chosen from data, GST split chosen from settings). |

### Your amendments, as built
1. **Split:** this is 3c-1; feature flags are 3c-2 (not started).
2. **Permissions:** `coupon:manage` -> four permissions; every holder gets all four, DENY -> DENY on all four;
   idempotent, reversible, audited. The deploy step (`seed_rbac.py` -> `sync_and_invalidate`) bumps the
   permission-cache version. Test: a role, an ALLOW override, a DENY override, and a pre-existing read ALLOW
   escalated to DENY, through upgrade -> downgrade -> upgrade, with the cached pre-migration payload invalidated.
3. **Basis points, integer math:** `(base * bps + 5000) // 10000`, once per coupon; explicit `percent_bps` /
   `flat_paise` / `max_discount_paise`; DB CHECKs per type; `StrictInt` rejects `1000.0`, `10.5` and `"1000"`.
4. **BOGO:** sort by price desc (ties: variant id, line order), pair, the cheaper unit of each pair is free, an odd
   unit pays; examples in ADR 0013; item + delivery components; largest-remainder allocation (Hypothesis: sums
   exactly, never negative).
5. **Validate:** chain order active -> allowlist -> outlet first (uniform), NOT_YET_VALID uniform; specific reasons
   as listed; same status + shape everywhere; **identical query count for all 9 outcomes (blocking test)** plus a
   nightly median-latency test; throttle 10 / 10 min per customer and per IP (validate only), masked logs;
   generated 10-character codes from an unambiguous alphabet + short vanity code warning; FIRST_ORDER_ONLY passes
   until Phase 5 (open item below).
6. **Stacking:** priority ties by `created_at` then id; max 3 per cart (setting); remaining base per line; item cap
   = eligible item subtotal, delivery cap = delivery fee; first-eligible non-stackable rule documented as
   intentionally less generous; Hypothesis test for up to 3 coupons.
7. **Reservations:** DB clock expiry; counters on the coupon row under the lock (O(1)); lazy release on the partial
   index; counter verifier + test; lock timeout -> 503 `COUPON_BUSY`; hot row + sharding in
   `docs/design/04-scaling-plan.md`; TTL >= payment timeout + 120 s (config validator); expired hold on redeem ->
   re-acquired or honoured over the limit (metric + WARN), recorded in ADR 0013; `engine_version` +
   `rounding_strategy` on every redemption.

### Bugs found and fixed while verifying
1. **Optimistic locking was silently off for coupons.** `Coupon.__mapper_args__ = {"eager_defaults": True}` shadowed
   `OptimisticLockMixin`'s `version_id_col` directive: PATCH returned version 1 forever (1 -> 1 -> 1 in the DB), so
   two admins could overwrite each other. Fixed by merging both settings in a `declared_attr`. Guard test: every
   `OptimisticLockMixin` model must have a version counter. Regression test: PATCH, PATCH with the returned version
   (200), stale version (409, nothing written).
2. **Downgrade of 0013 removed read access.** The upgrade correctly expanded `DENY coupon:manage` to a DENY on all
   four permissions, but the downgrade left the derived `DENY coupon:read`. A user who could read coupons before
   0013 could not after the round trip. The upgrade's audit entry now carries an undo log; the downgrade reverses
   exactly those rows (incl. an ALLOW -> DENY escalation).
3. **Validate did redundant work.** The outlet check loaded the whole row, `now()` was its own statement, and scopes /
   allowlist / usage were three queries: 8 statements. Now 5 on every path. The 9-vs-8 difference seen first came
   from the auth guard's principal-cache miss on a token's first request (per token, not per code).
4. **Hypothesis found two engine bugs** (an allocation exceeding the lines' capacity when BOGO followed a stacked
   coupon; an allocation summing to 0 while the coupon reported 1 paisa): the item discount is now bounded by what
   is left on the lines it is attributed to.

### Decisions (please review)
- Only CODE failures (uniform reasons, EXPIRED, usage / per-user / first-order limits) count towards the validate
  throttle; CART failures (MIN_ORDER, NO_ELIGIBLE_ITEMS, stacking) do not. A customer editing their cart is not
  guessing codes.
- The throttle fails OPEN when Redis is down (logged): validate is not an auth boundary and every check still runs
  in Postgres. Reserve / redeem / release never touch Redis.
- The permission-cache bump stays in the deploy step (`seed_rbac.py` after `alembic upgrade head`); migrations do not
  talk to Redis.
- `type` and `outlet_id` cannot change after creation (a different discount or outlet is a different coupon).
- Scoped admins do not see global coupons (read is outlet-scoped too); a global read grant does.
- Counter updates bypass the ORM so checkouts never bump the admin-facing `version`.
- Timing tests live behind the `nightly` marker (`.github/workflows/nightly.yml`); `ci.yml` runs `-m "not nightly"`.
- `pytest-timeout`: 60 s per test (SIGALRM), the slowest test takes ~4 s.

## How to verify Phase 3c-1
```bash
docker compose --profile core --profile messaging up -d
uv run alembic upgrade head && uv run python scripts/seed_rbac.py      # deploy order: migrate, then sync + cache bump
REQUIRE_DB=1 REQUIRE_KAFKA=1 uv run pytest -m "not nightly"           # full suite
uv run pytest -s tests/integration/test_coupon_concurrency.py          # prints the race results
uv run pytest -s -m nightly                                            # timing medians (non-blocking)
uv run python scripts/verify_coupon_counters.py                        # exit 0 = no drift
uv run python examples/patterns/12_strategy.py
```
Live walkthrough (2026-10-17, dev stack, port 8001):
- create PERCENT 2000 bps, cap 10000, min 30000 -> 201 DRAFT v1; activate -> ACTIVE v2; `percent_bps: 2000.0` -> 422.
- validate 2 x large biryani at the outlet's override price 32900 = 65800 -> 20 % = 13160, capped -> **10000**,
  payable 55800.
- 1 x 19900 -> `MIN_ORDER`, `shortfall_paise` 10100; expired (valid_to moved into the past in the DB) -> `EXPIRED`;
  unknown -> `COUPON_INVALID`, "This code can't be applied.", no detail.
- access log `query_count` for validate: **6, 5, 5, 5** (the first request with a new token adds the auth guard's
  principal lookup). Security log: `codes: ["OL***"]`, `["NO***"]`; the raw codes appear 0 times in the server log.
- race tests: 50 distinct buyers vs limit 10 -> `{'reserved': 10, 'limit': 40}`; 50 attempts by one customer vs
  per-user limit 2 -> `{'reserved': 2, 'limit': 48}`; without `FOR UPDATE` -> `{'reserved': 50}` (tests fail).

---

## Phase 3b-1 patch (Part 0 of the 3b-2 request)

| Item | Result |
|---|---|
| Lifecycle rule | `infra/s3/lifecycle.json` (= the rule applied on `food-media`) has ONE rule: `AbortIncompleteMultipartUpload` after 1 day; no `Expiration` / `NoncurrentVersionExpiration` / `Transitions`. A unit test forbids adding any. |
| CORS | Bucket CORS = the API's `ADMIN_CORS_ORIGINS` + `CUSTOMER_CORS_ORIGINS`; `scripts/s3_setup.py` now REFUSES a wildcard (any ENV); prod startup refusing wildcard API CORS is now tested explicitly. |
| Public bucket | Anonymous `GET /food-media-public`, `?list-type=2`, `?prefix=`, `GET /` all 403 (tested). Keys only `products/{product}/{upload}/...`; replace/remove deletes the whole per-image prefix after commit (`StorageProvider.delete_prefix`, refuses broad prefixes). |
| CI Kafka | `docker run apache/kafka:3.9.1` step + topic creation + `REQUIRE_KAFKA=1`; the exact command was run locally: 55 topics created, Kafka tests passed; with the broker stopped they FAIL (not skip). |
| `kyc:read` | New permission; `SENSITIVE_CATEGORIES = {kyc_document}`. Without it (even with `media:manage`, even as the uploader): 403 on get / download-url / content, hidden from the media library; every sensitive download writes an `upload.download` audit row (via presigned URL or ranged proxy, with the range). **Found:** the ACCOUNTANT role inherited `kyc:read` through `read_only(ALL_PERMISSIONS)`; fixed with `EXPLICIT_ONLY` permissions that the broad role builders never include. Dev DB: no role holds it. |

---

## Phase 3b-2: what was built

### Data (migration `0012`, reversible, no drift)
`outbox_events` (event id, DB-assigned `seq` for ordering, topic, aggregate, event type, schema version, payload,
headers with request_id / trace_id / traceparent, published_at, publish_attempts, last_error; partial indexes on
unpublished rows), `processed_events (consumer, event_id)`, `file_uploads` + reject_code, processing_attempts,
processing_started_at, processed_at, content_sha256, image dimensions, derivatives JSONB; state CHECK widened
(PROCESSING, FAILED); reaper index created CONCURRENTLY. Details: `docs/INDEXES.md`.

### Code
| Area | Files |
|---|---|
| Outbox (ADR 0009) | `messaging/outbox.py` (model, `OutboxMessage`, writer = `UnitOfWork` default), `messaging/outbox_publisher.py` (per-aggregate head claim with SKIP LOCKED, concurrent sends, published only after ack, bounded sends, backoff, independent metrics loop), `workers/outbox_publisher.py`. Completing an upload commits UPLOADED + `files.uploaded` together. |
| Idempotency | `messaging/idempotency.py`: `processed_events` check + insert (ON CONFLICT DO NOTHING) inside the side-effect transaction. |
| States | UPLOADED -> PROCESSING -> READY / REJECTED / FAILED (`static_data/upload_states.py`, `RejectReason` codes); only READY is usable; repeated `complete` stays idempotent (`COMPLETED_STATES`). 409 `UPLOAD_NOT_READY`. |
| Pipeline (Template Method) | `modules/media/pipeline.py`: claim (dedupe, UPLOADED->PROCESSING committed, PROCESSING = resume) -> verify_signature (HEAD + ranged GET) -> digest_and_scan (ONE streaming pass feeds SHA-256 and the scanner; client checksum compared) -> post_process hook -> finish (READY + processed_events + files.processed in one transaction) or reject (REJECTED + delete object + derivatives). |
| Images | `modules/media/imaging.py`: pixel cap from the header before decoding + Pillow's cap, EXIF orientation applied then all metadata dropped, main <= 2000 px + 800/200 px WebP, process pool (forkserver), per-file timeout with pool recycling. |
| Scanning | `core/scanner.py`: MockScanner (EICAR convention, identical to ClamAV's behaviour, measured), ClamAvScanner (clamd INSTREAM, no disk), GuardedScanner (`core/resilience.py` CircuitBreaker + timeout); "no verdict" is retryable, never clean. Compose profile `scan` (`clamav/clamav-debian:1.4`, native arm64; `docker/clamav/clamd.conf` raises the stream limit to 210 MB). |
| Consumers | `modules/media/consumers.py`: `FileProcessingConsumer` (files.uploaded + retry tiers, metrics + one log line per event), `FilesProcessedListener` (catalog cache invalidation via the worker's EventBus). `workers/media_worker.py` runs both; `workers/runner.run_service` (producer connect retried, consumers start when Kafka is up, asyncio `/metrics` server). |
| Product images | Attach requires READY (409 `UPLOAD_NOT_READY`); copies main + thumbnails (never the original) to `products/{product}/{upload}/`; customer list/detail expose `image_url` + `thumbnails {"200","800"}`. ADR 0012 (public bucket vs CloudFront). |
| Reaper | `modules/media/reaper.py` + `scripts/reap_processing.py`: PROCESSING older than `UPLOAD_PROCESSING_TIMEOUT_S` -> re-queued via the outbox (attempt+1) until `UPLOAD_PROCESSING_MAX_ATTEMPTS`, then FAILED (`PROCESSING_TIMEOUT`) + files.processed. |
| Metrics | `outbox_backlog`, `outbox_oldest_unpublished_age_seconds`, `outbox_published_total`, `outbox_publish_failures_total`, `file_processing_duration_seconds`, `file_processing_outcomes_total`, `kafka_consumer_retries_total`, `kafka_consumer_dlq_total`. |

### Tests added (all failure injections requested)
duplicate event processed once · killed mid-pipeline then redelivery finishes · corrupt image and decompression bomb
REJECTED without retry · transient S3 error -> `.retry.5s` (attempt 2) -> READY · scanner down -> retry tiers -> DLQ,
breaker open, file stays PROCESSING, reaper re-queues then FAILED · Kafka down at completion -> upload succeeds,
backlog 1, drains after recovery · per-aggregate order + envelope + mark-after-ack on real Kafka · full flow upload ->
outbox -> Kafka -> consumer -> READY + files.processed · checksum verified/rejected · thumbnails + EXIF/GPS stripped ·
marker file via mock AND via real ClamAV (`scan` marker, skipped without clamd) · hashing 200 MB in-process: RSS
peak 230 MB for 50 MB and 200 MB files (Linux) · breaker, scanners, clamd protocol (fake clamd), outbox trace headers,
exceptions crossing the process pool.

### Found and fixed while verifying
1. **aiokafka `send()` on a never-connected producer waits forever** (measured); in the publisher that would hold the
   claim transaction (row locks) open during a Kafka outage at boot. Producer now refuses to send until connected and
   every publish is capped.
2. **Backlog gauge read 0 during a Kafka outage**: it was refreshed only between batches, and a batch waits up to the
   publish timeout. Metrics now refresh on their own 2 s loop (live: backlog 3, oldest age 3.4 -> 19.5 s).
3. **`ImageRejectedError` could not cross the process pool** (pickle rebuilds `cls(*args)`); it broke the pool on the
   first corrupt image. All constructor args now live in `args`; tested through a real pool.
4. **fork() in a multi-threaded worker** (Linux `DeprecationWarning`: possible child deadlock): image pool uses
   forkserver/spawn. Linux suite now has 0 warnings.
5. **ClamAV does not flag EICAR embedded in a file** (measured: only a file that IS the EICAR string, <= 128 bytes);
   the mock flagged it anywhere, so mock-green could mean ClamAV-clean. The mock now follows the same convention.
6. **Worker startup took 35 s**: `prometheus_client.start_http_server` -> `HTTPServer.server_bind` -> `getfqdn()`
   (slow reverse DNS). Replaced by a 30-line asyncio `/metrics` server: startup ~50 ms.
7. **Repeated `complete` returned 409** once UPLOADED stopped being "usable": idempotency now keys on completed
   states, not usability.
8. Outbox ordering: UUIDv7 order would depend on the clocks of different processes; ordering uses a DB `seq`.
9. Migration 0012: autogenerate cannot see CHECK bodies (widened by hand) and a duplicate index op broke a downgrade
   (removed; a partially downgraded dev DB was repaired and the migration round-tripped twice).

### Decisions (as agreed)
- Retry tiers are consumed immediately until the Phase 4 delay consumer (sustained outages land in the DLQ; the file
  stays PROCESSING; the reaper re-queues).
- FAILED (our side) is separate from REJECTED (bad file); FAILED keeps the object, REJECTED deletes it.
- Only sanitized derivatives are ever public; originals stay private.
- `kyc:read` is needed to read sensitive uploads even for the uploader; uploading needs only `media:manage`.
- The `files.processed` cache listener rarely fires today (attach needs READY); it is the hook for re-processing
  (e.g. re-scan with new signatures) and is idempotent by nature (a version bump twice is harmless).

## How to verify Phase 3b-2

```bash
docker compose --profile core --profile messaging --profile observability up -d --wait   # + --profile scan for ClamAV
uv run alembic upgrade head && uv run python scripts/kafka_create_topics.py && uv run python scripts/seed_rbac.py
uv run ruff check . && uv run mypy && REQUIRE_DB=1 REQUIRE_KAFKA=1 uv run pytest -rs
OTEL_ENABLED=true uv run uvicorn app.main:create_app --factory --port 8001 --no-access-log &
OTEL_ENABLED=true uv run python -m workers.outbox_publisher &     # :59101/metrics
OTEL_ENABLED=true uv run python -m workers.media_worker &         # :59102/metrics
# upload (presigned) -> complete -> poll GET /uploads/{id} until READY -> PUT /catalog/products/{id}/image
docker compose stop kafka; # complete uploads: HTTP 200, outbox_backlog grows
docker compose start kafka # backlog drains, uploads become READY
```

### Live run (2026-10-03; API :8001 + publisher + media worker + Kafka + Jaeger + ClamAV)
```
1. product image (2400x1600 JPEG, EXIF orientation 6 + GPS + Make=SecretCam)
   right after complete: UPLOADED; attach -> 409 {"code":"UPLOAD_NOT_READY"}
   -> READY; attach -> image_key products/<product>/<upload>/main.webp
   customer: image_url + thumbnails {"200","800"}; anonymous GETs: 200 image/webp
     main (1333, 2000)  thumb_800 (533, 800)  thumb_200 (133, 200)   exif: none, "SecretCam": absent
2. marker file (EICAR, bulk_csv)  -> REJECTED "mock detected Eicar-Test-Signature" (30 ms); real ClamAV: same verdict
3. 200 MB video: 20 parts uploaded in 7 s -> UPLOADED -> READY 1 s later
   media.file_processed {"outcome":"ready","duration_ms":817}
4. Jaeger trace 270debdd...: 33 spans, services food-api / food-outbox-publisher / food-media-worker
   POST .../complete -> outbox publish files.uploaded -> send -> process files.uploaded (824 ms)
     -> outbox publish files.processed -> send -> process files.processed (listener)
5. Kafka stopped: 3 uploads complete HTTP 200 (UPLOADED)
   outbox_backlog=3 oldest_age_s=3.4 / 9.4 / 13.4 / 19.5 -> Kafka started -> backlog 0 within 3 s -> all 3 READY
metrics: outbox_published_total{files.uploaded}=4, outbox_publish_failures_total=3 (the outage),
         file_processing_outcomes_total{product_image,ready}=7, {video,ready}=1, {bulk_csv,rejected,MALWARE}=1
```

---

## Phase 3b-1: what was built

### Capability probe first (ADR 0004 requirement)
SeaweedFS 4.48 supports every S3 call the flow uses: presigned UploadPart (and **Content-Length as a signed header**:
a part URL accepts exactly its size, anything else 403), ListParts, ListMultipartUploads, Complete (rejects a wrong
ETag with InvalidPart), Abort, HEAD, ranged GET, presigned GET + Range + Content-Disposition, bucket CORS (ETag
exposed), lifecycle (AbortIncompleteMultipartUpload), CopyObject. Anonymous read needs an `anonymous` identity
(added for `food-media-public` only).

### Data (migration `0011`, reversible, no drift)
`file_uploads`: owner (audience + id), category, state, bucket/key, sanitized display filename, content type, size,
optional sha256, S3 upload id, part plan, etag, via_stream, reject reason. Indexes in `docs/INDEXES.md` (partial
index on INITIATED for the cleanup job).

### Code
| Area | Files |
|---|---|
| Adapter | `app/core/storage.py`: `StorageProvider` protocol + `S3StorageProvider` (aioboto3; lazy client so `AppContainer.create()` stays I/O-free; separate signer on the PUBLIC endpoint so presigned URLs point where clients can reach; botocore errors -> `StorageError` 503 / `UploadGoneError` / `InvalidPartsError` / `RangeNotSatisfiableError`; standard retries; checksums `when_required`). On the container; closed on shutdown; S3 reported in `/health/ready` (not a hard dependency). |
| Rules | `static_data/upload_rules.py` (+ extension<->type map, magic-byte signatures, part plan, per-surface categories), `static_data/upload_states.py` (states + transition table). |
| State | `modules/media/states.py`: one class per state (`accepts_parts`, `usable`, `move()` against the table). |
| Iterator | `modules/media/chunks.py`: `ChunkIterator` (body chunks -> fixed 10 MB parts, byte budget enforced while reading; single copy per part). |
| Facade | `modules/media/facade.py`: init (validate, CreateMultipartUpload, row, presigned size-locked part URLs; aborts S3 if the DB write fails), resume (ListParts + fresh URLs), complete (part list check, Complete, HEAD size, 4 KB ranged magic-byte check -> UPLOADED, or REJECTED + object deleted; idempotent; recovers when S3 completed but our commit was lost), abort (idempotent), streamed fallback (row committed before reading, <= 2 parts in flight with backpressure, 413 mid-stream, disconnect -> ABORTED via shield). |
| Proxy | `modules/media/proxy.py`: `ProtectedStorageProxy` (owner, or admin with `media:manage` for admin-surface uploads; usable states only; 5 min presigned GET with `attachment`; ranged stream). Someone else's upload = 404. |
| Routes | Admin `/api/v1/admin/uploads*` (9 routes, all `media:manage`, incl. `GET /{id}/content` with Range -> 206/416, `Content-Encoding: identity` so GZip never touches ranges). Customer `/api/v1/customer/uploads*` (7 routes, own uploads, `ticket_attachment` only). Body-limit override only for the two `/uploads/stream` paths. |
| Product images | `PUT/DELETE /api/v1/admin/catalog/products/{id}/image` (`catalog:manage`, audited): server-side COPY into the public bucket `products/{product}/{upload}.{ext}` (immutable cache headers), old object deleted after commit, catalog cache bump; customer list/detail expose `image_url`. |
| Cleanup | `modules/media/cleanup.py` + `scripts/cleanup_uploads.py`: try-advisory lock (one run at a time), INITIATED rows older than `UPLOAD_STALE_AFTER_S` -> EXPIRED + abort (`FOR UPDATE SKIP LOCKED`), orphan multipart uploads (no INITIATED row) aborted. `infra/s3/lifecycle.json` + `scripts/s3_setup.py` (buckets, CORS, lifecycle; refuses prod). |
| Settings | `S3_*`, `MEDIA_PUBLIC_BASE_URL`, `UPLOAD_*` (TTLs, stale threshold, in-flight parts); prod refuses a plain-http S3 endpoint. |
| CI | SeaweedFS started via `docker run` (service containers cannot take a command), `TEST_REDIS_URL`. |

### Found and fixed while verifying
1. **SeaweedFS out of volumes:** each bucket is a collection growing ~7 volumes; compose `-volume.max=20` ran out at
   3 buckets -> InternalError on PUT/COPY (first misread as a CopyObject gap; the server log showed the real cause).
   Cap raised to 200 (no preallocation).
2. **Ranged download 500:** `async with resp["Body"]` yields aiohttp's raw response (no `iter_chunks`); now iterates
   the StreamingBody and closes it in `finally` (also on client disconnect).
3. **Memory proof:** the first RSS test failed on macOS (growth ~ file size). tracemalloc inside the server showed
   the Python heap flat at 62 MB for any size; in-process footprint also grew on macOS but **not on Linux** (+61 MB
   for 50 MB vs +72 MB for 200 MB). Cause: macOS libmalloc keeps freed blocks dirty. The test compares a 50 MB and a
   200 MB upload through a real uvicorn process and runs on Linux (CI): +9 MB for 4x the file (3/3 runs).
4. `@require_permissions` gives the access parameter a default: it must follow required query/header parameters.
5. Pre-existing flaky test: `/metrics` asserted the digits `12345` were absent, which matched a float metric value
   on Linux; now asserts on the path segment itself.

### Decisions (please review)
- **UPLOADED is usable** until post-processing exists (decision 3); 3b-2 makes product images require READY.
- **S3 is reported, not required, in readiness** (an S3 outage must not take catalog-serving pods out of rotation).
- **Product images live in a separate public bucket** (server-side copy on attach); the private bucket never gets
  public access. Old public objects are deleted after commit (CDN caches may serve them until expiry).
- **Admins with `media:manage` can read every admin-surface upload** (media library); writes (complete/abort) stay
  owner-only. Customer uploads are invisible on the admin surface (support access comes with tickets).
- **Uploads are not audited** (they are not business-data changes); attaching an image to a product is.
- **Client sha256 is stored, not verified** yet (needs a full read: 3b-2 pipeline).
- **Dev-only changes:** `docker/seaweedfs/s3.json` gained an `anonymous` identity limited to `Read:food-media-public`;
  compose `-volume.max=200`; `.env` / `.env.example` got `S3_*`. The verification admin's password was reset for the
  walkthrough and discarded again.

## How to verify Phase 3b-1

```bash
docker compose up -d --wait                    # s3 (SeaweedFS) restarts with the new volume cap / anonymous identity
uv run alembic upgrade head                    # 0011 file_uploads
uv run python scripts/s3_setup.py              # buckets, CORS, lifecycle
uv run ruff check . && uv run mypy && REQUIRE_DB=1 uv run pytest -rs
uv run uvicorn app.main:create_app --factory --port 8001 --no-access-log
# init -> PUT parts (exactly `size` bytes each, keep ETag) -> complete:
curl -s -X POST $A/uploads -H "Authorization: Bearer $T" -H 'Content-Type: application/json' \
  -d '{"category":"product_image","filename":"biryani.png","content_type":"image/png","size":2320}'
curl -s -X PUT --data-binary @biryani.png "<parts[0].url>" -D - -o /dev/null | grep -i etag
curl -s -X POST $A/uploads/<id>/complete -H "Authorization: Bearer $T" -H 'Content-Type: application/json' \
  -d '{"parts":[{"part_number":1,"etag":"\"<etag>\""}]}'
```

### Live run (2026-10-03, port 8001, dev DB + SeaweedFS)
```
0. readiness            s3 {"status":"up","latency_ms":93.18}
1. product image        1 part of 2320 B, URL on http://localhost:58333, SignedHeaders=content-length;host
                        -> complete {"state":"UPLOADED","size_bytes":2320}
2. resume (25 MB pdf)   parts 10/10/5 MB; uploaded part 1 only -> GET parts {"uploaded":[1],"missing":[2,3]}
                        -> complete {"state":"UPLOADED","size_bytes":26214400,"part_count":3}
3. disguised .exe       {"code":"UPLOAD_REJECTED"} -> {"state":"REJECTED","reject_reason":"content does not look like image/png"}
4. size-locked URL      PUT 5000 B to a 2320 B part URL -> HTTP 403; abort -> ABORTED
5. streamed fallback    5 MB -> {"state":"UPLOADED","via_stream":true}; 12 MB chunked -> HTTP 413 PAYLOAD_TOO_LARGE
6. download             presigned GET 200, Content-Disposition: attachment; filename="biryani.png", identical bytes
                        /content Range bytes=0-7 -> 206, content-range: bytes 0-7/2320, accept-ranges: bytes
7. product image        image_key products/<product>/<upload>.png; customer list image_url ->
                        anonymous GET 200 image/png 2320 bytes
8. 200 MB video         20 parts PUT 6-way parallel to S3 -> {"state":"UPLOADED","size_bytes":209715200} in 3 s
9. cleanup              abandoned upload + UPLOAD_STALE_AFTER_S=1 -> expired=1 orphans_aborted=0 -> {"state":"EXPIRED"}
```
Access log: `complete` 3 queries / 17-27 ms; streamed 5 MB 4 queries / 71 ms; the 413 at 14 ms (stopped reading at
the limit). Memory (Linux, real uvicorn, streamed): peak RSS 222 MB after a 50 MB upload, 231 MB after 200 MB.

---

## Phase 2b patch (Part 0 of the 3a request): what changed

| Item | Where | Notes |
|---|---|---|
| Admin invite (migration `0007`) | `action_tokens` (purpose `admin_invite`, SHA-256 hash only, `used_at`, `expires_at`), `AccountStatus.INVITED`, `modules/auth/invites.py` | New staff account = INVITED, no password; email with a single-use link valid `ADMIN_INVITE_TTL_S` (48 h). `POST /auth/accept-invite` claims the token with ONE conditional `UPDATE ... RETURNING` (two concurrent accepts: one wins), sets the password, INVITED -> ACTIVE, audited. INVITED login -> 403 `INVITE_PENDING`. Login/reset OTPs stay 5 min. |
| Resend | `POST /users/{id}/resend-invite` (`admin_user:create`) | Consumes every pending invite of that admin, so only the newest link works; 409 once accepted. |
| Last SUPER_ADMIN, race-safe | `RbacService.lock_super_admin_changes` + `ensure_not_last_super_admin` | Advisory lock (`RBAC_SUPER_ADMINS`) FIRST, then `SELECT ... FOR UPDATE` of the SUPER_ADMIN assignment + admin rows, then count. **Fixed during 3a verification:** deactivate used to lock the target row before the advisory lock, so two crossed deactivations could deadlock (1 run in ~10 under load -> 500). Now the advisory lock is always taken first. |
| Self-modification ban | `RbacService._ensure_not_self`, `_editable_role` | You cannot assign/revoke your own roles, set/delete your own overrides, edit a role you hold, or deactivate yourself: 403 `SELF_MODIFICATION`. |
| Route coverage | `tests/unit/test_admin_route_permissions.py`, `@self_service` marker | Every admin route is exactly one of: `@require_permissions`, `@self_service` (must still depend on `get_current_admin`), or the explicit public allowlist (login, 2FA, refresh, forgot/reset, accept-invite). A meta-test proves an unprotected route is caught. Runs in CI (`.github/workflows/ci.yml`: Postgres+PostGIS + Redis services, `REQUIRE_DB=1`, ruff, mypy, migrations, pytest). |

---

## Phase 3a: what was built

### Data (migrations `0008`-`0010`, reversible, no autogenerate drift)
- `0008` outlets: `outlets` (geography POINT, timezone, FSSAI/GSTIN checks, status DRAFT/ACTIVE/SUSPENDED, manual `is_open`, `auto_accept`, soft delete), `outlet_timings` (overnight windows), `outlet_holidays`, `delivery_zones` (geography POLYGON, fee / min order / ETA). **FK `user_roles.outlet_id` and `user_permission_overrides.outlet_id` -> `outlets`**: orphan check that aborts with guidance (tested), `ADD CONSTRAINT ... NOT VALID`, then `VALIDATE CONSTRAINT`.
- `0009` catalog: `categories` (adjacency tree), `products` (veg, spice, allergens/tags arrays, nutrition JSONB, HSN, tax class, DRAFT/PUBLISHED, nullable `image_key`), `product_variants` (SKU unique, `CHECK price_paise > 0 AND price_paise <= mrp_paise`), `combo_items`, `outlet_variant_overrides` (price/availability, `version`, unique `(outlet_id, variant_id)`).
- `0010` pg_trgm operator cost (see INDEXES.md, planner finding 2).

### Code
| Area | Files |
|---|---|
| Outlets | `modules/outlets/` service (audited CRUD, open/close, timings with overlap check, holidays, zones validated by `ST_IsValid` + min area), admin router (outlet-scoped), customer router (`/outlets/nearby` ST_DWithin + KNN, `/serviceability` ST_Covers, live `is_open_now` from timings + holidays in the outlet's timezone). |
| Composite | `modules/catalog/composite.py`: `MenuNode` (get_price / get_availability / render) for `CategoryNode`, `ProductNode`, `ComboNode` (own fixed price, `components_total_paise`, `saving_paise`, unavailable if any component is) and `ProductSummaryNode` (SQL-aggregated menu leaf). |
| Catalog admin | `modules/catalog/service.py` + `router_admin.py`: category tree (cycle + depth checks with recursive CTEs under an advisory lock; deactivate cascades), products, variants (never hard-deleted), combo items, publish validation (lists every problem), unpublish, soft delete; overrides with `@retry_on_conflict(attempts=5)` outside `@audit_log`, strict 409 when the client sends `version`. |
| Customer catalog | `modules/catalog/read_repository.py`: one SQL per page with a LATERAL effective price (`COALESCE(override, catalog)`), combo availability in SQL, category subtree CTE, veg / price filters, trigram search (`ILIKE '%q%' OR %`), sorts relevance/name/price/newest, opaque keyset cursor (tamper -> 422), page cap 50. **Query budget: list 3, detail 3-4, menu 3** (tested via `x-db-query-count`). |
| Cache (Proxy) | `modules/catalog/cache.py`: `CachedProductRepository`: one Lua round trip reads both versions + the data key; TTL 300 s +-10 %; single-flight `SET NX` lock; negative caching 30 s; fail-open on Redis errors; `cache_requests_total{cache,op,result}`, `ctx.cache_hits/misses` (access log), `X-Cache` header. |
| Observer | `common/events/bus.py` (`EventBus` on the container), `modules/catalog/events.py` (`CatalogChanged`), `modules/catalog/listeners.py` (subscribed in the lifespan): global writes bump `catalog:v:global`, outlet writes bump `catalog:v:outlet:{id}`, always after COMMIT. |
| RBAC additions | `require_permissions(..., any_outlet=True)` + `EffectivePermissions.outlet_scope()` (outlet list filtered to the caller's outlets); unknown `outlet_id` on role assignment / override -> 422 (was a misleading 409 from the FK). |
| Evidence | `scripts/seed_catalog.py` (via `seed_bulk.py --preset catalog`: 20 outlets + zones, 104 categories, 5,000 products, 15,000 variants, 15,000 overrides in 0.5 s, COPY, tagged rows, refuses prod), `scripts/explain_catalog.py` (captures the real repository SQL; "before" drops the index in a rolled-back transaction). Results: `docs/INDEXES.md`, plans: `docs/explain/phase3a_catalog.md`. |
| Swagger | `app/api/docs.py::describe()` formats every new endpoint (purpose, who, permission + scope, rules, side effects, query cost / cache). New tags: Admin - Outlets, Admin - Catalog, Customer - Outlets, Customer - Catalog. |

### Found and fixed while verifying
1. Partial indexes silently unusable under generic plans (bind-param `status = $1`): predicates now SQL literals; regression test.
2. pg_trgm `%` priced at COST 1 -> seq scan at 5k rows: migration 0010.
3. `is_active IS true` did not match the zone index predicate.
4. `seed_super_admin.py` / `seed_rbac.py` crashed (`NoReferencedTableError`) once `user_roles` referenced `outlets`: scripts now import the model registry; fresh-interpreter test.
5. Last-SUPER_ADMIN deadlock (lock order), see the Part 0 table.

### Decisions (please review)
- **One global catalog** (decision 4): published products are sold at every ACTIVE outlet; overrides change price/availability per outlet. `catalog:manage` / `catalog:publish` are therefore global; outlet managers only get overrides (`catalog:price_manage` at their outlet).
- **Combo price is its own single variant** (decision 5); components only explain the saving.
- **Every catalog write bumps the global version** (also for drafts): simpler than deciding per write whether customers could see it; the cost is a cold cache after admin edits.
- **Category deactivation cascades** to the subtree; activation needs an active parent (invariant: an active category has an active parent).
- **Customer catalog endpoints are public** (browse before login); rate limiting applies.
- **Price sorts are not index-backed** (per-outlet computed minimum; 25.9 ms first page on a miss at 5k products), accepted with caching; OpenSearch in Phase 11.
- **Override retry budget 5 attempts** (8 concurrent writers on one row exhausted 3 attempts in ~25 % of runs).
- **Verification artefacts left in the dev DB:** a super admin `verify-3a@example.com` (random password, already discarded: unusable; deactivate it if you like) plus the demo outlet / categories / biryani product. The 5k-product dataset lives in a separate database `food_explain`.

## How to verify Phase 3a

```bash
docker compose up -d --wait
uv run alembic upgrade head                        # 0007 invites, 0008 outlets + FKs, 0009 catalog, 0010 trgm cost
uv run ruff check . && uv run mypy && REQUIRE_DB=1 uv run pytest
uv run python scripts/seed_bulk.py --preset catalog --replace   # dev DB, tagged rows only
uv run python scripts/explain_catalog.py
uv run uvicorn app.main:create_app --factory --port 8001 --no-access-log

B=http://localhost:8001/api/v1; J='Content-Type: application/json'
T=$(curl -s -X POST $B/admin/auth/login -H "$J" -d '{"email":"<super admin>","password":"<...>"}' | jq -r .data.tokens.access_token)
H=(-H "Authorization: Bearer $T" -H "$J")
O=$(curl -s -X POST $B/admin/outlets "${H[@]}" -d '{"code":"BLR-IND","name":"Indiranagar Kitchen","address_line":"12, 100 Feet Road","city":"Bengaluru","state_code":"29","pincode":"560038","lat":12.9719,"lng":77.6412,"fssai_number":"11223344556677","gstin":"29ABCDE1234F1Z5"}' | jq -r .data.id)
curl -s -X PATCH $B/admin/outlets/$O "${H[@]}" -d '{"status":"ACTIVE"}' >/dev/null; curl -s -X POST $B/admin/outlets/$O/open "${H[@]}" >/dev/null
curl -s -X POST $B/admin/outlets/$O/zones "${H[@]}" -d '{"name":"Core","area":{"type":"Polygon","coordinates":[[[77.625,12.957],[77.657,12.957],[77.657,12.987],[77.625,12.987],[77.625,12.957]]]},"fee_paise":3000,"min_order_paise":19900,"eta_minutes":35}'
# categories: POST $B/admin/catalog/categories {"name":"Mains"} -> {"name":"Biryani","parent_id":..} -> {"name":"Hyderabadi","parent_id":..}
# product:    POST $B/admin/catalog/products {"category_id":..,"name":"Hyderabadi Chicken Dum Biryani","is_veg":false,"hsn_code":"9963","tax_class":"RESTAURANT_SERVICE","variants":[{"sku":"BIR-HYD-200","label":"200 g","weight_grams":200,"price_paise":19900,"mrp_paise":21900},{"sku":"BIR-HYD-500","label":"500 g","weight_grams":500,"price_paise":34900,"mrp_paise":37900}]}
#             POST $B/admin/catalog/products/{id}/publish
curl -si "$B/customer/outlets/$O/products?q=biryani" | grep -i -e x-cache -e x-db-query-count   # MISS, 3
curl -si "$B/customer/outlets/$O/products?q=biryani" | grep -i -e x-cache -e x-db-query-count   # HIT, 0
curl -s "$B/customer/serviceability?lat=12.975&lng=77.645" | jq .data.serviceable   # true
curl -s "$B/customer/serviceability?lat=12.93&lng=77.58"  | jq .data.serviceable   # false
```

### Live run (2026-10-02, port 8001, dev DB)
```
1. create outlet      {"status":"DRAFT","code":"BLR-IND-191026","lat":12.9719,"lng":77.6412}
2. activate + open    {"status":"ACTIVE"}  {"message":"Outlet opened","is_open":true}
3. zone               {"name":"Core","type":"Polygon","points":5,"fee_paise":3000}
   bow-tie polygon    {"code":"INVALID_GEOMETRY","message":"Invalid zone polygon: Self-intersection[77.64 12.975]"}
4. tree               Mains (1) > Biryani (2) > Hyderabadi (3)
   Mains -> under Hyderabadi   {"code":"CATEGORY_CYCLE"}
5. product            DRAFT, 200 g 19900 / 500 g 34900  -> {"message":"Product published","status":"PUBLISHED"}
6. customer list      x-cache: MISS x-db-query-count: 3
                      x-cache: HIT  x-db-query-count: 0
7. override 500 g -> 32900 (version 1) -> next list: x-cache: MISS x-db-query-count: 3, 500 g = 32900
8. serviceability     inside:  {"serviceable":true, "mine":[{"zone":"Core","fee_paise":3000,"eta_minutes":35,"is_open_now":false}]}
                      outside: {"serviceable":false,"options":[]}
   (is_open_now=false: switched open but no timings configured yet -> closed by rule)
9. detail by slug     category "Hyderabadi", 200 g 19900, 500 g 32900
```
Access log (`logger=access`) for the three list calls:
```
{"path":"/customer/outlets/{id}/products","status":200,"query_count":3,"db_time_ms":5.56,"cache_hits":0,"cache_misses":1,"latency_ms":26.06}
{"path":"/customer/outlets/{id}/products","status":200,"query_count":0,"db_time_ms":0.0,"cache_hits":1,"cache_misses":0,"latency_ms":1.29}
{"path":"/customer/outlets/{id}/products","status":200,"query_count":3,"db_time_ms":2.88,"cache_hits":0,"cache_misses":1,"latency_ms":9.33}
```
`/metrics`: `cache_requests_total{cache="catalog",op="list",result="miss"} 2.0`, `...result="hit"} 1.0`; invalidations logged as
`catalog_cache.invalidated` (`scope=global reason=product.publish`, `scope=outlet reason=outlet_override.set`).

EXPLAIN (5k products, before -> after): list by name 31.6 -> 0.21 ms · trigram search 7.0 -> 1.15 ms · page variants
0.69 -> 0.07 ms · zone containment (5,020 zones) 0.64 -> 0.08 ms. Details: `docs/INDEXES.md`.

---

## Phase 2a patch (Part 0): what changed

| Item | Where | Notes |
|---|---|---|
| **Session split** (migration `0004`, reversible, in-place backfill) | `auth_sessions` (one row per login, **PK = JWT sid**), `refresh_tokens` (one row per rotation: `token_hash` unique, `session_id` FK, `family_id`, `used_at`, `replaced_by` deferrable FK) | Same code path for both audiences. sid is stable across refreshes; reuse revokes the session with ONE update. Backfill: 5 dev token rows -> 4 sessions + 5 chained tokens; downgrade restored the original rows exactly. |
| Admin per-request check | `modules/auth/guard.py` + `SessionRepository.admin_session_state` | ONE query: `auth_sessions` (PK) JOIN `admin_users` (PK): revoked_at, expires_at, token_version, status. No Redis, so no admin degraded mode exists any more. Live: Redis stopped -> logged-out admin token still `TOKEN_REVOKED`, live token 200. |
| Customer Redis mirror | `modules/auth/revocation.py` | 1 attempt + 3 retries (jittered backoff), then security WARN `auth.revocation_mirror_failed` + `revocation_mirror_failures_total{operation}`. |
| `/metrics` | `app/api/metrics.py`, `app/core/metrics.py` | Root app, `include_in_schema=False`; prod requires `METRICS_TOKEN` or `METRICS_ALLOWED_IPS` (startup fails otherwise); exempt from host check / HTTPS redirect / rate limit like probes. Metrics: `http_requests_total{method,route,status}`, `http_request_duration_seconds`, `db_query_duration_seconds{operation}`, `revocation_mirror_failures_total`, (2b) `permission_cache_invalidation_failures_total`. Route TEMPLATE labels only (`unmatched` for 404s). Multiprocess note in `core/metrics.py`. |
| OTP hash binding + rotation (migration `0005`) | `modules/auth/otp.py` | `code_hash = HMAC(pepper[key_id], key_id|otp_id|purpose|channel|destination|code)`; `otp_codes.key_id`; `OTP_PEPPER_KEYS` (JSON ring) + `OTP_PEPPER_ACTIVE_ID` replace `OTP_PEPPER`; lookups try every key. Tests: other purpose fails, **tampered purpose column fails**, rotation keeps in-flight codes, removed key invalidates them. |
| Seed safety | `scripts/seed_super_admin.py` | Refuses `ENV=prod` (exit 2, checked before anything else); password only from `SUPER_ADMIN_PASSWORD` (no flag; argparse rejects `--password`; AST test). |
| Latent bug fixed (migration `0003`) | 0002 check constraints | Alembic applied the naming convention on top of explicit names: `ck_customers_ck_customers_status`. `0003` normalizes all five; later migrations pass bare names. |

Concurrent refresh (10 parallel refreshes of one token, grace 0 and grace 5) run **20 times in a row: 20/20 passed**.

---

## Phase 2b: what was built

### Data (migration `0006`, reversible)
`permissions` (PK code), `roles` (unique name, `is_system`, optimistic `version`), `role_permissions` (PK role+code),
`user_roles` (`outlet_id` NULL = global, no FK until Phase 3; `UNIQUE NULLS NOT DISTINCT (admin_user_id, role_id,
outlet_id)`), `user_permission_overrides` (ALLOW/DENY, same uniqueness), `audit_logs` (JSONB before/after, BRIN on
created_at). Every index and the query it serves: `docs/INDEXES.md`. The 2a `admin_users.is_superuser` flag was
converted into a global SUPER_ADMIN assignment and dropped (downgrade restores it).

### Code
| Area | Files |
|---|---|
| Seed | `modules/rbac/seed.py` + `scripts/seed_rbac.py`: 78 permissions, 11 system roles; idempotent (second run: no changes), `--reset-defaults`; SUPER_ADMIN stores no rows (implicit ALL). `seed_super_admin.py` now grants the SUPER_ADMIN role. |
| Decision model | `modules/rbac/effective.py`: global SUPER_ADMIN -> DENY wins -> global/outlet grant -> deny. |
| `@require_permissions` (**Decorator**) | `modules/rbac/dependencies.py`: rewrites the endpoint signature to inject `PermissionChecker` (annotations resolved eagerly); optional `AdminAccess` parameter; `outlet_param` for outlet scope; `__required_permissions__` for the contract test. |
| `PermissionCacheProxy` (**Proxy**) | `modules/rbac/cache.py`: hit = ONE `MGET gv uv:{id} p:{id}`, 0 queries; miss = ONE UNION query; version-stamped payloads (no stale fill after an invalidation); Redis down -> Postgres + WARN; Postgres down -> 503. |
| Service | `modules/rbac/service.py`: role CRUD, role permissions, assignments, overrides; no-escalation; SUPER_ADMIN read-only + seed-only; last SUPER_ADMIN under an advisory lock; system roles undeletable/unrenamable; role in use -> 409; optimistic locking on roles. |
| `@audit_log` (**Decorator**) | `modules/audit/decorator.py`: before/after snapshots + `audit_logs` row in the SAME transaction, then one commit (a rejected write leaves no row). Used by every RBAC write, staff-account writes and force logout (`modules/auth/service_force_logout.py`). |
| Staff accounts | `modules/admin_users/service.py` + `router.py`: create (random unusable Argon2 password, set-password code via the existing reset flow, optional role under no-escalation, SUPER_ADMIN refused), keyset list with `is_active` / `role_id` / `q` filters (2 queries per page, cap 100), get, deactivate (status, sessions revoked, token_version bump, cache invalidated; last SUPER_ADMIN and self refused), activate. |
| Routes | `/api/v1/admin/rbac/*` (13 routes), `/api/v1/admin/users*` (5), force-logout routes now `user:force_logout`, admin `/debug/*` now `debug:read`. Self-service (`/auth/*`, `/rbac/me/permissions`) needs only authentication. Contract test: every other admin route declares a permission and its Swagger description names it. |
| Static data | permissions `role:assign`, `admin_user:create/read/update` + descriptions; error codes `PRIVILEGE_ESCALATION`, `LAST_SUPER_ADMIN`, `ROLE_NOT_EDITABLE`, `ROLE_IN_USE`; advisory namespace `RBAC_SUPER_ADMINS`. |

### Decisions (please review)
- **Super admin = global SUPER_ADMIN role**; outlet-scoped SUPER_ADMIN grants nothing special. Overrides cannot be set on a super admin (they would be ignored by the bypass), so the API refuses them.
- **Revoking SUPER_ADMIN via the API is allowed** (except for the last active one); assigning it is not (seed only).
- **System roles' permissions are editable** (except SUPER_ADMIN); their names are not (the seed upserts by name).
- **Deactivating yourself is refused** (not in the brief, but an admin locking themselves out is never intended).
- ~~Staff-account onboarding code uses the normal OTP TTL (5 min).~~ Superseded by the 48 h invite link (2b patch).
- **SQLite middleware tests act as a super admin** via explicit dependency overrides (`tests/conftest.py::act_as_super_admin`), because they have no auth tables. Real auth + RBAC are tested only on Postgres.

## How to verify Phase 2b (and the 2a patch)

```bash
docker compose up -d --wait
uv run alembic upgrade head                   # 0003 constraint names, 0004 session split, 0005 otp key_id, 0006 rbac
uv run python scripts/seed_rbac.py            # idempotent: run it twice
SUPER_ADMIN_EMAIL=root@foodapp.dev SUPER_ADMIN_PASSWORD='Very-Long-Dev-Passphrase-42' uv run python scripts/seed_super_admin.py
uv run ruff check . && uv run mypy && REQUIRE_DB=1 uv run pytest
for i in $(seq 20); do REQUIRE_DB=1 uv run pytest -q tests/integration/test_auth_customer.py::test_concurrent_refresh_only_one_wins || break; done
uv run uvicorn app.main:create_app --factory --port 8000 --no-access-log

B=http://127.0.0.1:8000/api/v1/admin; J='Content-Type: application/json'
ROOT=$(curl -s -X POST $B/auth/login -H "$J" -d '{"email":"root@foodapp.dev","password":"Very-Long-Dev-Passphrase-42"}' | jq -r .data.tokens.access_token)
STAFF_ID=$(curl -s -X POST $B/users -H "Authorization: Bearer $ROOT" -H "$J" -d '{"email":"meera@foodapp.dev","name":"Meera Iyer"}' | jq -r .data.user.id)
CODE=$(curl -s "http://127.0.0.1:8000/debug/otp-mailbox?destination=meera@foodapp.dev&channel=email" | jq -r .data.body | grep -oE '[0-9]{6}')
curl -s -X POST $B/auth/reset-password -H "$J" -d "{\"email\":\"meera@foodapp.dev\",\"code\":\"$CODE\",\"new_password\":\"meera-own-passphrase\"}"
STAFF=$(curl -s -X POST $B/auth/login -H "$J" -d '{"email":"meera@foodapp.dev","password":"meera-own-passphrase"}' | jq -r .data.tokens.access_token)
ROLE_ID=$(curl -s -X POST $B/rbac/roles -H "Authorization: Bearer $ROOT" -H "$J" -d '{"name":"STAFF_DIRECTORY","permissions":["admin_user:read"]}' | jq -r .data.id)
curl -s -i $B/users -H "Authorization: Bearer $STAFF"                                     # 403 PERMISSION_DENIED
A_ID=$(curl -s -X POST $B/rbac/users/$STAFF_ID/roles -H "Authorization: Bearer $ROOT" -H "$J" -d "{\"role_id\":\"$ROLE_ID\"}" | jq -r .data.id)
curl -s -i $B/users -H "Authorization: Bearer $STAFF"                                     # 200
curl -s -X DELETE $B/rbac/users/$STAFF_ID/roles/$A_ID -H "Authorization: Bearer $ROOT"
curl -s -i $B/users -H "Authorization: Bearer $STAFF"                                     # 403 again
curl -s http://127.0.0.1:8000/metrics | grep -E '^http_requests_total|^revocation_mirror'
```

Evidence captured on 2026-10-02 (real Postgres + Redis):
- create role `STAFF_DIRECTORY` [`admin_user:read`] -> 201; staff `GET /users` -> **403** `Missing required permission: admin_user:read`.
- assign -> 201; the same call immediately -> **200**; revoke -> 200; the same call immediately -> **403**.
- access-log `query_count` for staff `GET /users`: 403 cold = 2 (session + permission load); 200 right after assign = 4 (session + permission RELOAD + page + page roles); 200 next call (`cached-perm-check-01`) = **3 = session + page + roles, permission check 0 queries**; 403 after revoke = 2 (reload). `GET /rbac/me/permissions` with a warm cache: `query_count: 1` (only the admin session check).
- `audit_logs`: `admin_user.create`, `role.create`, `admin_user.role.assign` (roles 0 -> 1), `admin_user.role.revoke` (1 -> 0), each with its request_id.

---

## Phase 2a: what was built

### Data (migration `0002`, new tables, so plain CREATE INDEX)
| Table | Purpose | Indexes (query served) |
|---|---|---|
| `customers` | phone (E.164), optional email, Argon2id hash (nullable: OTP-only), status, `token_version` | `uq_customers_phone` partial (login/registration), `uq_customers_email` partial (email login) |
| `admin_users` | email, hash, status, `token_version`, `is_superuser` (break-glass), `twofa_enabled` | `uq_admin_users_email` partial (admin login) |
| `auth_sessions` | one row per refresh token; `family_id` = JWT `sid`; SHA-256 of the token; device/ip/UA; used/revoked/expires | `uq_..._refresh_token_hash` (refresh), `ix_..._subject_active` partial (sessions list / revoke-all), `ix_..._family_id` (family revoke, admin degraded check) |
| `otp_codes` | purpose, channel, HMAC(destination), HMAC(code), attempts/max, expiry, consumed | `ix_otp_codes_active_lookup` partial (latest active code) |
Autogenerate against the migrated DB reports **no drift** between models and migration.

### Code
| Area | Files |
|---|---|
| JWT | `app/core/security/jwt.py`: `KeyRing` per audience (RS256 `<kid>.pem` / verify-only `<kid>.pub.pem`; HS256 fallback), `TokenService` (all 10 claims required, 30 s leeway, alg pinned, kid must be in the audience's ring, WRONG_AUDIENCE vs TOKEN_INVALID vs TOKEN_EXPIRED). `scripts/generate_jwt_keys.py` (generate / `--retire` / `--print-pepper`; `secrets/` gitignored, 0600). |
| Passwords and secrets | `app/core/security/passwords.py` (Argon2id in a worker thread, rehash on login, dummy-hash for unknown users), `hashing.py` (SHA-256 for refresh tokens, peppered HMAC for OTPs and identifiers, constant-time compare, masking), `errors.py` (401s carry `WWW-Authenticate: Bearer`). |
| Sessions | `app/modules/auth/sessions.py`: start / rotate (atomic claim, grace, reuse -> family revoke) / logout / revoke one / `end_all` (`token_version` bump + revoke all). |
| Guard | `app/modules/auth/guard.py` + `revocation.py`: JWT verify -> one Redis MGET (jti blacklist, sid revoked, principal cache) -> Postgres only on a cache miss. Degraded: customer fail-open on the blacklist, admin checks `auth_sessions` in Postgres; both log `security` WARN `auth.degraded_check`. |
| OTP / lockout | `otp.py` (CSPRNG code, HMAC at rest, TTL 5 min, 5 attempts under `FOR UPDATE`, failed attempt committed before the error, 30 s cooldown + 5/h per destination, delivery after commit), `lockout.py` (5 failures / 15 min -> 423 + Retry-After, HMAC'd keys). |
| Notifications | `app/modules/notifications/senders.py`: **Factory Method** `NotificationSenderCreator` -> `SmsCreator` / `EmailCreator` -> `MockMailboxSender` (dev mailbox, 10 min TTL) or `NoopSender`. |
| Services and routers | `service_customer.py`, `service_admin.py`, `router_customer.py` (10 endpoints), `router_admin.py` (12 endpoints incl. sessions + force logout), `schemas.py` (extra="forbid", bounded strings), `dependencies.py` (`get_current_customer` / `get_current_admin`). Full Swagger standard with named error examples per status (`responses_for` now merges codes sharing a status). |
| Rate limiting | `core/middleware/rate_limit.py`: IP **and** verified-user dimensions in one atomic Lua call; verified claims passed to the guard (verify once). |
| Dev tools | `app/api/dev_tools.py`: `GET /debug/otp-mailbox`, registered only when ENV is dev/test AND the provider is `mock`. |
| Seed | `scripts/seed_super_admin.py` (env-only credentials, idempotent, `--reset-password`). |
| UoW | `after_commit()` hooks (Redis mirrors, OTP delivery run only after COMMIT); exit always rolls back. |
| Settings | JWT, Argon2, lockout, OTP, grace windows, `NOTIFICATION_PROVIDER`, `RATE_LIMIT_USER`. Prod rejects the mock provider and Argon2 memory below 19456 KiB; customer/admin kids must differ; HS secrets >= 32 bytes. |

### Your amendments, as built
1. **Test DB:** `scratch_db` session fixture creates `food_test_<hex>`, grants the app role, runs Alembic, and drops the database afterwards (verified: none left behind). Postgres unreachable -> skip; **`REQUIRE_DB=1` -> the run fails** (`tests/unit/test_require_db.py` proves both).
2. **Revocation with Redis down:** `token_version` + status are cached in Redis (5 min TTL, deleted after every bump), so a cache hit costs **0** auth queries (test: `/me` 2 queries cold, 1 warm). Customer: fail-open + WARN. Admin: Postgres session check + WARN. One test per behavior.
3. **Grace:** customer 5 s, admin 0 s. Inside the window -> 409 `REFRESH_TOKEN_ROTATED`, no tokens, family kept. Tests that assert revocation set grace 0.
4. **Mailbox:** neutral `/debug` prefix; dev/test + mock only; 404 in staging-mock, test-noop and prod configs; prod startup fails with mock; `otp_codes` stores only HMACs (asserted).

### Bugs found and fixed during 2a
1. **Cached structlog loggers ran a stale processor chain** after any reconfiguration (seen as access-log assertions failing only in full runs, after a test built a staging/prod app). `configure_logging` now keeps the processor list identity and replaces its contents in place.
2. **Alembic required the whole app config** (JWT keys, pepper). `env.py` now reads only the DB URLs, so the throwaway-DB fixture and CI can migrate without app secrets.
3. **Swagger lost error examples** when several codes shared a status (the last one won). `responses_for` now emits one named example per code.

### Decisions (please review)
- **Refresh tokens are JWTs** (typ=refresh, as SPEC requires), stored as SHA-256; one `auth_sessions` row per generation, family = `sid`.
- **OTP and identifier hashing use HMAC with a server pepper** (`OTP_PEPPER`), not Argon2: codes are only 10^6 possibilities, so a pepper (not slowness) is what stops offline brute force.
- **Force logout** exists for staff users and customers; any valid admin may call it until RBAC (documented as `user:force_logout`).
- **2FA** is an email-OTP skeleton behind `ADMIN_2FA_ENABLED` + per-user flag; TOTP is later.
- **Admin revocation mirrors in Redis are best-effort after the DB commit.** If Redis is up but the mirror write failed, an admin access token of a revoked session could live <= 15 min; the failure is logged on the `security` logger.

### Not in 2a
RBAC / permission cache (2b), refresh-cookie mode, JWKS endpoint, TOTP, real SMS/email providers (Phase 10), `/admin/debug/slow-queries` (needs RBAC).

## How to verify Phase 2a

```bash
docker compose up -d --wait                                          # core profile
uv run python scripts/generate_jwt_keys.py --print-pepper            # first time only; put the lines in .env
uv run alembic upgrade head
SUPER_ADMIN_EMAIL=root@foodapp.dev SUPER_ADMIN_PASSWORD='Very-Long-Dev-Passphrase-42' uv run python scripts/seed_super_admin.py
uv run ruff check . && uv run mypy && REQUIRE_DB=1 uv run pytest
uv run uvicorn app.main:create_app --factory --port 8000 --no-access-log

B=http://127.0.0.1:8000; C=$B/api/v1/customer/auth
curl -s -X POST $C/register -H 'Content-Type: application/json' \
  -d '{"phone":"+919812345678","name":"Priya Sharma","email":"priya@example.com","password":"correct-horse-battery"}'
curl -s "$B/debug/otp-mailbox?destination=%2B919812345678"          # dev only: read the SMS
curl -s -X POST $C/register/verify -H 'Content-Type: application/json' -d '{"phone":"+919812345678","code":"<code>"}'
LOGIN=$(curl -s -X POST $C/login -H 'Content-Type: application/json' \
  -d '{"identifier":"+919812345678","password":"correct-horse-battery"}')
R1=$(echo "$LOGIN" | jq -r .data.refresh_token); A1=$(echo "$LOGIN" | jq -r .data.access_token)
R2=$(curl -s -X POST $C/refresh -H 'Content-Type: application/json' -d "{\"refresh_token\":\"$R1\"}" | jq -r .data.refresh_token)
curl -s -X POST $C/refresh -H 'Content-Type: application/json' -d "{\"refresh_token\":\"$R1\"}"   # < 5 s: 409, family kept
sleep 6
curl -s -X POST $C/refresh -H 'Content-Type: application/json' -d "{\"refresh_token\":\"$R1\"}"   # 401 REFRESH_TOKEN_REUSED
curl -s -X POST $C/refresh -H 'Content-Type: application/json' -d "{\"refresh_token\":\"$R2\"}"   # 401 TOKEN_REVOKED
TOKEN=$(curl -s -X POST $C/login -H 'Content-Type: application/json' \
  -d '{"identifier":"+919812345678","password":"correct-horse-battery"}' | jq -r .data.access_token)
curl -s -i $B/api/v1/admin/auth/me -H "Authorization: Bearer $TOKEN"                             # 401 WRONG_AUDIENCE
```

Evidence captured on 2026-10-02 (RS256 keys, real Postgres + Redis):
- register -> `202 {"sent_to":"+91********78","expires_in_s":300,"resend_after_s":30}`; the mailbox returned the SMS; verify -> 200 with tokens whose header is `{"alg":"RS256","kid":"customer-20261002-b667"}`.
- login -> 200; refresh R1 -> R2 (same `session_id`).
- replay R1 immediately -> **409 REFRESH_TOKEN_ROTATED**; replay R1 after 6 s -> **401 REFRESH_TOKEN_REUSED**; then R2 -> `TOKEN_REVOKED`, A2 on `/me` -> `TOKEN_REVOKED`.
- customer token on `/api/v1/admin/auth/me` -> **401 WRONG_AUDIENCE** with `www-authenticate: Bearer realm="food-api"`; same token on the customer `/me` -> 200. The super admin token on the customer `/me` -> WRONG_AUDIENCE.
- security log: one `security.refresh_token_reused` line (audience, session_id, client_ip, no token). Leak scan of the whole server log for the passwords, the OTP and `eyJhbGci`: **0 matches**.

---

## Phase 1b: what was built

### Infrastructure
| Item | Where | Notes |
|---|---|---|
| Compose **profiles** `core` / `messaging` / `search` / `observability` | `docker-compose.yml` | Default `COMPOSE_PROFILES=core` (.env). Measured RAM per profile in README. Every service has a healthcheck. |
| Postgres 15 + **PostGIS 3.6** (own arm64-native image) | `docker/postgres/` | Preloads `pg_stat_statements,auto_explain`; SPEC 2.4 profiling flags; roles `food` (migrator) and `food_app` (DML only, 5 s statement / 2 s lock timeout). New volume `pgdata15gis`. |
| S3 = **SeaweedFS 4.48** (MinIO images unavailable) | `docker/seaweedfs/` | ADR 0004 |
| Kafka 3.9.1 KRaft + kafbat Kafka UI | | auto-create off; 55 topics via `scripts/kafka_create_topics.py` |
| OpenSearch 2.19.2, Jaeger 2.21, Prometheus 3.13, Grafana 13 (datasources provisioned) | `docker/prometheus`, `docker/grafana` | Prometheus `api` target stays DOWN until `/metrics` exists |

### Code
| Area | Files |
|---|---|
| **Alembic (async)** | `alembic.ini`, `alembic/env.py` (migrator URL, `lock_timeout=5s`, transaction per revision, extension objects excluded from autogenerate), `alembic/script.py.mako` (header standard + safety checklist), `versions/0001_enable_extensions.py` (postgis, pg_trgm, pg_stat_statements), `app/core/migration_helpers.py` (`create_index_concurrently` / `drop_index_concurrently`), `alembic/README.md` (migration safety) |
| **Base classes** | `app/common/base/models.py` (Base with naming conventions `pk_/fk_/uq_/ck_/ix_`; mixins: UUIDv7 PK, timestamps, soft delete, created_by/updated_by, optimistic `version`), `repository.py` (`BaseRepository[T]`: get/for_update/get_or_raise/exists/keyset `list_page` capped at 100/add/soft_delete), `service.py`; `app/common/ids.py` (UUIDv7); `app/db_models.py` (metadata registry) |
| **Unit of Work** | `app/core/uow.py`: explicit commit, rollback by default, repo registry, buffered events written by an outbox writer in the same transaction (refuses to commit events with no writer). `get_uow` dependency. |
| **Locks** | `app/core/locks.py`: `RedisLock` (SET NX PX + token, Lua release/extend, blocking acquire with jitter, auto-extend, `LockNotAcquiredError` -> 409 `RESOURCE_LOCKED`); `advisory_xact_lock` / `try_advisory_xact_lock` with `AdvisoryNamespace` + blake2b key hashing |
| **Tracing** | `app/core/tracing.py`: TracerProvider + OTLP/HTTP + ParentBased ratio sampler; **FastAPI native telemetry** on the root (mount-aware), SQLAlchemy (per engine), Redis, httpx, aiokafka instrumentation; `trace_id`/`span_id` in every log line; `request.id` span attribute. Off unless `OTEL_ENABLED=true`. |
| **Messaging** | `app/messaging/`: `envelope.py` (EventEnvelope, headers, poison detection), `topics.py` (partitions/retention), `producer.py` (acks=all, idempotent, lz4), `base_consumer.py` (**Template Method**: deserialize -> dedupe hook -> handle -> mark hook -> manual commit; retry tiers / DLQ routing; trace continued from producer; graceful stop), `retry_policy.py`, `dlq.py`. `workers/runner.py` + `workers/demo_consumer.py`, `scripts/kafka_demo_produce.py`. |
| **static_data (real content)** | error codes (60, by module), payment methods + payment/refund status + refund destinations, GST slabs + HSN/SAC + CGST/SGST vs IGST split + integer tax math, units with integer conversion, **74 `module:action` permissions**, 11 default roles (least privilege, request/approve split), upload rules + S3 key builder, demo topic |
| **Pattern demos** | `examples/patterns/02_factory_method.py`, `03_abstract_factory.py` + `tests/unit/test_pattern_demos.py` |
| **Scripts** | `scripts/seed_bulk.py` (skeleton: plan of 12 tables up to 20M rows, COPY plumbing, `--scale/--only/--dry-run`), `kafka_create_topics.py`, `kafka_demo_produce.py` |
| **Docs** | `README.md` (profiles + RAM + ports), `docs/{PATTERNS,ARCHITECTURE,INDEXES,DB_PROFILING,CONCURRENCY,MESSAGING,PERFORMANCE,SLO,FAILURE_MODES,THREAT_MODEL,FLAGSHIP_FLOWS,INTERVIEW_STORIES}.md`, `docs/design/01-04`, ADRs 0001-0006 accepted + 0007-0011 proposed stubs |
| **Tests** | unit: ids, base repository (incl. optimistic lock), UoW, Redis locks, static data invariants, messaging template (ok/duplicate/retry/DLQ/poison/exhausted/forward-failure/trace headers), pattern demos. `tests/infra` (marker `infra`, auto-skip when compose services are down). |

### Bugs found and fixed during 1b
1. **Alembic migrations silently rolled back** (exit code 0). SQLAlchemy 2.0 autobegin on `SET lock_timeout` made Alembic treat the transaction as caller-owned and never commit. Fixed in `env.py` (commit before configure).
2. **Disconnected traces.** The contrib FastAPI instrumentor disabled FastAPI's native telemetry on the root only, so each mounted surface started a new trace and DB spans were missing from request traces. Switched to native telemetry (ADR 0005).
3. **SQLAlchemy 2.1 not instrumentable.** The OTel SQLAlchemy instrumentor supports `< 2.1` and silently did nothing. Pinned `sqlalchemy>=2.0.36,<2.1` (SPEC says 2.0).
4. **lz4 codec missing.** aiokafka 0.14 uses `cramjam`; dependency is now `aiokafka[lz4]`.
5. **Duplicate `traceparent` on forwarded records.** Trace headers are now stripped before forwarding.
6. **Role grant precedence bug.** `-` binds tighter than `|`, so OUTLET_MANAGER kept `catalog:bulk_import`. Fixed and covered by a test.

### Decisions (please review)
- **SeaweedFS** instead of MinIO; **own PostGIS image** instead of `postgis/postgis` (ADR 0004).
- **Infra tests use the running compose services** instead of testcontainers (RAM). Testcontainers can come with the Phase 4/5 concurrency suites.
- **Producer lives in workers, not the API lifespan.** Requests publish only through the outbox (Phase 4).
- **App connects as `food_app`**, Alembic as `food` (`MIGRATION_DATABASE_URL`).
- **Unknown consumer exceptions are retryable**; only `NonRetryableError` and poison skip the retry tiers.

### Not in 1b (deferred)
Delay consumer for retry tiers, DB-backed `processed_events`, outbox table + publisher, scheduler, consumer-lag / DLQ metrics, `dlq_replay.py` (all Phase 4). `/metrics` endpoint, `/admin/debug/slow-queries` (Phase 2, needs auth). Real seed generators (with their tables). Bucket bootstrap for S3 (Phase 3).

## How to verify Phase 1b

```bash
uv sync && cp .env.example .env
docker compose --profile core --profile messaging --profile observability up -d --wait
docker compose --profile core --profile messaging --profile observability ps     # all (healthy)
docker compose --profile messaging --profile observability stop
docker compose --profile search up -d --wait && docker compose --profile search ps && docker compose --profile search stop

uv run alembic upgrade head && uv run alembic downgrade base && uv run alembic upgrade head && uv run alembic current
docker compose exec postgres psql -U food -d food -c "select extname, extversion from pg_extension"

uv run ruff check . && uv run mypy && uv run pytest            # infra tests skip if services are down
uv run pytest -m infra                                          # with core + messaging up

# Kafka + traces (needs core, messaging, observability)
uv run python scripts/kafka_create_topics.py
OTEL_ENABLED=true uv run python -m workers.demo_consumer &
for m in ok transient permanent poison; do OTEL_ENABLED=true uv run python scripts/kafka_demo_produce.py --mode $m; done
docker compose exec kafka /opt/kafka/bin/kafka-console-consumer.sh --bootstrap-server localhost:9092 \
  --topic foodapp.demo.ping.v1.dlq --from-beginning --timeout-ms 4000 --property print.headers=true
OTEL_ENABLED=true uv run uvicorn app.main:create_app --factory --port 8000 --no-access-log &
curl -s "http://127.0.0.1:8000/api/v1/admin/debug/n-plus-one?n=12" -H "X-Request-ID: demo-1"
open http://localhost:56686      # Jaeger: services food-api, food-demo-producer, food-worker-demo
```

Evidence captured on 2026-10-01:
- **Profiles healthy:** core (postgres, redis, s3), messaging (kafka, kafka-ui), observability (jaeger, prometheus, grafana): all `(healthy)`; search: opensearch `(healthy)`, cluster `green`.
- **Alembic:** `0001 (head)`; downgrade leaves only `plpgsql`; upgrade restores `pg_stat_statements 1.10`, `pg_trgm 1.6`, `postgis 3.6.4`.
- **Kafka:** `ok` -> `consumer.processed`; `transient` -> `.retry.5s` with `x-attempt:2`, `x-original-topic`, `x-last-error`, `x-not-before`; `permanent` -> `.dlq` `NON_RETRYABLE`; `poison` -> `.dlq` `POISON` with original bytes `{not json`; consumer lag 0 on all partitions; SIGTERM -> clean shutdown.
- **Jaeger, Kafka trace** `38cb412b…`: `food-demo-producer demo.publish_ping` -> `send` -> `food-worker-demo process foodapp.demo.ping.v1` -> `connect`, `SELECT`, `INCRBY` (one trace, two services).
- **Jaeger, API trace** `6eded9a7…`: `GET /api/v1/admin/debug/n-plus-one` -> `EVAL` (rate limiter) + `fastapi.endpoint` -> 13 x `SELECT`; the N+1 WARN log line carries the same `trace_id`.

---

## Phase 1a: what was built

### Core (`app/core/`)
| File | What |
|---|---|
| `config.py` | `Settings` (pydantic-settings). `DATABASE_URL` / `REDIS_URL` are required `SecretStr`s, so startup fails fast without them. A prod validator rejects wildcard CORS/hosts, debug routes, `FORCE_HTTPS=false` and `DB_ECHO`. |
| `container.py` | `AppContainer`: **Singleton (lifespan-scoped)** holding settings, async engine, session factory, DB profiler and Redis. Created once in the lifespan, closed on shutdown. The docstring explains why there is no module-level global. |
| `context.py` | A single `RequestContext` in one contextvar (request_id, trace_id, user/audience/outlet, DB counters, cache counters). It holds the live ASGI scope, so the route **template** can be read lazily. |
| `logging.py` | structlog. JSON by default, console optional. Request context is attached to every line, and secrets/PII are redacted (keys, DSN passwords, Bearer tokens). Named loggers: `app access audit security db.profiler integration consumer`. Uvicorn's logs go through the same formatter. |
| `db.py` | Engine with pool tuning, `pool_pre_ping`, server-side `statement_timeout`; `get_session` dependency; dev-only `explain_analyze()`. |
| `db_profiler.py` | SPEC 2.4. Listeners are registered once on `engine.sync_engine`. It produces the SQL fingerprint, masked params, per-request `query_count`/`total_db_ms`, a **slow-query WARN** (`DB_SLOW_MS`=200) with the calling app function, and an **N+1 WARN** (same fingerprint > `DB_N_PLUS_ONE_THRESHOLD`=10, fires once per fingerprint). |
| `redis.py` | One async client/pool with short socket timeouts. |
| `responses.py` / `exceptions.py` | Envelope `{success,message,data,meta,errors}`, `AppError` hierarchy. |
| `surfaces.py` | `Surface.CUSTOMER/ADMIN` with prefixes; health/docs path helpers. |

### Middleware (`app/core/middleware/`, one file each, ordered in `__init__.py`)
Outermost first: `RequestId → ServerErrorEnvelope → AccessLog → SecurityHeaders → SurfaceCORS → TrustedHost → HTTPSRedirect (prod) → RateLimit → BodyLimit → GZip`, followed by each app's exception handlers.
All custom middleware is **pure ASGI**, not `BaseHTTPMiddleware`, so contextvars are shared and streaming works. The reason is written up in `middleware/__init__.py`.

### API
- Root app: `/health/live`, `/health/ready` (DB `SELECT 1` + Redis `PING`, concurrent and with timeouts, 503 if either is down; Kafka/S3 report `not_configured`). The root app has no Swagger of its own.
- `/api/v1/customer` → separate FastAPI app, docs at `/api/v1/customer/docs`.
- `/api/v1/admin` → separate FastAPI app, docs at `/api/v1/admin/docs`.
- Dev-only `Admin - Debug` routes (only when `DEBUG_ROUTES_ENABLED`, forbidden in prod): `GET /debug/n-plus-one`, `GET /debug/slow-query`, `GET /debug/boom`, `POST /debug/echo-size`.

### Other
- `app/common/static_data/`: all 15 files from SPEC Part 4 with basic content (enums, transition table, catalogues). `error_codes`, `cache_keys` and `kafka_topics` are already in use.
- `examples/patterns/01_singleton.py`: thread-safe metaclass with double-checked locking. Unit test in `tests/unit/test_singleton.py`.
- `docker-compose.yml`: **Postgres 15 only** (`pg_stat_statements` preloaded and created by init SQL, `track_io_timing`, `log_min_duration_statement=200`, `log_lock_waits`) **plus Redis 7**. Host ports are **55432 / 56379** to avoid clashing with local installs.

### Decisions and deviations (please review)
1. **AccessLog sits outside the security stack, not after GZip as SPEC 2.2 lists it.** This way 400/413/429 rejections are logged too, and `bytes` are wire bytes. It's a one-line move in `middleware/__init__.py` if you want the spec order.
2. **CORS** is one pure-ASGI dispatcher choosing between two `CORSMiddleware` policies by path prefix. That keeps CORS at its spec position while giving each surface its own whitelist.
3. **TrustedHost / HTTPS redirect** are our own implementations so they return the envelope and exempt `/health/*` (kubelet probes call the pod by IP over HTTP).
4. **Rate limiting**: Redis sliding-window log in a Lua script (server `TIME`), per IP + route group (`auth` 10/min, `admin` 300/min, `default` 120/min). It fails **open** when Redis is down, except groups in `RATE_LIMIT_FAIL_CLOSED_GROUPS` (default `auth` → 503). The per-user dimension comes in Phase 2; the from-scratch `app/algorithms/` limiters come later.
5. **Body limit mid-stream** raises an `HTTPException(413)` subclass. A plain exception gets caught by Starlette's `ServerErrorMiddleware` and turned into a 500; this bug was found and fixed during 1a.
6. **Finding the N+1/slow-query caller under AsyncSession**: cursor events run in a child greenlet, so the profiler walks the *parent* greenlet's suspended frames (`gr_frame`) to find the app function.
7. **Unhandled exceptions** are logged exactly once (marker attribute). `ServerErrorEnvelopeMiddleware` absorbs Starlette's re-raise, so uvicorn doesn't print a second traceback without context.
8. **Logger caching** is disabled only when `ENV=test`, so `structlog.testing.capture_logs` works.
9. Root app is started via factory (`--factory app.main:create_app`), so imports have no side effects.

### Not in 1a (deferred, by agreement)
OTel tracing, locks, unit of work, `/admin/debug/slow-queries` (needs auth, Phase 2), Alembic, messaging, full compose, seeds, docs skeleton, demos 02-03, `app/algorithms/`, Prometheus `/metrics`.

---

## How to verify Phase 1a

> Historical (1a setup). Since 1b, compose uses profiles and the app connects as `food_app`; see the 1b section.

```bash
uv sync                                   # Python 3.12 venv + deps
cp .env.example .env                      # dev config matches docker-compose ports
docker compose up -d --wait               # Postgres 15 (55432) + Redis 7 (56379)

uv run ruff check . && uv run ruff format --check . && uv run mypy && uv run pytest
uv run python examples/patterns/01_singleton.py

uv run uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8000 --no-access-log
# in another shell:
curl -si "http://127.0.0.1:8000/api/v1/admin/debug/n-plus-one?n=12"   # X-DB-Query-Count: 13, N+1 WARN in app log
curl -s  "http://127.0.0.1:8000/api/v1/admin/debug/slow-query"         # db.slow_query WARN with caller
curl -si  http://127.0.0.1:8000/health/ready                           # 200
docker compose stop redis && curl -si http://127.0.0.1:8000/health/ready   # 503, redis "down"
docker compose start redis
open http://127.0.0.1:8000/api/v1/customer/docs http://127.0.0.1:8000/api/v1/admin/docs
```

Evidence captured on 2026-10-01 (real Postgres + Redis):

```json
{"message":"possible N+1: same query executed more than 10 times","fingerprint":"SELECT CAST(? AS integer) AS id, ? AS kind","fingerprint_id":"38bb9782f153","threshold":10,"caller":"app.api.debug:n_plus_one:72","event":"db.possible_n_plus_one","logger":"db.profiler","level":"warning","request_id":"26a78c637c64444e9d3637bddd9ea685","route":"/api/v1/admin/debug/n-plus-one"}
{"method":"GET","path":"/api/v1/admin/debug/n-plus-one","status":200,"latency_ms":48.33,"bytes":110,"client_ip":"127.0.0.1","query_count":13,"db_time_ms":5.69,"cache_hits":0,"cache_misses":0,"n_plus_one_suspects":["38bb9782f153"],"event":"http.request","logger":"access","level":"info","request_id":"26a78c637c64444e9d3637bddd9ea685","route":"/api/v1/admin/debug/n-plus-one"}
{"fingerprint":"SELECT pg_sleep(?)","duration_ms":258.29,"threshold_ms":200.0,"caller":"app.api.debug:slow_query:96","event":"db.slow_query","logger":"db.profiler","level":"warning"}
```
`/health/ready` with Redis stopped → `503` with `"redis":{"status":"down","error":"ConnectionError"}` and `"database":{"status":"up"}`. `/health/live` stayed `200`, and the rate limiter failed open (`rate_limit.redis_unavailable policy=fail_open`).

## Open items / notes for next session
- Deploy order: `alembic upgrade head` -> `scripts/seed_rbac.py` -> (first install only) the prod super-admin runbook
  (`seed_super_admin.py` refuses prod by design). After a `pg_dump` restore, re-apply migration 0010's ALTER FUNCTION.
- New processes to deploy: `workers.outbox_publisher` (1+ replicas), `workers.media_worker` (scale with partitions),
  cron for `scripts/cleanup_uploads.py` and `scripts/reap_processing.py` until the Phase 4 scheduler.
- Production S3: buckets, CORS, lifecycle, the public bucket behind CloudFront with Origin Access Control (ADR 0012),
  IAM: infrastructure code. ClamAV: run clamd with freshclam and StreamMaxLength >= 210 MB.
- Phase 4: delay consumer (honour `x-not-before`), `dlq_replay.py`, consumer-lag metrics, outbox partitioning +
  retention of published rows.
- A Postgres deadlock currently surfaces as 500; consider mapping `DeadlockDetectedError` / serialization failures to
  a retryable 409/503 globally.
- `tests/unit/test_singleton.py` fails in the Linux replay container under load (`/health/ready` probe just past its
  1 s timeout; 7c-2, every 8b-2 replay); passes on macOS. Give the test's probe timeout headroom (8b-2 open item).
- The Docker VM clock drifts / the VM is starved when the laptop sleeps (25 s and 927 s seen in 8b-2): resync with
  `docker run --rm --privileged alpine hwclock -s` before a Linux replay.
- CI has no clamd: the real-ClamAV test skips there (the mock follows the same EICAR convention, verified locally).
- The 1a Postgres volume `food-ordering-api_pgdata` is unused; `docker volume rm food-ordering-api_pgdata`.
- **FIRST_ORDER_ONLY always passes until Phase 5** (`NoOrderHistory` returns 0 prior orders); Phase 5 provides the
  real `OrderHistoryProvider` from orders.
- Coupon reserve / redeem / release have no HTTP endpoint yet: the Phase 5 checkout saga calls
  `CouponRedemptionService` (reserve at checkout, redeem on payment, release as compensation).
- **Phase 5 MUST expose reserve's `COUPON_BUSY` as HTTP 503 + `Retry-After`** (the service raises `CouponBusyError`
  with the header; the checkout endpoint must pass it through, not wrap it in a generic 500 / 409).
- **The hot-coupon throughput figure (a few hundred reservations/s per coupon) is an estimate and needs a Phase 12
  load test** before any flash sale relies on it (`docs/design/04-scaling-plan.md`).
- ~~New cron jobs until the Phase 4 scheduler~~: done in 4b. `coupons.release_expired` and
  `coupons.verify_counters` are scheduler jobs; remove any cron entries for the old scripts.
- Deploy order after 0013: `alembic upgrade head` -> `scripts/seed_rbac.py` (required: bumps the permission cache).
- Hot coupon row: single-coupon throughput is an estimate (~a few hundred reservations/s); load-test in Phase 12
  before a flash sale; sharding plan in `docs/design/04-scaling-plan.md`.
- `nightly.yml` and `clamav.yml` run on schedule only; check their first runs after pushing.
- **Dev databases migrated with the OLD 0013 must be reset** (0013 was edited in place in 3c-2):
  `alembic/README.md` -> "Dev-DB reset". Your `food` database is still on the old 0013 (not touched).
- Feature flags: experiment analysis (exposure logging, statistics), multivariate flags, segments and a UI are not
  built; boolean + percentage covers canary and simple A/B (ADR 0014).
- `nightly.yml` and the extended `clamav.yml` (now with Postgres + SeaweedFS) run on schedule only: check their first
  runs after pushing.
- New process to deploy: `workers.kafka_monitor` (one replica: lag exporter + DLQ ledger). Alert on
  `kafka_consumer_forward_failures_total`, rising `kafka_consumer_oldest_unprocessed_age_seconds`, and
  `kafka_dlq_arrivals_total` rate.
- Deploy order after 0015: as before; run `scripts/kafka_create_topics.py` (validates topic configs; consumers refuse
  misconfigured topics).
- **New process to deploy (4b): `workers.scheduler`, 2+ replicas.**
  - `SCHEDULER_DATABASE_URL` must be a DIRECT Postgres DSN (prod refuses to start without it; never PgBouncer in
    transaction mode); 1 connection per replica for the leader lock, plus 1 per running job lock.
  - Load `docker/prometheus/alerts/scheduler-retention.yml` into the production Prometheus / Alertmanager.
- Deploy order after 0016: `alembic upgrade head` (the autovacuum ALTERs take only SHARE UPDATE EXCLUSIVE, with a 5 s
  lock_timeout), then the scheduler. The first prune runs delete the backlog in 120 s slices; run
  `scripts/prune.py --all --dry-run` first to see the volume.
- A broker retention increase now needs a `DEDUPE_RETENTION_DAYS` review, or the guarded prunes stop (and alert).
- Phase 10 rule (ADR 0016 section 6): scheduled fan-out jobs only enqueue outbox commands with UUIDv7-shaped
  deterministic event ids.
- Outbox / processed_events partitioning: still deferred to Phase 12 (ADR 0017 alternatives).
- `food_verify` (verification database) can be dropped when you no longer need it:
  `docker exec food-ordering-api-postgres-1 dropdb -U food food_verify`.
- 5a-1 deploy order: `alembic upgrade head` (0017: CHECK swaps validated without the exclusive lock; read the
  warnings for outlets whose GSTIN state differs from their state code, fix them, then
  `ALTER TABLE outlets VALIDATE CONSTRAINT ck_outlets_gstin_matches_state`).
- CI: push, then check that the "Required tests really ran" step passes on the GitHub runner (it needs Docker there
  for the broker-restart and promtool tests).
- Your dev `food` database is still on the OLD 0013 (reset first: `alembic/README.md`), then it needs 0014-0017.
- 5a-2 open items:
  - **Confirm with a CA:** the fee slab (5 % with restaurant service; mixed-slab carts), the place-of-supply rule,
    and the 24-month tombstone window (ADR 0019 / 0020).
  - ~~Combo component check at ADD time and in validate~~: done in 5b-1 Part 0.
  - **Watch:** `test_media.py::test_200mb_multipart_upload` failed ONCE (httpx ReadError from SeaweedFS, late in a
    5.5-minute full run); it passed on its own 3/3 and in both final full runs. Not related to pricing; if it
    recurs, look at SeaweedFS connection limits under load.
  - `food_verify` now also has `seed_bulk.py --preset pricing` data and the live test rows; drop it when done
    (command above).
- 5b-1 deploy order: `alembic upgrade head` (0019: new tables only, no lock on existing ones; 0020: one index built
  CONCURRENTLY), then the API; the
  scheduler picks up `checkout.resume_sagas` and the two new retention jobs; load
  `docker/prometheus/alerts/checkout.yml` into the production Prometheus.
- 5b-1 open items:
  - Statement cost of a checkout (32 / 50 with a coupon) is pinned; reducing it (fewer round trips per step) is a
    Phase 12 performance item, after 5b-2's latency benchmark.
  - `food_mig5b` (throwaway migration database) was dropped after the round trip.
- 5b-2 deploy order: `alembic upgrade head` (0021: new tables; CHECK swaps NOT VALID + VALIDATE; one index
  CONCURRENTLY); set `PAYMENT_GATEWAY=disabled` in prod (prod refuses `mock`; ONLINE stays off until Phase 6); deploy
  the API, then the new process `workers.payments_worker` (1+ replicas); reload `docker/prometheus/alerts/checkout.yml`.
- 5b-2 open items:
  - **Until Phase 6:** any `payment_intents.needs_refund` row (alert PaymentLateCaptureNeedsRefund) is refunded BY
    HAND. In dev / test only, since prod has no gateway yet.
  - pay -> placed latency is dominated by the outbox publisher's 0.5 s idle poll (Phase 12: lower it, or
    LISTEN/NOTIFY).
  - `food_mig5b2` (throwaway migration DB) was dropped after the round trip.
  - **Watch:** a sleeping laptop can skew the Docker VM clock enough for SeaweedFS to refuse signed requests
    (`RequestTimeTooSkewed`); re-run once the clocks agree (`docker run --rm alpine date -u` vs `date -u`).
- 7c-2 open items: one unexplained failure in 60 runs of the POS loop (see the 7c-2 checks); counter refunds / credit
  notes, B2B invoices and the invoice PDF are later phases; a forgotten pending UPI QR has no auto-expiry (it blocks the
  close, so it cannot be lost).
- 8a open items: the menu does not yet show sold out from stock (8c); `test_provider_down...breaker` missed its 0.3 s
  limit once under full-suite load (watch it); the 7c-2 unexplained loop failure (1 in 60) did not recur in 8a's runs.
- 8b-1 open items: the cart-concurrency statement timeout and the 200 MB upload ReadError seen once under full-suite
  load (both green alone; watch them); suggestions use the 2x-reorder-level heuristic until 8c's par level; no
  supplier invoices / payables or PO PDF yet (later phases).
- 8b-2 open items: `test_singleton` hit its readiness timeout in all four 8b-2 Linux replays (it passed in 8c-1's); an approval step for large wastage and a driver step for transfers are extension points, not built.
- 8c-1 open items: found stock ignores an emptied newer costed batch (shelf cost only, by design); no RECOUNT step;
  count sheets / schedules / scanning are extension points.
- 8c-2 open items: values still visible with inventory:read (wastage / transfer / count values, the supplier's last
  price on suggestions); the stock read shows no expired_qty yet; a hold outliving its usable stock is cooked from the
  expired batch (metric + alert) until 8c-3 re-checks holds; valuation pages are not a point-in-time snapshot (one
  REPEATABLE READ export in Phase 11); no consumer of BatchesExpiring / LowStockDigest yet (Phase 9/10).
- 8c-3a open items: the overlay is recomputed on every menu read (+1 statement) until 8c-3b's invalidation; the
  tree without products keeps manual-only category flags; no "only N left" badges; holds are not re-checked at the
  use-by midnight (8c-2 decision 1).
- 8c-3b open items: the Redis pool (50, non-blocking) is exhausted under 50 readers (fail-open, counted; more often with
  the cache on): consider a BlockingConnectionPool (Phase 12 load work). An add-to-cart statement timeout was seen once
  under 50 in-process readers (known since 8b-1). A miss computes every tracked variant of the outlet (29.7 ms at 200).
  The manual `run_manually` path (scripts/run_inventory_job.py) has no bumper: the expiry job run by hand relies on the
  TTL (counted `no_bumper`).
- 9b-2 open items: the customer stream goes quiet instead of closing at the end; off-duty riders leave the map at the next
  snapshot; the ETA ignores traffic and the outlet wait; the map's tail latency is one process's send rate.
- Next: **Phase 9c-2** (rider earnings, shortfall deduction, payouts). Not started; waiting for "continue".
