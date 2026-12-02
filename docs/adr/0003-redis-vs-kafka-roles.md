# 0003. Redis vs Kafka roles

* Status: Accepted · Date: 2026-10-01

## Decision
* **Kafka** is the only queue / event backbone: domain events, commands, retries, DLQ, scheduled jobs.
* **Redis** is ephemeral coordination: cache-aside, rate limits, locks, OTP, JWT blacklist, idempotency keys,
  feature flags, WebSocket pub/sub fan-out. Never a queue (no lists, no streams as work queues).

## Why
Kafka gives durable, replayable, partition-ordered logs with consumer groups (Bulkhead per channel) and
retention for replay. Redis queues lose data on failover or eviction (`allkeys-lru` in dev) and have no replay.
Losing Redis must only degrade the system (cache misses, rate limiter fail-open), never lose work.

## Consequences
Two systems to operate. Every Redis key has a TTL or is rebuildable from Postgres.
