# 0021. Idempotency-Key store in Postgres, Redis lock as an advisory accelerator

* Status: Accepted · Date: 2026-10-23 · Phase 5b-1
* Code: `app/modules/checkout/idempotency.py`, `facade.py` (`_customer_lock`, `checkout`), `models.py`
  (`IdempotencyKey`), `app/retention/policies.py` (`idempotency_keys`)
* Tests: `tests/integration/test_checkout.py` (replay, reuse with another body, refusals write nothing),
  `tests/integration/test_checkout_saga.py` (same key sent 8 times at once, different keys at once, Redis down)

## Context
SPEC 2.7: `Idempotency-Key` on checkout. Store the key, a hash of the request and the response:
* the same key → the same response;
* the same key with a different body → 409.

A mobile client retries on timeouts, so a double submit must never create two orders. SPEC 2.6 lists idempotency
keys among Redis' roles. The question is where the key lives, and what guarantees "one order".

## Decision

### 1. The key is a Postgres row in the saga's transaction
`idempotency_keys` is UNIQUE (customer_id, scope, key) and stores:
* `request_hash`: sha256 of the scope plus the canonical body (sorted keys);
* `status`: IN_PROGRESS or COMPLETED;
* `resource_id`: the saga it started;
* the stored `response_status` and `response_body`.

The row's lifecycle:
* **Inserted** (`ON CONFLICT DO NOTHING`) in the SAME transaction as the saga it names. A key never exists without
  its saga, nor the other way round.
* **Completed** in the SAME transaction as the saga's final step: the 201 on ORDER_PLACED → COMPLETED, or the
  mapped failure on COMPENSATING → FAILED.

What a request with a key gets:

| Request | Answer |
|---|---|
| Key COMPLETED | The stored status and body, byte for byte (1 statement) |
| Key IN_PROGRESS | Resume its saga (the retry after a 503) |
| Same key, different body | 409 IDEMPOTENCY_KEY_REUSED |
| Concurrent same-key insert | The loser rolls back and is answered from the winner |

### 2. Refusals write nothing
The validation chain runs BEFORE the insert, so a refused request stores no key and the customer can fix the cart
and reuse the key. The refusals:
* CHECKOUT_BLOCKED (blocking issues, with `data.pricing`);
* PRICE_CHANGED (with the new `data.pricing`);
* CART_EMPTY;
* PAYMENT_METHOD_UNAVAILABLE.

Only an attempt that started a saga has an answer to replay.

### 3. Redis: one checkout at a time per customer, fail-open
`RedisLock(app:{env}:lock:checkout:{customer})` uses SET NX PX with a unique token, Lua release and auto-extend.
* **Held by another request:** 409 `IDEMPOTENCY_IN_PROGRESS` if the key is already known, `CHECKOUT_IN_PROGRESS`
  otherwise. Both mean "retry the same key".
* **Redis unreachable:** checkout proceeds (logged `checkout.lock_unavailable`).

### 4. What guarantees "one order"
The database, not Redis:
* the unique key;
* the cart row lock plus `status = ACTIVE` plus the priced `version`, checked by the placement step;
* `UNIQUE orders.cart_id`;
* `UNIQUE orders.checkout_saga_id`.

Tested: 8 concurrent submits with different keys give exactly 1 order, with Redis up and with Redis DOWN (the losers
get CHECKOUT_IN_PROGRESS, CART_EMPTY or CART_CHANGED).

### 5. Retention
* COMPLETED keys are pruned after `expires_at` (`IDEMPOTENCY_KEY_TTL_HOURS`, default 24) by
  `retention.idempotency_keys`.
* IN_PROGRESS keys are never pruned: the recovery job finishes their saga first.

## Alternatives
* **Keys in Redis (SET NX with a TTL, response cached):** rejected as the source of truth. After an eviction, a
  failover (async replication) or a flush, a retry would start a second checkout. Atomicity with the saga insert
  would also need a two-store protocol. Redis remains the lock: a fast early 409 that correctness never depends on.
* **A generic idempotency middleware (hash and store every POST):** rejected for now. It cannot put the key in the
  SAME transaction as the business change, and that transaction is the whole point. 6 (payments, wallet top-up,
  refund) reuses `IdempotencyStore` with new scopes.
* **The client's `pricing_hash` as the idempotency key:** rejected. Two intentional identical orders would collide,
  and the hash is a staleness check, not an identity (ADR 0018).

## Consequences
* A replay costs 1 statement; a new checkout 32 (50 with a coupon).
* `IdempotencyScope` is append-only (CHECK constraint); Phase 6 adds `payment`, `topup` and `refund`.
