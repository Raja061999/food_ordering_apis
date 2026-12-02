# 0030. Live streams: WebSockets fanned out through Redis pub/sub (KDS + customer order status), station capacity, sold out from the kitchen

* Status: Accepted · Date: 2026-10-26 · Phase 7b (POS = 7c; payments stay on the mock simulation)
* Code:
  * `app/live/`: `hub.py` (LiveHub: one PSUBSCRIBE per API process, per-socket mailboxes), `session.py` (the socket
    template + LiveFeed strategies), `relay.py` (Kafka -> Redis)
  * `app/modules/kitchen/live.py` (KitchenFeed), `app/modules/orders/live.py` (OrderStatusFeed), the websocket routes
  * `workers/live_relay.py`; `app/common/static_data/live.py` (protocol, close codes)
  * kitchen capacity: `kitchen/service.py` (`_check_capacity`, `loads`), migration `0029`
  * sold out: `kitchen/service.py` (`set_availability`), route `PUT .../kitchen/availability/{variant_id}`
  * `orders/outlet.py`: `ORDER_AUTO_REJECT_NOT_BEFORE`
* Tests:
  * `tests/integration/test_live.py`: real uvicorn + real WebSocket clients; two API processes on one Redis; the
    handshake; logout; caps; slow client; Redis down; the customer stream and its IDOR rule;
  * `test_kitchen_7b.py`: capacity, sold out, the cutoff;
  * `test_kitchen_concurrency.py`: the last capacity slot;
  * `test_kitchen_queries.py`: the snapshot's fixed statement count;
  * `tests/unit/test_live_units.py`.

## Context
SPEC: "WebSocket/SSE for order status (customer), KDS (kitchen) ... Fan-out across workers via Redis pub/sub
(ephemeral, not a queue); source of truth stays Postgres/Kafka" and "kitchen/KDS (stations, capacity,
out-of-stock)". Several API processes run behind a load balancer: a chef's action is handled by one process, while the
screens that must show it are connected to any of them.

## Decision

### 1. Path of an event: Kafka -> relay -> Redis pub/sub -> every API process -> its sockets
* The `live-relay` consumer (its own process) reads `foodapp.kot.events.v1` and `foodapp.orders.events.v1` and
  publishes a compact frame on `food:{env}:live:{stream}:{key}`:
  * kitchen: key = outlet id;
  * order status: key = order id. Only status events go out (confirmed, status changed, rejected, cancelled,
    modified), not refunds or placement.
* Every API process holds ONE `PSUBSCRIBE food:{env}:live:*` (LiveHub) and hands each frame to its own sockets for that
  key. Publishers never know who listens.
* **Why not each API process consuming Kafka itself:**
  * a consumer GROUP gives each event to ONE process, but every process needs it;
  * one group per process means dynamic groups, offsets and rebalances for every deploy.
  * Pub/sub is the right tool for "everyone currently listening, now".
* **Why not Redis as the queue:** it is not. The frame is fire-and-forget. A process that was down misses it and
  nothing is lost: Kafka keeps the event for every real consumer, and Postgres keeps the state the next snapshot reads.
* **Scaling note:**
  * every process receives every live frame and filters locally;
  * at a few hundred kitchen + order events per second that is noise;
  * beyond that: per-channel SUBSCRIBE (dynamic, reference-counted) or Redis 7 sharded pub/sub, with no protocol
    change.

### 2. Correctness without delivery guarantees: snapshot + versions
* After auth the server sends a **snapshot** from Postgres:
  * the KDS gets the open tickets with their lines, plus the station load;
  * the order stream gets the order's status, version, payment / refund state and timeline.
* Every frame carries its aggregate version (kots.version / orders.version, ADR 0015 / 0029). Each socket remembers the
  last version per aggregate and drops an older or equal one, so the at-least-once relay and pub/sub reordering
  never move a screen backwards.
* **Resync:**
  * a fresh snapshot every `LIVE_RESYNC_S` (60 s);
  * every `LIVE_DEGRADED_RESYNC_S` (5 s) while the hub's subscription is down (the socket also gets
    `{"type": "degraded"}`);
  * at once after a resubscription (the hub's epoch moved: frames may have been missed).
* So the worst case after any failure is a screen that is `LIVE_RESYNC_S` old; a dropped frame never leaves it wrong.
* **The relay drops on a Redis error** (counted + warned) and never retries through Kafka: a "ticket started" frame
  minutes late is worse than the next snapshot.

### 3. The socket: one template, one strategy per stream
* `serve_live` (Template Method) fixes the lifecycle:
  * Origin check;
  * accept, then the first frame must be `{"type": "auth", "token": ...}` within `LIVE_AUTH_TIMEOUT_S`;
  * the feed authorizes;
  * register (caps), snapshot, then sender / receiver / ticker tasks (pings, re-auth, resync, expiry);
  * close with an application code.
* A `LiveFeed` (Strategy) answers only "may this principal watch this key?" and "what is the current state?":
  * `KitchenFeed`: `kot:read` at the outlet; optional `?station=`;
  * `OrderStatusFeed`: the order's own customer only, someone else's order = 4404 like HTTP.
* **The token is never in the URL** (access logs, proxies, browser history). Cookies were rejected: the API is
  bearer-token based, and cookies would bring CSRF-style cross-site socket hijacking.
* **Foreign Origin:** a browser Origin that is not one of the surface's CORS origins is refused at the handshake
  (403), before any token is read. No Origin (a native app) is allowed; it still needs a token.
* **The token is re-checked every `LIVE_REAUTH_S`** with the same guard as HTTP: revoked session, disabled account or
  new token_version -> 4001. The socket closes when the token expires (4001); the client refreshes and reconnects.
* **Back-pressure:**
  * each socket has a bounded buffer (`LIVE_SEND_BUFFER`); a slow client that overflows it is closed with 1013 and
    reconnects to a snapshot, so it never grows memory or slows other sockets;
  * caps: `LIVE_MAX_PER_SUBJECT` and `LIVE_MAX_CONNECTIONS` -> 1013.
* **Close codes** (static_data.live):
  * 1013 try again; 1012 restart; 4001 session ended;
  * 4400 bad first frame; 4401 unauthorized; 4403 forbidden / foreign Origin; 4404 not found; 4408 auth timeout.
  * Clients reconnect on 1012 / 1013 / 4001, never on 44xx.

### 4. Station capacity (D2)
* `kitchen_stations.capacity`: the most tickets cooking (IN_PROGRESS) at once. NULL = unlimited; MAIN is unlimited.
* A start beyond it -> 409 STATION_AT_CAPACITY. A kitchen manager (`kitchen:manage`) may still start one (a rush).
  Creation and claims are not limited; tickets wait QUEUED.
* **The last slot:** start locks order -> ticket -> **station row** (`FOR UPDATE`, LOCK 3), then counts IN_PROGRESS.
  Two chefs racing for the last slot serialise on the station row, and the second counts the first's ticket (Read
  Committed: a fresh snapshot after the lock). Tested with real concurrency.
* `GET .../kitchen/load` and the KDS snapshot show capacity / queued / cooking per station.

### 5. Sold out from the kitchen (D3)
* `PUT .../kitchen/availability/{variant_id} {"available": false}` writes the SAME per-outlet override that carts and
  checkout already read, through CatalogService.set_override:
  * audited `outlet_override.set`, the outlet's catalog cache bumped after commit, the override's price kept;
  * there is ONE availability, so the kitchen can never disagree with the menu.
* The answer lists this outlet's PENDING orders containing the dish. Staff decide (reject with ITEM_OUT_OF_STOCK, or
  call the customer); nothing is rejected automatically.

### 6. The auto-reject cutoff (D5, from the 7a live run)
* `ORDER_AUTO_REJECT_NOT_BEFORE`: the job never touches an order that became PENDING before it, in the scan AND in the
  re-check under the row lock.
* Set it to the go-live time of the outlet queue: the backlog of old PENDING orders stays with staff instead of being
  rejected and refunded in the first minutes. Unset = no cutoff.

## Consequences
* New process: `workers.live_relay` (group `live-relay`, metrics :59107). One Redis pub/sub connection per API process.
* A load balancer must allow WebSocket upgrades with an idle timeout above `LIVE_PING_S` (20 s pings).
* A KDS screen is at most `LIVE_RESYNC_S` stale after any failure, usually live. A frame never makes it wrong.
* Metrics:
  * `live_connections{stream}`, `live_frames_total{stream,outcome}`, `live_closes_total{stream,reason}`;
  * `live_relay_total{stream,outcome}`, `live_hub_subscribed`.
