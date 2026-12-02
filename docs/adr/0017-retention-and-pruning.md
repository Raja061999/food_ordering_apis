# 0017. Retention: batched pruning on existing access paths, guarded by the broker's real retention

* Status: Accepted · Date: 2026-10-18 · Phase 4b
* Code:
  * `app/retention/policies.py` (PkRange, ScopedPk, TidRange, AuthSessions; the `policies()` registry)
  * `app/retention/pruner.py` (batches, timeouts, pauses, max runtime, leadership check)
  * `app/retention/invariant.py` (broker check); `scripts/prune.py`; scheduler jobs `retention.<table>` and
    `ops.dedupe_invariant`
  * migration `0016` (autovacuum settings)
* Tests:
  * `tests/integration/test_retention.py` (windows, protected rows, refusal, dry run, max runtime, plans, live inserts)
  * `tests/integration/test_retention_kafka.py` (the real broker), `tests/unit/test_scheduler_schedules.py`
    (invariant decisions)

## Context
Several tables grow with every event, login or job run and are never read after a while. The consumer bookkeeping
tables are special: deleting them too early is a correctness bug, not a space saving. A dedupe marker deleted while
Kafka can still redeliver its record means that record is processed twice. The same goes for a high-water mark, a
DLQ ledger row or a replay record.

## Decision

### What is kept, and for how long

| Table | Deleted when | Window (setting) | Guarded |
|---|---|---|---|
| outbox_events | `published_at IS NOT NULL AND published_at < cutoff` (**unpublished rows: never**; the oldest-unpublished alert covers them) | 7 d `OUTBOX_RETENTION_DAYS` | |
| processed_events | `processed_at < cutoff` | 30 d `DEDUPE_RETENTION_DAYS` | yes |
| consumer_offsets_by_aggregate | `updated_at < cutoff` (last update, NOT creation) | 30 d | yes |
| dead_letters | **resolved** = `status IN ('REPLAYED','ACKNOWLEDGED') AND resolved_at < cutoff`; ARRIVED: never (alert `DlqUnresolvedOld` > 1 d, `DlqUnresolvedNearExpiry` > 10 d) | 30 d | yes |
| dlq_replays | `coalesce(finished_at, started_at) < cutoff` | 30 d | yes |
| scheduler_runs | `status <> 'RUNNING'` and finished (or started) before the cutoff | 30 d `SCHEDULER_RUNS_RETENTION_DAYS` | |
| otp_codes | consumed or expired before the cutoff | 24 h `OTP_RETENTION_HOURS` | |
| action_tokens (admin invites) | used or expired before the cutoff | 30 d `ACTION_TOKEN_RETENTION_DAYS` | |
| auth_sessions + refresh_tokens | the SESSION expired or was revoked before the cutoff | 30 d grace `AUTH_RETENTION_GRACE_DAYS` | |
| **never**: `audit_logs`, `flag_changes`, `migration_undo_log` | append-only history | | |

**Refresh tokens (reuse detection).** A refresh token is deleted only once its session has expired or been revoked
for longer than the grace. Then nobody can still present a token of that family and expect reuse detection: an
expired session's tokens fail JWT `exp`, and a revoked session answers TOKEN_REVOKED. Tokens are deleted first, in
batches; the session row goes once it has none, and "dead" is re-checked at that moment. Tokens of LIVE sessions are
kept, even very old rotated ones. (They could be pruned once past their own `expires_at`, because the JWT `exp`
check rejects them before reuse detection runs. That is a possible later tightening, not done here.)

### <a id="the-invariant"></a>The invariant, against the broker
`DEDUPE_RETENTION_DAYS >= the longest time any record can still be (re)delivered`.

Kafka deletes whole segments. A record lives until its segment is closed (`segment.ms`, or `segment.bytes` sooner),
then for `retention.ms` past the segment's newest record, plus the cleaner check interval. The bound per topic is
therefore `retention.ms + segment.ms + 5 min`, read with `describe_configs` for every registry topic, including the
retry tiers and the DLQs. The DLQ replay window is the DLQ topic's lifetime, so it is covered too.
* **Fail closed:** Kafka unreachable, `retention.ms = -1`, or a lifetime longer than the window means the guarded
  prune REFUSES (`RetentionRefusedError`, so the job is FAILED and `retention_refused_total{table,reason}` counts it)
  and `retention_dedupe_invariant_ok` = 0.
* `ops.dedupe_invariant` refreshes the gauge every 10 min. Alerts: `RetentionDedupeInvariantViolated` (critical) and
  `RetentionPruneRefused`.
* **Measured:**
  * The dev broker's longest lifetime is 21 d (a DLQ: 14 d retention + 7 d default segment), within the 30 d window.
  * A test topic with retention 25 d and segment 7 d is REFUSED: 32 d, although `retention.ms` alone would pass.
  * After `alter_configs` to 14 d + 1 d, the same topic passes.
* The startup Settings check (`DEDUPE_RETENTION_DAYS >= LONGEST_RETENTION_DAYS`) stays as a fast first line, but it
  only compares our constants. The broker check is the one that counts.

### How a batch finds its rows (no new index)

| Strategy | Tables | Access path |
|---|---|---|
| PkRange | outbox_events, dead_letters, dlq_replays, scheduler_runs, otp_codes, action_tokens | UUIDv7 PK keyset `id > :after AND id < uuid7_floor(cutoff + 1 h)` + predicate |
| ScopedPk | processed_events | PK `(consumer, event_id)`: keyset per consumer; consumers listed by a recursive loose index scan |
| TidRange | consumer_offsets_by_aggregate | `ctid >= (p,0) AND ctid < (p+64,0)` (TID Range Scan), whole heap walked per run |
| AuthSessions | auth_sessions, refresh_tokens | PkRange over sessions (500 per chunk) + `ix_refresh_tokens_session_id` for their tokens |

* The **boundary only bounds the scan**; the predicate on the real timestamp decides. The +1 h covers app-clock skew
  (ids are generated by the app; timestamps by the DB).
* **Outbox:** the PK range scan was chosen over an index on `published_at`.
  * Measured: the publish UPDATE is already 0 % HOT. The partial indexes `WHERE published_at IS NULL` make
    `published_at` count as an indexed column (PK-only copy: 11 % HOT; with the partial index: 0 %).
  * So HOT was not the argument. One extra index write on every publish is.
* **High-water:** `updated_at` changes on every upsert, so any index on it (B-tree, and BRIN on PG 15) would make the
  hot upsert non-HOT. The TID walk reads the heap sequentially in small batches instead.
* **Deletes:** `DELETE ... WHERE id = ANY(ARRAY(SELECT ... ORDER BY id LIMIT 5000 FOR UPDATE SKIP LOCKED))`.
  `IN (subquery)` planned a hash semi-join over a sequential scan of the whole table, measured on 1M outbox rows. The
  ARRAY form plans as a PK lookup: 5k rows in 4.5-6 ms. Batch 2 continues after batch 1's last id, so it never
  re-walks the dead index entries batch 1 left behind.
* Plans are asserted in a test, on 20k-row tables: no Seq Scan, an Index Scan (or a TID Range Scan) on the target.
* **UUIDv7 ids are required** for the PK-range tables. A deterministic id made with uuid5 would scatter the PK, so the
  Phase 10 fan-out commands use UUIDv7-shaped deterministic ids (ADR 0016 section 6).

### Batching and load
* **Each batch:**
  * `RETENTION_BATCH_SIZE` 5000 rows in its own transaction;
  * `SET LOCAL statement_timeout` 5 s (`RETENTION_BATCH_STATEMENT_TIMEOUT_MS`) and `lock_timeout` 1 s;
  * `SKIP LOCKED`, so it never waits behind live traffic.
* **Between batches:** a `RETENTION_BATCH_PAUSE_S` sleep (50 ms), a leadership check (epoch), and a stop at
  `RETENTION_MAX_RUNTIME_S` (120 s). The next hourly run continues; every batch already committed.
* **Live traffic (measured):** consumer-style single-row inserts into processed_events while 200k rows were pruned in
  42 batches.
  * Before: p50 0.32-0.34 ms, p99 0.64-0.94 ms.
  * During: p50 0.32-0.33 ms, p99 1.12-2.98 ms.
* **Live (food_verify):** dry run and real run deleted the same counts (processed_events 15,000, outbox 9,980,
  high-water 2,000). All 20 old unpublished outbox rows were kept, and every surviving marker is inside the 30 d
  window.

### Autovacuum (set in migration 0016)

| Table | Settings | Why |
|---|---|---|
| processed_events | `autovacuum_vacuum_scale_factor = 0.02`, `autovacuum_vacuum_insert_scale_factor = 0.05` | insert-heavy, then bulk deletes: vacuum early, keep the visibility map fresh (index-only dedupe checks) |
| outbox_events | `vacuum_scale_factor = 0.02`, `analyze_scale_factor = 0.05` | every row is updated once (publish) and later deleted; fresh stats for the partial indexes |
| consumer_offsets_by_aggregate | `vacuum_scale_factor = 0.05`, `fillfactor = 90` | upsert churn; free space on the page lets the high-water update stay HOT (new pages only) |
| refresh_tokens, auth_sessions, otp_codes | `vacuum_scale_factor = 0.05` | rotation churn + batch deletes |

Defaults (20 % dead rows) would let a 10M-row table carry 2M dead rows before vacuum. Watch `n_dead_tup` and
`last_autovacuum` in `pg_stat_user_tables`. On a large table, a run that deletes much more than the scale factor
triggers vacuum anyway.

## Alternatives
* **Partitioning by time (DROP PARTITION):** the cheapest delete of all, but it changes PKs and uniqueness
  (`processed_events` would need the partition key in its PK) and adds partition management. Deferred to Phase 12;
  batch deletes are enough at this size.
* **An index on every time column:** write amplification on the hottest paths (publish, high-water upsert) to speed
  up a background job. Rejected.
* **`DELETE ... WHERE ts < cutoff` in one statement:** a long transaction, long lock holds, bloat in one burst and
  replication lag. Rejected.
* **Trusting config values for the invariant:** they drift from the broker (manual `kafka-configs`, broker defaults
  such as `segment.ms`). Rejected; the broker is asked.

## Consequences
* New tables that grow must be added to `policies()`, or be documented as never-pruned history.
* A broker retention increase now also needs a `DEDUPE_RETENTION_DAYS` review, or guarded prunes stop, loudly.
* Ops: `scripts/prune.py --all --dry-run`, `--table X`, `--check-invariant`. The scripts take the same per-job lock.
