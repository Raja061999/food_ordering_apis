# Messaging (Kafka)

> **Status:** scaffolding (1b); **transactional outbox + publisher, `processed_events`, retry/DLQ metrics and the
> first real consumers (media) since 3b-2**. Delay consumer, `dlq_replay.py`, consumer-lag metrics and outbox
> partitioning/retention: Phase 4.

**Kafka is the only queue.** Redis is never used as one.

## Topics (`app/common/static_data/kafka_topics.py`, `app/messaging/topics.py`)
`foodapp.<domain>.<name>.v1`, each with `.retry.5s`, `.retry.1m`, `.retry.10m` and `.dlq`: 12 primaries, 60
topics in total (3b-2 added `foodapp.files.processed.v1`). The broker has `auto.create.topics.enable=false`; create them with
`uv run python scripts/kafka_create_topics.py` (idempotent).

## Envelope (`app/messaging/envelope.py`)
`event_id` (UUIDv7, idempotency key), `event_type`, `schema_version`, `aggregate_type`, `aggregate_id`
(**partition key**), `occurred_at`, `producer`, `request_id`, `trace_id`, `payload`.
Headers: `event_id`, `event_type`, `request_id`, W3C `traceparent` (injected by OpenTelemetry), and on failure
`x-attempt`, `x-original-topic`, `x-last-error`, `x-not-before`, `x-dead-letter-reason`, `x-failed-at`.

## Producer (`app/messaging/producer.py`)
`acks=all`, `enable_idempotence=true`, lz4, `linger_ms=5`. Owned by worker processes. API requests never publish
directly: they write to the outbox in their transaction. `enqueue()` (batched sends, one ack future per record)
refuses to send before the producer connected: aiokafka would otherwise wait for metadata forever (measured).

## Transactional outbox (3b-2, ADR 0009)
* **Write:** `uow.add_event(OutboxMessage(...))`; `UnitOfWork.commit()` inserts `outbox_events` rows in the SAME
  transaction (default writer), with `request_id`, `trace_id` and `traceparent` of the request.
* **Publish:** `python -m workers.outbox_publisher`: per round, the oldest unpublished event of each aggregate
  (`FOR UPDATE SKIP LOCKED`, ordered by the DB sequence `seq`), sent concurrently, `published_at` set only for
  acked rows, each send bounded by `OUTBOX_PUBLISH_TIMEOUT_S`. Safe to run N replicas (no reordering; tested with
  2 publishers). PRODUCER RULE: emit an aggregate's events in the transaction holding that aggregate's row lock, or
  commit order can invert `seq` order (ADR 0009, "Per-aggregate order with N publishers").
* **Metrics** (`:OUTBOX_PUBLISHER_METRICS_PORT/metrics`, refreshed every 2 s independently of publishing):
  `outbox_backlog`, `outbox_oldest_unpublished_age_seconds`, `outbox_published_total{topic}`,
  `outbox_publish_failures_total{topic}`. Alert idea: oldest age > 60 s for 5 min.

## Events in use
| Topic | Event | Producer | Consumers (group) |
|---|---|---|---|
| `foodapp.files.uploaded.v1` | `FileUploaded` (`reason`: completed / requeued) | API (upload complete), reaper | `media-file-processor` |
| `foodapp.files.processed.v1` | `FileProcessed` (state READY / REJECTED / FAILED, reject_code) | media worker, reaper | `catalog-cache-files` |
| `foodapp.orders.events.v1` | `OrderPlaced` (key = order id; ids, amounts, lines; **no name / phone / address**); 5c: `OrderModified` (version, revision, payable, refund_due, lines) and `OrderCancelled` (version, reason, refund_due); 6a: `RefundRequested` / `RefundSucceeded` / `RefundFailed` (amount, refunds_issued, refund_due, payment_status); 7a: `OrderConfirmed` (version, lines; 7c: + channel, fulfilment, table_no: a POS order is born CONFIRMED at version 1), `OrderRejected` (reason, refund_due), `OrderStatusChanged` (from_status, status: PREPARING / READY / DELIVERED), `OrderCancelled` also by staff. **aggregate_version = orders.version after the change** (placement = 1) | checkout saga placement step (5b-1); `OrderChangeService` modify / cancel (5c); 7a: `OutletOrderService` (accept / reject / hand moves / staff cancel), the auto-reject job, the kitchen (order follows its tickets); each in the SAME transaction as the order change | `kitchen-kot` (7a, `workers.kitchen_worker`: OrderConfirmed only); `inventory-deduct` (8a, `workers.inventory_worker`: OrderStatusChanged -> PREPARING / READY / OUT_FOR_DELIVERY / DELIVERED; COMMUTATIVE with a DB-state gate: the hold's status under its lock; consumes once); `invoicing` (7c-2, `workers.billing_worker`: OrderStatusChanged -> DELIVERED only; COMMUTATIVE with a DB-state gate: issues once for an ONLINE delivered order, a duplicate or a counter sale is a no-op); notifications (Phase 10), reports (Phase 11), refunds (6a: the job reads the orders table, not the topic). Ordering contract for them: a consumer keeping an order's latest state declares LAST_WRITE_WINS on aggregate_version; a refund consumer acts once per (order_id, revision). `base_consumer` refuses a consumer class without `ordering` |
| `foodapp.inventory.events.v1` | 8a: `StockLow` (key = the stock row: outlet x item; outlet_id, item_id, on_hand, reserved, available, reorder_level; aggregate_version = the row's version), ONCE per crossing below the reorder level ; 8b-2: `WastageRecorded` (key = the entry; outlet, item, qty, reason, value, unvalued qty, transfer for TRANSIT_LOSS), `TransferDispatched` / `TransferReceived` / `TransferCancelled` (key = the transfer; outlets, status, value sent / received, per line sent / received; aggregate_version = the transfer's version); 8c-2: `BatchesExpiring` (key = the outlet; stage SOON / EXPIRED, local_date, <= 200 entries: batch, item, use-by, qty, value or null; total_count, truncated; no aggregate version: the batch's monotonic stage is the dedupe) and `LowStockDigest` (key = the outlet; local_date, <= 200 entries: on hand, reserved, expired, available, reorder / par level, target + source, on order, need, packs, supplier code; total_count, truncated; one per outlet-local day), written by the `inventory.expiry_watch` / `inventory.low_stock_digest` jobs in the transaction that advanced the stage / inserted the day's run row; 8c-1: `StockCounted` (key = the count; outlet, full, loss / gain value, needs_review, the lines that moved with qty / value / unvalued qty; aggregate_version = the count's version); 8b-1: `GoodsReceived` (key = the purchase order; receipt, number, outlet, supplier, status, total, per line item / batch / qty / cost / expiry; aggregate_version = the order's version) | `Movements.watch_levels`, in the transaction of the hold / adjustment / goods receipt that crossed; `purchasing.receiving`, in the receipt's transaction | notifications (Phase 10); valuation (8c) and the reporting read model (Phase 11) for GoodsReceived. Reorder suggestions are a read, not a consumer (ADR 0034) |
| `foodapp.payments.events.v1` | `PaymentCaptured`, `PaymentFailed` (key = payment intent id; ids, amount, status, decline code; 6b: `purpose` CHECKOUT | TOPUP with `saga_id` / `topup_id`; **carries the CHECKOUT's trace context**, not the notifying request's) | the provider's notification handler (5b-2: the mock's dev endpoint; 6a: Razorpay's signed webhook `POST /webhooks/payments/razorpay`, the Checkout verify callback and the admin verify), in the same transaction as the notification record | `checkout-payments` (`workers.payments_worker`, COMMUTATIVE + capture-wins rule, ADR 0022) |

| `foodapp.delivery.events.v1` | 9a: `DeliveryCreated` (reattempt flag), `DeliveryOffered` (offered rider), `DeliveryAssigned` (by rider / dispatcher; previous rider on a reassign), `DeliveryUnassigned`, `DeliveryPickedUp`, `DeliveryDelivered` (cod_due_paise; by dispatcher on a confirmation), `DeliveryFailed` (reason), `DeliveryCancelled` (key = delivery id; order, outlet, attempt, status, rider id, version; **no positions, no customer data**). aggregate_version = deliveries.version after the change | the delivery consumer (creation), the dispatch loop, rider actions, dispatcher commands, the order closing path; same transaction as the delivery change | 9c-2a: `rider-earnings` (DeliveryDelivered / DeliveryFailed); later: 10 notifications |
| `foodapp.kot.events.v1` | 7a: `KotCreated` (with lines), `KotAssigned`, `KotStarted`, `KotDone`, `KotVoided`, `KotReprinted`, `KotPriorityChanged` (key = KOT id; station, kot_no, business_date, status, priority, chef profile id, print_count; **no customer data**). aggregate_version = kots.version after the change (creation = 1) | the KOT consumer (creation), the kitchen service, the commands, the staff cancel (voids); same transaction as the ticket change | none yet: KDS (7b, LAST_WRITE_WINS on aggregate_version), reports (chef performance, Phase 11) |

## Consumers in use (9c-2a addition, ADR 0044; verified through real Kafka 2026-11-30: `test_rider_earnings_kafka.py`)
* `rider-earnings` (`app/modules/delivery/earnings_consumer.py`, process `workers.delivery_worker`, next to
  `delivery-dispatch`): `DeliveryDelivered` / `DeliveryFailed` of aggregate `delivery` only (everything else on the
  topic is acknowledged with no transaction). IdempotentDbConsumer, **COMMUTATIVE with a DB-state gate**: it reads the
  delivery's current row (a finished delivery and its pay facts never change) and the card in force at its
  `finished_at`, so order and duplicates do not matter. Exactly once: dedupe marker + existence check under the rider
  lock + UNIQUE (delivery_id, kind). No card in force: the delivery is parked in `rider_earnings_pending` (priced by
  the card publish or the `delivery.earnings_pending` sweep). Deliveries finished before 0046 (no stored distance) are
  acknowledged unpaid: the group starts at the earliest retained offset.
* New events on `foodapp.delivery.events.v1`, aggregate **`rider`** (key = rider id; aggregate_version = the rider
  row's version): `RiderEarningRecorded` (entry, delivery, amount, outcome, rate card), `RiderVarianceResolved`
  (variance, resolution, decision, requested / decided amount, still open), `RiderAdjustmentApproved` (adjustment,
  entry, target, amount). **Ids and amounts only: no customer data, no positions.** Consumers: none yet (9c-2b
  payouts, Phase 10 notifications, Phase 11 reports).
* 9c-2b-1 (ADR 0045): new events on `foodapp.delivery.events.v1`, aggregate **`rider_payout_batch`** (key = the batch
  id; aggregate_version = the batch row's version): `RiderPayoutDrafted` (batch, outlet, status, total, line count,
  skipped count), `RiderPayoutApproved` (consumed by `rider-payouts`, 9c-2b-2), `RiderPayoutCancelled` (cancelled or
  expired, `status` says which; the amount given back). **Ids and amounts only: no names, no account details**; a
  consumer reads the lines from the database. The `rider-earnings` consumer and the live relay ignore this aggregate.
* 9c-2b-2 (ADR 0046): `RiderPayoutCompleted` (same aggregate; + paid / failed counts and sums): the bank answered
  for every line of the batch. Ids and amounts only. Consumers: none yet (Phase 10 notifications will tell riders).
* `rider-payouts` (`app/modules/delivery/payout_consumer.py`, process `workers.delivery_worker`): RiderPayoutApproved
  -> the batch's approved lines sent to the bank (`payout_sender.send_batch`: claim, call the bank with no
  transaction open, settle each answer). COMMUTATIVE; **no dedupe marker**: the effect is idempotent by the lines'
  state (a claim takes only APPROVED lines, SKIP LOCKED) and the bank's transfer key is the line id, so a redelivery
  sends nothing. It never raises for the bank (an outage leaves the lines to the `delivery.payouts_send` job instead
  of the retry tiers); a bad payload is poison (DLQ). One run stops claiming after RIDER_PAYOUT_SEND_BUDGET_S (far
  inside the poll interval); the job sends the rest.

## Consumers in use (9a addition)
* `delivery-dispatch` (`app/modules/delivery/consumer.py`, process `workers.delivery_worker`, metrics :59110):
  `OrderStatusChanged` -> PREPARING / READY only; COMMUTATIVE with a DB-state gate (the order's current row under
  its lock: one delivery per order unless a dispatcher reattempts; duplicates and late events create nothing).
  The same process runs the DISPATCH LOOP (not a consumer: a poll of the deliveries table with FOR UPDATE SKIP LOCKED,
  replicas share it).

## Consumers in use (10a-1 addition: notifications, ADR 0048)
* `notify-sms`, `notify-email`, `notify-push`, `notify-whatsapp`, `notify-in_app` (`app/modules/notifications/consumer.py`,
  process `workers.notifications_worker`, metrics :59111; `NOTIFICATION_CHANNELS` picks which a process runs): ONE
  group per channel on foodapp.notifications.commands.v1 (the Bulkhead). Every group reads every command and acks the
  other channels' with no write; the retry tiers are shared topics read by each group's own tier groups (a retried SMS
  command is skipped the same way by the email tiers).
* Command `NotificationRequested` {delivery_id, channel, event}: written with its `notification_deliveries` row in the
  requester's transaction; event_id = delivery id; key = the recipient (one person's messages stay in order per
  channel). No contact detail, parameter or body in Kafka.
* No dedupe marker: idempotent by the row (claim under its row lock -> SENDING + lease; settled = duplicate; a running
  lease = busy -> RetryableError). COMMUTATIVE. No answer -> retry tiers with the same provider key; on the LAST
  attempt the row is FAILED (RETRIES_EXHAUSTED) before the command goes to the DLQ; a DLQ replay (x-replay-count)
  re-opens it. A refusal is an outcome (acked). A malformed command -> DLQ (NON_RETRYABLE).
* NOT through Kafka: secret-bearing messages (OTP, POS wallet code, admin invite links) are sent directly after COMMIT
  and only logged (ADR 0048 section 2).
* Guarantee: at-least-once to the provider. The simulated provider dedupes by key; a real provider without an
  idempotency key may get a message twice in the window "accepted, not yet recorded".

## Consumers in use (7b addition)
* `live-relay` (`app/live/relay.py`, process `workers.live_relay`, metrics :59107): BaseKafkaConsumer on
  foodapp.kot.events.v1 + foodapp.orders.events.v1, no dedupe table (COMMUTATIVE: frames carry the aggregate version
  and every socket drops what is not newer). It republishes KOT events on `food:{env}:live:kitchen:{outlet}` and
  order STATUS events on `food:{env}:live:order:{order}` (Redis pub/sub, fire-and-forget). A Redis failure drops the
  frame (`live_relay_total{outcome="failed"}`), never retried through Kafka; the sockets' snapshots repair it.
  **Redis is not a queue here:** nothing is stored, nothing is acknowledged.

## Consumers in use (7a addition)
* `kitchen-kot` (`app/modules/kitchen/consumer.py`, process `workers.kitchen_worker`, metrics :59106):
  IdempotentDbConsumer on foodapp.orders.events.v1. OrderConfirmed -> the order's KOTs in ONE transaction with the
  dedupe marker (order row lock -> routing -> advisory-locked numbering -> auto-assign). Every other order event is
  acknowledged with no transaction and no marker. Ordering COMMUTATIVE + a DB-state gate: tickets only for an order
  that is CONFIRMED / PREPARING under its lock (an OrderConfirmed consumed after a cancel creates nothing), idempotent
  per (order, station). An order lock timeout (ORDER_BUSY) goes through the retry tiers; a malformed event is
  NonRetryable -> DLQ.

## Consumers in use (5b-2 addition)
* `checkout-payments` (`app/modules/payments/consumer.py`, process `workers.payments_worker`): IdempotentDbConsumer.
  It applies the provider's outcome to the saga in ONE transaction (marker + intent + saga state), then runs the
  saga after the commit (placement / compensation); the recovery job covers a crash between the two. A malformed event
  is NonRetryable -> DLQ. Ordering COMMUTATIVE with an explicit rule (capture wins), because "newest wins" is the
  wrong business rule for money.

## Consumers in use (4a)
Every consumer runs its base group plus three delay groups (`{group}.retry.5s|1m|10m`) as tasks of one process
(`consumer_tasks()`), and declares its ordering (ADR 0015).
* `media-file-processor` (`app/modules/media/consumers.py`, worker `python -m workers.media_worker`):
  IdempotentDbConsumer, LAST_WRITE_WINS. `prepare` = claim + signature + scan + derivatives with NO transaction
  open; `apply` = READY / REJECTED + processed_events + files.processed in one short transaction. A sustained
  failure walks 5 s -> 1 m -> 10 m into the DLQ while the file stays PROCESSING; the reaper re-queues it later.
* `catalog-cache-files`: COMMUTATIVE. On `files.processed` for an upload used by a product, publishes
  `CatalogChanged` on the process EventBus -> catalog cache version bump in Redis (Observer across processes).
* `ops.dlq-tracker` (worker `python -m workers.kafka_monitor`): records every `.dlq` arrival in `dead_letters`.

## Operations (4a)
* **Lag**: `workers.kafka_monitor` measures every registered group FROM OUTSIDE (a stopped consumer cannot report its
  own lag): `kafka_consumer_lag{group,topic,partition}`, `kafka_consumer_oldest_unprocessed_age_seconds{...}`.
* **DLQ depth** = `dead_letters` rows still ARRIVED (arrived minus acknowledged-or-replayed): `kafka_dlq_depth{topic}`;
  arrivals `kafka_dlq_arrivals_total{topic}` (alert on rate).
* **Replay**: `scripts/dlq_replay.py --topic T --actor WHO --note WHY [--since/--until/--event-id/--error-reason/
  --limit] [--rate N] [--dry-run | --acknowledge] [--force] [--confirm-prod]`.
  * Behaviour: original key and bytes, original order per partition, throttled, back to the PRIMARY topic.
  * Records: every replayed offset (`dlq_replays`); already replayed or acknowledged messages are skipped, so a rerun
    after a crash is safe.
  * Guards: the `x-replay-count` cap (`DLQ_REPLAY_MAX_COUNT`); the window must not exceed the dedupe retention.
* **Other metrics**:
  * `kafka_consumer_outcomes_total{group,outcome}` (PROCESSED / DUPLICATE / STALE / ...)
  * `kafka_consumer_paused_partitions{group}`
  * `kafka_consumer_forward_failures_total{group,topic}`
  * `kafka_consumer_stale_total{consumer}`
* Metrics: `kafka_consumer_retries_total{group,topic}`, `kafka_consumer_dlq_total{group,topic,reason}`,
  `file_processing_duration_seconds{category,outcome}`, `file_processing_outcomes_total{category,outcome,reason}`.
  One log line per event: `media.file_processed` with event_id, file_id, outcome, reason, attempt, duration_ms.

## Retention of the bookkeeping (4b, ADR 0017)
`processed_events` (by `processed_at`), `consumer_offsets_by_aggregate` (by `updated_at`), resolved `dead_letters`
(REPLAYED / ACKNOWLEDGED, by `resolved_at`; ARRIVED is never pruned: `kafka_dlq_oldest_unresolved_age_seconds` alerts)
and `dlq_replays` are pruned hourly after `DEDUPE_RETENTION_DAYS`, ONLY while the broker's real record lifetime
(`retention.ms + segment.ms` per topic) fits in that window; otherwise the prune refuses and alerts. Published
`outbox_events` go after `OUTBOX_RETENTION_DAYS` (7); unpublished rows never.

**RULE (Phase 10):** a scheduled fan-out job (auto-cancel unpaid orders, cart reminders, expiry alerts) only FINDS
candidates and enqueues one command per entity through the outbox with a deterministic, UUIDv7-shaped `event_id`
(timestamp = scheduled_for, rest = hash of job + entity + scheduled_for); the command consumers do the work (ADR 0016
section 6).

## Consumer template (`app/messaging/base_consumer.py`)
deserialize -> `is_duplicate` -> `handle` -> `mark_processed` -> commit, with manual offset commits after each
partition batch.

| Failure | Destination |
|---|---|
| Undecodable value | `.dlq` immediately (`POISON`), original bytes kept |
| `NonRetryableError` | `.dlq` immediately (`NON_RETRYABLE`) |
| Any other exception, attempts left | next tier `.retry.5s` -> `.retry.1m` -> `.retry.10m`, `x-attempt+1`, `x-not-before` |
| Attempts exhausted (`KAFKA_MAX_ATTEMPTS=4`) | `.dlq` (`RETRIES_EXHAUSTED`) |
| Unsupported `schema_version` | `.dlq` immediately (`UNSUPPORTED_SCHEMA`) |
| Forwarding itself fails | `ForwardFailedError`: offset **not** committed, partition paused with backoff, alert |

Forwarded records keep the original value, key and headers byte-for-byte (only `x-*` protocol headers are added or
updated; the producer's `traceparent` is kept as `x-original-traceparent`).

## Guarantees
* **At-least-once.** An offset is committed only after the record was processed or durably forwarded.
  Duplicates are possible, so handlers are idempotent: `processed_events(consumer, event_id)` is inserted in the
  SAME transaction as the side effect (`app/messaging/idempotency.py`); tested: a redelivered event is a no-op, a
  consumer killed mid-pipeline resumes on redelivery and finishes.
* **Ordering per aggregate.** Same `aggregate_id` -> same partition -> processed sequentially. Not guaranteed
  across aggregates, after a retry (a retried event is processed after later events of the same aggregate),
  or across a partition-count change. Consumers declare LAST_WRITE_WINS (skip stale `aggregate_version`) or
  COMMUTATIVE (ADR 0015).
* **Delay.** Kafka has no delayed delivery: per-tier delay groups pause a partition until `x-not-before` (ADR 0006).
  Per-tier latency granularity instead of per-message timers.
* **Exactly-once EFFECT** for DB consumers (two phases, ADR 0015); tested with a real `kill -9` after the DB commit
  and before the offset commit, and with a broker restart mid-consume.
* **Publisher crash** between ack and UPDATE: the batch is published again (duplicates, never loss).

## Why polling outbox, not Debezium CDC
ADR 0009. In short: no Kafka Connect cluster or replication slot to operate for latency we do not need; the table
layout is Debezium-outbox-router compatible, so switching later is a deployment change.

## Demo
```bash
docker compose --profile core --profile messaging up -d --wait
uv run python scripts/kafka_create_topics.py
uv run python -m workers.demo_consumer &
uv run python scripts/kafka_demo_produce.py --mode ok|transient|permanent|poison
```
