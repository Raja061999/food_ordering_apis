# 0041. Rider location history: monthly partitions owned by SQL functions, batched ingest (9b-1)

* Status: Accepted · Date: 2026-11-17 · Phase 9b-1 (9b-2: live streams + ETA)
* Code:
  * migration `0044` (`rider_locations` + `rider_location_partitions_ensure` / `_drop`);
  * `delivery/riders.py` (`report_fixes`), `delivery/partitions.py` (the job), `delivery/facade.py` (`track`);
  * routes: `router_rider` (`POST /rider/locations`), `router_admin` (`GET .../deliveries/{id}/track`);
  * job `delivery.location_partitions`; `alembic/env.py` (skips partition children); alert `RiderLocationPartitionMissing`.
* Tests: `test_rider_locations.py` (7), the alert's promtool test, the updated delivery statement pins.

## Context
SPEC 2.5 / 2.10 ask for rider pings in a monthly-partitioned table with BRIN. It is the project's first partitioned
table: the lifecycle (create ahead, drop after retention) has to be automatic, safe at month boundaries, and run by a
DML-only application role.

## Decision

### 1. The table
* `rider_locations (rider_id, recorded_at, location, accuracy_m, speed_kmh, received_at)`.
* `PARTITION BY RANGE (recorded_at)`, one partition per UTC month, named `rider_locations_yYYYYmMM`.
* PK `(rider_id, recorded_at)`: it serves the track reads, and a repeated device timestamp is the same fix, so a
  retried batch is harmless (`ON CONFLICT DO NOTHING`).
* BRIN on `recorded_at`, for time-range scans of an append-only, time-ordered table. A FK to `riders`.
* **No DEFAULT partition:** creating a month later would have to scan it. Instead the ingest guarantees every
  accepted fix falls inside a kept month (section 3).

### 2. One definition of the partition lifecycle, in SQL
* `rider_location_partitions_ensure(months_ahead)` makes sure the previous, current and next N UTC months exist.
  * Each new month is built as a plain table, with a CHECK matching its bounds, then ATTACHed. ATTACH takes SHARE
    UPDATE EXCLUSIVE on the parent, so inserts keep running, and the CHECK lets it skip the validation scan.
  * Month arithmetic is done on UTC timestamps without a zone, never in the session's TimeZone. It is tested from an
    America/New_York session.
* `rider_location_partitions_drop(keep_days)` detaches and drops months that ended before
  `now() - RIDER_LOCATION_RETENTION_DAYS` (90). This takes a brief ACCESS EXCLUSIVE; the job sets `lock_timeout`
  2 s and simply retries on its next run.
* The migration calls `ensure(2)`. The scheduled job `delivery.location_partitions` (every 6 h) calls both and sets
  the gauge `rider_location_partitions_ahead`. The alert fires below 1 for an hour.
* **Found by the job's test:**
  * The application role is DML-only (`docker/postgres/init`), so the DDL failed with "must be owner".
  * Both functions are now `SECURITY DEFINER` with `search_path` pinned, EXECUTE revoked from PUBLIC and granted to
    `food_app` only. The app runs exactly this DDL as the table's owner, nothing else.
* Alembic ignores the children (`include_object`): the parent is in the metadata, the months never are.

### 3. Ingest: a batch, one history statement
* `POST /rider/locations` takes up to `RIDER_LOCATION_BATCH_MAX` (50) fixes; a phone buffers while moving or
  offline.
* One `INSERT ... SELECT FROM unnest(...) ON CONFLICT DO NOTHING` stores them, and the newest fix updates the latest
  position (rider_positions, newest device time wins).
* 5 statements for 1 fix or 50.
* Validation:
  * a fix older than `RIDER_LOCATION_MAX_AGE_H` (24 h) is skipped, so it always lands in a kept month (the previous
    month exists);
  * a fix more than `DELIVERY_POSITION_FUTURE_S` ahead refuses the batch (a broken clock).
* The response counts stored / duplicate / too old (metric `rider_location_fixes_total{outcome}`).
* 9a's `PUT /rider/position` is a batch of one, so it also lands in the history (+1 statement, pinned 5).

### 4. Reads: a delivery's track, pruned
* `GET /outlets/{o}/deliveries/{d}/track` (dispatchers, `delivery:read`) returns the rider's fixes from the
  assignment to the delivery's end, at most `RIDER_TRACK_MAX_POINTS`, with `truncated`.
* An active delivery's window is OPEN-ended. A device clock slightly ahead, which is allowed, must not hide the newest
  fixes; the test found exactly that with the first version, which capped at `now()`.
* The rider id plus a time range prunes to the months of the window (EXPLAIN in `docs/explain/phase9b1_locations.md`).
* PII: a person's movements, shown to that outlet's dispatchers only. They are never logged and are kept 90 days.
  The customer's live view is 9b-2.

## Consequences
* Every position write stores history (one more statement than in 9a).
* The job must run at least once a month. It runs every 6 h, keeps 2 months ahead, and alerts.
* Not here: live streams, ETA and the rider's offer push (9b-2); downsampling old tracks; geofencing.
