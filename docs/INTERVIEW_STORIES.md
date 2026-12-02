# Interview stories: real bugs from this codebase

Every entry happened in this repository and is pinned by a test. The format is **symptom -> root cause -> how it was
found -> fix -> test**. Add new entries at the end of every phase. Keep them honest, including misdiagnoses: "what I
thought first" is often the most useful part.

---

## 1. Optimistic locking was silently off for coupons (Phase 3c-1)
* **Symptom:** a coupon PATCH always returned `version: 1`. In the database it went 1 -> 1 -> 1, so two admins
  editing the same coupon would overwrite each other without a 409.
* **Root cause:** `OptimisticLockMixin` declares the version through `__mapper_args__ = {"version_id_col": ...}`.
  `Coupon` set its own `__mapper_args__ = {"eager_defaults": True}`, and a class attribute simply SHADOWS the
  mixin's: no error, no warning, and no version check.
* **How found:** a test written for a different bug ("PATCH must return a version you can send back"). It patched
  twice with the returned version, and the second response still said 1.
* **Fix:** merge both settings in a `declared_attr`. Plus a guard over EVERY model using the mixin, so the next model
  that defines `__mapper_args__` fails CI instead of failing silently.
* **Tests:** `tests/unit/test_optimistic_lock_models.py::test_every_optimistic_lock_model_has_a_version_counter`,
  `tests/integration/test_coupons.py::test_update_returns_a_reusable_version_and_rejects_stale_ones`.
* **Lesson:** "configuration by class attribute" composes badly. Test the property you rely on (concurrent updates
  conflict), not the line of code that should provide it.

## 2. A migration downgrade removed read access (Phase 3c-1, then 3c-2)
* **Symptom:** after upgrade -> downgrade -> upgrade of migration 0013, a user who could READ coupons before the
  migration could not any more.
* **Root cause:** 0013 split `coupon:manage` into four permissions. A `DENY coupon:manage` correctly became a DENY
  on all four, including `coupon:read`. The downgrade merged the four back but did not know which DENYs it had
  DERIVED and which existed before, so the derived `DENY coupon:read` survived. One phase later the mirror bug
  appeared: reusing the same helper for 0014's downgrade would have GIVEN `feature_flag:manage` back to anyone
  holding read or kill (privilege escalation).
* **How found:** a round-trip test with a deliberately awkward fixture: a role, an ALLOW override, a DENY override,
  and a pre-existing read ALLOW that the upgrade escalates to DENY.
* **Fix:** the upgrade writes an **undo log** (`migration_undo_log`, its own table so audit retention can never
  delete it), and the downgrade reverses exactly those rows. The 0014 helper takes `restore_from=("feature_flag:update",)`
  so only real update holders get `manage` back.
* **Tests:** `tests/integration/test_migration_coupon_permissions.py::test_manage_holders_keep_working_through_upgrade_downgrade_upgrade`,
  `tests/integration/test_migration_flag_permissions.py` (with mutation checks: no `restore_from` -> test fails).
* **Lesson:** a lossy upgrade (many-to-one, one-to-many) needs a recorded inverse. "Reverse the SQL" is not a
  downgrade.

## 3. A frozen scheduler leader crashed when it woke up (Phase 4b)
* **Symptom:** in 3 of 20 runs of the SIGSTOP test, the old leader process did not print "stepped down" after
  SIGCONT. It had exited.
* **Root cause:** two coroutines used the ONE leader-lock connection at the same moment: the run loop's heartbeat and
  the scheduler's `ensure()` right before starting a job. After a freeze both timers fire together, which makes the
  race almost certain. asyncpg rejects concurrent use with `InternalClientError` ("another operation is in
  progress"), a type not in the caught error list, so it escaped and killed the leader.
* **How found:** only by repetition (the 20x rule). The first diagnosis attempts failed: the test alone passed 12/12;
  a "failed" grep matched log text; the last line of output was an unrelated warning. Keeping the worker's full
  stdout in the test showed the traceback.
* **Fix:** an `asyncio.Lock` serializes every statement on the lock session, and waiting for it counts inside the
  heartbeat timeout. ANY exception from a lock check now means "step down", never "crash".
* **Tests:** `tests/unit/test_scheduler_leader_unit.py::test_heartbeat_and_ensure_never_overlap_on_the_lock_session`
  (a fake connection that fails on concurrent use; mutation-checked),
  `::test_an_unexpected_error_in_the_lock_check_steps_down_instead_of_crashing`,
  `tests/integration/test_scheduler_leader.py::test_frozen_scheduler_leader_runs_nothing_after_resume_and_the_standby_takes_over`
  (20/20 after the fix).
* **Lesson:** "one connection per role" also means "one operation at a time on it". Freeze/resume tests find timer
  pile-ups that steady-state tests never do.

## 4. The alert rules would have grouped by the wrong label (Phase 4b)
* **Symptom:** none yet; caught before deployment. `max by (job) (scheduler_job_consecutive_failures)` would have
  grouped by SCRAPE target, so a failing job would alert as "job=workers".
* **Root cause:** Prometheus attaches its own `job` label (the scrape job) to every target. A metric that also has a
  `job` label gets it renamed to `exported_job` (unless `honor_labels`), silently.
* **How found:** while wiring the worker scrape config next to the new alert rules: the scrape job was literally
  named `workers`.
* **Fix:** the scheduler metrics use `job_name`. The metrics module documents the rule, and promtool unit tests
  assert the alert's labels.
* **Tests:** `tests/infra/test_alert_rules.py` (promtool `check rules` + `test rules` with `job_name` series).
* **Lesson:** labels are an API with reserved words: `job`, `instance`, `le`, `quantile`.

## 5. 9 query paths vs 8: the noise was the auth cache (Phase 3c-1)
* **Symptom:** the coupon-validate "identical query count for every outcome" test (an anti-enumeration
  requirement: a valid and an invalid code must cost the same) showed 9 statements for one outcome and 8 for the
  others.
* **Root cause:** two separate things.
  * The 9-vs-8 came from the auth guard's principal-cache MISS on a token's first request: it is per token, not
    per code.
  * Underneath, validate did redundant work: the outlet check loaded the whole row, `now()` was its own statement,
    and scopes / allowlist / usage were three queries.
* **How found:** printing the SQL of both paths side by side, as you asked, instead of guessing.
* **Fix:** the test warms the token first. Validate was rewritten as a fixed 5-statement pipeline (outlet + `now()`;
  lines; ancestry; coupon + scopes as `json_agg`; usage via `unnest(:ids)`), the same on every path.
* **Tests:** `tests/integration/test_coupons.py::test_validate_runs_identical_query_count_for_every_outcome`
  (blocking), plus the nightly median-latency test.
* **Lesson:** before optimizing a count, make sure you are measuring the code under test and not a cache in front of
  it.

## 6. The memory test "proved" a leak that was macOS's allocator (Phase 3b-1)
* **Symptom:** the streamed-upload memory test failed on macOS: process RSS grew roughly with the file size, which
  looked like the upload being buffered in memory.
* **Root cause:** not a leak. `tracemalloc` inside the server showed the Python heap flat at about 62 MB for any file
  size. macOS libmalloc keeps freed blocks dirty, so RSS does not drop. On Linux the same run was flat: +61 MB for
  50 MB vs +72 MB for 200 MB.
* **How found:** refusing to "fix" the streaming code before measuring at the right level: Python heap
  (tracemalloc) vs process RSS, on two operating systems.
* **Fix:** the test compares a 50 MB and a 200 MB upload through a real uvicorn process, and runs on Linux (CI):
  +9 MB for 4x the file, 3/3 runs. On macOS it is skipped, with the reason.
* **Tests:** `tests/integration/test_media_memory.py::test_streamed_upload_memory_does_not_grow_with_file_size`.
* **Lesson:** RSS is the allocator's opinion, not your program's. Measure at the layer the claim is about.

## 7. Stopping a consumer during a broker restart leaked aiokafka's own cancellation (Phase 5a-1 Part 0)
* **Symptom:** the broker-restart test failed once with a bare `CancelledError` in teardown, then passed every rerun.
* **Root cause:** two things together.
  * `docker restart` returns when the container is up, not when Kafka accepts clients. Sometimes all 40 messages
    were consumed BEFORE the broker went down, so the test stopped the consumer while the broker was still booting.
  * In that state aiokafka's `stop()` cancels its own fetch tasks, and that `CancelledError` surfaced from `stop()`
    in a task nobody had cancelled. In production: a SIGTERM during a Kafka outage ends the worker with a traceback.
* **How found:** the new CI guard (`scripts/ci_required_tests.py`) flagged the required test as failed. The JUnit
  report kept the traceback that the console filter had dropped.
* **Fix:** `ConsumerLoop._stop_kafka()` re-raises a cancellation only if THIS task is being cancelled
  (`Task.cancelling() > 0`); otherwise it logs it and finishes the shutdown, capped at 30 s. The test now slows
  consumption so the restart provably lands mid-consume (asserted), and waits for the broker before teardown.
* **Tests:** `tests/unit/test_messaging.py::test_shutdown_during_a_broker_outage_does_not_leak_aiokafka_cancellations`,
  `::test_a_real_cancellation_of_the_loop_still_propagates`,
  `tests/integration/test_consumer_crash_kafka.py::test_broker_restart_mid_consume_applies_every_message_exactly_once`.
* **Lesson:** a test that does not ASSERT its precondition ("the restart lands mid-consume") can pass without testing
  anything, and then fail for an unrelated reason.

## 8. The losing side of a merge race answered 500 (Phase 5a-1)
* **Symptom:** two customers merging the same guest cart at once: one got 200 and the other, instead of 404,
  `MissingGreenlet` (a 500).
* **Root cause:** the loser locks the guest cart, sees it is already MERGED, rolls back and then reads the guest
  cart's `merged_into_cart_id` to decide between "replay" and 404. `rollback()` EXPIRES every loaded ORM object;
  reading an expired attribute triggers a lazy load, and lazy I/O outside an awaited call is impossible with async
  SQLAlchemy (MissingGreenlet).
* **How found:** the two-customer race test, at the service level, on its first run.
* **Fix:** after the rollback, re-read the row with an explicit query instead of touching the stale object.
* **Test:** `tests/integration/test_cart_concurrency.py::test_two_customers_racing_for_one_guest_cart_one_wins`
  (20/20).
* **Lesson:** in async SQLAlchemy, after `commit()` / `rollback()` treat loaded objects as stale. Re-query, never
  lazy-load.

## 9. Address coordinates leaked through the SQL parameter log (Phase 5a-1)
* **Symptom:** the new PII redaction test found the address latitude / longitude digits in the rendered logs.
* **Root cause:** the DB profiler's per-query log masks string parameters (only `<str:N>`) but logged numbers as
  they are. The zone lookup binds lat / lng as floats, so a dev-mode query log printed exactly where the customer
  lives. Key-based redaction cannot help: a SQL parameter has no key name.
* **How found:** a test that drives the real flows with query logging ON and searches the RENDERED output for
  distinctive digits (12.973517).
* **Fix:** floats are masked too (`<float>`). Money is integer paise in this codebase, so a float bound to SQL is in
  practice a coordinate. Exact-key redaction was also added for address fields and the guest token.
* **Tests:** `tests/integration/test_pii_redaction.py`, `tests/unit/test_db_profiler.py`.
* **Lesson:** grep the RENDERED logs for the actual values. A redaction list says what you thought of, not what
  leaks.

## 10. `no-store` disappeared exactly when the response was an error (Phase 5a-1)
* **Symptom:** `GET /cart?address_id=<someone else's>` answered 404 without `Cache-Control: no-store`, while the 200
  responses had it.
* **Root cause:** the header was set by a router-level dependency on the `Response` object. When an exception
  becomes an error response, the handler builds a NEW response; the dependency's headers are gone.
* **How found:** the IDOR test also asserted the cache header on the 404.
* **Fix:** a pure-ASGI middleware on the customer app sets `no-store` on every response under the personal-data
  prefixes, error responses included.
* **Test:** `tests/integration/test_cart.py::test_carts_are_per_customer_and_address_id_is_owner_checked`.
* **Lesson:** cross-cutting response policy belongs to middleware, not to the happy path.

## 11. The HTTP test client hid a race (Phase 5a-1, a test-design story)
* **Symptom:** with the customer-row lock removed, the "20 concurrent address inserts at count 9" test still
  passed: exactly one insert.
* **Root cause:** not the product. The in-process HTTP client staggered one token's 20 requests: the first one
  committed before the others even counted. The test ran "concurrently" without ever overlapping.
* **How found:** a mutation check (remove the lock; the test must fail) plus a debug print of the count and
  timestamps: one count of 9, then 19 counts of 10, about 180 ms later.
* **Fix:** the race tests run at the SERVICE level, with 20 independent transactions, and a 50 ms pause after the
  count widens the window. With the lock: 1 created; without it: 20 created.
* **Test:** `tests/integration/test_addresses.py::test_twenty_concurrent_inserts_at_count_nine_exactly_one_succeeds`.
* **Lesson:** a concurrency test is only evidence once it has failed without the protection it claims to test.

## 12. `= ANY (SELECT array_column ...)` is not "any element of that array" (Phase 5a-1)
* **Symptom:** after per-user coupon limits started counting the deleted accounts linked to an identity, the
  existing "50 attempts by one customer" race test failed with `operator does not exist: uuid = uuid[]`.
* **Root cause:** in PostgreSQL, `x = ANY (subquery)` means "x equals any ROW of the subquery". The subquery
  returned one row, and that row was a whole `uuid[]`. `x = ANY (array_expression)` (an expression, not a
  subquery) is the "any element" form. SQLAlchemy's `any_(scalar_subquery())` rendered the subquery form.
* **How found:** an OLD test (3c-1) on the reserve path, not the new tests. The new tests covered validate, which
  uses a hand-written statement with `ANY(me.ids)`, where `me.ids` is an expression.
* **Fix:** `customer_id IN (SELECT unnest(linked_customer_ids) ...)`, plus a reserve-level test of linked
  identities.
* **Test:** `tests/integration/test_coupon_concurrency.py::test_reserve_counts_the_deleted_accounts_linked_to_the_identity`.
* **Lesson:** when a rule changes, every code path that enforces it needs its own test. The full suite is the
  safety net that catches the path you forgot.

## 13. Proving erasure: scan every column, not the ones you remember (Phase 5a-1)
* **Symptom (avoided):** "account deletion erases personal data" is easy to claim and hard to prove. A test that
  checks `customers.phone IS NULL` proves only the columns its author thought of.
* **Root cause (of the usual gap):** PII spreads: addresses, session IP / user agent, cached snapshots, JSON
  payloads, and every table added later.
* **How it was done:** after a real deletion, the test reads `information_schema.columns` and searches EVERY
  text-like column (varchar, text, json / jsonb, arrays, PostGIS) of EVERY table for the old phone (with and without
  +91), email, name and address text.
  * It immediately confirmed the scrub, the hard delete of addresses (soft-deleted ones too) and the cleared
    session device data.
  * Mutation check: skipping the name scrub makes it fail (`customers.name ~ Zephyrine Quillon`).
* **Fix / design:** erasure happens IN the deletion transaction. Only id, deleted_at, keyed-HMAC tombstones and
  links stay; anything else that must survive (5b orders) carries its own snapshot.
* **Test:** `tests/integration/test_customer_profile.py::test_deletion_erases_identity_from_every_table`. A new
  table that copies identity text fails it automatically.
* **Lesson:** turn a privacy promise into a schema-wide query. The test then also covers tables that do not exist
  yet.

## 14. Splitting the GST rate loses a paisa; split the amount (Phase 5a-2)
* **Symptom (avoided):** an intra-state line of Rs 300 at 5 % inclusive has GST 1428.57 paise, so the invoice should
  show 1429. Taxing CGST at 2.5 % and SGST at 2.5 % separately gives 714.29 -> 714 twice = 1428. The invoice is a
  paisa short, and the totals no longer reconcile.
* **Root cause:** rounding twice. Every rounding step can drop up to half a paisa; two half-rates double the error.
* **Fix / design:** compute the line's tax ONCE (integer half-up), then split the AMOUNT: CGST = tax // 2,
  SGST = tax - CGST, so the odd paisa goes to SGST. Money is integer paise and rates are basis points; a test fails
  on any float literal, `float()` or `/` in the pricing package.
* **Test:** `tests/unit/test_pricing_rules.py::test_the_tax_amount_is_split_not_the_rate`, plus the Hypothesis
  invariant "CGST + SGST == tax, SGST - CGST in {0, 1}" over random carts (mutation: `(tax + 1) // 2` fails 6 tests).
* **Lesson:** decide where rounding happens and do it once; derive everything else by subtraction so it adds up.

## 15. An empty cart was still charged delivery (Phase 5a-2)
* **Symptom:** a rule test for the empty cart expected a grand total of 0 and got 4000: the delivery fee.
* **Root cause:** the packaging step charged only when at least one line was available, but the delivery step
  charged the zone fee whenever there was a serviceable address. The same would have hit a cart whose every line
  had become unavailable: a customer looking at a bill for nothing.
* **How found:** writing the blocking-issue rules one by one at the ENGINE level (no database), where such a case
  costs one line to state.
* **Fix:** the delivery fee needs something to deliver; both fee steps now use the same "available lines" rule.
* **Test:** `tests/unit/test_pricing_rules.py::test_empty_cart`, and the Hypothesis invariant "no available line ->
  grand total 0".
* **Lesson:** a pure engine makes edge cases cheap to state, so state them all.

## 16. A test that expired while the suite ran (Phase 5a-2, a test-design story)
* **Symptom:** after the pricing tests were added, a JWT test (`nbf` in the future must be rejected) failed in the
  full run only. On its own it passed every time.
* **Root cause:** the "future" value `int(time.time()) + 300` sat in a `parametrize` list, so it was computed at
  IMPORT time. The suite had grown past 5 minutes; by the time that test ran, "now + 300 s" was in the past and the
  token was valid.
* **Fix:** the parameter is a marker (`"NOW+300"`) resolved inside the test, when it runs.
* **Lesson:** anything time-relative in a test must be computed when the test runs, never at collection. Suites
  only get longer.

## 17. A price hash that does not change every second (Phase 5a-2)
* **Problem:** `pricing_hash` lets checkout tell the customer "the price changed since you looked". Hashing every
  input naively includes the clock (it decides whether the outlet is open and whether the coupon is in its window)
  and the coupon's usage counters (other customers change them). Then the hash would change on every request and
  every time somebody else used the coupon: useless.
* **Design:** time- and usage-dependent inputs enter through their EFFECT. The clock enters as `outlet_open` and the
  coupon outcome (applicable + reason); usage counts enter as that same outcome. Everything else that decides an
  amount is hashed by CONTENT (prices, slabs, SAC, fee config, thresholds and their bases, the address state only
  under the DESTINATION rule), plus a schema version and a golden-value test.
* **Rule:** the hash is a staleness check, not authentication. 5b always recomputes from the database; a client
  cannot buy anything cheaper by sending a hash.
* **Test:** `tests/unit/test_pricing_rules.py::test_hash_tracks_amount_inputs_but_not_the_clock`.
* **Lesson:** for a "did it change?" fingerprint, hash what the user would call the price, not the raw inputs.

## 18. The menu hid a combo the cart would still sell (Phase 5a-2)
* **Symptom (found by reading, not by a failure):** while adding the combo test, the catalog test showed that a
  combo is UNAVAILABLE when one of its components is sold out at the outlet. The cart loader checked only the
  combo's own variant, so a combo already in a cart stayed orderable after its drink sold out.
* **Root cause:** availability lived in two places (the catalog read model and the cart), and only one knew about
  combo components.
* **Fix:** the loader's line statement applies the catalog's exact rule (component inactive, unpublished, deleted
  or overridden unavailable at the outlet -> `COMBO_COMPONENT_UNAVAILABLE`). It is still one statement, and the
  EXISTS is not executed for non-combo lines.
* **Test:** `tests/integration/test_cart_pricing.py::test_combo_is_one_line_and_needs_its_components`
  (mutation-checked).
* **Lesson:** when two features share a rule, test the second one against the first one's examples.

## 19. A foreign key took a lock I never wrote (Phase 5b-1)
* **Symptom:** the 50-buyer race on a 10-use coupon produced one order and 49 "service unavailable" answers, with
  `CouponBusyError` bursts exactly 2 s (the lock timeout) after a few `DBAPIError`s in the placement step.
* **Root cause:** the placement step inserted the order and THEN redeemed the coupon. The order's foreign key to
  `coupons` makes Postgres take `FOR KEY SHARE` on the coupon row during the insert; the redeem then asks for
  `FOR UPDATE` on the same row. Two placements both got KEY SHARE (compatible) and each waited for the other's to
  go away: a deadlock. Postgres killed one, and 48 reservations queued behind the survivors timed out.
* **Fix:** redeem first (FOR UPDATE), insert second; the FK check then rides on our own lock. The lock order is
  written down: saga row -> cart row -> coupon row (FOR UPDATE, before any insert that references it).
* **Test:** `test_fifty_buyers_race_for_ten_coupon_uses`: 10 orders, 40 COUPON_LIMIT_REACHED, and ZERO deadlocks
  (mutation: the old order gives 44).
* **Lesson:** foreign keys are row locks too. Order your locks by the rows they touch, including the implicit ones.

## 20. The retry that hid the deadlock (Phase 5b-1, a test-design story)
* **Symptom (avoided):** after adding in-place retries for transient database errors (a hot coupon row in a flash
  sale is a legitimate reason to wait and retry), the mutation check for story 19 PASSED: with the buggy lock order
  restored, retries and client retries still reached 10 orders.
* **Root cause:** a deadlock victim is "transient" to the database, so the safety net absorbed a real bug. The test
  only checked the outcome, not the price paid for it.
* **Fix:** every retry is logged with its reason (`checkout.saga_step_retry`, `deadlock_detected` /
  `lock_not_available` / `coupon_busy`); the race test asserts `deadlock_detected == 0`. Now the mutation fails
  (44 deadlocks, 738 coupon-busy retries).
* **Lesson:** a retry policy needs a test that the thing it retries does not happen in the normal path; otherwise
  it converts bugs into latency.

## 21. "Exactly one order" without trusting Redis (Phase 5b-1)
* **Problem:** SPEC 2.6 lists idempotency keys among Redis' roles. But a Redis key can be evicted, lost on failover
  (asynchronous replication) or flushed; a retry would then start a second checkout.
* **Design:** the key is a Postgres row, UNIQUE (customer, scope, key), inserted in the SAME transaction as the
  saga it starts and completed in the SAME transaction as the saga's last step; refusals write nothing. Redis keeps
  one job: a per-customer lock that turns concurrent submits into an early 409, and it FAILS OPEN.
* **Proof:** 8 concurrent submits with different keys -> exactly one order with Redis up AND with a Redis that
  refuses every connection (the database's cart row lock + `version` + UNIQUE cart_id decide); the same key 8x at
  once -> one order; crash before / after every step's commit -> one order, coupon redeemed once (32 cases).
* **Lesson:** put the guarantee where the data is; use the fast store to make the common case fast, never to make it
  correct.

## 22. My mutation harness left the mutant in the tree (Phase 5b-1, a process story)
* **Symptom:** a mutation run reported "mutant: failed" and "restored: failed" for the same test.
* **Root cause:** the shell line was `lint && SP=...; cp $F $SP/st.bak; <apply mutant>; run; cp $SP/st.bak $F`. The
  lint step failed, so `SP` was never set; the backup went to `/st.bak` (refused), the mutant was applied anyway,
  and the "restore" copied nothing. Both runs tested the mutant.
* **How found:** the two results disagreed with what the code should do; `grep MUTANT` found the marker in the file.
* **Fix:** restored by hand and verified (`grep -c MUTANT` = 0, tests green); the harness now sets paths first,
  aborts if the backup fails, restores in a `trap ... EXIT`, and greps for the marker afterwards.
* **Lesson:** tooling that edits code must be at least as defensive as the code; check the tree, not the log.

## 23. A failure reason too long for its column (Phase 5b-2)
* **Symptom:** with the payment provider down, the checkout answered a generic 503 "still being processed" instead
  of the designed 503 PAYMENT_GATEWAY_UNAVAILABLE, and the saga stayed at COUPON_RESERVED, never compensated.
* **Root cause:** the compensation's own write failed: `checkout_sagas.failure` was `varchar(24)`, and the new
  reason `PAYMENT_GATEWAY_UNAVAILABLE` has 27 characters. The error happened while RECORDING a failure, so it looked
  like a crash.
* **How found:** the outage test; then the saga row (no `last_error`, state unchanged) pointed outside the step, and
  the cause of the DBAPIError said `StringDataRightTruncationError`.
* **Fix:** migration 0021 widens the column (metadata-only in Postgres). A unit test checks EVERY enum value against
  the length of the column that stores it (saga state / failure, payment status, order status, ...).
* **Lesson:** an enum and its column are one contract; test them together, or the next value breaks a write in
  production.

## 24. The mock that starved itself (Phase 5b-2)
* **Symptom:** the first benchmark of 200 ONLINE checkouts at concurrency 20: p95 3.25 s, 8 x 503, the payment
  breaker OPEN, on a healthy laptop with nothing down.
* **Root cause:** each saga step holds one app DB connection while it calls the provider. The mock provider used the
  SAME pool (10 + 10). With 20 steps in flight, the mock waited for a 21st connection until the gateway timeout
  (3 s). The breaker read that as an outage.
* **Fix:** the mock owns its pool, like the external system it imitates (`MOCK_GATEWAY_POOL_SIZE`). The gateways a
  process or a recovery run builds are closed when it ends (no pool leak per job run). After: 200/200, p95 442 ms,
  86 /s. ADR 0022 records the real lesson: concurrent checkouts x provider latency sizes the pool.
* **Test:** `test_online_checkouts_never_starve_the_provider_of_connections`: 6 checkouts on a 3-connection pool
  (mutation: sharing the pool again fails it).
* **Lesson:** a fake dependency must not share resources the real one would not; otherwise it injects failures the
  real system never has, and hides the ones it does.

## 25. A mutant that survived for a good reason (Phase 5b-2, a test-design story)
* **Symptom:** the mutation "reconciliation voids without asking the provider for the status first" SURVIVED.
* **Root cause:** an equivalent mutant for the MOCK: voiding an already-captured payment simply reports CAPTURED, so
  skipping the status call gave the same result. Real providers usually REFUSE to void a captured payment with an
  error. That is why reconciliation asks first.
* **Fix:** a strict test double that raises on voiding a captured payment
  (`test_reconciliation_asks_the_provider_before_voiding`). The mutant now fails.
* **Lesson:** a surviving mutant is either a missing test or a missing reason. Find which, and write the reason down
  as a test.

## 26. My mutation harness relied on a shell feature I did not have (Phase 5b-2, a process story)
* **Symptom:** after a mutation run, 7 mutation markers were still in 5 source files, and most runs reported "no
  tests ran".
* **Root cause:** the harness used bash's `trap ... RETURN` to restore each file; the shell was zsh, where that
  signal does not exist. So nothing was restored, each backup was overwritten by the next mutant, and the quoted
  `-k "..."` selection reached pytest as one argument. (Story 22's lesson, "check the tree", caught it again.)
* **Fix:** reversed each mutation by exact text (the pairs were known), verified with lint, mypy and 60 green
  tests, then replaced the shell harness with a Python one. It restores in `finally`, passes arguments as a list,
  and exits non-zero if any marker remains.
* **Lesson:** do not write safety-critical tooling in a shell whose behaviour you assume; write it in the language
  you test with.

## 27. Every order was born at version 2 (Phase 5c)
* **Symptom:** the first 5c test asserted that a new order is at version 1 (the client sends it back as
  `expected_order_version`). It was 2, for every order ever placed.
* **Root cause:** the placement INSERTed the order and only then called `next_aggregate_version(order)` to stamp
  `event_version` for `OrderPlaced`. That made the new row dirty, so the ORM issued a second UPDATE, and the
  optimistic-lock counter bumped the version too. The 5b statement-count pin (32) included that UPDATE, so it looked
  normal.
* **Fix:** the builder decides `version = event_version = 1` before the INSERT; `OrderPlaced` reads it. Checkout went
  from 32 to 31 statements (50 to 49 with a coupon), and the pin's comment now says why.
* **Lesson:** a pinned number proves "nothing changed", not "it is right". Read what the count is made of once, the
  day you pin it.

## 28. The coupon that refused its own order (Phase 5c, a design story)
* **Symptom (on paper, before code):** re-validating a modified order's coupon with the checkout rules would refuse
  a coupon limited to one use per customer, because that one use is THIS order's. It would also refuse "first order
  only", because the order itself is now a prior order, and a coupon deactivated or expired since placement.
* **Root cause:** the checkout chain answers "may this customer START using this coupon now?". A modify asks "does
  the coupon still fit the changed cart?". Those are different questions.
* **Fix:** a named `EvaluationMode.POST_REDEMPTION` on the same engine runs only the cart-dependent handlers
  (outlet, minimum order, scope). The strategies still apply BOGO pairing and the cap. A changed amount updates the
  same use in place (counters untouched); dropping it is REDEEMED -> RELEASED with the counters decremented. Tests:
  each skipped rule, both modes; a deactivated + expired coupon whose only use is this order still applies;
  `verify_coupon_counters` is clean.
* **Lesson:** "re-run the validation" is only right if it is still the same question. Name the second question
  instead of special-casing the first.

## 29. The test-count gap that was three different things (Phase 5c Part 0)
* **Symptom:** every phase report showed a different number of tests on the Mac and on Linux, explained differently
  each time.
* **Root cause:** collect-only on both sides gave the SAME 856 tests. The gap came from selection, not collection:
  * 21 `scan` tests (real ClamAV) run in clamav.yml, not ci.yml;
  * 1 `nightly` timing test runs in nightly.yml;
  * 2 memory tests are Linux-only and skip on the Mac;
  * my own local "CI replay" deselected 3 Docker tests that the real ci.yml runs.
* **Fix:** a scripted replay, `scripts/ci_replay.py`. It runs ci.yml's exact selection in the CI image with the
  Docker socket mounted, then the required-tests guard. Result: 834 passed and 22 deselected (21 `scan` + 1
  `nightly`), and every test runs in some workflow.
* **Lesson:** compare lists, not counts. A count difference has as many explanations as you are willing to invent.

## 30. The laptop slept and a teardown hid the result (Phase 5c Part 0)
* **Symptom:** a green run ended with one ERROR: `RequestTimeTooSkewed` while deleting the S3 test bucket.
* **Root cause:** after the laptop slept, Docker Desktop's VM clock drifted. SeaweedFS refuses signed requests more
  than 15 minutes off its own clock, and the session fixture's teardown had no try/finally, so a cleanup failure
  became the run's headline.
* **Fix:**
  * a preflight (`scripts/clock_skew.py`, and pytest_sessionstart when REQUIRE_DB=1): Postgres and S3 must be within
    60 s of the host, or the run stops before any test with "restart Docker Desktop";
  * the bucket teardown is in try/finally, and a cleanup failure is a `BucketCleanupWarning` naming the bucket;
  * both are tested, and the preflight was demonstrated with a faked 120 s skew.
* **Lesson:** environment failures should fail first and loudly, with the fix in the message; cleanup failures
  should never outrank the test result.

## 31. The seed that the verifier did not believe (Phase 6a Part 0)
* **Symptom:** `verify_coupon_counters` on the verification database reported 500 coupons with counter drift. None
  of them had ever been used by a real checkout.
* **Root cause:** the bulk seeder inserted 200,000 coupon redemptions directly, but left the coupons' counters at
  0 / 0. Those counters ARE the limit checks (ADR 0013), so every seeded coupon looked unused and broken at the same
  time.
* **Fix:** the seeder now sets the counters from the rows it inserted, in the same way the verifier recounts them.
  A test runs the seeder on a scratch DB and asserts zero drift (mutation: without the fix, the test fails).
  `food_verify` was reseeded: 0 drift.
* **Lesson:** test data that the system's own invariant checks reject is not test data. Run the verifiers against
  the seed.

## 32. The tests flushed; production did not (Phase 6a)
* **Symptom:** a fully refunded, cancelled order stayed CANCELLED when its last refund was settled by Razorpay's
  webhook. The same settlement through the refund job (in the tests) moved it to REFUNDED.
* **Root cause:** the settle step marked the refund SUCCEEDED, then counted "open refunds" to decide whether the
  order was done. The app's session factory has `autoflush=False`, so the count still saw the refund as PROCESSING.
  The refund-job tests built their own session factories with SQLAlchemy's default `autoflush=True`, which hid it.
* **Fix:**
  * an explicit flush before the count;
  * every 5c / 6a test factory now uses the app's `build_session_factory`;
  * the 5c tests passed unchanged (5c flushed explicitly already);
  * a mutation removing the flush is killed.
* **Lesson:** a test fixture that configures infrastructure differently from production is testing another system.
  Build test sessions, pools and clients with the production factory.

## 33. The refund that would have gone to the wrong company (Phase 6a)
* **Symptom (caught before it happened):** preparing the live run, the verification database had 203 orders owing
  refunds. All of them had been paid through the mock provider, and the live API was about to run with Razorpay
  configured.
* **Root cause:** the refund job issued every refund through the ONE gateway configured in the process. A refund
  must go back through the provider that captured the payment. Razorpay would have rejected 203 unknown payments
  three times each, and the job would have blocked them all and paged someone. In production the same thing happens
  on any provider switch.
* **Fix:**
  * each claimed refund carries its intent's provider;
  * a refund for a provider that is not configured is left REQUESTED, counted (`wrong_provider`) and alerted
    (critical RefundsWrongProvider), never sent elsewhere;
  * a test with a different provider configured; a mutation is killed.
* **Live:** the 203 refunds then went through the mock (203 refunds at the provider, 368,021 paise) and the new
  Razorpay orders through Razorpay.
* **Lesson:** "the configured X" is a hidden assumption that every record was made under today's configuration.
  Money remembers where it came from; the code must too.

## 34. The hot row we did not create (Phase 6b, a design story)
* **Question:** double-entry bookkeeping says the other side of every wallet payment is a SALES account. If that
  account stores its balance, every wallet payment of every customer must lock and update the same row.
* **Decision:**
  * only customer accounts store a balance (updated under their own row lock, CHECK >= 0);
  * system accounts store none (CHECK = 0) and are never locked: their balance is the sum of their lines;
  * a daily verification proves that stored balances equal their lines and that the whole ledger sums to 0.
* **Evidence:** 50 concurrent debits on one wallet serialize on that wallet alone; wallets of different customers
  never wait for each other.
* **Lesson:** a correct model can still have a bad physical design. Ask which row every transaction locks.

## 35. A mutant that only proved my harness wrong (Phase 6b, a process story)
* **Symptom:** the mutant "compensation does not reverse the wallet debit" reported SURVIVED, with an empty test
  summary.
* **Root cause:** the harness's anchor stopped in the middle of a comment. The leftover "(LOCK: the wallet row,
  last)" turned the mutated line into a syntax error, so pytest never ran a test, and "no failure" read as
  "survived".
* **Fix:** the anchor now covers the full line; the rerun was KILLED. A second survivor was a real equivalent
  mutant: the debit and its state commit together, so a resumed saga can never debit again. That reason is recorded
  in ADR 0028.
* **Lesson:** an empty or odd test summary is a harness failure, not a verdict. A surviving mutant has to be either
  explained or killed, never assumed.

## 36. The SKIP LOCKED mutant that survived (Phase 7a, a "my mental model was wrong" story)
* **Expectation:** without `SKIP LOCKED`, a chef waiting on a locked ticket would re-check it after the winner
  commits, find it taken and get nothing although other tickets wait. I had written that into the ADR.
* **Evidence:** the mutant "plain FOR UPDATE" SURVIVED the 24-claims-for-12-tickets race. Postgres's Read Committed
  re-check (EvalPlanQual) skips the row that no longer matches and the LockRows node keeps pulling the next one, so
  every chef still got a ticket. It was only slower: everyone queued behind the head of the queue.
* **Fix:** a deterministic test holds the oldest ticket in an open transaction and requires a claim to return the
  NEXT ticket within 3 s. The mutant is killed, and the ADR / PATTERNS / CONCURRENCY now say what is true:
  plain FOR UPDATE is correct but serial; SKIP LOCKED is what makes claims parallel.
* **Lesson:** a surviving mutant is either an equivalent mutant or a missing test, and sometimes it is a wrong
  belief written in the docs. Test the property you claim (no waiting), not a neighbouring one (no double claim).

## 37. `dict()` of a query result (Phase 7a, a debugging story)
* **Symptom:** the first end-to-end kitchen test died in the routing code with
  `TypeError: 'ChunkedIteratorResult' object is not subscriptable`, on `dict(result.tuples())`.
* **Root cause:** `dict()` checks for a `keys()` method first and then treats the argument as a mapping. A
  SQLAlchemy Result HAS `keys()` (the column names), so `dict()` called `result["<column>"]` instead of iterating
  rows. The same line existed in the order-follows-kitchen count.
* **Fix:** `.tuples().all()` (a list of pairs) in both places. Unit tests with fakes would not have caught it; the
  integration test on Postgres did, on its first run.

## 38. "Any station" did not match any station (Phase 7a, a review story)
* **Bug (found by reading, before a test existed):** the skill-match strategy selected chefs whose skills contain
  the station. A chef with NO skills listed means "cooks anything", and MAIN is everyone's fallback station; neither
  matched, so a MAIN ticket in a skill-match kitchen would never be auto-assigned.
* **Fix:** match the code OR an empty skill list, and MAIN for everyone; the claim uses the same rule. The test puts a
  GRILL-only chef as the least loaded and proves they never get a TANDOOR ticket but do get MAIN.
* **Lesson:** an empty set is a value with a meaning; write down what it means and test that meaning.

## 39. Kitchen tickets at accept, not at placement (Phase 7a, a design story)
* **Question:** SPEC's example wires `OrderPlaced -> KOT listener`.
* **Decision:** tickets are created from `OrderConfirmed` (the outlet accepted). A PENDING order can still be
  modified or cancelled by the customer (5c); tickets at placement would mean reprints and voids on every change and
  food cooked for orders that never happen.
* **How the consumer stays safe without event ordering:** COMMUTATIVE + a DB-state gate. It locks the order and
  creates tickets only if it is still CONFIRMED / PREPARING, per (order, station) idempotently. Delivered in
  reverse order after a cancel, the OrderConfirmed creates nothing (tested).

## 40. The capacity lock that a race test could not see (Phase 7b, a testing story)
* **Setup:** a station with capacity 1; two chefs start two tickets "at the same time"; exactly one may cook. The fix
  is a station row lock (order -> ticket -> station) before counting IN_PROGRESS.
* **Symptom:** the mutant "no station row lock" SURVIVED the two-chefs race test once, and was killed on another
  run. Both starts ran in one event loop, and the first usually committed before the second counted.
* **Fix:** a deterministic test. A raw transaction plays "the other chef mid-start": it holds the station lock with
  its ticket IN_PROGRESS, uncommitted. The real start must still be waiting after 0.5 s, then see that ticket and
  refuse. The mutant is killed 3/3; the race test stays as a second witness.
* **Lesson (same as story 36):** a concurrency test that relies on timing tests the scheduler, not the lock. Hold
  the conflicting transaction open yourself and assert the waiting.

## 41. Exactly-once delivery to a screen is not needed (Phase 7b, a design story)
* **Question:** how do we guarantee a kitchen screen never misses or double-applies "ticket started" when the relay
  is at-least-once and Redis pub/sub may drop frames?
* **Decision:** don't guarantee delivery; make the screen state idempotent and self-healing.
  * Every frame carries the aggregate's version; each socket drops what is not newer.
  * A snapshot from Postgres comes on connect, every 60 s, every 5 s while Redis is down, and right after the hub
    resubscribes.
* **Result:** duplicates, reordering and losses can at worst make a screen 60 s old, never wrong. The relay can drop a
  frame on a Redis error instead of retrying it through Kafka (a late "started" is worse than the next snapshot).
* **Lesson:** "exactly once" is usually "at least once + idempotent state". Find the version you can compare.

## 42. A snapshot read after its transaction ended (Phase 7b, a debugging story)
* **Symptom:** the first KDS test failed with `DetachedInstanceError: Instance <Kot> is not bound to a Session`
  while building the snapshot.
* **Root cause:** the tickets were loaded inside a UnitOfWork and serialised after it. Leaving a UnitOfWork always
  rolls back (by design: nothing is ever committed implicitly), and a rollback expires every loaded instance; the
  first attribute read then needs a session that is gone.
* **Fix:** serialise inside the unit of work (and take the versions from the serialised dicts).
* **Lesson:** "rollback on exit" is a safety rule with a cost: loaded objects do not outlive their unit of work.
  Return plain data out of it.

## 43. Twenty changes, version 3 (Phase 7c-1, a concurrency story)
* **Symptom:** two terminals added 20 items to one bill at once. Every quantity was right (the bill row lock
  serialised them), but the bill's `version` read 3 instead of 21.
* **Root cause:** the version is SQLAlchemy's version counter on the BILL row. Adding to an existing line (the same
  dish again) or changing a quantity updates only `pos_bill_lines`, so the bill row was never written and its version
  never moved. A stale screen sending `expected_version` would have overwritten a change it never saw.
* **Fix:** the command invoker touches the bill on every command (`updated_at = now()`), so any change to the bill,
  lines included, bumps its version. A mutant that removes it is killed by a test made from exactly this case.
* **Lesson:** an optimistic-lock version protects the row it is on. If the aggregate is several tables, decide which
  row carries the version and make every change write it.

## 44. A cashier's discount is a coupon nobody can redeem (Phase 7c-1, a design story)
* **Question:** a POS discount needs exactly what coupons already do right (allocate a percentage across lines without
  losing a paisa, tax AFTER the discount, record the rounding), but it is not a promotion: no code, no limits, no row.
* **Decision:** build a one-off PERCENT `CouponRule` in memory and run it through the same coupon engine and pricing
  pipeline. It is never stored as a coupon, and the order keeps `item_discount_paise` with no `coupon_id`.
  `pos:discount` + a cap guard who may give how much.
* **Evidence:** a Hypothesis property over random bills: discount = half-up(gross x bps), the per-line allocations sum
  to it exactly, each line between 0 and its gross, intra-state tax only, never a delivery fee.
* **Lesson:** reuse the algorithm, not the storage. The engine's contract was "a rule", not "a database row".

## 45. One kitchen for two channels (Phase 7c-1, an architecture story)
* **Question:** should a counter sale get its own order table and its own route to the kitchen?
* **Decision:** no. A sent bill becomes an ordinary order (channel POS, born CONFIRMED) and emits the same
  OrderConfirmed. Tickets, stations, chefs, capacity and the live KDS from 7a / 7b work unchanged; reports and the GST
  invoice (7c-2) get one source.
* **Cost:** five order columns became optional, which is dangerous for online orders. CHECK constraints per channel
  keep them mandatory where they matter, and mypy found the five code paths that read them; each now states it is
  online-only.
* **Lesson:** make the invariant conditional in the database, not optional everywhere.

## 46. A code for Rs 150 must not pay Rs 1,500 (Phase 7c-2, a security story)
* **Question:** a wallet payment at the counter needs the customer's consent, but the cashier types the amount. A
  plain OTP proves "the customer is here"; it does not prove "the customer agreed to THIS amount".
* **Decision:** the code's HMAC binds `bill:<id>:amount:<paise>` next to the purpose and the phone, and the SMS says
  "approves a wallet payment of Rs 150.00 at <outlet>". Any other amount or bill recomputes a different hash: 400
  OTP_INVALID. Unbound codes (login, reset) hash exactly as before, so nothing issued earlier breaks.
* **Details that matter:** the code is verified BEFORE any lock (a wrong guess is counted and committed with nothing
  else done); a payment refused later (not enough balance) rolls the consumption back, so the same code works after
  a top-up; an unknown phone gets the same answer and no SMS.
* **Evidence:** a test pays 150.00 with the code, then tries 150.01 with it (refused); a mutant that drops the binding
  is killed.
* **Lesson:** an authorization code should name the action it authorizes, in the message and in the hash.

## 47. Invoice numbers without gaps, in two time zones (Phase 7c-2, a correctness story)
* **Constraint:** GST invoice numbers are consecutive per series per financial year (April - March), at most 16
  characters, and both the counter (at the last payment) and a Kafka consumer (online orders at DELIVERED) issue them.
* **Why not a sequence:** a rolled-back payment would burn its number (a gap auditors ask about). A counter row would
  be the same lock with one more table.
* **Decision:** `pg_advisory_xact_lock(INVOICE_NUMBER, hash(outlet, FY))` -> `max(seq) + 1` -> INSERT in the issuing
  transaction, the LAST lock taken; the builder checks the invoice BEFORE taking the number; `uq_invoices_outlet_fy_seq`
  is the backstop. Eight tills settling at once get 1..8.
* **The time-zone trap:** 1 April 00:00 IST is 31 March 18:30 UTC. The financial year comes from the transaction's own
  clock (the same `now()` as `issued_at`) converted to the OUTLET's zone; a unit test pins both sides of midnight, and
  a mutant that uses UTC is killed.
* **Lesson:** "gap-free" is a transaction property (number and row commit together); "which year" is a time-zone
  property. Test both at the boundary.

## 48. The drawer counts what it keeps (Phase 7c-2, a design story)
* **Question:** a Rs 500 note for a Rs 430 bill: what does the drawer expect at close, and which shift owns a bill
  that one cashier sent and another was paid for?
* **Decision:** a CASH tender stores amount, tendered and change (a CHECK keeps change = tendered - amount); the
  drawer adds the AMOUNT (430), never the tendered cash. Change is allowed only on the tender that settles the bill.
  Sales belong to the bill's shift, money to the drawer that took it. The close locks the shift FOR UPDATE and every
  writer to it takes FOR SHARE, so the frozen Z-report always matches the rows.
* **Evidence:** the split-payment test checks the drawer after a card + cash-with-change payment; a race test closes
  against a cash movement in both orders; a mutant that sums `tendered_paise` is killed.
* **Lesson:** model the physical flow (note in, change out) explicitly; derived totals then come out right.

## 49. The foreign key that hid a missing lock (Phase 7c-2, a testing story)
* **Symptom:** a mutant that removed the payment's bill row lock (`FOR UPDATE`) survived two tests: the race for the
  last rupee (the ORDER lock serialised the payments anyway) and a "hold the bill lock from another connection, the
  payment must wait" test. It waited even without the lock.
* **Root cause:** inserting a `pos_payments` row checks its foreign key to `pos_bills`, and that check takes FOR KEY
  SHARE on the bill row, which conflicts with the test's FOR UPDATE. The payment waited at the INSERT, after it had
  already read the bill as SENT. In production that is the bug: a void holds the bill, counts zero payments and
  cancels the order; the waiting payment then inserts onto a VOID bill.
* **Fix (of the test):** the test holds FOR NO KEY UPDATE (any other writer of the bill), which does not conflict
  with the FK check, only with the payment's own FOR UPDATE, and uses a PART payment (a settling one updates the bill
  row and waits for that reason). The mutant is now killed. The code was right; the test proved nothing until then.
* **Lesson:** a "this waits for the lock" test must make sure nothing ELSE waits on the same row. Know the row-lock
  conflict table: foreign keys take locks too.

## 50. The alert that never re-armed (Phase 8a, a persistence story)
* **Symptom:** StockLow fired once, as designed. After the stock was topped up and ran low again, no second event
  came. The API even showed `low: false` in between.
* **Root cause:** the re-arm (`low_alerted = False`) was set on the ORM object after the last flush. The admin
  adjustment then called `session.refresh(stock)` to return fresh values. A refresh REPLACES pending in-memory changes
  with the database's row, so the reset was discarded before COMMIT. The API's `low` flag is computed from the numbers,
  not the column, which hid it.
* **Fix:** `watch_levels` flushes its own change. The test now crosses the level twice and counts the events.
* **Lesson:** `refresh()` is a read that throws away unflushed writes. Flush before you refresh, and never let a
  derived API field stand in for the stored state you meant to test.

## 51. Cancelled after cooking: release or consume? (Phase 8a, a design story)
* **Question:** stock is held at checkout and consumed when cooking starts (the kitchen's PREPARING event, via a
  consumer). The outlet cancels an order in PREPARING before the consumer has run. What happens to the hold?
* **Wrong answer:** release it. The food was cooked; releasing makes stock appear that is no longer on the shelf, and
  the consumer would later find the hold RELEASED and deduct nothing.
* **Decision:** the stock port's `replace(order, old, [])` checks the order's status under the hold's lock. Once
  cooking has started (PREPARING or later) it CONSUMES the hold itself; the consumer then finds it spent. Both paths
  lock the hold first, so they serialise.
* **Evidence:** a test cancels a PREPARING order with the consumer not yet run, checks the books (stock down, nothing
  reserved), then runs the consumer and checks nothing changed. A mutant that releases instead is killed.
* **Lesson:** when an event may arrive after the state it describes was overtaken, decide from the CURRENT state under
  a lock, not from which message came first.

## 52. Optimistic locking under contention answers 409, by design (Phase 8a, a concurrency story)
* **Expectation:** "the reorder level is optimistic with `@retry_on_conflict`, so six managers editing it at once while
  orders keep holding stock will all succeed." The test said otherwise: two of six got 409.
* **Why:** every hold bumps the stock row's version, and each manager's write retries at most 3 times with jitter. Under
  that much contention a write can lose all three races. The retry exists to hide occasional collisions, not to
  serialise a hot row.
* **Decision:** keep it optimistic (a settings write must never block checkouts). The contract is "200, or 409
  STALE_VERSION: reload and retry; never a 500, never a lost hold", and that is what the test asserts. Quantity changes
  stay pessimistic (row lock, item-id order), because they ARE the hot path.
* **Lesson:** choose the lock by who writes the row how often. Optimistic for rare writers next to frequent ones, and
  state the failure answer as part of the API.

## 53. The append-only trigger caught our own receipt (Phase 8b-1, a persistence story)
* **Symptom:** the first goods receipt in the tests answered 500: `goods_receipts is append-only (UPDATE rejected)`.
  Nobody had tried to edit a receipt.
* **Root cause:** the service inserted the receipt with `total_paise = 0` (it needed the id for the ledger rows), then
  set the real total after the lines were built. To the database, that is an UPDATE of an append-only row, and the
  trigger refused it.
* **How found:** the first integration run, because the trigger applies to EVERY role, the app's included.
* **Fix:** price the lines first, compute the total, give the receipt its id in Python (`uuid7()`), and insert it
  complete. The model now says "born complete: the table is append-only".
* **Lesson:** an append-only table changes how you write, not just who may edit. "Insert, then fill in" is an UPDATE;
  build the row whole. A trigger that also binds the application finds that on the first run instead of in an audit.
* **Test:** every receipt test (`tests/integration/test_purchasing.py`); `test_goods_receipts_are_append_only` checks
  the trigger directly.

## 54. An idempotency store that could not hold an admin's key (Phase 8b-1, a design story)
* **Plan:** "the goods receipt uses the existing Idempotency-Key middleware."
* **Reality:** there is no middleware. The store (`idempotency_keys`) is keyed by CUSTOMER, with a foreign key, because
  checkout and order changes are customer actions. An admin receiving goods has no customer id.
* **Options:** make the store polymorphic (nullable customer, a new admin column, a new partial unique index on a
  hot table), or let the business row be its own key record.
* **Decision:** the receipt row IS the key: UNIQUE (order, key) plus the hash of the canonical body, inserted in the
  same transaction as the batches. Same key + same body: the stored receipt (`replayed: true`); another body: 409.
* **The subtle part:** a duplicate that waited on the order's lock must re-check the key under it. It then raises a
  private exception, the service rolls back and answers from the winner's row, so the replay writes nothing, not even
  an audit row. Six identical submits at once give one receipt, five replays and one audit row (tested).
* **Lesson:** an idempotency key is only as good as the transaction that records it. When the operation is a single
  insert, its own unique constraint is the cheapest correct store.

## 55. A mutant that survived because the guard has a twin (Phase 8b-1, a testing story)
* **Mutant:** delete "only an APPROVED / PARTIALLY_RECEIVED order takes goods" from the receiving service. The
  refusal test still passed.
* **Why:** after writing the batches, the service moves the order to PARTIALLY_RECEIVED / RECEIVED through
  `PoLifecycle.move()`, and the transition table has no DRAFT -> PARTIALLY_RECEIVED edge. The move raised the same
  409 INVALID_STATE_TRANSITION, and the transaction rolled back. The outcome is identical; the early check only fails
  faster (before any stock row is locked).
* **Decision:** keep both. The early check is the readable rule and saves locks; the table is the safety net. Recorded
  as an EQUIVALENT mutant rather than "fixed" with a test that measures lock counts.
* **Lesson:** a surviving mutant is a question, not a verdict. Here the answer was "two independent layers say the same
  thing", which is the design working. Elsewhere (story 49) a survivor exposed a missing lock.

## 56. A CHECK caught a half-written row between two flushes (Phase 8b-2, a persistence story)
* **Symptom:** receiving a transfer answered 500: `violates check constraint ck_stock_transfers_received_has_receiver`.
* **Root cause:** the service moved the status to RECEIVED at the start, then built the destination batches and
  flushed them (they are the foreign-key targets of the portions), and only at the end set `received_by`. The
  intermediate flush wrote the transfer row too, RECEIVED without a receiver, and the CHECK
  `(status = 'RECEIVED') = (received_by IS NOT NULL)` refused it.
* **Fix:** the status and its actor are set together, in the same step (`receive` and `cancel`). Any flush in between
  then writes a row that is already consistent.
* **Lesson:** with the ORM, "the transaction is consistent at COMMIT" is not enough: every FLUSH sends the row as it
  is. Cross-column CHECKs turn "I forgot to set it yet" into a loud error instead of a row that is briefly wrong (or
  wrong forever, if the later assignment is skipped by an exception path).
* **Test:** every transfer test receives or cancels; the CHECKs are in migration 0036.

## 57. A backstop hid a missing check, and the test was too generous to notice (Phase 8b-2, a testing story)
* **Mutant:** delete the dispatch's "re-check the Idempotency-Key under the stock locks". Six identical dispatches at
  once still produced one transfer and five replays. The mutant survived.
* **Why:** the duplicates that skipped the re-check took the stock again, then hit the UNIQUE (source, key) index on
  insert; a savepoint turned that into "replay after rollback", undoing their stock moves. Same answer.
* **Where it DOES matter:** the test sent 3 kg of 10 kg, so a duplicate always found enough stock. With 6 kg of 10, a
  duplicate that checks stock BEFORE its key sees 4 kg free and answers 409 STOCK_BELOW_RESERVED to a client that
  should get its replay. That was exactly the ordering bug fixed while writing the code.
* **Fix:** the test now sends 6 kg of 10 kg; the mutant is killed.
* **Lesson:** a survivor can mean "two layers", as in story 55, or "the test cannot see the difference". Ask which
  input would make the layers disagree, and test that input.

## 58. The CHECK was stricter than the business (Phase 8c-1, a modelling story)
* **Symptom:** cancelling a count that had already been submitted answered 500: `violates check constraint
  ck_stock_counts_submitted_has_by`.
* **Root cause:** the first CHECK said `(status IN ('SUBMITTED', 'POSTED')) = (submitted_by IS NOT NULL)`. It assumed a
  count only carries a submitter while it is submitted or posted, but a reviewer may cancel a SUBMITTED count, and that
  count was still submitted by someone. The constraint encoded "the current state", not "the history the row carries".
* **Fix:** `CASE status WHEN 'OPEN' THEN submitted_by IS NULL WHEN 'CANCELLED' THEN true ELSE submitted_by IS NOT NULL
  END`: OPEN never has one, SUBMITTED / POSTED always do, CANCELLED may (it depends on when it was cancelled). The
  migration had not been applied to any shared database, so 0037 was edited, not followed by a 0038.
* **Lesson:** for every terminal state, ask "which paths lead here, and what has each one already written?". A CHECK
  per transition, not per status, is what the state machine really guarantees. The integration test that walked
  submit -> cancel found it before any user did.

## 59. A race test that could not see the lock it was meant to test (Phase 8c-1, a testing story)
* **Setting:** counters recount lines while someone submits the count. Counting takes the count row FOR SHARE; submit
  takes it FOR UPDATE, so a recount either lands before the submit or sees SUBMITTED and gets 409.
* **The gap:** the first test checked "the final value was written by a recount that answered 200". Without the FOR
  SHARE, a recount that read OPEN before the submit committed could still write AFTER it, and still answer 200: the
  assertion held. The test would have passed with the lock deleted (found while planning the mutant, before running it).
* **Fix:** `counted_at` and `submitted_at` became `clock_timestamp()` (when the row was written; `now()` is the
  transaction START, which says nothing about lock order), and the test asserts no line has counted_at > submitted_at,
  over 5 rounds of 8 recounts. The mutant "no FOR SHARE" is now killed.
* **Lesson:** for every lock, write down the bad interleaving it prevents and check the test can OBSERVE that
  interleaving's result. `now()` vs `clock_timestamp()` is the difference between "when it started" and "when it
  happened".

## 60. FEFO sold yesterday's milk first, and a test said that was right (Phase 8c-2 Part 0, a correctness story)
* **Symptom (found by asking, not by a user):** "how does FEFO treat a batch whose use-by date has passed?" It picks
  it FIRST: it expires earliest. Availability counted it too, so the shop sold expired stock, and cooked it first.
* **Root cause:** each piece was correct alone. The strategy orders batches; the availability check reads on_hand -
  reserved; nobody owned "is this batch still usable?". Worse, an 8a test created a batch with a FIXED use-by date of
  9 Nov and asserted that cooking took it first: on 12 Nov the same test was asserting the bug.
* **Fix:** ONE SQL definition (`inventory_batch_expired`, the outlet's local date from the DB clock, inclusive), used
  by every reader; the availability check subtracts the expired quantity inside the statement that already locks the
  stock rows (no extra round trip, every statement count unchanged); cooking takes usable batches first, transfers
  never send expired stock. The 8a test now uses dates relative to today.
* **Lesson:** a predicate every reader needs belongs in one place, ideally the database, or each caller grows its own
  version (the receiving check used the app server's clock). And a test with a hard-coded date is a time bomb: when
  the date passes, it may keep passing for the wrong reason.

## 61. The retention test that could not prune a 40-day-old row (Phase 8c-2, a testing story)
* **Setting:** the digest's dedupe rows are pruned by the retention framework. The test back-dated `created_at` by
  40 days and expected the prune to delete them. It deleted nothing.
* **Why that was correct:** the PkRange strategy walks UUIDv7 primary keys in time order and bounds the scan with
  `id < uuid7_floor(cutoff + 1 h)` (no index on created_at needed); `created_at` only confirms. A fresh id with an old
  timestamp is "new" to the scan. The framework was right, the fixture was impossible: real rows never get an old
  created_at after insert.
* **Fix:** the test inserts a row whose id is `uuid7_floor` of 40 days ago AND whose created_at matches, plus today's
  row: the old one goes, today's stays.
* **Lesson:** when a test "fails", first ask whether the fixture can exist in production. Faking one column of a
  correlated pair (id time and created_at) tests a world the code was designed never to see.

## 62. A downgrade that half-ran, and an index that "vanished" (Phase 8c-2, a migrations story)
* **Symptom:** the round trip of migration 0039 failed on `downgrade` (`DROP CONSTRAINT
  ck_inventory_batches_ck_inventory_batches_expiry_alert_stage`), and afterwards `alembic check` said the partial
  index the upgrade had created was missing, although the database still said 0039.
* **Root cause, twice:** `op.drop_constraint("ck_inventory_batches_expiry_alert_stage", ...)` applied the naming
  convention a SECOND time to a name that was already full. And the downgrade's first step was `DROP INDEX
  CONCURRENTLY`, which must run outside the migration transaction: it committed on its own, then the constraint drop
  failed and rolled back everything else. Result: a database at revision 0039 without 0039's index.
* **Fix:** explicit `ALTER TABLE ... DROP CONSTRAINT <full name>`, and the project's `create_index_concurrently` /
  `drop_index_concurrently` helpers. Round trip down to 0037 and 0038 and back up, `alembic check` clean; the two
  migration round-trip tests that downgrade from head (they had failed in the first full run) pass.
* **Lesson:** anything in an `autocommit_block` is a point of no return inside an otherwise atomic migration: put it
  LAST in upgrade() and FIRST in downgrade() only if nothing after it can fail, or make the rest idempotent. And run
  the downgrade before believing it: it is the code path nobody exercises until the night it matters.

## 63. The lock waited, the subquery did not (Phase 8c-3a Part 0, a concurrency story)
* **Setting:** 8c-2 made holds count only usable stock: `SELECT stock ..., (SELECT sum(expired batches)) FROM
  inventory_stock ... FOR UPDATE`. One statement, no extra round trip, every pinned count unchanged. It looked ideal.
* **The bug:** in READ COMMITTED, when that statement waits for a row lock, Postgres re-reads the LOCKED row (its new
  version) but the subquery keeps the statement's original snapshot. A checkout waiting behind a transaction that
  marked the only batch expired (a corrected use-by date) saw on_hand fresh and expired stale: 400 g "free", 0 g
  usable. The test placed the order: 201. Found while asking "is the hold's free stock the same function as the
  menu's?" before 8c-3a.
* **Fix:** `lock` only locks; the free quantity (`stock_shortage`, the shared SQL rule) is the NEXT statement, whose
  snapshot starts after the lock was granted. +1 statement on checkout (40 -> 41), pinned. A mutant that moves the
  check before the lock is killed by the test.
* **Lesson:** `FOR UPDATE` protects the rows it returns, not what the same statement reads elsewhere. Read anything
  that depends on the locked rows AFTER the lock, in a new statement, or lock that too.


## 64. Measure before you cache: the baseline had a bug (Phase 8c-3b Part 0, a performance story)
* **Setting:** 8c-3a made the menu compute stock availability fresh on every read (1 statement). 8c-3b was meant to
  cache it, so I was asked to measure the fresh path first: "the number the cache has to beat".
* **What the measurement showed:** 50 readers at 154 rps, p99 1.36 s, and the overlay statement taking 99.6 % of DB
  time at 37 ms mean.
  * `pg_stat_statements` (track=all) showed 256 nested `stock_free_qty` calls per page.
  * `variant_portions` called it once per (variant, ingredient) recipe row instead of once per distinct ingredient.
* **Fix:** a forward migration (0041) with a MATERIALIZED CTE of distinct ingredients.
  * Isolated: 46 ms -> 3.3 ms, identical results.
  * Under load: overlay mean 37 -> 10.7 ms, p50 231 -> 174 ms, 154 -> 200 rps.
  * The new baseline is the one the cache must beat.
* **Lesson:** a cache in front of a slow query hides the bug and adds an invalidation problem. Profile first, fix the
  query, then decide whether the cache still pays (ADR 0039's rollout decision is made against the FIXED baseline).

## 65. Crossings, not changes: invalidating a cache on stock (Phase 8c-3b, a caching / concurrency story)
* **Problem:** a menu's "sold out" changes only when free stock crosses a dish's per-unit need. A bump on every stock
  write would invalidate on every sale. Missing a single crossing serves a wrong menu.
* **Design:**
  * the thresholds come from the SAME recipe resolution the sold-out rule uses, so they cannot drift from it;
  * crossings are judged in the statement the checkout hold already ran under its row locks, so the statement count is
    unchanged;
  * bumps run after COMMIT only, and readers store under the versions they read FIRST;
  * a drift checker job compares cached against fresh and alerts.
* **The race nobody asked about:** a recipe edit racing a sale.
  * The sale judged its crossing on the OLD recipe and committed after the edit's bump. A reader cached in between and
    the menu stayed wrong.
  * Fix: the edit locks every outlet's stock rows of the ingredients involved, so either the sale commits first or it
    reads the new recipe. It is proven by a test that waits on `pg_stat_activity`, not on a sleep.
* **Lesson:** "over-bump is allowed, under-bump is a bug" turns a vague cache into a checkable invariant. A Hypothesis
  property over random sequences of every writer checks it after each step.

## 66. "Never ask a rider twice" was too strong (Phase 9a, a dispatch story)
* **Rule as written:** a rider who has been offered a delivery is not offered it again. It sounds fair: a rejection
  should stick.
* **The bug the tests found:** a rider whose shift ended while an offer was pending had it WITHDRAWN. They came back
  on duty 10 minutes later, were the only rider near the outlet, and were never offered that delivery again. The
  order sat UNASSIGNED forever. The same happened after a dispatcher reassigned and then revoked.
* **Fix:** exclude only offers the rider actually refused: REJECTED, or EXPIRED by not answering. A WITHDRAWN offer
  (shift end, KYC change, a dispatcher's assign, a cancel) says nothing about the rider. The test that caught it
  (`test_shift_rules`) now guards it.
* **Lesson:** in a matching system an exclusion is a decision someone made. Record WHY an offer ended, and let only
  the rider's own "no" exclude them.

## 67. The spec asked for a geohash; the EXPLAIN said no (Phase 9a, a performance story)
* **Setting:** the spec wants a from-scratch geohash used by the product as a rider candidate pre-filter. I built it:
  property-tested that every point within the radius falls in the 9 cells, and it matches PostGIS `ST_GeoHash`.
* **Measurement:** 5,000 riders, rolled back. Plain `ST_DWithin` + KNN on GiST: 0.279 ms. With the pre-filter:
  0.285 ms.
  * For a 5 km radius the cells must be at least 5 km wide: precision 4, about 20 km.
  * The 9 cells cover 60 km, so the filter removes nothing the GiST bounding box had not already removed.
* **Decision:** keep the code and the stored cell (9b groups riders by cell for the dispatcher map). The flag stays
  off, and the index is removed from the migration because it would tax every position write for nothing.
* **Lesson:** "use the clever structure" is a hypothesis. A spatial index is a better geohash; measure before
  layering one on the other.


## 68. Two things a partitioned table taught me in one afternoon (Phase 9b-1, a database story)
* **The app could not run its own partition job.**
  * The migration created the table and its partition functions, so it ran as the table's owner, and every migration
    test passed.
  * The scheduled job runs as the application role, which is DML-only by design, and failed: "must be owner of table
    rider_locations".
  * Fix: both functions are `SECURITY DEFINER` with `search_path` pinned (against hijacking), EXECUTE revoked from
    PUBLIC and granted to the app role only. The app can run exactly that DDL, nothing else.
  * Found because the job's test uses the app's real session factory, not the migration's.
* **BRIN that silently did nothing.**
  * 2.1M time-ordered pings, query "the last 10 minutes": 137 ms, with 1.16M rows removed by recheck.
  * Ranges filled after a BRIN index exists stay UNSUMMARIZED until VACUUM or a summarize call, and unsummarized
    ranges always match. On an append-only table that is precisely the recent data people query.
  * Fix: `WITH (autosummarize = on)`, so Postgres summarizes each range as it fills.
  * The EXPLAIN shows the difference only once the ranges are summarized: a "time-ordered" seed was not enough.
* **Lesson:** test operational code with the identity that will run it in production, and read BRIN plans for
  "Rows Removed by Index Recheck", not just "Bitmap Index Scan".


## 69. Not every event belongs on Kafka (Phase 9b-2, a design story)
* **The question:** the project's rule is "Kafka for events, Redis pub/sub only for the live fan-out". Kitchen and order
  frames go outbox -> Kafka -> relay -> Redis. Should rider pings go the same way?
* **No:**
  * nothing else consumes a ping (the history is already in Postgres);
  * a frame is worthless a few seconds later;
  * at about one ping per rider per second, it would double the broker's write load for data that is never replayed.
* **What I did:**
  * The ping's transaction builds the frames from rows it has already loaded. One extra LEFT JOIN, folded into an
    existing statement, finds the deliveries the rider holds, so the ping still costs 5 statements.
  * An after-commit hook publishes them, so no screen shows a position the database lacks.
  * One Lua script does a per-rider `SET NX PX` throttle (shared by every API process) and the `PUBLISH`es, in one round
    trip.
* **But offers DO go through Kafka:**
  * they are already outbox events that other consumers use;
  * they must not be lost, since a rider has to see them;
  * the relay just gained a topic.
* **The privacy part is the real design:**
  * the customer sees an ETA before pickup, never where the rider is;
  * after pickup, a position rounded to about 11 m;
  * never the rider's id;
  * nothing once the food is delivered.
  * Each rule is pinned by a test and a mutation check.
* **A small surprise:** SQLAlchemy's `eager_defaults` does not fetch a column assigned a SQL expression
  (`expires_at = now() + 30 s`), so I used an explicit `INSERT ... RETURNING` to keep the offer push on the database
  clock.
* **Lesson:** choose the transport per event by asking who consumes it, whether losing it matters, and how long it
  stays useful, not by "we have Kafka".



## 70. "Capture through the same path as online" had no path to share (Phase 9c-1, a money story)
* **The ask:** a COD order's payment must become CAPTURED at delivery through the SAME path as an online capture, and
  write the same payment record reconciliation uses.
* **What Part 0 found:** neither existed. An online order is *created* captured (the order does not exist until the
  money does); the only code that changed an existing order to CAPTURED was the POS settle, by direct assignment; and
  online, counter and wallet money each live in their own table. A COD order simply stayed PENDING forever.
* **What I did:** made the path, not a table. `payments.capture.capture_values` is the only function that moves an
  existing order's payment to collected (a transition table: PENDING -> CAPTURED; a COD order whose wallet part was
  refunded keeps PARTIALLY_REFUNDED; CAPTURED again is a 409). It also adds the cash to `captured_paise`, so refunds
  after delivery work for COD. The POS settle now calls it too, and a unit test fails if any other module assigns
  CAPTURED. Its values ride the order's status UPDATE: zero extra statements.
* **What I did not do:** a cross-channel `payment_transactions` table. It would rewrite three finished phases; the COD
  collection row is COD's record the way `pos_payments` is the counter's. I said so instead of guessing.
* **The second lesson, the cash limit:** "check the limit when offering" sounds right, but an offer adds no cash; cash
  in flight grows at accept and assign. So the offer query only pre-filters (no lock, the same statement), and the
  binding check runs under the rider row lock at exactly the points where exposure grows. Three concurrent assigns
  near the limit: exactly one wins.
* **And the counter:** a rider standing at the counter while their last delivery completes is the classic stale read.
  The cashier sends the balance they saw; under the rider lock a mismatch is a 409 carrying the new balance, not a
  wrong count.



## 71. Three phases written blind, verified in one sitting (Phase 9c-2, a verification story)
* **The situation:** Docker stopped answering for a week. Rider pay (9c-2a), payout batches (9c-2b-1) and payouts at
  the bank (9c-2b-2) were written on top of each other with only static checks (ruff, mypy strict, unit tests), and
  explicitly NOT marked done. Verification then ran bottom-up, stopping at every failure.
* **What the database found that the static checks could not:**
  * every rider adjustment request answered **500**: the response was built with orjson, and after
    `session.refresh` the ids come back as asyncpg's own UUID class, which orjson refuses. mypy saw a `uuid.UUID`
    and was satisfied. The same code shape sat in the payout module and was fixed before it could fail;
  * a test helper compared a row with a multi-column subquery, which Postgres rejects: a 9c-2b-2 helper broke every
    9c-2a test that called the shared invariant;
  * a distance test that was wrong, not the code: the helper places points with 111,320 m per degree of latitude
    (the equator's), 0.6 % long at 13 N, so "4 km" was 3,975 m and PostGIS was right.
* **What the mutation checks found:** deleting `CHECK earnings_balance_paise >= 0` broke no test, because the app checks
  the balance first and nothing ever reached the database guard. A guard nobody tests is a guard nobody knows is
  still there; one app-role test now pushes the balance below zero and expects the CHECK by name.
* **A test that taught me the design:** the kill-the-worker-mid-batch test assumed some lines would still be APPROVED.
  None were: a run claims 20 lines (one committed UPDATE) before calling the bank, so a crash leaves them all SENDING.
  That is the stronger case: the redelivered event correctly sends nothing, and the job asks the bank about every
  SENDING line before sending the same key. Six lines, one transfer each.
* **And the EXPLAIN:** every payout path reads only the open lines through one partial index (70 of 120,600: under
  4 ms), but the variance review queue aggregates the outlet's whole history (31 ms at 20,000), because an
  append-only row can never be marked closed. Recorded as an open item with the fix, not hidden.
* **Lesson:** "written but unverified" is a real state and it has to be visible (PROGRESS said so for a week). Verify
  bottom-up, stop at the first failure, and separate "the test is wrong" from "the code is wrong" before fixing
  either.



## 72. The test suite imported everything; the worker did not (Phase 9c-3, a deployment story)
* **The change:** a delivery got an optional handover photo: one new nullable column, `deliveries.photo_upload_id`,
  a foreign key to the media module's `file_uploads`. Every test passed: flow, concurrency x 20, mutation checks.
* **What the live run found:** with the real processes, the delivery worker could no longer create a single delivery.
  Its consumer retried `NoReferencedTableError`: SQLAlchemy could not resolve the new FK because the delivery worker
  process had never imported the media models. The API imports every router (so every model), and the test suite
  imports everything, so neither could ever see it.
* **The fix:** the module that declares an FK imports the model it points at (`delivery/models.py` imports
  `FileUpload`). Then the real lesson: a test that sees what a worker sees. `test_worker_model_metadata.py` starts a
  FRESH interpreter per worker entry point, imports only that module and resolves every FK in the metadata.
* **It paid off at once:** the new test found the same latent gap from earlier phases (`orders -> carts / coupons`,
  `checkout_sagas -> carts` in the kitchen worker), which had never failed only because that worker never inserts
  those rows through the ORM. Fixed the same way.
* **Lesson:** a test process is the most-loaded process you will ever run. Anything that depends on "what got
  imported" (ORM metadata, registries, decorators that register) needs a test in a process as thin as production's.
