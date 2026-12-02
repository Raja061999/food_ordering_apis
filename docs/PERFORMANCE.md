# Performance

> **Status:** skeleton. Filled in during Phases 5-12 (benchmarks on the bulk dataset).

## Method
k6/locust against the API with the bulk dataset loaded; p50/p95/p99 and RPS; DB query counts from the access log.

| Endpoint | Before | After | Change |
|---|---|---|---|
| _none yet_ | | | |

## Checkout (Phase 5b-2, `scripts/bench_checkout.py`)
Setup:
* MacBook (M-series), everything local in Docker (Postgres 15 + PostGIS, Redis, Kafka KRaft single broker);
* ONE uvicorn process (no `--workers`), DB pool 10 + 10, tracing ON (Jaeger), rate limiting OFF (one client IP);
* `food_verify` (300k orders, 100k customers, 15k variants seeded); 200 customers registered through the API, 2
  lines each, concurrency 20;
* ONLINE "pay -> placed" = the mock provider's page -> outbox -> publisher (0.5 s idle poll) -> Kafka -> payments
  worker -> saga, observed by polling `GET /checkout/{saga_id}` every 50 ms.

| Flow | Statements | p50 | p95 | p99 | max | Throughput | Result |
|---|---|---|---|---|---|---|---|
| COD, POST /checkout -> 201 | 32 (50 with a coupon) | 237 ms | 432 ms | 494 ms | 523 ms | 76 checkouts/s | 200/200 placed |
| ONLINE, POST /checkout -> 202 | 23 (33 with a coupon) | 196 ms | 442 ms | 501 ms | 512 ms | 86 checkouts/s | 200/200 pending |
| ONLINE, pay -> order placed | (consumer + saga) | 489 ms | 696 ms | 778 ms | | | 200/200 placed |
| ONLINE **before** the fix below | | 200 ms | **3254 ms** | **3343 ms** | 3390 ms | 39 /s | **8 x 503**, breaker opened |

* **Found by this benchmark:** the mock provider used the app's DB pool. Each saga step holds one app connection
  while it calls the provider, so 20 concurrent checkouts on a 20-connection pool left the provider nothing. That
  produced provider "timeouts" (3 s), the breaker opened, and 8 checkouts got 503. Now the mock owns its pool, like a
  real external system (story 24, ADR 0022). Regression test: `test_online_checkouts_never_starve_the_provider_of_connections`.
* **pay -> placed:** most of the ~0.5 s is the publisher's idle poll (`OUTBOX_POLL_INTERVAL_S` = 0.5). Lower it, or
  add LISTEN/NOTIFY, if this latency matters (Phase 12).
* **Not a capacity statement:** one process on a laptop, sharing the CPU with Postgres, Kafka and the benchmark
  client. Load tests with thresholds that fail CI (k6 / locust, on the bulk dataset) are Phase 12.

## Menu stock overlay, fresh path (Phase 8c-3b Part 0a baseline, 2026-11-13)
The number an overlay cache has to beat. Setup:
* same machine and single uvicorn process as above (DB pool 10 + 10, Redis pool 50); `food_verify` at 0040;
* Seed Kitchen 1: 200 variants (the first product pages) get a 2-3 line recipe over 40 ingredients, with 20 batches
  per ingredient (usable, expired and empty mixed);
* load for 60 s:
  * 50 closed-loop readers on `GET /outlets/{id}/products?limit=50` (the pages holding those variants; catalog cache
    warm);
  * buyers try 2 COD orders/s (2 dishes each), and an admin restocks one ingredient every 5 s;
* DB numbers come from `pg_stat_statements` (reset before the load), top-level statements only.

| Variant | Menu rps | p50 | p95 | p99 | Overlay mean | Overlay share of DB time | DB statements/s (top-level) | Nested calls/s |
|---|---|---|---|---|---|---|---|---|
| 8c-3a as built | 154 | 231 ms | 790 ms | 1362 ms | 37.3 ms | 99.6 % | 881 | 152,759 |
| `variant_portions` per distinct ingredient (temporary, then restored) | 186 | 189 ms | 663 ms | 1056 ms | 13.8 ms | 99.2 % | 1,075 | 54,036 |
| **migration 0041 (the baseline the cache must beat)** | **200** | **174 ms** | **618 ms** | **1007 ms** | **10.7 ms** | 99.4 % | 1,110 | 57,988 |

* **Found:** 0040's `variant_portions` called `stock_free_qty` once per (variant, ingredient) recipe row, not once
  per distinct ingredient. That was about 256 nested calls per page.
  * Isolated, for 200 variants: 46.2 ms as built, 3.3 ms with the fix, and identical results (0 rows differ).
  * The fix was applied to `food_verify` only for the measurement, then restored; the md5 of the function
    definition matches 0040 again.
* Each menu read is exactly 1 DB statement (the overlay); the catalog payload came from the cache (HIT).
* Menu p50 / p99 are dominated by queueing in one Python process at 50 concurrent readers: even with the overlay at
  13.8 ms, p99 is about 1 s. A cache removes DB work, but the menu's latency is bound by the process's CPU.
* Redis pool exhaustion was seen twice (`MaxConnectionsError`, failed open to the DB) in an earlier run. redis-py's
  default pool raises at once instead of waiting.
* Script: the Part 0 scratch benchmark; it moves to `scripts/bench_menu_overlay.py` in 8c-3b.

## Checkout hold with menu crossings (Phase 8c-3b, amendment 1 gate)
* 20 concurrent buyers, 200 COD checkouts each of 2 tracked dishes (2-3 ingredients, 20 batches each), A/B on the same
  build: "before" = the hold statement temporarily reverted to 0041's `stock_shortage` (restored afterwards; `cmp` ok).
* EXPLAIN (`docs/explain/phase8c3_sold_out.md`): `stock_moves` 0.834 ms vs `stock_shortage` 0.228 ms over 500 calls
  (+0.6 ms, mostly `stock_thresholds`, 0.71 ms alone); under load 0.53 -> 1.73 ms.

| Run | p50 | p95 | p99 | Checkouts/s | Statements per checkout |
|---|---|---|---|---|---|
| before (1) | 343 ms | 775 ms | 1180 ms | 30.9 | 42-45 |
| after (1) | 333 ms | 557 ms | 857 ms | 34.0 | 42-45 |
| before (2) | 367 ms | 580 ms | 919 ms | 29.7 | 42-45 |
| after (2) | 314 ms | 511 ms | 955 ms | 35.2 | 42-45 |

* Result: no measurable slowdown (p99 within noise, in both directions); the statement count is unchanged. Gate (p99
  +10 %) not hit.

## Menu overlay: cached vs fresh (Phase 8c-3b, the LOAD RESULT)
The same setup and load as the 8c-3b Part 0a baseline (200 tracked variants, 50 closed-loop readers, buyers at 2
orders/s, a restock every 5 s), on 0042, one run each.

| Path | Menu rps | p50 | p95 | p99 | DB statements/s | Overlay hit ratio | Bumps |
|---|---|---|---|---|---|---|---|
| fresh (flag off, 0042) | 220 | 163 ms | 539 ms | 907 ms | 1,217 | - | (would be 27.5/min) |
| **cached (flag on)** | **289** | **109 ms** | **461 ms** | **837 ms** | **111** | **99.6 %** (18,853 / 18,932) | 19.2/min |

* DB statements/s fall by 91 % (the overlay is 0.01 statement per menu read); throughput +31 %, p50 -33 %.
* p99 only -8 %: as predicted in Part 0a, the tail is queueing in ONE Python process at 50 concurrent readers, not
  the database.
* A miss costs 29.7 ms: it computes every tracked variant of the outlet, not one page. With the cache's hit ratio this
  is 79 statements in 65 s.
* Seen: 2 `FRESH` (Redis pool exhausted -> the fresh path, served correctly) and 15 catalog `BYPASS`. Turning the
  cache on doubles Redis round trips per menu read, so the Redis pool ceiling (50, a non-blocking pool) is reached
  more often. That is an open item.
* Decision: see PROGRESS 8c-3b (the flag stays OFF by default; the numbers support a canary).

## Rider ping ingest (Phase 9b-1, `scripts/bench_rider_pings.py`)
* 100 on-duty riders, each POSTing a batch of 1-5 fixes every second for 60 s, to ONE uvicorn process on food_verify.
  That is about the load of 500 riders sending a batch every 5 s.
* Results:
  * 98 requests/s, 292 fixes/s stored (17,833 rows), 0 errors;
  * p50 7.7 ms, p95 25.9 ms, p99 270.6 ms;
  * 5 statements per request (6 on an admin session-cache miss), whatever the batch size.
* The p99 tail is the single process (shared with the benchmark client and Postgres on one laptop), not the insert:
  one batch is ONE `INSERT ... SELECT FROM unnest(...)`.
* Reads at volume: `docs/explain/phase9b1_locations.md`. A track is 0.76 ms over 2.1M fixes, pruned to one month.

## Live location fan-out (Phase 9b-2, `scripts/bench_live_locations.py`, 2026-11-19)
* Setup:
  * 100 on-duty riders POST one fix per second for 60 s to ONE uvicorn process on food_verify;
  * 200 dispatcher sockets watch the outlet's map (`WS .../riders/stream`);
  * the throttle (3 s per rider) gives about 33 frames/s, so the process makes about 6,600 socket sends per second.
* **The client was the first bottleneck.** One Python process holding all 200 sockets and sending all the pings could
  not decode about 6,600 frames/s, and its own loop lag showed up as both ping and screen latency: client-side ping
  p50 572 ms against 124 ms in the server's access log. The final numbers below use three client processes: one sends
  the pings, two hold 100 sockets each.
* **Fixed while measuring:** the hub decoded each Redis message and then every socket re-serialized it, 200 times per
  frame. It now queues the bytes as published (`LiveConnection.offer(frame, raw)`, unit-tested). With the
  single-process client, the server's p50 went from 124 to 22 ms and its p95 from 906 to 488 ms.
* **Also fixed:** the benchmark left its riders on duty. Each map snapshot had grown to 902 riders. It now takes them off
  duty at the end.

| Run (server-side latency from the access log) | p50 | p95 | p99 |
|---|---|---|---|
| Pings only, no sockets (9b-1 benchmark, the same day) | 7.1 ms | 15.7 ms | 241.5 ms |
| Pings + 200 map sockets (split clients, final code) | 7.0 ms | 89-269 ms | 285-749 ms |

* Ping to screen (the fix's device time to the frame received; one host clock):
  * p50 **13 ms**, p95 875 ms, p99 1.8 s;
  * about 1,530 frames per socket (the throttle's ceiling is about 1,930);
  * 0 errors, 5 statements per ping (6 on a session-cache miss).
* **Reading it:**
  * the median is fine;
  * the tail is ONE process doing about 6,600 sends/s next to the pings, on a laptop that also runs Postgres, Kafka,
    Redis and three clients;
  * it varied by 3x between identical runs, so treat the p95 / p99 as a range;
  * in production, the sockets spread over the API processes (each holds its own) and the pings over the pods.
* Two environment notes:
  * Docker's clock drifted more than 60 s behind the host during one run, so pings were refused (422 "in the future")
    and latency spiked. Resync before long runs (`docker run --rm --privileged alpine hwclock -s`).
  * The macOS default of 256 open files is too few for one client with 300 connections. Run `ulimit -n 4096` first.
* Next steps if a real outlet needs more: per-channel subscriptions instead of one PSUBSCRIBE (ADR 0030), a cached
  labelled metric child per stream in the send path, and coarser frames for the map (e.g. 5 s).
