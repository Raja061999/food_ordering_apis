# Food Ordering API

API-only, production-grade backend for a multi-outlet packaged-food ordering and management system
(FastAPI, PostgreSQL + PostGIS, Redis, Kafka, OpenSearch, S3). It doubles as a reference for 15 GoF patterns and
for distributed-systems patterns (outbox, saga, CQRS, retry topics, DLQ).

Spec: [docs/SPEC.md](docs/SPEC.md) · Progress: [docs/PROGRESS.md](docs/PROGRESS.md) ·
Patterns: [docs/PATTERNS.md](docs/PATTERNS.md)

## Quick start

```bash
uv sync                                  # Python 3.12 venv + dependencies
cp .env.example .env                     # dev config (COMPOSE_PROFILES=core by default)
docker compose up -d --wait              # core profile: Postgres+PostGIS, Redis, S3
uv run alembic upgrade head              # extensions (postgis, pg_trgm, pg_stat_statements)
uv run uvicorn app.main:create_app --factory --port 8000 --no-access-log
```

* Customer API docs: http://localhost:8000/api/v1/customer/docs
* Admin API docs: http://localhost:8000/api/v1/admin/docs
* Probes: `/health/live`, `/health/ready`

## Authentication (Phase 2a)

```bash
uv run python scripts/generate_jwt_keys.py --print-pepper   # RS256 key ring per audience -> secrets/jwt (gitignored)
# copy the printed JWT_*_ACTIVE_KID and OTP_PEPPER lines into .env
uv run alembic upgrade head
uv run python scripts/seed_rbac.py                         # permission catalogue + system roles (idempotent)
SUPER_ADMIN_EMAIL=you@example.com SUPER_ADMIN_PASSWORD='a-long-passphrase' uv run python scripts/seed_super_admin.py
# ^ refuses ENV=prod; password only from the environment; grants the SUPER_ADMIN role (the API never can)
```

In dev the `mock` notification provider stores OTP messages in Redis for 10 minutes; read them with
`GET /debug/otp-mailbox?destination=+91...` (dev/test only, rejected in prod). Module docs: `app/modules/auth/README.md`.

Tests that need Postgres are marked `db`. They run against a throwaway database (created, migrated, dropped) and
are skipped when Postgres is down. **CI must run `REQUIRE_DB=1 uv run pytest`**, which turns that skip into a failure.

## Authorization (Phase 2b)

Admin routes declare `@require_permissions("module:action")`. Permissions come from roles (global or per outlet)
and per-user ALLOW/DENY overrides, cached in Redis per admin. See `app/modules/rbac/README.md`. Staff accounts are
created through `POST /api/v1/admin/users`; the new user gets a single-use invite link (48 h) and sets their own
password via `POST /api/v1/admin/auth/accept-invite`. Admins cannot change their own roles, overrides or status.

## Outlets and catalog (Phase 3a)

- Admin: `/api/v1/admin/outlets*` (PostGIS location, open/close, timings, holidays, zone polygons; outlet-scoped),
  `/api/v1/admin/catalog/*` (category tree, products, variants, combos, publish), `/api/v1/admin/outlets/{id}/overrides`.
- Customer (public): `/outlets/nearby`, `/serviceability`, `/outlets/{id}/products` (search, filters, keyset),
  `/outlets/{id}/products/{id-or-slug}`, `/outlets/{id}/menu`. Cached in Redis (`X-Cache: HIT|MISS|BYPASS`).

```bash
uv run python scripts/seed_bulk.py --preset catalog --replace       # 20 outlets, 5k products, 15k variants (dev only)
uv run python scripts/explain_catalog.py [--database food_explain]  # EXPLAIN before/after -> docs/INDEXES.md
```

## Uploads (Phase 3b)

Files up to 200 MB go straight to S3 with presigned multipart URLs (`POST /uploads` -> PUT parts -> `POST
/uploads/{id}/complete`); `POST /uploads/stream` is the server-streamed fallback. Details: ADR 0008.

```bash
uv run python scripts/s3_setup.py        # dev buckets: private (CORS + lifecycle) and public (product images)
uv run python scripts/cleanup_uploads.py # manual run of media.cleanup_uploads (the scheduler runs it every 15 min)
```

**Post-processing (3b-2).** Completing an upload queues `files.uploaded` in the transactional outbox; two workers do
the rest (profiles `core` + `messaging`; add `observability` for Jaeger, `scan` for real ClamAV):
```bash
uv run python -m workers.outbox_publisher   # outbox -> Kafka; metrics on :59101/metrics (outbox_backlog, ...)
uv run python -m workers.media_worker       # hash + scan + thumbnails -> READY/REJECTED; metrics on :59102/metrics
uv run python scripts/reap_processing.py    # manual run of media.reap_processing (scheduled every 5 min)
VIRUS_SCANNER=clamav uv run python -m workers.media_worker   # with `docker compose --profile scan up -d clamav`
```
Uploads are usable (download, product image) only when `READY`. ADR 0009 (outbox), ADR 0012 (public bucket).

**Linux-only tests.** `tests/integration/test_media_memory.py` (streamed upload keeps memory flat) is skipped on
macOS, where the allocator keeps freed memory dirty. Run it the way CI does:
```bash
docker run --rm --network host -e UV_PROJECT_ENVIRONMENT=/tmp/venv -e REQUIRE_DB=1 -v "$PWD":/app:ro -w /app \
  ghcr.io/astral-sh/uv:python3.12-bookworm-slim sh -c 'mkdir /w && tar --exclude=./.venv -cf - . | tar -xf - -C /w \
  && cd /w && uv sync --frozen -q && /tmp/venv/bin/python -m pytest -q -s tests/integration/test_media_memory.py'
```

## Messaging operations (Phase 4a)

```bash
uv run python scripts/kafka_create_topics.py [--fix]   # create + VALIDATE topics (retention, policy); exit 1 if unsafe
uv run python -m workers.media_worker                  # base + .retry.5s/.1m/.10m delay groups, one process
uv run python -m workers.kafka_monitor                 # lag exporter + DLQ ledger; metrics on :59103/metrics
uv run python scripts/dlq_replay.py --topic foodapp.files.uploaded.v1 --actor you@x.io --note "why" --dry-run
```
Consumers declare `ordering = LAST_WRITE_WINS | COMMUTATIVE` and DB consumers extend `IdempotentDbConsumer` (prepare
outside any transaction, apply in one short transaction with the dedupe marker): ADR 0015. Retry delays, pause /
resume, forward-failure handling: ADR 0006. External side effects never run in a consumer transaction (outbox command +
provider idempotency key).

## Scheduler and retention (Phase 4b)

```bash
uv run python -m workers.scheduler                      # run 2+ replicas: one leader, hot standbys; metrics :59104
SCHEDULER_METRICS_PORT=59105 uv run python -m workers.scheduler   # a second replica locally
uv run python scripts/prune.py --all --dry-run          # count what retention would delete (deletes nothing)
uv run python scripts/prune.py --table processed_events # one table, for real (same lock as the scheduled job)
uv run python scripts/prune.py --check-invariant        # broker's REAL record lifetimes vs DEDUPE_RETENTION_DAYS
```
- Leader election: a session advisory lock on a DIRECT Postgres connection (`SCHEDULER_DATABASE_URL`, never through
  PgBouncer in transaction mode), `idle_session_timeout` + heartbeat. Takeover: crash <= 3 s, frozen leader <= 13 s
  (ADR 0016).
- Every run is a `scheduler_runs` row (UNIQUE (job_name, scheduled_for), fenced by the lock epoch): two leaders for a
  moment still run a slot once. Manual scripts take the same per-job lock (exit 2 = skipped: the job is running).
- Jobs: `media.cleanup_uploads` 15 min, `media.reap_processing` 5 min, `coupons.release_expired` 5 min,
  `coupons.verify_counters` daily 03:30 UTC (report-only), `ops.dedupe_invariant` 10 min, `retention.<table>` hourly.
  No cron needed any more.
- Retention: ADR 0017. Never pruned: `audit_logs`, `flag_changes`, `migration_undo_log`, unresolved dead letters,
  unpublished outbox rows. Alert rules: `docker/prometheus/alerts/scheduler-retention.yml` (+ promtool tests).

## Profile, addresses and cart (Phase 5a-1)

Customer surface, `/api/v1/customer` (Swagger: Customer - Profile / Addresses / Cart / Guest cart):
- `GET/PATCH /profile`; phone / email change with an OTP to the NEW contact (`POST /profile/contact-change`, then
  `/confirm`: other sessions revoked); `DELETE /profile` needs the password or a fresh code from
  `POST /profile/reauth-otp` and ERASES identity in the same transaction (scrubbed row, addresses hard-deleted,
  keyed-HMAC tombstones keep coupon limits: ADR 0020).
- Coupons need a login: guests get a fixed 401 `LOGIN_REQUIRED` (no lookup).
- `/addresses` CRUD (max 10, one default, GST state code), `POST /addresses/{id}/default`,
  `GET /addresses/{id}/serviceability`.
- `GET /cart[?address_id=]`, `POST /cart/items`, `PATCH/DELETE /cart/items/{variant_id}` (PATCH sends the cart
  `version`), `DELETE /cart`, `PUT/DELETE /cart/coupon`, `POST /cart/merge` (guest token in the `X-Guest-Cart` header).
- Guests: `POST /guest-cart` returns a token ONCE; send it as `X-Guest-Cart` (never in a URL).
- Responses under `/cart`, `/guest-cart`, `/profile`, `/addresses` are `Cache-Control: no-store` (errors too).

```bash
uv run python scripts/seed_bulk.py --preset customers --customers 100000 --replace   # EXPLAIN volume (after --preset catalog)
uv run python scripts/prune.py --table carts --dry-run                               # expired / merged carts
```

## Priced cart (Phase 5a-2)

Every cart response carries `pricing`, computed from Postgres on that request by a pure engine (`app/pricing/`):
- Per line: unit price, coupon share, GST after discount (CGST + SGST intra-state, IGST inter-state), HSN.
- Packaging and delivery fees: each its own GST line.
- Totals in integer paise (no round-off) and `pricing_hash`, a staleness check only (checkout always recomputes).
- The attached coupon is re-evaluated on every read. It stays attached with `applicable: false` and a masked reason
  when it stops applying.
- `blocking_issues` (MIN_ORDER, UNAVAILABLE_ITEM, OUTLET_CLOSED, NOT_SERVICEABLE, NO_ADDRESS, TAX_CONFIG_MISSING)
  never fail the request; `checkout_ready` is true without any.
- At most 6 queries on every path, whatever the number of lines.

Settings (typed, `.env`; they move to the DB in Phase 11):

| Setting | Default | Meaning |
|---|---|---|
| `TAX_MODE` | `INCLUSIVE` | menu prices contain GST (`EXCLUSIVE`: added on top) |
| `PLACE_OF_SUPPLY_RULE` | `DESTINATION` | address state vs outlet state decides CGST+SGST / IGST (`OUTLET`: always intra-state) |
| `PACKAGING_FEE_PAISE`, `PACKAGING_FEE_RATE_BPS`, `PACKAGING_FEE_SAC` | `1000`, `500`, `996331` | flat packaging fee and its own GST slab / SAC |
| `DELIVERY_FEE_RATE_BPS`, `DELIVERY_FEE_SAC` | `500`, `996331` | GST on the zone's delivery fee |
| `FREE_DELIVERY_THRESHOLD_PAISE`, `FREE_DELIVERY_BASE` | `49900`, `POST_DISCOUNT` | delivery waived at this subtotal (`0` = never) |
| `MIN_ORDER_BASE` | `PRE_DISCOUNT` | which subtotal the zone's minimum order compares |

Design: ADR 0018 (engine: decorated pipeline, builder, hash, query budget), ADR 0019 (GST; confirm the fee slab and
place-of-supply rule with a CA).

```bash
uv run python scripts/seed_bulk.py --preset pricing --replace     # windows, holidays, coupons, 200k redemptions
uv run python scripts/explain_cart_pricing.py                     # EXPLAIN of the 4 loader statements
```

## Checkout and orders (Phase 5b-1)

`POST /api/v1/customer/checkout` places an order from my cart at the price I was shown. It re-prices from Postgres,
checks the `pricing_hash` and the blocking issues, then runs the checkout saga:
reserve stock (a no-op until Phase 8) -> reserve the coupon -> place the order in ONE transaction (order + lines +
status log, cart CHECKED_OUT, COD coupon redeemed, `OrderPlaced` in the outbox).
- **Idempotency-Key header is required.** The same key and body give the same answer and never a second order; the
  same key with another body gives 409. Keys live in Postgres, in the saga's transaction (ADR 0021).
- **One checkout at a time per customer:** a Redis lock (advisory, fail-open). The database alone already allows only
  one order.
- **503 + Retry-After** means the saga stopped mid-way: retry with the SAME key and it resumes. The
  `checkout.resume_sagas` job (every minute) also finishes it, or compensates it after `CHECKOUT_SAGA_DEADLINE_S`.
- **ONLINE (5b-2):** 202 with `payment.pay_url`; the order is placed when the provider reports the capture (outbox ->
  Kafka -> `workers.payments_worker`). The same key returns the 202 while pending, then 201 / the payment failure.
  Declined -> 402 (compensated, intent voided); no outcome by `PAYMENT_TIMEOUT_S` -> the recovery job ASKS the
  provider (captured -> placed; else 409 PAYMENT_TIMED_OUT); provider down -> 503 PAYMENT_GATEWAY_UNAVAILABLE after
  the breaker opens. A capture after a checkout gave up is kept + flagged `needs_refund` and refunded automatically (6a).
  One live checkout per customer. Design: ADR 0022.
- Dev / test only (`PAYMENT_GATEWAY=mock`): the mock provider's page `GET /debug/mock-gateway/intents/{ref}`, pay /
  decline `POST .../{ref}/succeed|fail`, outage `PUT /debug/mock-gateway/control {"down": true, "latency_ms": 400}`.
  Real provider: Razorpay (6a, next section). `WALLET`: 6b.
- `GET /checkout/{saga_id}` returns the saga state; `GET /orders` (keyset pages) and `GET /orders/{id}` return the
  placed-order snapshot.

Design: ADR 0011 (orchestrated saga), ADR 0021 (idempotency), docs/FLAGSHIP_FLOWS.md (sequence, failure table,
numbers).

```bash
H="Authorization: Bearer $TOKEN"
HASH=$(curl -s localhost:8000/api/v1/customer/cart -H "$H" | jq -r .data.pricing.pricing_hash)
curl -s -X POST localhost:8000/api/v1/customer/checkout -H "$H" -H "Idempotency-Key: $(uuidgen)" \
  -H 'Content-Type: application/json' -d "{\"payment_method\": \"COD\", \"pricing_hash\": \"$HASH\"}"
# 201 {"data": {"saga_id": "...", "state": "COMPLETED", "order": {"id": "...", "status": "PENDING",
#                "payment_method": "COD", "payable_paise": 24900}}}
# same key again        -> the same 201, byte for byte
# price changed         -> 409 PRICE_CHANGED, data.pricing = the new price (nothing written; the key is reusable)
# not checkout-ready    -> 422 CHECKOUT_BLOCKED, errors = [MIN_ORDER shortfall_paise=5100, ...]
curl -s localhost:8000/api/v1/customer/orders -H "$H"
uv run python scripts/seed_bulk.py --preset orders --replace   # 300k orders for EXPLAIN (after customers)
uv run python scripts/explain_orders.py                        # EXPLAIN of the order / checkout statements
uv run python -m workers.payments_worker                       # 5b-2: applies payment outcomes (checkout-payments)
uv run python scripts/bench_checkout.py --customers 200 --concurrency 20 --method ONLINE --pay   # docs/PERFORMANCE.md
```

| Setting | Default | Meaning |
|---|---|---|
| `CHECKOUT_LOCK_TTL_MS` | `30000` | Redis checkout lock lifetime (auto-extended while held) |
| `CHECKOUT_STEP_STUCK_S` | `30` | a live saga untouched this long is resumed by the recovery job |
| `CHECKOUT_SAGA_DEADLINE_S` | `600` | a saga not placed by then is compensated |
| `CHECKOUT_LOCK_TIMEOUT_MS` | `2000` | lock_timeout of each saga step |
| `IDEMPOTENCY_KEY_TTL_HOURS` | `24` | answered keys are replayed this long, then pruned |
| `CHECKOUT_SAGA_RETENTION_DAYS` | `30` | terminal sagas are pruned after this |
| `PAYMENT_GATEWAY` | `mock` (dev/test), `razorpay`, `disabled` | the PaymentGateway adapter (must belong to `INFRA_FAMILY`) |
| `PAYMENT_TIMEOUT_S` | `600` | an ONLINE checkout waits this long for the payment, then is reconciled |
| `PAYMENT_GATEWAY_TIMEOUT_S` / `PAYMENT_BREAKER_FAILURES` / `PAYMENT_BREAKER_RESET_S` | `3` / `3` / `30` | per-call timeout; the breaker |
| `MOCK_GATEWAY_PAY_URL` / `MOCK_GATEWAY_POOL_SIZE` | `http://localhost:8000/debug/mock-gateway/intents` / `5` | the mock's page; its OWN DB pool |

## Modify and cancel an order (Phase 5c)

While an order is **PENDING** the customer can change it (lines and/or delivery address) for `ORDER_MODIFY_WINDOW_S`
after it became PENDING, at most `ORDER_MAX_MODIFICATIONS` times, and cancel it at any time while PENDING.
- **Preview first:** `POST /orders/{id}/modify-preview` takes the FULL desired order (`lines` replace the current
  ones, `address_id`, `expected_order_version`). It writes nothing, needs no key and is rate-limited. It returns the
  new breakdown, its `pricing_hash`, the refund owed back, the coupon outcome and every reason a modify would be
  refused.
- **Modify:** `POST /orders/{id}/modify` with the same body plus `expected_pricing_hash`. An **Idempotency-Key is
  required** (also on cancel). The same key + body replays the answer; the same key on another body, operation or
  order -> 409.
- **Price lock (ADR 0024):**
  - a line you keep (same variant, same quantity) keeps its sold price; new or changed lines use today's price;
  - the order's rounding rule is kept;
  - the delivery fee stays while the address is in the same zone;
  - the coupon is re-checked against the new cart only (it may have expired since: your use still counts). When it
    no longer applies you get both prices and resend with `drop_coupon=true`.
- **Paid ONLINE orders** can only stay the same price or get cheaper (409 ORDER_TOTAL_INCREASE: cancel and reorder).
  `refund_due_paise` is derived from what was paid; the `payments.refunds` job refunds it (6a).
- **Cancel:** `POST /orders/{id}/cancel {"reason": "CUSTOMER_CHANGED_MIND"}`. It releases the coupon use and stock,
  writes the status history and owes back everything paid.
- **History:**
  - `GET /orders/{id}/revisions` lists the order as it was before each change;
  - `/revisions/{n}` returns one with the computed diff (ADR 0025);
  - `GET /orders/{id}` shows `version` and `modifiable_until`.

```bash
O=localhost:8000/api/v1/customer/orders/$ORDER
BODY='{"lines": [{"variant_id": "'$BIRYANI'", "qty": 1}, {"variant_id": "'$COLA'", "qty": 2}],
       "address_id": "'$ADDR'", "expected_order_version": 1}'
HASH=$(curl -s -X POST $O/modify-preview -H "$H" -H 'Content-Type: application/json' -d "$BODY" | jq -r .data.pricing_hash)
curl -s -X POST $O/modify -H "$H" -H "Idempotency-Key: $(uuidgen)" -H 'Content-Type: application/json' \
  -d "$(echo "$BODY" | jq --arg h "$HASH" '. + {expected_pricing_hash: $h}')"     # 200 {changed, revision_no: 1, order}
curl -s $O/revisions/1 -H "$H"                                                   # before / after / diff
curl -s -X POST $O/cancel -H "$H" -H "Idempotency-Key: $(uuidgen)" -H 'Content-Type: application/json' \
  -d '{"reason": "CUSTOMER_CHANGED_MIND"}'
uv run python scripts/verify_orders.py                       # every order invariant (report-only, exit 1 on a problem)
```

| Setting | Default | Meaning |
|---|---|---|
| `ORDER_MODIFY_WINDOW_S` | `300` | modify allowed this long after the order became PENDING (DB clock) |
| `ORDER_MAX_MODIFICATIONS` | `5` | modifications per order |
| `ORDER_LOCK_TIMEOUT_MS` | `2000` | wait for the order row; then 503 ORDER_BUSY (retry with the same key) |
| `COD_MAX_ORDER_PAISE` | `1000000` | largest COD payable, at checkout and after a modify |
| `RATE_LIMIT_PREVIEW` | `30` | modify-previews per window, per IP and per user |

## Payments: Razorpay, webhooks, refunds (Phase 6a)

- **One family of adapters** (`INFRA_FAMILY`, Abstract Factory, ADR 0026): `local` (dev / test: the mock gateway,
  or Razorpay with TEST keys `rzp_test_...` = its sandbox, the dev mailbox, SeaweedFS) or `cloud` (prod: Razorpay,
  real senders, S3). Unset = cloud in prod. A gateway outside its family, or live keys locally, refuse to start.
- **Razorpay:** ONLINE checkout creates a Razorpay order (`pay_url` = `RAZORPAY_CHECKOUT_URL?order_id=...`, the
  page that opens Razorpay Checkout). The payment reaches us three ways, all through the same path as the mock:
  - the signed webhook `POST /webhooks/payments/razorpay` (HMAC of the raw body; 2 secrets during a rotation;
    event ids stored once; events older than 48 h refused);
  - the Checkout callback `POST /api/v1/customer/payments/razorpay/verify` (signature checked AND the provider
    asked);
  - an operator: `POST /api/v1/admin/payments/{intent_id}/verify` (`payment:verify`, audited).
- **Refunds** (ADR 0027): every minute `payments.refunds` turns what orders owe (`refund_due_paise`, 5c) and late
  captures into refunds, exactly once at the provider (the refund key is its idempotency key). A cancelled order
  whose money is all back becomes REFUNDED. Failures are retried on a new row, then blocked + paged after 3.
  `GET /api/v1/admin/payments/refunds?status=FAILED` (`payment:read`).

```bash
# dev against Razorpay's sandbox (test keys only in the local family)
PAYMENT_GATEWAY=razorpay RAZORPAY_KEY_ID=rzp_test_xxx RAZORPAY_KEY_SECRET=... \
RAZORPAY_WEBHOOK_SECRETS='["whsec_new"]' uv run uvicorn app.main:create_app --factory --port 8000
uv run python -m workers.scheduler            # runs payments.refunds every minute (with the other jobs)
```

| Setting | Default | Meaning |
|---|---|---|
| `INFRA_FAMILY` | unset (cloud in prod, else local) | the adapter family InfraFactory builds |
| `RAZORPAY_KEY_ID` / `RAZORPAY_KEY_SECRET` | none | API credentials (local family: `rzp_test_` keys only) |
| `RAZORPAY_WEBHOOK_SECRETS` | none | JSON list of 1-2 webhook secrets, current first (rotation) |
| `RAZORPAY_API_BASE` / `RAZORPAY_CHECKOUT_URL` | `https://api.razorpay.com/v1` / `http://localhost:8000/pay` | API base; our Checkout page |
| `WEBHOOK_MAX_AGE_S` / `WEBHOOK_EVENT_RETENTION_DAYS` | `172800` / `14` | replay window; how long seen event ids are kept (must outlive the window) |
| `REFUND_BATCH_SIZE` / `REFUND_CLAIM_TIMEOUT_S` | `100` / `300` | refunds per job run; a PROCESSING refund untouched this long is re-issued / polled |
| `RATE_LIMIT_WEBHOOK` | `1200` | webhook requests per window per IP |

## Wallet (Phase 6b)

An immutable double-entry ledger (ADR 0028). Payments stay on the mock simulation.
- **Balance and history:** `GET /api/v1/customer/wallet` shows the balance and every movement: top-ups, order
  payments and their reversals, refunds, staff adjustments.
- **Top up:** `POST /api/v1/customer/wallet/topups {"amount_paise": 50000}` with an Idempotency-Key answers 202 with
  `payment.pay_url`. The capture is credited once. Money that arrives late is credited anyway.
- **Pay with it:**
  - `payment_method=WALLET` pays everything from the wallet (409 INSUFFICIENT_WALLET_BALANCE otherwise);
  - `use_wallet=true` uses the wallet first and the rest by COD / ONLINE;
  - the COD cap counts the cash part only.
- **Refunds:** they go back to the card first and the rest to the wallet. `{"refund_to_wallet": true}` on cancel
  sends everything to the wallet.
- **Staff adjustments** (two people): `POST /api/v1/admin/wallets/{customer_id}/adjustments` (`wallet:adjust_request`),
  then `POST /api/v1/admin/wallets/adjustments/{id}/approve|reject` (`wallet:adjust_approve`, not the requester).
- **The database enforces the rules:** entries are append-only and balanced, and a balance never goes below 0.
  `scripts/verify_wallet.py` and the daily `wallet.verify_ledger` job check the books.

| Setting | Default | Meaning |
|---|---|---|
| `WALLET_MAX_BALANCE_PAISE` | `1000000` | a top-up / credit may not take a wallet above this |
| `WALLET_TOPUP_MIN_PAISE` / `WALLET_TOPUP_MAX_PAISE` | `10000` / `500000` | top-up bounds |
| `WALLET_ADJUSTMENT_MAX_PAISE` | `500000` | largest single staff credit / debit |
| `WALLET_LOCK_TIMEOUT_MS` | `2000` | wait for a wallet row; then 503 WALLET_BUSY |

## Outlet orders and the kitchen (Phase 7a)

The outlet accepts or rejects; the kitchen cooks from tickets (KOTs); the order follows its tickets (ADR 0029).
Every route is outlet-scoped (`/api/v1/admin/outlets/{outlet_id}/...`) and every write is audited.
- **Queue:** `GET .../orders?status=PENDING` (oldest first, with `accept_by`), `GET .../orders/{id}`.
- **Accept / reject:** `POST .../orders/{id}/accept`, `POST .../orders/{id}/reject {"reason": "OUTLET_BUSY"}`.
  - After accept the customer can no longer modify or cancel.
  - Reject gives back the stock and the coupon use; the refund job pays back everything paid.
  - Nobody accepts within `ORDER_ACCEPT_TIMEOUT_S` -> the `orders.auto_reject` job rejects it (`ACCEPT_TIMEOUT`).
- **Hand moves:** `POST .../orders/{id}/status {"to": "PREPARING|READY|DELIVERED"}`. Normally the kitchen moves the
  order itself; DELIVERED is the counter / own-fleet handover until riders (Phase 9).
- **Staff cancel** of an accepted order: `POST .../orders/{id}/cancel {"reason": "ITEM_OUT_OF_STOCK"}` voids its open
  tickets.
- **Tickets:** the kitchen worker creates one KOT per station when an order is accepted. Routing is the product's
  station, else its category's, else MAIN. KOTs are numbered 1, 2, 3 ... per outlet per day, with no gaps.
  - `GET .../kitchen/kots` is the queue (priority, then age);
  - `POST .../kitchen/kots/claim` gives a chef the next ticket of their stations (never the same one to two chefs);
  - `POST .../kots/{id}/start|done|void|reprint`; `PUT .../kots/{id}/priority {"priority": 2}`.
- **Chefs:** `POST .../kitchen/chefs {"admin_user_id", "skills": ["TANDOOR"], "on_shift": true}`.
  - New tickets are auto-assigned (`least_load` or `skill_match`);
  - `POST .../kots/{id}/assign {"chef_id"}` / `revoke` are undoable commands:
    `POST .../kitchen/commands/{id}/undo`, history at `GET .../kitchen/commands`.
- **Stations / routing:** `POST .../kitchen/stations {"code": "TANDOOR", "name": "Tandoor"}`;
  `PUT /api/v1/admin/kitchen/routing/categories/{id}` or `.../products/{id}` with `{"station_code": "TANDOOR"}`.

```bash
uv run python -m workers.kitchen_worker      # 7a: OrderConfirmed -> KOTs (group kitchen-kot, metrics :59106)
uv run python scripts/auto_reject_orders.py  # run the auto-reject job now (scheduled every minute)
```

| Setting | Default | Meaning |
|---|---|---|
| `ORDER_ACCEPT_TIMEOUT_S` | `600` | a PENDING order nobody accepted this long is auto-rejected (keep it > `ORDER_MODIFY_WINDOW_S`) |
| `ORDER_AUTO_REJECT_BATCH` | `100` | orders rejected per job run |
| `KITCHEN_AUTO_ASSIGN` | `true` | give a new KOT to a chef at once (false: chefs claim) |
| `KITCHEN_ASSIGN_STRATEGY` | `least_load` | `least_load` / `skill_match` |
| `KITCHEN_QUEUE_LIMIT` | `200` | tickets per queue read |

## Live screens, capacity, sold out (Phase 7b)

Live updates over WebSocket, fanned out across API processes through Redis pub/sub (ADR 0030). Redis only carries
live frames; Postgres + Kafka stay the truth, and every screen gets snapshots.
- **Kitchen display:** `WS /api/v1/admin/outlets/{outlet_id}/kitchen/stream[?station=TANDOOR]` (`kot:read` there).
- **Customer order status:** `WS /api/v1/customer/orders/{order_id}/stream` (own orders only).
- **Protocol:**
  - send `{"type": "auth", "token": "<access token>"}` first (within 5 s; never put the token in the URL);
  - then `snapshot`, `event` (with `version`), `ping`, `degraded` frames;
  - close codes in `app/common/static_data/live.py`: reconnect on 1012 / 1013 / 4001, not on 44xx.
- **Station capacity:** `POST/PATCH .../kitchen/stations {"capacity": 2}`. A start beyond it -> 409
  STATION_AT_CAPACITY (kitchen managers may). `GET .../kitchen/load` shows capacity / queued / cooking.
- **Sold out:** `PUT .../kitchen/availability/{variant_id} {"available": false}` (`kitchen:manage`). It uses the same
  per-outlet availability as the menu, and the answer lists the PENDING orders that contain the dish.
- **Auto-reject cutoff:** set `ORDER_AUTO_REJECT_NOT_BEFORE` to the go-live time so older PENDING orders stay with
  staff.

```bash
uv run python -m workers.live_relay          # 7b: kot / order events -> Redis pub/sub (group live-relay, :59107)
uv run python -m workers.billing_worker      # 7c-2: online order DELIVERED -> GST invoice (group invoicing, :59108)
uv run python -m workers.inventory_worker    # 8a: cooking started -> stock hold consumed FEFO / FIFO (group inventory-deduct, :59109)
```

| Setting | Default | Meaning |
|---|---|---|
| `LIVE_ENABLED` | `true` | accept live WebSockets in this API process |
| `LIVE_AUTH_TIMEOUT_S` / `LIVE_REAUTH_S` | `5` / `60` | time to send the auth frame / token re-check interval |
| `LIVE_RESYNC_S` / `LIVE_DEGRADED_RESYNC_S` | `60` / `5` | snapshot interval normally / while Redis is down |
| `LIVE_PING_S` | `20` | heartbeat (keep load-balancer idle timeouts above it) |
| `LIVE_SEND_BUFFER` | `100` | frames queued per socket; overflow -> 1013 |
| `LIVE_MAX_CONNECTIONS` / `LIVE_MAX_PER_SUBJECT` | `2000` / `5` | sockets per process / per user per process |
| `ORDER_AUTO_REJECT_NOT_BEFORE` | unset | the auto-reject job ignores orders PENDING since before it |

## POS: shifts, bills, send to kitchen (Phase 7c-1)

Counter sales (ADR 0031). Routes under `/api/v1/admin/outlets/{outlet_id}/pos`, outlet-scoped, every write audited.
- **Shift:** `POST /shifts {"opening_float_paise": 200000}` (one open shift per cashier per outlet), `GET
  /shifts/current` (expected drawer cash), `POST /shifts/{id}/cash {"kind": "CASH_OUT", "amount_paise", "reason"}`.
- **Bill:** `POST /bills {"fulfilment": "TAKEAWAY" | "DINE_IN", "table_no", "customer_name"}`, `GET /bills`
  (open + held), `GET /bills/{id}` (priced with the same engine as online orders; no delivery fee; packaging only for
  takeaway).
- **Commands** (all undoable except void, all take an optional `expected_version`):
  - `POST /bills/{id}/items {"variant_id", "qty"}`, `PATCH|DELETE /bills/{id}/items/{line_no}`;
  - `PUT /bills/{id}/discount {"percent_bps": 1000}` (`pos:discount`, at most `POS_MAX_DISCOUNT_BPS`);
  - `POST /bills/{id}/hold|resume`, `POST /bills/{id}/void {"reason"}` (`pos:void`);
  - `POST /bills/{id}/undo` (the last change; repeat to go back), `GET /bills/{id}/commands`.
- **Send to the kitchen:** `POST /bills/{id}/send`. The bill becomes a POS order (CONFIRMED at once) and the kitchen
  worker creates its tickets. Then payment (below).

| Setting | Default | Meaning |
|---|---|---|
| `POS_MAX_DISCOUNT_BPS` | `2000` | largest bill discount (basis points: 2000 = 20 %) |
| `POS_MAX_BILL_LINES` / `POS_MAX_QTY` | `100` / `99` | lines per bill / quantity per line |
| `POS_MAX_FLOAT_PAISE` | `5000000` | largest opening float / cash movement |

## Expiry, par level, the morning digest, valuation (Phase 8c-2)

ADR 0037.
- **Expired stock is not usable** (one SQL definition, outlet-local, use-by inclusive): never held, cooked or
  transferred while usable stock exists.
- **Par level:** `PUT /api/v1/admin/outlets/{id}/inventory/stock/{item_id}/reorder-level {"reorder_level",
  "par_level"?, "expected_version"?}` (`par_level` >= reorder level, 422 PAR_BELOW_REORDER; omitted = kept, null =
  cleared). An item's own expiry window: `PATCH /api/v1/admin/inventory/items/{id} {"expiry_warn_days"}`.
- **Suggestions** top up to the par (`target_source: PAR`) or 2 x the reorder level (`HEURISTIC`); covered items
  are not listed.
- **Jobs:** `inventory.expiry_watch` (hourly, `BatchesExpiring` once per batch per stage, alert-only),
  `inventory.low_stock_digest` (hourly, one `LowStockDigest` per outlet-local day from 08:00), `inventory.verify`
  (daily; also `uv run python scripts/verify_inventory.py`).
- **Valuation** (`inventory:valuation_read`; batch costs on the stock read need it too): `GET
  /api/v1/admin/outlets/{id}/inventory/valuation[?after&limit]` (per item, usable vs expired value, totals over every
  item), `GET /api/v1/admin/inventory/valuation[?after&limit]` (per-outlet totals for the caller's outlets).

## Stock counts (Phase 8c-1)

ADR 0036. Under `/api/v1/admin/outlets/{id}/inventory/counts` (`inventory:adjust` to write, `inventory:read` to read);
every write audited.
- `POST "" {"item_ids"?, "note"?}` (omit `item_ids` for a full count; one open count per outlet), `PUT /{id}/lines
  {"lines": [{item_id, counted_qty}]}` (blind while OPEN: the system quantity is hidden), `POST /{id}/submit
  {"version"}`, `POST /{id}/post {"version"}`, `POST /{id}/cancel {"version", "reason"}`; `GET ""[?status]`, `GET
  /{id}`.
- Posting applies counted - system-when-counted to today's stock (nothing is frozen while counting): losses at batch
  cost, found stock at the newest shelf cost. Above `INVENTORY_COUNT_REVIEW_PAISE` (Rs 2,000) or with an unknown cost,
  the poster must not have opened, counted or submitted the count (403 COUNT_SELF_APPROVAL).
- **Event:** `StockCounted`.

## Wastage and transfers between outlets (Phase 8b-2)

ADR 0035. Under `/api/v1/admin/outlets/{id}/inventory`; every write audited.
- **Wastage:** `POST /stock/{item_id}/wastage {"qty", "reason", "note"?, "batch_id"?}` (`inventory:wastage`; EXPIRED /
  SPOILED / DAMAGED / OVERCOOKED / OTHER), valued at batch cost, never below what orders hold. `GET /wastage
  [?reason&since&before]`: entries + value per reason.
- **Transfers** (`inventory:transfer`): `POST /transfers {"to_outlet_id", "lines": [{item_id, qty}]}` with an
  **`Idempotency-Key`** (at the source); `POST /transfers/{id}/receive {"version", "lines"?: [{item_id,
  qty_received}]}` (at the destination; list only short items: the shortfall is the source's TRANSIT_LOSS); `POST
  /transfers/{id}/cancel {"version", "reason"}` (at the source, while IN_TRANSIT). `GET /transfers[?direction=in|out]`,
  `GET /transfers/{id}` (lines + the source batches they came from).
- **Events:** `WastageRecorded`, `TransferDispatched` / `TransferReceived` / `TransferCancelled`.

## Purchasing: suppliers, purchase orders, goods received (Phase 8b-1)

ADR 0034. Prices are per PACK (a pack = a whole number of the item's base unit); every write is audited.
- **Head office** (`/api/v1/admin/inventory/suppliers`, `supplier:manage` held globally to write; `inventory:read` at
  any outlet to read): `POST|GET ""`, `GET|PATCH /{id}` (GSTIN, contact, payment terms, active), `PUT|DELETE
  /{id}/items/{item_id} {"pack_size", "last_price_paise"?, "is_preferred"}` (one preferred supplier per item).
- **An outlet's purchase orders** (`/api/v1/admin/outlets/{id}/purchase-orders`):
  - `POST ""` (a DRAFT: `supplier_id`, `lines: [{item_id, packs, pack_size, price_per_pack_paise}]`), `PATCH /{po}`
    (DRAFT only), `POST /{po}/submit` (`purchase:manage`);
  - `POST /{po}/approve | /reject {"version", "note"}` (`purchase:approve`; **never the creator or submitter**: 403
    PURCHASE_SELF_APPROVAL);
  - `POST /{po}/cancel` (before any goods) / `/close` (a short delivery accepted as final), `GET ""` / `GET /{po}`.
- **Goods received:** `POST /{po}/receipts` with an **`Idempotency-Key` header** and `lines: [{po_line_id, packs,
  price_per_pack_paise?, expires_on?, supplier_batch_code?}]`. Each line becomes a costed, dated batch (FEFO items need
  `expires_on`; expired goods and more than outstanding are refused). The same key + body answers `replayed: true`.
- **Reorder suggestions:** `GET /api/v1/admin/outlets/{id}/inventory/reorder-suggestions`: items below their reorder
  level, what is on order, the preferred supplier, the packs to top up to the par level (8c-2) or twice the level.
- **Events:** `GoodsReceived` on `foodapp.inventory.events.v1`.

## Inventory: ingredients, recipes, holds, FEFO (Phase 8a)

ADR 0033. Stock is tracked per outlet in ingredients (whole g / ml / pcs).
- **Head office** (`/api/v1/admin/inventory`, `recipe:manage` held globally to write): `POST|GET /items`, `PATCH
  /items/{id}` (name, FEFO / FIFO rule, active; the unit never changes), `GET|PUT /recipes/{variant_id}` (base units
  per ONE unit sold; `lines: []` = untracked). A dish without a recipe is not tracked; a combo uses its components'.
- **An outlet** (`/api/v1/admin/outlets/{id}/inventory`): `GET /stock` (on hand, held, available, low), `GET
  /stock/{item_id}` (+ open batches in FEFO order), `GET /stock/{item_id}/ledger`, `POST /stock/{item_id}/adjustments
  {"delta", "reason", "expires_on"?}` (`inventory:adjust`), `PUT /stock/{item_id}/reorder-level`.
- **Orders:** checkout and counter send HOLD the ingredients (not enough -> 409 OUT_OF_STOCK); when the order reaches
  PREPARING, `workers.inventory_worker` takes them from the batches; a cancel before cooking gives them back.
- **Events:** `StockLow` on `foodapp.inventory.events.v1`, once per crossing below the reorder level.

## POS payment, GST invoices, shift close (Phase 7c-2)

ADR 0032. Same prefix, outlet-scoped, audited.
- **Pay a sent bill** (split: repeat): `POST /bills/{id}/payments {"method", "client_key", "amount_paise"?}`
  (omitted amount = everything due; the same `client_key` again = the same payment):
  - `CASH` + `tendered_paise` (change only on the payment that settles the bill);
  - `CARD` + `reference` (the terminal's approval code; never a card number);
  - `UPI`: answers PENDING with `pay_url` (the QR, mock gateway); then `POST /bills/{id}/payments/{pid}/check` or
    `/cancel`;
  - `WALLET`: first `POST /bills/{id}/payments/wallet-code {"phone", "amount_paise"}` (the customer gets a code for
    exactly that amount), then pay with `phone`, `amount_paise`, `code`.
  - `GET /bills/{id}/payments`: total, captured, pending, due, change, tenders, invoice number.
  - Fully paid -> the bill PAID, the order CAPTURED (method or SPLIT), the GST invoice issued. A bill with any payment
    cannot be voided.
- **Close the drawer:** `POST /shifts/{id}/close {"counted_cash_paise", "variance_reason"?}` (no open / unpaid bill,
  no pending QR; someone else's shift needs `pos:shift_manage`). `GET /shifts` (history), `GET /shifts/{id}/report`
  (X while open, the frozen Z after close; `pos:z_report`).
- **Invoices:** `GET /api/v1/admin/outlets/{id}/invoices?financial_year=2026-27` (+ `before_seq`), `GET
  .../invoices/{invoice_id}` (`order:read`); customers `GET /api/v1/customer/orders/{id}/invoice`. Numbers
  `SERIES/2627/000123`, gap-free per outlet per financial year (April - March, outlet time zone); the outlet's
  `invoice_series` (1-4 characters starting with a letter, or 4 assigned digits) is set at create / PATCH until the
  first invoice. Online orders are invoiced at DELIVERED by `workers.billing_worker`.

| Setting | Default | Meaning |
|---|---|---|
| `POS_MAX_TENDER_PAISE` | `5000000` | largest single counter payment / cash tendered |
| `POS_VARIANCE_REASON_PAISE` | `10000` | a close off by more than this needs a reason |
| `BILLING_WORKER_METRICS_PORT` | `59108` | /metrics of the billing worker |

## Coupons (Phase 3c-1)

Percent (integer basis points: `2000` = 20 %), flat, free-delivery and BOGO coupons, scoped to categories / products /
variants, optionally targeted to an allowlist, stackable by priority. Money is integer paise everywhere; floats are
rejected. Design and race-safety: ADR 0013.

* Admin: `/api/v1/admin/coupons` (CRUD, activate / deactivate, scopes, allowlist, `/report`), permissions
  `coupon:create|read|update|delete`, outlet-scoped (global coupons need a global grant).
* Customer: `GET /outlets/{id}/coupons` (public, cached), `GET /coupons/mine`, `POST /coupons/validate` (the server
  prices the cart; every outcome is 200 with the same shape; failed code attempts are throttled).
* Reserve / redeem / release (`CouponRedemptionService`) are called by the Phase 5 checkout.

```bash
uv run python scripts/release_expired_coupons.py   # manual run of coupons.release_expired (scheduled every 5 min)
uv run python scripts/verify_coupon_counters.py    # recount usage counters; exit 1 on drift, --fix to repair
uv run pytest -s tests/integration/test_coupon_concurrency.py   # 50 buyers vs limit 10, per-user limit, expiry, ...
uv run pytest -s -m nightly                        # statistical timing checks (not run by ci.yml)
```
After `alembic upgrade head`, run `scripts/seed_rbac.py` (sync + permission-cache bump). As a backstop, each API process
bumps the cache at startup when the permission catalogue or the schema revision changed (Redis-locked).

**Edited migration 0013 (3c-2).** Databases migrated with the earlier 0013 must be reset: see
`alembic/README.md` -> "Dev-DB reset".

## Feature flags (Phase 3c-2)

Boolean flags with a percentage rollout (canary, simple A/B), allow / deny / audience / outlet rules and a kill
switch. Every flag is defined in `app/common/static_data/feature_flags.py` (registry: key, safe default, owner,
subject, client visibility, public alias); state is in Postgres. Design and measurements: ADR 0014.

* Evaluation is in-process (0 queries, 0 Redis calls): `flag_service(container).evaluate(FlagKey.X, FlagContext(...))`
  in the API, in workers (same snapshot via `workers/runner.py`) and in scripts (`await FlagService.load_once(...)`).
* Admin: `/api/v1/admin/feature-flags` (list, detail + history, `explain`, create, PATCH, `/kill`, `/unkill`, `/revert`).
  `feature_flag:kill` can only turn a kill switch ON (version optional in an emergency); unkill, rollout and rules need
  `feature_flag:update`. ADMIN has read + kill by default.
* Customer: `GET /api/v1/customer/feature-flags` returns `{public_alias: bool}` for client-visible flags (login optional,
  otherwise send a stable `X-Device-Id`). **Aliases are an API contract**: renaming one is a breaking change.
* Freshness: the writing process applies a change at once; others within milliseconds via pub/sub, within
  `FLAG_POLL_INTERVAL_S` (2 s) if a nudge is lost, within `FLAG_RESYNC_S` (60 s) while Redis is down. Redis or Postgres
  down: the last-known-good snapshot is served (`feature_flag_snapshot_age_seconds`).
* Evaluate a flag ONCE per business decision and record the outcome when it must stay stable (`coupon.rounding_v2`
  is evaluated at validate; reserve reuses the recorded strategy).

## Metrics

`GET /metrics` (root app, not in Swagger): `http_requests_total`, `http_request_duration_seconds`,
`db_query_duration_seconds`, `revocation_mirror_failures_total`, `permission_cache_invalidation_failures_total`,
`cache_requests_total{cache,op,result}`, `catalog_cache_invalidation_failures_total`.
Open in dev; prod requires `METRICS_TOKEN` (bearer) or `METRICS_ALLOWED_IPS` (CIDRs) or startup fails. Multi-worker
Gunicorn: set `PROMETHEUS_MULTIPROC_DIR` (see `app/core/metrics.py`).

## Docker Compose profiles

The stack is split so a laptop runs only what the current phase needs. Select profiles with
`COMPOSE_PROFILES` in `.env` or `--profile` flags; services without the selected profile do not start.

| Profile | Services | RAM measured idle (2026-10-01) | Plan for under load | Needed from |
|---|---|---|---|---|
| `core` | Postgres 15 + PostGIS 3.6, Redis 7, SeaweedFS (S3) | **~260 MiB** (pg 69, redis 10, s3 182) | ~0.6 GB | always |
| `messaging` | Kafka 3.9 (KRaft, 512 MB heap), Kafka UI | **~890 MiB** (kafka 532, ui 357) | ~1.0 GB | Phase 4 (outbox, consumers) |
| `search` | OpenSearch 2.19 (512 MB heap) | **~865 MiB** | ~1.2 GB | Phase 11 (search) |
| `observability` | Jaeger 2, Prometheus 3, Grafana 13 | **~200 MiB** (grafana 138, prom 44, jaeger 21) | ~0.5 GB | whenever you want traces |

Measured with `docker stats` on Apple Silicon (Docker VM: 7.75 GB). Jaeger keeps traces in memory and grows
with use; restart it to reset.

```bash
docker compose --profile core --profile messaging up -d --wait     # e.g. Phase 4 work
docker compose --profile observability up -d --wait                # add tracing on demand
docker compose --profile messaging stop                            # free RAM again
docker compose --profile core --profile messaging --profile search --profile observability ps
```

### Ports (host)

| Service | URL / port |
|---|---|
| Postgres | `localhost:55432` (owner `food/food`, app role `food_app/food_app`) |
| Redis | `localhost:56379` |
| S3 (SeaweedFS) | `http://localhost:58333` (dev keys in `docker/seaweedfs/s3.json`) |
| Kafka | `localhost:59092` · Kafka UI http://localhost:58080 |
| OpenSearch | http://localhost:59200 |
| Jaeger UI | http://localhost:56686 · OTLP HTTP `localhost:54318`, gRPC `localhost:54317` |
| Prometheus | http://localhost:59090 |
| Grafana | http://localhost:53000 (anonymous admin, dev only) |

### Local substitutes (ADR 0004)

* **PostGIS**: `docker/postgres/Dockerfile` builds `postgres:15-bookworm` + PGDG `postgresql-15-postgis-3`,
  because the official `postgis/postgis` image is amd64-only (emulated, slow on Apple Silicon).
* **S3**: SeaweedFS replaces MinIO, which no longer publishes community images. Only the `StorageProvider`
  adapter talks to it, so AWS S3 in production is a config change.

## Common commands

```bash
uv run ruff check . && uv run ruff format --check . && uv run mypy && uv run pytest   # all checks
uv run pytest -m infra                    # tests against running compose services (skipped if down)
uv run alembic upgrade head | downgrade -1 | revision --autogenerate -m "..."
uv run python scripts/kafka_create_topics.py                     # idempotent, 55 topics
uv run python -m workers.demo_consumer                           # demo Kafka consumer
uv run python scripts/kafka_demo_produce.py --mode ok|transient|permanent|poison
uv run python scripts/seed_bulk.py --scale 0.01 --dry-run        # bulk-data plan
uv run python examples/patterns/01_singleton.py                  # pattern demos 01-03
```

Set `OTEL_ENABLED=true` (and start the `observability` profile) to export traces to Jaeger.

### Test environment checks
* **Restart Docker Desktop after the laptop sleeps.** Its VM clock drifts, and then SeaweedFS refuses signed
  requests (`RequestTimeTooSkewed`) and DB-clock deadlines disagree with the tests. With `REQUIRE_DB=1` the session
  stops before any test if Postgres or S3 is more than 60 s off the host. Run the check by hand with
  `uv run python scripts/clock_skew.py --docker`. A failed test-bucket cleanup is a `BucketCleanupWarning` naming the
  bucket, never a teardown ERROR.
* **Replay CI locally:** `uv run python scripts/ci_replay.py` runs ci.yml's exact selection
  (`-m "not nightly and not scan"`, 880 tests at the end of 5c) in the Linux CI image, followed by the required-tests guard. The Mac
  run collects the same tests (902 at the end of 5c). The extra 21 `scan` tests (real ClamAV) run in clamav.yml, and the one `nightly`
  timing test in nightly.yml.

## Layout

```
app/
  main.py                 root app + lifespan; mounts customer_app and admin_app
  api/                    surfaces (customer_app, admin_app), health, dev-only debug routes
  core/                   config, container (singletons), db + profiler, redis, uow, locks, tracing,
                          logging, exceptions, middleware/ (one file per SPEC 2.2 middleware)
  messaging/              envelope, topics, producer, BaseKafkaConsumer, retry policy, DLQ
  common/static_data/     enums and catalogues (one concern per file, no magic strings)
  common/base/            Base + mixins, BaseRepository[T], BaseService
  db_models.py            model registry for Alembic
workers/                  one entrypoint per consumer group (demo_consumer for now)
scripts/                  kafka_create_topics, kafka_demo_produce, seed_bulk (+ catalog / customers / pricing presets), explain_*
examples/patterns/        standalone pattern demos (01-03 so far)
alembic/                  async migrations (README: migration safety)
docker/                   postgres image + init, seaweedfs, prometheus, grafana provisioning
docs/                     spec, progress, design docs, ADRs
```
