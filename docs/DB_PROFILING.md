# DB profiling

Two layers: an **app-side** profiler that attributes every query to a request, and **Postgres-side** settings
that catch what the app cannot see (lock waits, plans, cross-service load).

## App side (`app/core/db_profiler.py`, registered once on the engine in the lifespan)

| Signal | Where | Default |
|---|---|---|
| Per-query log (fingerprint, duration_ms, rowcount, masked params) | logger `db.profiler` | on in dev (`DB_PROFILER_LOG_QUERIES`) |
| `query_count`, `db_time_ms` per request | access log; `X-DB-Query-Count` / `X-DB-Time-Ms` headers (dev/test) | always |
| Slow query WARN `db.slow_query` with calling `module:function:line` | `db.profiler` | `DB_SLOW_MS=200` |
| N+1 WARN `db.possible_n_plus_one` (same fingerprint > N times in one request, fires once) | `db.profiler` + `n_plus_one_suspects` in access log | `DB_N_PLUS_ONE_THRESHOLD=10` |
| SQL spans in the request trace | Jaeger (OpenTelemetry SQLAlchemy instrumentation) | `OTEL_ENABLED=true` |
| `explain_analyze(session, stmt)` | `app/core/db.py` | dev only (raises in prod) |

The fingerprint replaces literals and bind params with `?` and collapses `IN (...)` lists, so
`WHERE id = 1` and `WHERE id = 2` count as the same statement. Params are masked: strings and bytes are logged as
`<str:N>`, numbers as-is.

Try it: `GET /api/v1/admin/debug/n-plus-one?n=12` (N+1 WARN) and `GET /api/v1/admin/debug/slow-query`
(slow WARN). Both are dev-only routes.

## Postgres side (`docker-compose.yml`, `docker/postgres/init/`)

| Setting | Value (dev) | Why |
|---|---|---|
| `shared_preload_libraries` | `pg_stat_statements,auto_explain` | must load at server start |
| `pg_stat_statements.track` | `all` | include statements inside functions |
| `track_io_timing` | `on` | I/O time in `pg_stat_statements` and `EXPLAIN (BUFFERS)` |
| `log_min_duration_statement` | `200` ms | server-side slow log, mirrors `DB_SLOW_MS` |
| `auto_explain.log_min_duration` | `500ms` (+ `log_analyze`, `log_buffers`, JSON) | plans of slow statements in the server log |
| `log_lock_waits` / `deadlock_timeout` | `on` / `1s` | log any lock wait longer than 1 s |
| Role `food_app` | `statement_timeout=5s`, `lock_timeout=2s`, `idle_in_transaction_session_timeout=30s` | app can't hold locks or run away |
| Role `food` (migrator) | `statement_timeout=0`, `lock_timeout=5s` | long DDL is OK, waiting behind traffic isn't |

```sql
-- top statements by total time (needs pg_read_all_stats; granted to food_app)
SELECT calls, round(total_exec_time) AS total_ms, round(mean_exec_time, 2) AS mean_ms, rows, query
FROM pg_stat_statements ORDER BY total_exec_time DESC LIMIT 20;
SELECT pg_stat_statements_reset();
```

Production notes: on RDS use a parameter group for the preload libraries and prefer `auto_explain.log_analyze=off`
(ANALYZE timing overhead), or sample with `auto_explain.sample_rate`. `/admin/debug/slow-queries`
(SUPER_ADMIN, off in prod) arrives with auth in Phase 2.
