# 0014. Feature flags: code registry, sha256 bucketing, in-process snapshot, last-known-good

* Status: Accepted · Date: 2026-10-17 · Phase 3c-2
* Code: `app/common/static_data/feature_flags.py` (registry), `app/modules/flags/` (rules, evaluator, service,
  admin service, routers), migration `0014`
* Tests: `tests/unit/test_flag_evaluator.py`, `test_flag_registry.py`, `tests/integration/test_flag_service.py`,
  `test_flags_admin.py`, `test_flags_customer.py`, `test_coupon_rounding_flag.py`, `test_migration_flag_permissions.py`

## Context
SPEC 2.17 asks for canary rollout of a new pricing or assignment strategy, A/B bucketing by user id, and a kill
switch per integration. A flag is read on hot paths (every coupon validate, every app start) and can change a
customer's price, so it has four requirements:
* It must add no latency and no new failure mode to a request.
* It must give the same answer for the same subject in every process.
* It must change quickly, and it must be possible to turn it off in an emergency.
* It must be auditable.

## Decision

### 1. A registry in code; state in Postgres
* Every flag is a `FlagDefinition` in `static_data/feature_flags.py`. Each definition has:
  * `key`
  * `default`, the SAFE value
  * `subject` (customer or outlet)
  * `owner`
  * `description`
  * `client_visible`, and if so a hand-picked `public_name`
* The admin API can only create or update registered keys. A database row without a registry entry is ignored, with
  a WARN when the set of such keys changes.
* State lives in `feature_flags`:
  * `enabled`, `kill_switch`, `rollout_bps` (0..10000) and `rules` (jsonb)
  * `client_visible`
  * an optimistic `version`, which the ORM really increments (guard test)
* History lives in `flag_changes`: who, when, why, before and after. A trigger makes it append-only for every role.

### 2. Evaluation: fixed order, a reason on every result, never raises
The checks run in this order:

kill_switch → not enabled → no subject → denylist → allowlist → targeting (audience, outlet) → percentage → default

* "On" means `not default`. Every other outcome serves the safe default.
* Every result carries a `FlagReason`, which admin `explain` exposes and customers never see.
* Rules are a Pydantic discriminated union of plain data: allowlist, denylist, audience, outlet. There are no
  expressions and no `eval`; unknown rule types and extra fields are rejected. A row whose rules fail validation is
  skipped, so that flag serves its default.

### 3. Bucketing: `int(sha256("{flag_key}:{subject_id}")) mod 10000 < rollout_bps`
* **sha256, never Python's `hash()`.** `hash()` is randomized per process. A test runs the bucket function under three
  `PYTHONHASHSEED` values, and the golden vectors were cross-checked with the system `shasum`.
* **Monotonic.** Raising the percentage only adds subjects; this is tested from 0 to 10000 bps.
* **Uniform.** 10,000 ids at 30% land within ±1.5 points.
* **Independent per flag.** The key salts the hash, so two flags at 50% overlap about 25% and their buckets have
  |Pearson r| < 0.03.
* **Salted by the INTERNAL key**, never the public alias, so renaming an alias cannot reshuffle anyone.
* **Subjects:**
  * the customer id for logged-in customers;
  * the outlet id for outlet flags;
  * for anonymous callers, a client-supplied stable `X-Device-Id`.
* **No subject** returns the default (`NO_SUBJECT`). Never a random per-request value, which would flicker.
* Measured live, using the real `FlagService` over 1000 synthetic users: 0% → 0, **50% → 502**, 100% → 1000.

### 4. In-process snapshot: 0 DB queries and 0 Redis calls per evaluation
Each process (API workers, Kafka workers, and scripts via `FlagService.load_once`) holds an immutable snapshot of
every flag. A refresh swaps the whole object. Evaluation is a dict lookup plus one sha256. In the live run, the
customer flags endpoint showed `query_count = 0` on 44 of 44 requests, and coupon validate still runs its 5
statements with the flag evaluation included.

Freshness, measured with two separate API processes and 20 kills each, with a random 0–2 s phase before each kill:

| Path | Process that handled the kill | Other process |
|---|---|---|
| pub/sub nudge (default) | p50 3.5 ms, max 6.8 ms | **p50 8.1 ms, max 12.7 ms** |
| pub/sub disabled (version poll every 2 s) | p50 2.6 ms, max 4.7 ms | **p50 689 ms, max 1912 ms** |

* The process that commits a change applies it to its own snapshot immediately after COMMIT (the "handled" column is
  one HTTP round trip). It then INCRs `{env}:flag:v` and PUBLISHes `{env}:flag:changed`.
* Other processes reload on the nudge.
* A poll of the version key (`FLAG_POLL_INTERVAL_S`, default 2 s) catches a lost nudge.
* An unconditional reload from Postgres every `FLAG_RESYNC_S` (default 60 s) catches a lost bump or a Redis outage.
* **Staleness bound:**
  * pub/sub latency normally (milliseconds);
  * at most `FLAG_POLL_INTERVAL_S` plus reload time if the nudge is lost;
  * at most `FLAG_RESYNC_S` while Redis is down.
* The version is read before the Postgres load, so a change committed during a load can never hide behind a newer
  version stamp.
* Pub/sub is only a nudge: the state always comes from Postgres, and a lost message is covered by the poll. Redis is
  never a queue (CLAUDE.md).

### 5. Failure: last-known-good, indefinitely
* If Redis or Postgres is unreachable, the process keeps serving its last snapshot. It logs a WARN once per failure
  streak, increments `feature_flag_refresh_failures_total{source}`, and `feature_flag_snapshot_age_seconds` keeps
  growing.
* Coded defaults are used only if no snapshot has ever loaded (`NO_SNAPSHOT`; the gauge reads -1). The poll keeps
  retrying.
* An exception inside evaluation returns the default with reason `ERROR`. It never propagates to the caller.

### 6. Kill switch, permissions, history
* **`feature_flag:kill`** can only turn a kill switch ON:
  * `POST /{key}/kill` with a required reason;
  * the version is OPTIONAL, so on-call never re-fetches during an incident (a supplied stale version is still 409);
  * killing an already-killed flag is 409 and writes nothing.
* **`feature_flag:update`** covers clearing the kill switch (`POST /{key}/unkill`), enable/disable, rollout, rules,
  visibility and revert. All of these require the current version and a reason.
* **`feature_flag:read`** covers list, detail with history, and `explain`.
* The generic PATCH rejects `kill_switch` with 422, so there is exactly one path for each direction.
* **Defaults:** ADMIN gets read + kill; only SUPER_ADMIN, or an explicit grant, has update; no other role has any of
  the three. All three are `EXPLICIT_ONLY`, so a broad builder such as ACCOUNTANT's `read_only(ALL)` cannot sweep them
  in. The no-escalation rule applies: ADMIN cannot grant `update`.
* Migration 0014 renames `feature_flag:manage` to the three, reversibly. The downgrade restores `manage` only where
  `update` is held, so a read + kill holder is never escalated (tested).

### 7. Customer endpoint: aliases are an API contract
`GET /api/v1/customer/feature-flags` returns `{"flags": {public_name: bool}}`:
* Only flags registered as client_visible, and not hidden by the stored `client_visible`, sorted by alias.
* Never internal keys, rollout values, rules, reason codes or buckets. A test scans successes, the 401 / 422 / 429
  errors and the headers for every one of them.
* `Cache-Control: private, max-age=60` and `Vary: Authorization, X-Device-Id`.
* Login is optional.
* Changing an alias is a breaking change for app clients. The internal key may never be renamed either, because it
  salts the buckets; add a new flag instead.

### 8. Strategy chosen by a flag, evaluated once and recorded
`coupon.rounding_v2` chooses `HalfEvenRounding` or `HalfUpRounding` for coupon discounts:
* Validate evaluates the flag **once per cart** and returns the chosen strategy name (`rounding_strategy`).
* Reserve stores the recorded name and amounts and **never** evaluates the flag, so ramping it mid-checkout cannot
  change a customer's discount.
* Test: validate at 0% (half_up, 501 paise) → ramp to 100% → reserve stores 501 / half_up, with `FlagService.evaluate`
  patched to raise → a new cart gets half_even / 500.
* The Hypothesis money invariants run against both strategies.

## Not in scope (3c-2)
Multivariate experiments, a flag UI and customer segments are out of scope. Boolean flags with a percentage rollout
cover canary releases (ramp 1% → 5% → 25% → 100%, kill on regression) and simple A/B tests (two arms = ON / OFF at
50%, stable per subject, independent per flag). Experiment analysis (exposure logging, statistics) is not part of this
phase.

## Consequences
* Each process keeps a few KB of state. A change is visible everywhere within milliseconds, and within the poll
  interval in the worst normal case.
* Each process does one tiny full-table load per change, plus one per `FLAG_RESYNC_S`. The tables need no index
  beyond the PK and the unique key (docs/INDEXES.md).
* `explain` answers for the process that serves it, and shows that snapshot's version and age.

## Alternatives
* **Read Redis on every evaluation** (the literal "Redis-backed" reading of SPEC 2.17): a network round trip per
  flag per request, and a new failure mode on the hot path. Rejected. Redis carries the version and the nudge;
  Postgres is the source of truth.
* **A hosted service (LaunchDarkly, Unleash, Flagsmith):** same architecture (local evaluation, streamed updates),
  but it adds a vendor and moves the price-affecting configuration and its audit trail outside our database. A
  reasonable later swap behind the same `FlagService` interface.
* **Random or `hash()` bucketing:** flickers between requests or between processes. Rejected.
