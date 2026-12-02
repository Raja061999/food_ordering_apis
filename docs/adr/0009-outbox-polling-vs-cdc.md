# 0009. Transactional outbox: polling publisher, not Debezium CDC

* Status: Accepted · Date: 2026-10-03 · Phase 3b-2 (pulled forward from Phase 4 for `files.uploaded`)
* Code: `app/messaging/outbox.py`, `app/messaging/outbox_publisher.py`, `workers/outbox_publisher.py`,
  `app/core/uow.py` (default outbox writer), migration `0012`

## Context
A business change and "tell the rest of the system" must not diverge: an upload marked UPLOADED whose
`files.uploaded` event is lost is never scanned; an event for a rolled-back change makes consumers act on a ghost.
Committing to Postgres and publishing to Kafka cannot be one atomic operation. Kafka is the only queue (CLAUDE.md).

## Decision
1. **Transactional outbox.** `uow.add_event(OutboxMessage)` buffers events; `UnitOfWork.commit()` writes them to
   `outbox_events` in the SAME transaction as the change (default writer since 3b-2). Rows carry the envelope parts,
   the request's `request_id` / `trace_id` and its W3C `traceparent`.
2. **Polling publisher** (separate worker process): every round claims the OLDEST unpublished event of each
   aggregate (`seq = min(seq) per aggregate_id`) with `FOR UPDATE SKIP LOCKED`, publishes all of them
   (`acks=all`, idempotent producer, lz4, partition key = aggregate id), and sets `published_at` only for the rows
   whose ack arrived, in the same transaction that holds the locks. A second publisher instance skips locked heads and
   can never take an aggregate's next event (it is not the head), so N publishers never reorder an aggregate.
3. **Order = `seq`**, a database identity column, not the UUIDv7 id: events of one upload come from different
   processes (API, media worker, reaper), whose clocks may skew.
4. **Bounded:** each send+ack is capped (`OUTBOX_PUBLISH_TIMEOUT_S`); the producer refuses to send before it has
   connected (aiokafka otherwise waits for metadata forever, measured), so a dead broker can never hold the claim
   transaction open indefinitely. Failures increment `publish_attempts` / `last_error`; the loop backs off to 30 s.
5. **Metrics** on an independent 2 s loop: `outbox_backlog`, `outbox_oldest_unpublished_age_seconds`,
   `outbox_published_total{topic}`, `outbox_publish_failures_total{topic}`.

### Per-aggregate order with N publishers (verified in Phase 4a Part 0)
* **Publisher side: guaranteed.** A round claims only each aggregate's HEAD (lowest unpublished `seq`) with
  `FOR UPDATE SKIP LOCKED`; the next event becomes the head only after the previous one was acked AND its
  `published_at` committed, so event n+1 is never SENT before event n was ACKED, whichever publisher holds it. A claim
  that races a head's commit re-checks the row (`published_at IS NULL` fails) and takes nothing for that aggregate.
  Test: `tests/integration/test_outbox_ordering.py` (2 publishers, 20 x 15 events, random ack delays, 15 % failed
  sends re-claimed; plus real Kafka per-key order; 20/20 runs). Mutation check: without the head rule the test fails
  ("seq 161 sent before seq 141 was acked").
* **Producer side: a RULE.** `seq` is assigned at INSERT, so two transactions that emit events for the SAME aggregate
  without serializing on it can commit in the opposite order and be published inverted (demonstrated by
  `test_without_the_aggregate_row_lock_commit_order_can_invert_seq_order`). Rule: emit an aggregate's events in the
  transaction that holds that aggregate's ROW LOCK (UPDATE / SELECT ... FOR UPDATE); a second writer then blocks until
  the first commits, so seq order == commit order (`test_with_the_aggregate_row_lock_...`). Every producer today
  complies (`file_uploads` locked in complete, pipeline finish / reject, reaper). Phase 4a makes it structural:
  `aggregate_version` is read from the aggregate's own version column in that transaction.
* A send that timed out but is written later by the broker can land AFTER a newer event as a DUPLICATE of an older
  one: consumers dedupe on `event_id` (and LAST_WRITE_WINS consumers skip it as stale).

## Consequences
* At-least-once: a crash between the broker ack and the UPDATE re-publishes; every consumer dedupes on `event_id`
  (`processed_events(consumer, event_id)` written in the same transaction as the consumer's side effect).
* Kafka down never fails a request; the backlog grows and drains on recovery (live run: 3 uploads during an outage,
  backlog 3 with the oldest age climbing to 19.5 s, drained 3 s after Kafka restarted, all READY).
* Latency = poll interval when idle (0.5 s) + batch time; fine for these flows. One extra index-only query per poll.
* Retention: published rows accumulate. Phase 4 adds monthly partitions + a retention job (SPEC 2.5); until then the
  partial indexes keep the hot path small because published rows are not in them.
* One trace spans API -> outbox -> Kafka -> consumer (the publish span's parent is the stored `traceparent`).

## Alternatives
* **Debezium CDC** (read the WAL, publish rows of `outbox_events` via Kafka Connect): no polling, lower latency,
  ordering from the WAL. Rejected for now: it adds a Kafka Connect cluster, a replication slot whose lag can bloat
  WAL and fill the disk if the connector stalls, logical-replication privileges, and connector upgrades to operate,
  all for latency we do not need. The table layout is CDC-compatible (Debezium's outbox event router expects exactly
  `aggregate_type` / `aggregate_id` / `event_type` / `payload`), so switching later is a deployment change.
* **Publish from the request after COMMIT** (no outbox): loses events whenever the process dies or Kafka is down
  between the commit and the send. Rejected.
* **Kafka transactions spanning DB + Kafka:** not possible (no XA between Postgres and Kafka).
