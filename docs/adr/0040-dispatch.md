# 0040. Dispatch: deliveries, one offer at a time, SKIP LOCKED, rider capacity under a row lock (9a)

* Status: Accepted · Date: 2026-11-14 · Phase 9a (9b: tracking; 9c: settlement and KYC documents)
* Code:
  * migration `0043`;
  * `app/modules/delivery/`: models, states, strategies, dispatch, handover, riders, commands, otp, customer_view,
    facade, consumer, and the routers `router_rider` / `router_admin`;
  * `workers/delivery_worker.py`; `app/algorithms/geohash.py`;
  * hooks in `orders/closing.py` (cancel) and `orders/outlet.py` (the hand move).
* Tests:
  * `test_delivery.py` (13), `test_delivery_concurrency.py` (5), `test_delivery_queries.py` (pinned);
  * `tests/unit/test_delivery_units.py`, `tests/unit/test_geohash.py`.

## Context
Until 9a, staff hand-moved a DELIVERY order READY -> DELIVERED. SPEC flagship flow (b) asks for:
* PostGIS nearest rider;
* SKIP LOCKED auto-assignment;
* RiderAssignmentStrategy (nearest / least load / manual);
* AssignRider / ReassignRider commands;
* a Delivery State machine.

## Decision

### 1. A delivery is its own aggregate, created when the kitchen starts
* A `delivery-dispatch` consumer of `OrderStatusChanged` creates the delivery when a DELIVERY order reaches PREPARING
  (READY if the event comes late), so the rider arrives as the food is ready.
* It decides under the ORDER row lock and is idempotent: a duplicate, a late event, or an order cancelled meanwhile
  creates nothing.
* One ACTIVE delivery per order (partial UNIQUE). A failure is final for that row; a reattempt is a NEW row
  (attempt + 1, a new code), started by a dispatcher.
* `DeliveryStatus`: UNASSIGNED -> OFFERED -> ACCEPTED -> PICKED_UP -> DELIVERED | FAILED, plus CANCELLED before
  pickup. A State class per status; `DeliveryStateMachine` is the only writer (compare-and-set; architecture test).

### 2. One offer at a time, by a loop that never blocks
* The delivery worker runs a dispatch loop (every `DELIVERY_DISPATCH_INTERVAL_S`). Each delivery is handled in its own
  short transaction.
* Overdue offers are expired first. Then queued deliveries are taken with `FOR UPDATE SKIP LOCKED` and each is offered
  to ONE rider for `DELIVERY_OFFER_TIMEOUT_S` (30 s, DB clock).
* Any number of worker replicas share the queue without double offers. The loop never waits on a dispatcher or a rider
  holding a delivery.
* A rider rejecting or letting an offer expire is not asked again for that delivery. A withdrawn offer (shift ended,
  dispatcher assigned someone) does not count against them.
* One pending offer per delivery and per rider: partial UNIQUEs, with the offer inserted in a SAVEPOINT so a race only
  skips that delivery for this pass.
* Not a broadcast: first-to-accept would be faster at times, but it is unfair, harder to reason about, and hides the
  "who saw it" record the offers table keeps.
* A scheduled job was rejected for the loop: the scheduler fences every run with a row, and a 2 s cadence would write
  43k rows per day.

### 3. Who is offered: RiderAssignmentStrategy (one read, the ORDER BY differs)
* Candidates (the same for every strategy), all in one statement:
  * the outlet's own riders;
  * on duty, active, under capacity;
  * a fresh position (`DELIVERY_POSITION_MAX_AGE_S`) within `DELIVERY_RIDER_RADIUS_M`;
  * no pending offer, and not having turned this delivery down.
* The strategies:
  * **NEAREST:** KNN `<->` on the GiST index.
  * **LEAST_LOAD:** fewest in hand, then distance.
  * **MANUAL:** none; dispatchers assign.
* A strategy only reads. The accept locks the rider row and re-checks.

### 4. Capacity and the lock order
* `riders.active_count` (0..max_active, CHECK) changes only under the rider row lock: on accept, assign and reassign,
  and when a delivery is delivered, failed, cancelled or revoked.
* LOCK ORDER everywhere: order -> delivery -> offer -> rider (two riders in id order). Cancels and finishes lock the
  order first; dispatch and commands never lock the order.
* Tested: 3 assigns into 2 slots gives exactly 2; accept vs assign, accept vs expiry and cancel vs accept stay
  consistent (`active_count` = deliveries held, checked after each race).

### 5. Proof of delivery: a derived 4-digit code
* The code is HMAC(OTP pepper, delivery id, attempt) -> 4 digits. Nothing secret is stored.
* It is shown to the customer only while PICKED_UP, and verified against every configured pepper, so it survives a
  rotation.
* Wrong codes are counted under the delivery lock. The router commits the count, then answers 422. At
  `DELIVERY_OTP_MAX_ATTEMPTS` (5) the code is locked and a dispatcher confirms the handover (audited).
* 4 digits with 5 tries: a 1-in-2000 guess. Photo proof is in 9c, with media.

### 6. The rest of the order flow
* Pickup moves the order READY (or FAILED_DELIVERY, a reattempt) -> OUT_FOR_DELIVERY. Deliver -> DELIVERED. Fail ->
  FAILED_DELIVERY. All go through `OrderStateMachine`, so the invoicing consumer and the refunds flow see the same
  events as before.
* The order's ONE closing path cancels a delivery that has not left the outlet. It withdraws a pending offer and
  frees the rider's slot. It looks only when the order is PREPARING / READY, so reject and early-cancel statement
  counts are unchanged.
* A staff hand move to DELIVERED is refused while a rider leg is active (409 `DELIVERY_IN_PROGRESS`). Without one
  (a counter or own-fleet handover) it stays allowed.
* Dispatcher Commands AssignRider / ReassignRider / RevokeRider, with undo, go in `command_log` (target = delivery),
  audited. None of them work once the food is picked up.
* COD: the delivery carries `cod_due_paise` (the order's payable). The cash is settled in 9c.

### 7. The geohash pre-filter: built, measured, off
* The spec asks for a geohash candidate pre-filter. It is implemented from scratch (`app/algorithms/geohash.py`,
  property-tested; it matches PostGIS `ST_GeoHash`) and stored per position.
* EXPLAIN with 5,000 riders (rolled back, `docs/explain/phase9a_dispatch.md`): plain GiST + KNN 0.279 ms against
  0.285 ms with the pre-filter.
* For a 5 km radius the cells are precision 4 (~20 km), so the filter removes nothing the GiST box did not. GiST wins.
* `DELIVERY_GEOHASH_PREFILTER` stays off, and the unused index was removed from 0043. The stored cell is kept for 9b's
  dispatcher grouping.

## Consequences
* A new worker process, `workers.delivery_worker` (consumer + dispatch loop; 1+ replicas). Its consumer group is new, so
  on first start it reads the orders topic from the EARLIEST offset: orders already PREPARING / READY get deliveries
  (correct for real in-flight orders at deploy; found live on food_verify, where 3 stale test orders appeared).
* Rider actions are checked against the caller's own profile; another rider's ids are 404.
* The rider sees the drop-off (customer name, address, location) only for deliveries they hold. Dispatchers see
  status, never positions, in 9a.
* Customer `GET /orders/{id}` gains `delivery` (+1 statement for DELIVERY orders).
* Not here:
  * live tracking and position history (9b);
  * cash settlement, earnings, KYC documents and photo proof (9c);
  * ETA;
  * notifying the rider of an offer (they poll, until 9b's stream).
