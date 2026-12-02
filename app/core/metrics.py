"""
PURPOSE:    Prometheus metrics (SPEC 2.3 / 2.11), kept deliberately small until the Phase 12 dashboards:
              http_requests_total{method,route,status}
              http_request_duration_seconds{method,route}           (histogram)
              db_query_duration_seconds{operation}                   (histogram)
              revocation_mirror_failures_total{operation}            (customer revocation not mirrored to Redis)
              permission_cache_invalidation_failures_total{scope}     (RBAC change not propagated to the cache)
LAYER:      core / observability
DEPENDS ON: prometheus-client
USED BY:    core.middleware.access_log (HTTP), core.db_profiler (DB), modules.auth.revocation (mirror failures),
            api.metrics (exposition)

RULE: LOW-CARDINALITY labels only. `route` is the route TEMPLATE (`/api/v1/admin/users/{admin_id}`), never the raw
      path; unmatched requests are labelled "unmatched". Never a user id, email, token or IP.

Multiprocess (Gunicorn with several Uvicorn workers): each worker has its own in-memory registry, so a scrape would
see only the worker that answered. Set PROMETHEUS_MULTIPROC_DIR to an empty, writable directory (wiped on every
deploy) BEFORE the workers start; prometheus-client then writes per-process files there, and api.metrics serves a
MultiProcessCollector that aggregates them. Add `child_exit` in gunicorn.conf.py calling
`prometheus_client.multiprocess.mark_process_dead(worker.pid)`. Single-process (uvicorn) needs nothing.
"""

from __future__ import annotations

from prometheus_client import Counter, Gauge, Histogram

UNMATCHED_ROUTE = "unmatched"

HTTP_REQUESTS = Counter(
    "http_requests_total",
    "HTTP requests by method, route template and status code.",
    ["method", "route", "status"],
)
HTTP_DURATION = Histogram(
    "http_request_duration_seconds",
    "HTTP request latency by method and route template.",
    ["method", "route"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0),
)
DB_QUERY_DURATION = Histogram(
    "db_query_duration_seconds",
    "SQL statement latency by operation (first SQL keyword).",
    ["operation"],
    buckets=(0.0005, 0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 1.0),
)
REVOCATION_MIRROR_FAILURES = Counter(
    "revocation_mirror_failures_total",
    "Customer revocations committed to Postgres but NOT mirrored to Redis after all retries.",
    ["operation"],
)

PERMISSION_CACHE_INVALIDATION_FAILURES = Counter(
    "permission_cache_invalidation_failures_total",
    "RBAC changes committed to Postgres whose permission-cache invalidation failed after all retries.",
    ["scope"],
)

CACHE_REQUESTS = Counter(
    "cache_requests_total",
    "Read-through cache lookups. result: hit | miss | error (Redis unavailable -> served from Postgres).",
    ["cache", "op", "result"],
)
CATALOG_CACHE_INVALIDATION_FAILURES = Counter(
    "catalog_cache_invalidation_failures_total",
    "Catalog version bumps that failed (stale reads bounded by CATALOG_CACHE_TTL_S).",
    ["scope"],
)

# ---------------------------------------------------------------- outbox + consumers (3b-2)
OUTBOX_BACKLOG = Gauge("outbox_backlog", "Unpublished rows in outbox_events (refreshed by the publisher).")
OUTBOX_OLDEST_AGE = Gauge(
    "outbox_oldest_unpublished_age_seconds", "Age of the oldest unpublished outbox event (0 when empty)."
)
OUTBOX_PUBLISHED = Counter("outbox_published_total", "Outbox events acknowledged by Kafka.", ["topic"])
OUTBOX_PUBLISH_FAILURES = Counter("outbox_publish_failures_total", "Outbox publish attempts that failed.", ["topic"])
KAFKA_CONSUMER_RETRIES = Counter(
    "kafka_consumer_retries_total", "Records forwarded to a retry tier.", ["group", "topic"]
)
KAFKA_CONSUMER_DLQ = Counter("kafka_consumer_dlq_total", "Records dead-lettered.", ["group", "topic", "reason"])
KAFKA_CONSUMER_OUTCOMES = Counter(
    "kafka_consumer_outcomes_total", "Records by outcome (PROCESSED, DUPLICATE, STALE, ...).", ["group", "outcome"]
)
DB_TRANSIENT_RETRIES = Counter(
    "db_transient_retries_total", "Transactions re-run after a transient DB error.", ["reason", "outcome"]
)
DB_TRANSIENT_ERRORS = Counter(
    "db_transient_errors_total", "Transient DB errors surfaced as 503 + Retry-After.", ["reason"]
)
KAFKA_CONSUMER_FORWARD_FAILURES = Counter(
    "kafka_consumer_forward_failures_total",
    "Retry / DLQ forwards that FAILED (partition paused, offset not committed): alert on any.",
    ["group", "topic"],
)
KAFKA_CONSUMER_PAUSED_PARTITIONS = Gauge(
    "kafka_consumer_paused_partitions", "Partitions currently paused (delay tiers, forward backoff).", ["group"]
)
KAFKA_CONSUMER_STALE = Counter(
    "kafka_consumer_stale_total", "LAST_WRITE_WINS events skipped as not newer than the high-water.", ["consumer"]
)
# Exported by the SEPARATE Kafka monitor worker (a stopped consumer cannot report its own lag).
KAFKA_CONSUMER_LAG = Gauge("kafka_consumer_lag", "End offset - committed offset.", ["group", "topic", "partition"])
KAFKA_CONSUMER_OLDEST_AGE = Gauge(
    "kafka_consumer_oldest_unprocessed_age_seconds",
    "Age of the oldest record not yet committed by the group (0 = caught up).",
    ["group", "topic", "partition"],
)
KAFKA_DLQ_DEPTH = Gauge(
    "kafka_dlq_depth", "DLQ messages ARRIVED and neither acknowledged nor replayed (dead_letters table).", ["topic"]
)
KAFKA_DLQ_ARRIVALS = Counter("kafka_dlq_arrivals_total", "Messages that arrived in a DLQ (alert on rate).", ["topic"])
FILE_PROCESSING_DURATION = Histogram(
    "file_processing_duration_seconds",
    "Post-processing time per file (hash + scan + derivatives).",
    ["category", "outcome"],
    buckets=(0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120),
)
FILE_PROCESSING_OUTCOMES = Counter(
    "file_processing_outcomes_total", "Post-processing outcomes.", ["category", "outcome", "reason"]
)
COUPON_VALIDATIONS = Counter(
    "coupon_validations_total", "Coupon codes evaluated by the validate endpoint.", ["result"]
)  # result: applied | invalid (uniform) | <specific reason, lower-case> | locked
COUPON_REDEMPTION_OPS = Counter(
    "coupon_redemption_ops_total", "Reserve / redeem / release outcomes.", ["op", "outcome"]
)
COUPON_OVER_LIMIT_REDEMPTIONS = Counter(
    "coupon_over_limit_redemptions_total",
    "Paid orders whose expired reservation could not be re-acquired within the limit and were HONOURED anyway.",
)
COUPON_THROTTLE_FALLBACK = Counter(
    "coupon_throttle_fallback_total",
    "Validate-lockout operations served by the in-process fallback (Redis down), or failed open.",
    ["op", "outcome"],
)  # op: check | record; outcome: fallback | fail_open
FEATURE_FLAG_EVALUATIONS = Counter(
    "feature_flag_evaluations_total",
    "Feature-flag evaluations. Bounded labels: `flag` = a registry key or 'unregistered'; `reason` = a FlagReason.",
    ["flag", "reason"],
)
FEATURE_FLAG_SNAPSHOT_AGE = Gauge(
    "feature_flag_snapshot_age_seconds",
    "Seconds since this process last loaded the flag snapshot from Postgres (-1 = never loaded: coded defaults).",
)
FEATURE_FLAG_REFRESH_FAILURES = Counter(
    "feature_flag_refresh_failures_total", "Snapshot refresh failures (last-known-good kept).", ["source"]
)  # source: postgres | redis_poll | redis_pubsub
COUPON_LOCK_TIMEOUTS = Counter("coupon_lock_timeouts_total", "Coupon row lock waits that hit lock_timeout.", ["op"])
# Checkout saga (Phase 5b, ADR 0011). Alert rules: docker/prometheus/alerts/checkout.yml.
CHECKOUT_SAGA_OUTCOMES = Counter(
    "checkout_saga_outcomes_total",
    "Checkout sagas that reached a terminal state; `failure` is the compensation reason ('' for COMPLETED).",
    ["outcome", "failure"],
)
CHECKOUT_STEP_RETRIES = Counter(
    "checkout_saga_step_retries_total",
    "Saga steps retried in place after a transient DB condition (deadlock_detected must stay 0: a lock-order bug).",
    ["reason"],
)
PAYMENT_OUTCOMES = Counter(
    "payment_outcomes_total",
    "Payment outcomes applied to checkout sagas (captured / failed / reconciled_captured / reconciled_timed_out).",
    ["outcome"],
)
PAYMENT_LATE_CAPTURES = Counter(
    "payment_late_captures_total",
    "Payments captured AFTER their checkout gave up: kept as CAPTURED + needs_refund (refunded by the 6a job).",
)
REFUND_OUTCOMES = Counter(
    "refund_outcomes_total",
    "6a refunds by outcome (requested / succeeded / pending / failed / retry_later / blocked / wrong_provider).",
    ["kind", "outcome"],
)
WALLET_LEDGER_DRIFT = Gauge(
    "wallet_ledger_drift", "6b: wallet ledger problems found by the daily verification (must stay 0). Alerted."
)
PAYMENT_WEBHOOKS = Counter(
    "payment_webhooks_total",
    "6a provider webhooks by outcome (accepted / duplicate / bad_signature / too_old / malformed / ignored).",
    ["provider", "outcome"],
)
CHECKOUT_LOCK_UNAVAILABLE = Counter(
    "checkout_lock_unavailable_total", "Checkouts that ran WITHOUT the Redis lock because Redis was unreachable."
)
# Scheduler (Phase 4b, ADR 0016). Label `job_name`, never `job`: Prometheus owns `job` (the scrape job) and would
# rename ours to `exported_job`. Alert rules: docker/prometheus/alerts/scheduler-retention.yml.
SCHEDULER_IS_LEADER = Gauge("scheduler_is_leader", "1 while this process holds the scheduler leader lock.", ["lock"])
SCHEDULER_HEARTBEAT_FAILURES = Counter(
    "scheduler_heartbeat_failures_total", "Leader heartbeats that failed; each one is a step-down.", ["lock", "reason"]
)  # reason: timeout | lost (lock no longer ours) | connection (session gone, e.g. idle_session_timeout)
SCHEDULER_LOCK_EPOCH = Gauge("scheduler_lock_epoch", "Fencing epoch of this process's current leadership.", ["lock"])
SCHEDULER_JOB_RUNS = Counter("scheduler_job_runs_total", "Scheduled job runs by outcome.", ["job_name", "outcome"])
# outcome: succeeded | failed | timed_out | cancelled | lock_lost | skipped_overlap | skipped_locked | fenced
SCHEDULER_JOB_DURATION = Histogram(
    "scheduler_job_duration_seconds",
    "Wall time of a scheduled job run.",
    ["job_name"],
    buckets=(0.05, 0.1, 0.5, 1, 5, 15, 30, 60, 120, 300, 600),
)
SCHEDULER_JOB_LAG = Histogram(
    "scheduler_job_lag_seconds",
    "Start (DB clock) minus scheduled_for.",
    ["job_name"],
    buckets=(0.1, 0.5, 1, 2, 5, 15, 60, 300, 900, 3600),
)
SCHEDULER_MISSED_RUNS = Counter(
    "scheduler_missed_runs_total", "Slots skipped by the misfire policy (overdue past the grace).", ["job_name"]
)
SCHEDULER_JOB_CONSECUTIVE_FAILURES = Gauge(
    "scheduler_job_consecutive_failures",
    "Latest runs of the job that failed in a row (from scheduler_runs).",
    ["job_name"],
)
RETENTION_ROWS_PRUNED = Counter("retention_rows_pruned_total", "Rows deleted by retention jobs.", ["table"])
RETENTION_REFUSED = Counter(
    "retention_refused_total", "Prune runs refused before deleting anything.", ["table", "reason"]
)  # reason: invariant (dedupe window shorter than a topic's lifetime) | kafka_unreachable
RETENTION_INVARIANT_OK = Gauge(
    "retention_dedupe_invariant_ok", "1 = dedupe retention covers the longest ACTUAL record lifetime on the broker."
)
RETENTION_DEDUPE_WINDOW = Gauge("retention_dedupe_window_seconds", "DEDUPE_RETENTION_DAYS in seconds.")
KAFKA_MAX_RECORD_LIFETIME = Gauge(
    "kafka_max_record_lifetime_seconds", "Longest lifetime a record can have on the broker: retention.ms + segment.ms."
)
KAFKA_DLQ_OLDEST_UNRESOLVED_AGE = Gauge(
    "kafka_dlq_oldest_unresolved_age_seconds", "Age of the oldest ARRIVED (unresolved) dead letter.", ["topic"]
)
COUPON_COUNTER_DRIFT = Gauge("coupon_counter_drift", "Coupons whose counters differ from a recount (daily verify).")

_SQL_OPERATIONS = frozenset({"SELECT", "INSERT", "UPDATE", "DELETE", "WITH", "BEGIN", "COMMIT", "ROLLBACK"})


def sql_operation(statement: str) -> str:
    """Bounded label for a SQL statement: its first keyword if known, else OTHER."""
    keyword = statement.lstrip().split(None, 1)[0].upper() if statement.strip() else ""
    return keyword if keyword in _SQL_OPERATIONS else "OTHER"


# ---- 7b: live streams
LIVE_CONNECTIONS = Gauge("live_connections", "7b: open live-stream WebSockets in this process.", ["stream"])
LIVE_FRAMES = Counter(
    "live_frames_total",
    "7b: live frames by outcome (sent / stale / slow_client / dropped_no_socket).",
    ["stream", "outcome"],
)
LIVE_CLOSES = Counter("live_closes_total", "7b: live sockets closed by the server, by reason.", ["stream", "reason"])
LIVE_RELAY = Counter(
    "live_relay_total",
    "7b: events relayed from Kafka to Redis pub/sub (published / skipped / failed).",
    ["stream", "outcome"],
)
LIVE_HUB_UP = Gauge("live_hub_subscribed", "7b: 1 while this process's Redis pub/sub subscription is live, else 0.")
LIVE_LOCATION_FANOUT = Counter(
    "live_location_fanout_total",
    "9b-2: rider pings fanned out to the live streams after commit (published / no_listener / throttled / failed).",
    ["outcome"],
)

# ---- 8c-2: expired stock, expiry alerts, low-stock digests, inventory drift (no per-user labels)
INVENTORY_EXPIRED_CONSUMED = Counter(
    "inventory_expired_consumed_total",
    "8c-2: units consumed from an EXPIRED batch because a hold placed before its use-by midnight outlived the usable "
    "stock (the last-resort path; should stay ~0).",
)
INVENTORY_EXPIRY_ALERTS = Counter(
    "inventory_expiry_alerts_total", "8c-2: batches whose expiry stage advanced (one alert each).", ["stage"]
)
INVENTORY_EXPIRY_BACKLOG = Gauge(
    "inventory_expiry_unalerted_expired_batches",
    "8c-2: batches with stock left, past their use-by date, whose EXPIRED alert is not out yet (after the last run).",
)
INVENTORY_DIGESTS_SENT = Counter("inventory_digests_sent_total", "8c-2: low-stock digests written to the outbox.")
INVENTORY_UNBATCHED_DRIFT = Gauge(
    "inventory_unbatched_drift_items",
    "8c-2: stock rows whose on_hand differs from the sum of their batches (verify_inventory; must be 0).",
)

OVERLAY_CACHE_HITS = Counter(
    "overlay_cache_hits_total", "8c-3b: menu stock-overlay states served from Redis (flag STOCK_OVERLAY_CACHE on)."
)
OVERLAY_CACHE_MISSES = Counter(
    "overlay_cache_misses_total",
    "8c-3b: overlay states computed (no entry under the current versions), by outcome: stored | discarded (the "
    "versions moved during the compute: never stored) | redis_down (the fresh 8c-3a path served).",
    ["outcome"],
)
OVERLAY_BUMPS = Counter(
    "overlay_bumps_total",
    "8c-3b: overlay version bumps after commit, by reason (hold / release / adjust / wastage / transfer / count / "
    "receipt / expired_consumed / expiry / recipe / combo) and scope (outlet / global).",
    ["reason", "scope"],
)
OVERLAY_BUMPS_SKIPPED = Counter(
    "overlay_bumps_skipped_total",
    "8c-3b: stock moves that changed free stock without crossing any menu threshold (no bump needed), by path.",
    ["path"],
)
OVERLAY_BUMP_FAILURES = Counter(
    "overlay_bump_failures_total",
    "8c-3b: bumps that could not be applied (Redis down after commit, or a session without a bumper): the overlay "
    "TTL (STOCK_OVERLAY_CACHE_TTL_S) bounds the staleness.",
    ["cause"],
)
OVERLAY_DRIFT = Gauge(
    "overlay_drift",
    "8c-3b: outlets whose cached overlay differs from a fresh compute at the last verify_menu_overlay run.",
)

RIDER_LOCATION_PARTITIONS_AHEAD_GAUGE = Gauge(
    "rider_location_partitions_ahead",
    "9b-1: month partitions of rider_locations that exist AFTER the current month (alert below 1: inserts for next "
    "month would fail).",
)
# ---- 9c-1: COD cash (ADR 0043). No per-rider labels (cardinality, and a rider's cash is not a metric label).
RIDER_CASH_DEPOSITS = Counter(
    "rider_cash_deposits_total",
    "9c-1: rider cash deposits taken into a POS drawer, by mode (SETTLE / PARTIAL).",
    ["mode"],
)
RIDER_CASH_VARIANCES = Counter(
    "rider_cash_variance_total",
    "9c-1: SETTLE deposits whose count differed from the balance, by direction (SHORT / OVER).",
    ["direction"],
)
RIDER_CASH_VARIANCE_PAISE = Counter(
    "rider_cash_variance_paise_total", "9c-1: absolute paise of deposit variances, by direction.", ["direction"]
)
RIDERS_HOLDING_CASH = Gauge("riders_holding_cash", "9c-1: riders holding COD cash now (set by the hourly aging job).")
RIDERS_CASH_HELD_TOO_LONG = Gauge(
    "riders_cash_held_too_long",
    "9c-1: riders holding COD cash longer than RIDER_CASH_MAX_HOLD_HOURS now (set by the hourly aging job).",
)
RIDER_CASH_HELD_TOO_LONG_ALERTS = Counter(
    "rider_cash_held_too_long_alerts_total", "9c-1: riders newly flagged as holding cash too long (once per holding)."
)
RIDER_CASH_LIMIT_BLOCKS = Counter(
    "rider_cash_limit_blocks_total",
    "9c-1: COD deliveries refused to a rider at the cash limit, by where (accept / assign); override = let through "
    "with dispatch:override_cash_limit.",
    ["at"],
)
RIDER_CASH_DRIFT = Gauge(
    "rider_cash_drift", "9c-1: problems found by the rider cash verification (stored balances vs the ledger, links)."
)
RIDER_EARNINGS = Counter(
    "rider_earnings_total",
    "9c-2a: finished deliveries handled by the rider pay path, by outcome (delivered / failed / failed_unproven: a "
    "failure with no proof of an attempt at the door, paid 0 / pending: no rate card in force, parked in "
    "rider_earnings_pending / legacy: finished before 9c-2a, never paid).",
    ["outcome"],
)
RIDER_EARNINGS_PENDING = Gauge(
    "rider_earnings_pending",
    "9c-2a: finished deliveries waiting for a rate card (rider_earnings_pending rows; set by the pending sweep).",
)
RIDER_EARNINGS_PENDING_OLDEST_SECONDS = Gauge(
    "rider_earnings_pending_oldest_seconds",
    "9c-2a: age of the oldest delivery waiting for a rate card (0 = none; set by the pending sweep).",
)
RIDER_EARNINGS_PAISE = Counter("rider_earnings_paise_total", "9c-2a: paise earned by riders (EARNING rows).")
RIDER_VARIANCE_RESOLUTIONS = Counter(
    "rider_variance_resolutions_total", "9c-2a: deposit variances resolved, by decision.", ["decision"]
)
RIDER_VARIANCE_RESOLVED_PAISE = Counter(
    "rider_variance_resolved_paise_total",
    "9c-2a: shortfall paise resolved, by decision (DEDUCT / WAIVE).",
    ["decision"],
)
RIDER_ADJUSTMENTS = Counter(
    "rider_adjustments_total",
    "9c-2a: rider adjustments decided, by target and decision (approved / rejected / expired).",
    ["target", "decision"],
)
RIDER_PAYOUTS = Counter(
    "rider_payouts_total",
    "9c-2b-1: rider payout events: account_set / drafted / approved / cancelled / expired (batches; account_set: "
    "accounts; 9c-2b-2: account_rejected / account_bank_unavailable: the bank refused / did not answer a "
    "registration).",
    ["event"],
)
RIDER_PAYOUT_PAISE = Counter(
    "rider_payout_paise_total",
    "9c-2b-1: paise in payout batches, by event (drafted: taken from balances / approved / cancelled and expired: "
    "given back; 9c-2b-2: paid: the bank moved it / failed: the bank refused it, given back).",
    ["event"],
)
RIDER_PAYOUT_LINES = Counter(
    "rider_payout_lines_total",
    "9c-2b-2: rider payout lines handled by the sender, by outcome (paid / failed: the bank refused, the money went "
    "back / pending: accepted, not settled / unknown: no answer, asked again later / released: claimed but never sent "
    "/ already: settled by someone else / mismatch: the bank reported another amount).",
    ["outcome"],
)
RIDER_PAYOUT_LINES_STUCK = Gauge(
    "rider_payout_lines_stuck",
    "9c-2b-2: payout lines of batches approved over RIDER_PAYOUT_STUCK_ALERT_MINUTES ago with no answer from the bank "
    "yet (set by the delivery.payouts_send job).",
)
RIDER_EARNINGS_DRIFT = Gauge(
    "rider_earnings_drift",
    "9c-2a: problems found by the rider earnings verification (balances, recomputed pay, deductions, adjustments).",
)
RIDER_LOCATION_FIXES = Counter(
    "rider_location_fixes_total",
    "9b-1: GPS fixes received, by outcome: stored | duplicate (same rider + device time) | too_old (skipped).",
    ["outcome"],
)

ADD_TO_CART_REJECTED = Counter(
    "add_to_cart_rejected_total",
    "8c-3a: add-to-cart / quantity raises refused, by reason (OUT_OF_STOCK, or the line's unavailable reason).",
    ["reason"],
)

NOTIFICATION_DELIVERIES = Counter(
    "notification_deliveries_total",
    "10a-1: notification deliveries settled by the channel senders, by channel and outcome (sent / failed / expired "
    "/ skipped / released: the breaker was open, the call never made / unknown: no answer, retried / duplicate: "
    "already settled or claimed by another consumer).",
    ["channel", "outcome"],
)
NOTIFICATION_SEND_SECONDS = Histogram(
    "notification_send_seconds",
    "10a-1: duration of one provider call per channel (validate + render + send; the bulkhead wait included).",
    ["channel"],
    buckets=(0.01, 0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10),
)
NOTIFICATION_IN_FLIGHT = Gauge(
    "notification_provider_in_flight",
    "10a-1: provider calls in flight per channel in this process (the bulkhead's used slots).",
    ["channel"],
)
NOTIFICATION_DELIVERIES_STUCK = Gauge(
    "notification_deliveries_stuck",
    "10a-1: deliveries QUEUED / SENDING for over NOTIFICATION_STUCK_MINUTES, by channel (set by the "
    "notifications.stuck_check job: the outbox publisher or a channel's consumers are not keeping up).",
    ["channel"],
)
