# 0006. Kafka retry topics and DLQ

* Status: Accepted (routing 1b; delay consumer 4a) · Code: `app/messaging/retry_policy.py`, `base_consumer.py`,
  `consumer_loop.py`, `topic_check.py`

## Decision
Failed records are forwarded to tiered retry topics `.retry.5s` -> `.retry.1m` -> `.retry.10m`, then `.dlq`.
Poison and `NonRetryableError` go to `.dlq` immediately. Unknown exceptions count as retryable.

## Why not retry in place
Sleeping in the consumer blocks the whole partition (head-of-line blocking) and risks `max.poll.interval.ms`
eviction and rebalance storms.

## Delay consumer (Phase 4a)
* **One consumer GROUP per tier**, `{group}.retry.5s|1m|10m`, run as tasks in the SAME worker process as the base
  group (the process count does not grow). A paused tier never holds back the primary stream, and each tier's lag is
  visible on its own.
* **`x-not-before` = now + delay x (1 +- 20 %)**, computed ONCE by the forwarder (no synchronized retry storm when a
  dependency recovers). Each tier consumer compares it with its own clock. Clock-skew tolerance: hosts are NTP-synced
  (skew far below 1 s, negligible against the 5 s tier); a host whose clock runs ahead processes a retry early by that
  skew and never loses it. Compressed in tests with `KAFKA_RETRY_DELAY_SCALE` (refused in prod).
* **Not-due head record:** pause THAT partition, seek back to it, and resume at `x-not-before`. Other partitions keep
  flowing, and the loop keeps polling with a short timeout while paused, so no rebalance happens even when every
  partition stays paused longer than `max.poll.interval.ms` (tested: 6 s paused against a 3 s interval, 15 polls,
  0 rebalances).
* **Commits:** only offsets of fully processed or durably forwarded records. The rebalance listener waits for the
  in-flight record, then commits those offsets for the revoked partitions. Assignor: RoundRobinPartitionAssignor
  (eager).
* **Forward failure** (tier / DLQ publish fails): no commit, seek back, pause the partition with exponential backoff
  (`KAFKA_FORWARD_FAILURE_BACKOFF_S`, max 60 s), ERROR log and `kafka_consumer_forward_failures_total` (alert on
  any). A broker that is briefly unreachable for a COMMIT defers the commit to the next batch.
* **Forwarding keeps the original bytes and headers** (value, key and every header; only `x-*` protocol headers are
  added or updated; the producer's `traceparent` is kept as `x-original-traceparent`). Unknown JSON fields survive to
  the DLQ (tested).
* **Topic configuration is validated** by `scripts/kafka_create_topics.py` (`--fix`) and by every consumer loop
  before it consumes:
  * retry retention >= 1 day (registry: 3 days, far above the 10-minute tier);
  * DLQ retention >= 14 days;
  * `cleanup.policy=delete`;
  * retry partitions == primary partitions.

  Measured ladder (scale 0.01, so the 50 ms / 600 ms / 6 s delays have +-20 % jitter): gaps between attempts 0.52 s,
  1.03 s and 5.08 s, then the DLQ; no attempt ran before its `x-not-before`.

## Consequences
A retried event is processed after newer events of the same aggregate, so handlers must tolerate reordering (ADR
0015: LAST_WRITE_WINS consumers skip stale versions; COMMUTATIVE consumers are order-free). Latency granularity is
per tier, not per message.
