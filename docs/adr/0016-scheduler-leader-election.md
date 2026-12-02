# 0016. Scheduler: leader election on a session advisory lock, fenced runs, in-process jobs

* Status: Accepted · Date: 2026-10-18 · Phase 4b
* Code:
  * `app/scheduler/leader.py` (LeaderLock, `holding`), `runs.py` (fenced RunStore), `scheduler.py` (Scheduler),
    `schedules.py` (Every, DailyAt), `jobs.py` (job contract, `execute_job`, `job_lock`, timed sessions),
    `registry.py` (the jobs), `runtime.py` (wiring + `run_manually`), `models.py`; `workers/scheduler.py`
  * migration `0016` (`scheduler_leader`, `scheduler_runs`); settings `SCHEDULER_*`
  * alert rules `docker/prometheus/alerts/scheduler-retention.yml` (+ promtool tests)
* Tests:
  * `tests/integration/test_scheduler_leader.py` (dedicated session, kill -9, SIGSTOP with and without the real
    Scheduler, hung heartbeat), `tests/integration/leader_worker.py` (the real leader process)
  * `tests/integration/test_scheduler_runs.py` (two leaders on one slot, stale epoch, takeover, overlap, crash,
    misfires, statement / job timeouts, job lock)
  * `tests/unit/test_scheduler_leader_unit.py`, `tests/unit/test_scheduler_schedules.py`, `tests/infra/test_alert_rules.py`

## Context
Maintenance jobs need to run on a schedule, and each run needs exactly ONE runner. These jobs are stale-upload
cleanup, the PROCESSING reaper, coupon reservation expiry, counter verification and retention pruning. Until now
they were cron scripts. Several scheduler replicas give availability, but they must not run the same job at once.
The failure that matters is not a crash, because a crash is easy to detect. It is a **frozen** leader: SIGSTOP, a VM
pause, a long GC or a network black hole. Its TCP connection stays open, so anything tied to the connection is held
forever. When the leader wakes up, it still believes it is the leader.

## Decision

### 1. The lock: a session advisory lock on ONE dedicated connection
* `pg_try_advisory_lock(3, hash("leader:<name>"))`. Namespace 3 is `AdvisoryNamespace.SCHEDULER_LEADER`, the
  two-int form. Postgres releases it when the session ends, for whatever reason; there is no TTL to tune.
* **Dedicated connection.** The lock is held on a plain asyncpg connection outside the SQLAlchemy pool, with
  `application_name = 'scheduler-lock'` so it is visible in `pg_stat_activity`. Jobs never use this session: they
  run on the pool.
* **Direct DSN: `SCHEDULER_DATABASE_URL`.** It must NOT go through PgBouncer in transaction mode. There, every
  statement may run on a different server backend. The lock would be taken on one backend, could be "held" on a
  connection that another client then uses, and is not visible to the next statement. Production refuses to start
  without `SCHEDULER_DATABASE_URL`; dev and test fall back to `DATABASE_URL`. PgBouncer in **session** mode would
  work, but it adds nothing for one connection per replica, so the rule is simply "direct".
* **Self-check.** Right after acquiring, and in every heartbeat, the leader verifies in `pg_locks` that the lock is
  held by `pg_backend_pid()` of the session answering the statement. Behind a transaction pooler this fails, and
  acquisition raises `LockSessionError` instead of silently electing a leader that does not hold anything.

### 2. Zombie leader: `idle_session_timeout` + heartbeat
The lock session sets three settings as startup parameters:

| Setting | Value | Purpose |
|---|---|---|
| `idle_session_timeout` | T = `SCHEDULER_LOCK_IDLE_TIMEOUT_S` (10 s) | Postgres ENDS a session that has waited T for its next statement, outside a transaction; that frees the lock |
| `statement_timeout` | B (1 s) | The server also abandons a heartbeat the client gave up on |
| `application_name` | `scheduler-lock` | Visibility |

* **Heartbeat.** Every H (2 s) the leader runs the `pg_locks` check on the lock session, under
  `asyncio.wait_for(B)`. This keeps the session non-idle while the process is healthy, and re-verifies that the lock
  is still ours.
* **Any failure means step down AT ONCE.** A timeout, a lost lock or a dead session: the leader
  1. sets `is_leader = False`;
  2. cancels the `lead` task, which owns every running job as a child task;
  3. `terminate()`s the lock connection. It does not `close()` it, because close waits for a server that may be
     unreachable.
* **Settings rule:** T ≥ 3 × (H + B), so a single slow heartbeat never costs the leadership.
* **`ensure()` before every unit of work.** A job is only started after a live heartbeat; "I am the leader" is never
  cached.

### 3. Failure modes and bounds (R = standby retry, 2 s)

| Failure | What frees the lock | Takeover bound (defaults) | Measured (20 runs, compressed timings H=0.2 B=0.3 T=1.5 R=0.2) |
|---|---|---|---|
| Leader crash / `kill -9` | The OS closes the socket at once | R + B = **3 s** | p50 0.017 s, max 0.197 s (bound 0.5 s) |
| Leader frozen (SIGSTOP) | `idle_session_timeout` ends the session | T + R + B = **13 s** | p50 1.637 s, max 1.651 s (bound 2.0 s; floor T = 1.5 s) |
| Network black hole (stalled proxy) | Leader: `wait_for` timeout. Postgres: idle timeout | Step down ≤ H + B = **3 s**; takeover ≤ T + R + B | step down p50 0.483 s, max 0.510 s; takeover p50 1.639 s |
| Frozen leader resumes | Its next heartbeat fails (session ended): it steps down | Starts no job after the freeze | 20/20: 0 jobs started after SIGSTOP, reason `connection` |
| Hung job query when stepping down | Cancelling the task makes asyncpg send a server-side cancel | ≤ B | `pg_sleep(60)` gone from `pg_stat_activity` (20/20) |

**Gap:** a job that passed `ensure()` just before a freeze can finish its in-flight statement after resuming. The
leader lock alone is not a fence. Section 4 closes that gap.

### 4. Fencing: the real guarantee
The lock makes ONE leader likely; fencing makes two leaders harmless.
* **Slot row.** `scheduler_runs UNIQUE (job_name, scheduled_for)`. A run starts ONLY by inserting its row with
  `ON CONFLICT DO NOTHING`; no row inserted = someone else owns that slot. Slots are deterministic (section 5), so two
  leaders computing "now" pick the same `scheduled_for` and collide.
* **Epoch.** `scheduler_leader.epoch` += 1 on every acquisition, ON THE LOCK SESSION right after `pg_try_advisory_lock`
  (i.e. while the lock is provably held). The run INSERT carries
  `WHERE EXISTS (scheduler_leader WHERE epoch = mine)`, and the outcome UPDATE carries the same check plus
  `status = 'RUNNING' AND epoch = mine`: a resumed zombie can neither start a slot nor overwrite an outcome.
* **Takeover.** The new leader marks RUNNING rows of earlier epochs ABANDONED (error says which epoch replaced them).
* **Between batches.** `ctx.still_leader()` = local flag AND epoch still current; jobs stop when it turns False.
* **Per-job advisory lock** (namespace `SCHEDULER_JOB` = 8, key = hash of the job name) held for the whole run on its
  own direct session with the same `idle_session_timeout` + heartbeat as the leader lock (`holding()`). The manual
  scripts take the same lock, so a manual and a scheduled run never overlap (script exit 2 = skipped). A lost job
  lock cancels the job (`LOCK_LOST`).
* **Jobs** are idempotent, batched, `FOR UPDATE SKIP LOCKED`: a zombie may still finish ONE batch.
* Mutation-checked: removing the slot fence gives two rows (the job lock still stopped the second execution: two
  layers); removing the epoch check lets a zombie insert a row. Both are caught by the tests.

| Run status | Meaning |
|---|---|
| RUNNING | in flight (only non-final state) |
| SUCCEEDED / FAILED | finished; FAILED keeps `TypeName: message` |
| TIMED_OUT | job timeout (asyncio) or statement_timeout (SQLSTATE 57014) |
| CANCELLED | the leader stepped down / shut down mid-run |
| LOCK_LOST | the job lock failed its heartbeat mid-run |
| ABANDONED | still RUNNING under an older epoch at takeover |
| SKIPPED | previous run still going (overlap) or the job lock is held (manual run, zombie) |
| MISSED | misfire policy: overdue beyond the grace after a leader gap |

### 5. Schedules, jitter and misfires
* **Clock:** every decision uses Postgres `clock_timestamp()`, read each tick (1 s); never the app clock.
* **`Every(interval, jitter=0.1)`:** slot k is anchored to the Unix epoch (`k * interval`), plus a deterministic
  offset in ±10 % of the interval from sha256(job, k). Identical on every replica; it spreads jobs that share an
  interval (retention jobs are hourly but start at different minutes).
* **`DailyAt(time)`:** an explicit UTC time; a tz-aware time is rejected so nobody passes a local zone by accident.
* **Misfire policy:** each tick looks only at the job's LATEST due slot.
  * Overdue by at most the job's `grace_s`: run it ONCE, and count the slots strictly between the previous row and
    this one in `scheduler_missed_runs_total`.
  * Beyond the grace: insert a MISSED row and count it, plus the gap.
  * Missed slots are never replayed one by one.
  * A job's first deployment (no previous row) beyond its grace simply waits for the next slot.
* **Overlap:** while a run is still going, the next slot gets a SKIPPED row ("previous run still running").
* **Timeouts:** `timeout_s` cancels the job coroutine. Every transaction from `ctx.session_factory` starts with
  `SET LOCAL statement_timeout / lock_timeout` (a SQLAlchemy `after_begin` hook, so it also holds after each commit).
  asyncio cancellation alone does not stop a statement already running on the server. Tested both ways with
  `pg_sleep(30)`: the 300 ms statement_timeout gives a server-side 57014; the 0.7 s job timeout makes asyncpg send a
  cancel request, and the query leaves `pg_stat_activity`.
* **Adding full cron later:** write a `Cron(expr)` Schedule strategy with the same two methods, `latest(job, now)`
  (the last fire time <= now, computed in UTC) and `index_of(scheduled_for)` (a monotonic slot number, e.g. minutes
  since the epoch). A library such as croniter can compute `latest`. Nothing else changes: slot identity is still
  `scheduled_for`, so fencing and misfires work unchanged. Keep cron expressions in UTC: DST-local cron has
  ambiguous and missing fire times.

### 6. Deviation from SPEC 2.8: jobs run in-process, not via `jobs.scheduled` (*recorded now*)
SPEC 2.8 says the scheduler publishes to `jobs.scheduled` and idempotent consumers run the handlers. Phase 4b runs
the maintenance jobs **inside the scheduler process** instead.
* **Why:** they are few and small, DB-only and batched. A Kafka hop would add a topic, a consumer group and the
  retry ladder to jobs that already have fencing, idempotency and timeouts.
* **Trade-offs:** jobs share the scheduler's CPU and connections; a job's progress is not visible as Kafka lag; and
  scaling job execution means scaling the scheduler.
* **RULE (Phase 10 and later):** a scheduled job that fans out per entity only FINDS candidates. Examples:
  auto-cancel unpaid orders, abandoned-cart reminders, expiry alerts. The job enqueues one command per entity
  through the outbox, with a **deterministic `event_id`**. It never does the per-entity work in the scheduler. The
  command consumers do that work with the usual retry, DLQ and idempotency.
* The deterministic `event_id` must stay **time-ordered**, because the outbox is pruned by PK range (ADR 0017).
  Use UUIDv7 bits: the timestamp is `scheduled_for`, and the remaining bits come from a hash of
  (job, entity id, scheduled_for). A plain uuid5 would scatter the PK.

## Alternatives
* **Redis lease (SET NX PX + renewal):** it needs a TTL tuned against pauses, adds a second system to the
  correctness path, and is not a fence either. Rejected; the existing `RedisLock` stays for short coordination only.
* **`pg_advisory_xact_lock` held in a long transaction:** an open transaction holds back vacuum's xmin horizon and
  trips `idle_in_transaction_session_timeout`. Rejected.
* **A lease row with `expires_at` (UPDATE ... WHERE expires_at < now()):** workable, and it fences naturally. But it
  writes a row every heartbeat, and the frozen-holder bound becomes the lease length. The epoch in section 4 gives
  the same fencing on top of the session lock.
* **Kubernetes Lease / etcd:** not available in every deployment target, and outside the DB that the jobs write to.

## Consequences
* Two settings to keep in step: T (outage bound for a frozen leader) against H + B (false step-downs). Settings
  enforces the ratio.
* Metrics:
  * `scheduler_is_leader{lock}` (a standby exports 0), `scheduler_lock_epoch{lock}`,
    `scheduler_heartbeat_failures_total{lock,reason}`
  * `scheduler_job_runs_total{job_name,outcome}`, `scheduler_job_duration_seconds{job_name}`,
    `scheduler_job_lag_seconds{job_name}` (start - scheduled_for, DB clock), `scheduler_missed_runs_total{job_name}`,
    `scheduler_job_consecutive_failures{job_name}` (read from scheduler_runs, so it survives failover; reset to 0 on
    step-down)
  * The label is `job_name`, never `job`: Prometheus owns `job` (the scrape job) and would rename ours to
    `exported_job`.
* Alerts (`docker/prometheus/alerts/scheduler-retention.yml`, promtool unit-tested): SchedulerNoLeader
  (`(sum(scheduler_is_leader) or vector(0)) == 0` for 1 min), SchedulerTwoLeaders, SchedulerJobFailingRepeatedly
  (>= 3 in a row), SchedulerMissedRuns, SchedulerHeartbeatFlapping, SchedulerJobLagHigh.
* Live (default timings, two processes on food_verify): kill -9 takeover 1.98 s (bound 3 s); SIGSTOP takeover
  10.06 s (T = 10 s, bound 13 s); the resumed process reported `scheduler_is_leader 0`.
