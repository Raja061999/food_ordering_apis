# 0015. Idempotent consumers, two phases, and explicit ordering

* Status: Accepted · Date: 2026-10-18 · Phase 4a
* Code: `app/messaging/idempotent.py` (IdempotentDbConsumer, high-water statement), `app/messaging/base_consumer.py`
  (ConsumerOrdering, class guard), `app/messaging/outbox.py` (`aggregate_version`, `next_aggregate_version`),
  `app/modules/media/pipeline.py` + `consumers.py` (first user), migration `0015`
* Tests:
  * `tests/integration/test_consumer_loop_kafka.py` (reordering, poison, the ladder, pause)
  * `test_consumer_crash_kafka.py` (kill -9, broker restart)
  * `test_outbox_ordering.py`
  * `tests/unit/test_messaging.py`

## Context
Kafka delivers at least once. A consumer that is killed after its side effect but before its offset commit gets the
same record again. A partition-count change, a replay or a send that timed out and landed late can also deliver an
aggregate's events out of order. A consumer that writes "the latest state" must not let an older event overwrite a
newer one. A consumer that ADDS things (stock deduction, loyalty points) must apply every event exactly once,
whatever the order.

## Decision

### 1. Two phases, one short transaction
`IdempotentDbConsumer.consume()` does:
1. A cheap dedupe read on `processed_events (consumer_name, event_id)`.
2. **`prepare()`** with NO transaction open. It does slow or external READ-ish work (S3 reads, virus scan, thumbnails)
   and must be safe to repeat.
3. **ONE short transaction:**
   1. insert the `processed_events` marker (ON CONFLICT DO NOTHING; a conflict means duplicate, so roll back);
   2. the ordering check;
   3. `apply()`, the state change;
   4. COMMIT.
4. **`after_commit()`** for idempotent cleanup, such as deleting a rejected object.

`processed_events` is keyed by (consumer_name, event_id), so two different consumers handle the same event
independently. The `food_app` role caps an open transaction with `idle_in_transaction_session_timeout = 30 s`
(tested), so a bug that holds a transaction across slow work fails loudly instead of holding locks.

Media is the first user. `BaseUploadPipeline` now has these steps:
* `prepare()`: claim, which is its own short commit and safe to repeat (PROCESSING means resume), then the checks;
* `apply_in(uow)`: READY or REJECTED plus the files.processed outbox row, inside the framework's transaction;
* `after_commit()`: deletes a rejected object.

No transaction is held across the scan or the thumbnail work.

### 2. External side effects never run in `apply()`
**RULE (Phase 10 depends on it):** SMS, e-mail, push, HTTP calls and payments are NOT made inside `apply()`, nor
anywhere in a consumer's transaction. `apply()` writes an **outbox command** (for example `notifications.commands`)
in its transaction. The command's own consumer then calls the provider with the provider's **idempotency key**
(the command's `event_id`). A crash then never sends twice, and never loses a send that was decided.

### 3. Ordering is declared, never defaulted
Every consumer class declares `ordering = ConsumerOrdering.LAST_WRITE_WINS | COMMUTATIVE`. Class creation fails
without it.
* **LAST_WRITE_WINS** (state replacement) uses the per-aggregate high-water mark in
  `consumer_offsets_by_aggregate`, advanced by ONE atomic statement:
  ```sql
  INSERT INTO consumer_offsets_by_aggregate (consumer, aggregate_type, aggregate_id, version, updated_at)
  VALUES (:c, :t, :a, :v, now())
  ON CONFLICT (consumer, aggregate_type, aggregate_id) DO UPDATE SET version = EXCLUDED.version, updated_at = now()
   WHERE consumer_offsets_by_aggregate.version < EXCLUDED.version
  RETURNING version
  ```
  No row returned means **STALE**. The dedupe marker is still committed, so the event is settled and never
  re-evaluated, and `kafka_consumer_stale_total` counts it. It requires a DB-backed consumer; the class guard refuses
  LAST_WRITE_WINS on a plain consumer. Events without `aggregate_version` (older events, unversioned aggregates) are
  applied, with idempotency only.
* **COMMUTATIVE** (additive or order-free effects) never skips and relies on idempotency only.

| Consumer | Ordering | Why |
|---|---|---|
| `FileProcessingConsumer` (files.uploaded, group media-file-processor) | LAST_WRITE_WINS | Drives the upload's state machine; an older files.uploaded than one already applied (e.g. replayed after a reaper re-queue was handled) is stale |
| `FilesProcessedListener` (files.processed, catalog-cache-files) | COMMUTATIVE | A cache version bump: order-free, harmless twice |
| `DemoPingConsumer` (dev) | COMMUTATIVE | A counter |
| `DlqTracker` (all `.dlq`, ops.dlq-tracker) | COMMUTATIVE | Idempotent upsert per DLQ position (not a BaseKafkaConsumer: never decodes, never forwards) |
| Planned: inventory deduction (Phase 8), loyalty points | COMMUTATIVE | Additive: every event applied exactly once, any order |
| Planned: order status projections, search index (Phase 11) | LAST_WRITE_WINS | State replacement |

### 4. The producer side of the version
`aggregate_version` is read from the aggregate's **own** version column, in the same transaction as the outbox row
(`next_aggregate_version(aggregate)`: media uses `file_uploads.event_version`). That transaction therefore holds the
aggregate's row lock. Two writers serialize, so versions, outbox `seq` and commit order agree (the producer rule in
ADR 0009, demonstrated in `test_outbox_ordering.py`).

### 5. Envelope: write strict, read lenient
Producers build envelopes with `extra="forbid"`. Consumers decode ignoring unknown fields, so a consumer on version N
accepts an event from a producer already on N+1 that added an optional field (rolling deploys, expand/contract).
An unsupported `schema_version` goes to the DLQ (`UNSUPPORTED_SCHEMA`), as do undecodable bytes (`POISON`). Neither
is retried.

## Consequences
* Measured on real Kafka:
  * A worker killed with `kill -9` after its DB commit and before its offset commit: the redelivery is a DUPLICATE, so
    there is exactly one effect.
  * A broker restart in the middle of consumption: 40/40 applied exactly once.
  * v2 then v1 under LAST_WRITE_WINS: v1 is STALE. Under COMMUTATIVE: both applied.
* **Retention invariant:** dedupe markers, high-water rows and DLQ bookkeeping must outlive every possible
  redelivery: `DEDUPE_RETENTION_DAYS >= max(topic retention, DLQ replay window)`. Settings refuses anything less.
  Pruning (Phase 4b) re-checks it against the broker's REAL record lifetimes before every guarded prune: ADR 0017.
* A new DB consumer is about 30 lines: prepare, apply, ordering.

## Alternatives
* **Kafka transactions / exactly-once semantics:** these cover Kafka-to-Kafka pipelines only, not a Postgres side
  effect. Rejected for DB consumers.
* **Dedupe in Redis:** a separate store that can disagree with the DB after a crash or failover. Rejected; the
  marker shares the side effect's transaction.
* **Ordering by offset or `occurred_at`:** offsets change across partitions and replays, and clocks skew between
  producers. Rejected in favour of the aggregate's own version.
