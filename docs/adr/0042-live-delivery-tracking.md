# 0042. Live delivery tracking: pings fanned out after commit, throttled; offers pushed through the relay; a rough ETA (9b-2)

* Status: Accepted · Date: 2026-11-19 · Phase 9b-2 (after 9b-1, ADR 0041; builds on the 7b live streams, ADR 0030)
* Code:
  * `delivery/live.py`: `LocationFanout`, `customer_view`, and the feeds `FleetFeed`, `DeliveryTrackFeed`, `RiderFeed`;
  * `delivery/eta.py`: `EtaStrategy`, `StraightLineEta`;
  * `delivery/riders.py`: the held deliveries, joined into the clock-check statement;
  * `live/relay.py`: `frames_for`, now also reading `foodapp.delivery.events.v1`;
  * `delivery/dispatch.py`: the offer insert returns `expires_at`.
* Routes (WebSocket):
  * `WS /admin/outlets/{o}/riders/stream`
  * `WS /customer/orders/{id}/delivery/stream`
  * `WS /admin/rider/stream`
* Tests: `test_live_delivery.py` (5), `test_live_delivery_units.py` (6).
* Benchmark: `scripts/bench_live_locations.py` (PERFORMANCE.md, 9b-2).

## Context
SPEC 1C asks for live rider location for the customer and the dispatcher. It also asks for a fan-out across API
processes through Redis pub/sub, which is never a queue. 9a left riders polling for offers. Two points shape the design:

* Pings are the hottest write in the system.
* A position is PII.

## Decision

### 1. Pings are published directly after the commit, not through Kafka
* Kitchen and order events are published through the outbox, Kafka and the relay. That route suits events that other
  consumers need too, and that must not be lost.
* Pings are different:
  * nothing else consumes them, since the history is already in Postgres;
  * a frame is worthless a few seconds later;
  * a durable copy per ping would double the broker's load for nothing.
* So `POST /rider/locations` builds its frames inside the transaction, from rows it has already loaded, and publishes
  them in an **after-commit hook**. No screen ever shows a position the database does not have.
* A Redis failure drops the frame and counts it (`live_location_fanout_total{outcome="failed"}`). The ping itself
  still succeeds.
* **Throttle:** at most one frame per rider every `LIVE_LOCATION_MIN_INTERVAL_S` (3 s), across all API processes.
  * One Lua script does `SET NX PX` on a per-rider key and, only if the key was free, every `PUBLISH`. That is one
    round trip per ping.
  * The throttle key has a TTL; it is not a queue.
  * A throttled fix is still stored. The next frame or snapshot carries the newer one.
* **Cost:** the deliveries the rider holds, with the outlet and drop-off points, are LEFT JOINed into the clock-check
  statement. The ingest stays at **5 statements**, pinned with two deliveries in hand.
* An older batch, one that did not move the current position, publishes nothing.

### 2. Who sees what
| Stream | Key | Who | What |
|---|---|---|---|
| `fleet` | outlet | `delivery:read` at that outlet | On-duty riders: position, load. `RiderMoved` per rider, versioned by device time (a reordered frame is dropped). |
| `delivery` | order | the order's customer (otherwise 4404) | Status and phase (TO_OUTLET / TO_CUSTOMER) plus `eta_s`. **The position only after pickup**, rounded to 4 decimals (about 11 m). Status events come from the relay. |
| `rider` | rider | the rider (`rider:self` plus a profile) | Offers (with the database clock's `expires_at`) and deliveries given or taken away. |

* The customer never receives the rider's id or the delivery code.
* Only deliveries the rider still holds are published to, so pings stop reaching the customer the moment the delivery
  finishes.
* A reassignment switches whose pings reach the customer, because the frames follow the delivery, not the rider.

### 3. The offer push goes through the existing relay
* 9a already writes `DeliveryOffered`, `DeliveryAssigned` and the other delivery events to the outbox. The `live-relay`
  now also reads `foodapp.delivery.events.v1`.
* **Offers:** a `DeliveryOffered` frame goes to the offered rider only. The offer's INSERT now RETURNs `expires_at`, so
  the push carries the database clock's expiry without a second read.
  * `eager_defaults` was tried first. It does not fetch a column assigned a SQL expression.
* **Withdrawals:** when a dispatcher assigns someone else, or the order is cancelled, the event names the withdrawn
  rider (`withdrawn_rider_id`). That rider is told the offer is gone.
* Polling `GET /rider/offers` remains the fallback. Offer accept/reject stays over HTTP.

### 4. The ETA is a Strategy, and an honest estimate
* `StraightLineEta`: haversine distance × `DELIVERY_ETA_ROAD_FACTOR` (1.35), at a believable speed.
  * It uses the device's speed if that falls between 5 and 60 km/h, else a typical speed for the vehicle.
* Before pickup, the route is rider → outlet → drop-off. After pickup, it is rider → drop-off.
* It ignores traffic and the wait at the outlet. The API says "estimate".
* A routing service would be another `EtaStrategy`; nothing else changes.

### 5. One serialization per frame, not per socket
* The hub used to decode each Redis message, and every socket re-serialized it. A map frame reaches every dispatcher
  screen of the outlet, so at 200 screens that was 200 `orjson.dumps` per frame.
* The hub now queues the bytes as published. A dispatcher screen gets exactly the frame the publisher wrote.
* Measured in PERFORMANCE.md 9b-2: server p50 124 to 22 ms, p95 906 to 488 ms, with the single-process client.

## Consequences
* One more Redis round trip per ping, at most every 3 s per rider, and none at all when the throttle is shut.
* Every API process receives every live frame (one PSUBSCRIBE, filtered locally; see ADR 0030).
  * At about 1 frame per rider per 3 s, 3,000 riders is about 1,000 frames/s per process.
  * Past that: per-channel subscriptions, or sharded pub/sub (Redis Cluster also needs it for PUBLISH inside a script).
* The customer's stream does not close itself at the end. It just goes quiet and its snapshot says DELIVERED.
* Riders going off duty leave the map at the next snapshot (every 60 s), not instantly.
