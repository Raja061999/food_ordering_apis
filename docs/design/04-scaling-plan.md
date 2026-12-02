# Scaling plan

> **Status:** first entry (hot coupon row, 3c-1). The rest is filled in Phase 12 (what breaks at 10x/100x).

## Hot coupon row (3c-1)

**Bottleneck.** Every reserve / redeem / release of one coupon serializes on that coupon's row
(`SELECT ... FOR UPDATE`, ADR 0013). The critical section is short (lazy-expiry UPDATE on a partial index, the limit
check on the row, one INSERT, one counter UPDATE). ESTIMATE, not yet benchmarked: ~1-3 ms per critical section,
so one coupon would top out at a few hundred reservations per second (Phase 12 load test to confirm). Above that, waiters exceed `COUPON_LOCK_TIMEOUT_MS` and get 503 `COUPON_BUSY`
(retryable). Other coupons are unaffected: the contention is per row, not per table.

**Signals.** `coupon_lock_timeouts_total{op}` rising, p99 of reserve, `pg_stat_activity` waits on
`transactionid` / `tuple` for the coupons table.

**10x: shard the counter.** Split one coupon's limit into N buckets, `coupon_counter_shards(coupon_id, shard,
reserved, redeemed, capacity)` with `sum(capacity) = total_usage_limit`. A reservation picks a random shard and locks
only that row; if the shard is full, it tries the others (lowest load first) before refusing. Throughput scales with
N; the cost is that "full" is reached shard by shard (the last few uses may need several attempts), and per-user
limits need a second key (customer, coupon) row instead of a COUNT under the coupon lock. Rebalance capacity between
shards in the background.

**100x / flash sales: pre-allocated tokens.** Insert `total_usage_limit` token rows up front; a reservation claims one
with `UPDATE ... WHERE id = (SELECT id ... WHERE state = 'FREE' LIMIT 1 FOR UPDATE SKIP LOCKED) RETURNING`. No shared
hot row at all; only practical for bounded limits (thousands to low millions of tokens).

**Not Redis.** A Redis `DECR` counter would be fast, but a second source of truth that must be reconciled, and it
loses acknowledged uses on failover. Postgres stays the system of record; Redis is never a queue or a counter of record.

## TODO (Phase 12)
What breaks at 10x / 100x for the rest of the system.
