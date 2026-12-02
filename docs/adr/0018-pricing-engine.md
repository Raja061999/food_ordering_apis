# 0018. Pricing engine: a pure, decorated pipeline over a frozen snapshot

* Status: Accepted · Date: 2026-10-20 · Phase 5a-2
* Code: `app/pricing/` (snapshot, calculators, pipeline, builder, tax, hashing, engine),
  `app/modules/cart/pricing_loader.py` (the I/O half), `app/modules/cart/service.py` (`view`)
* Tests: `tests/unit/test_pricing_golden.py` (carts a-h, arithmetic in comments), `test_pricing_rules.py`,
  `test_pricing_properties.py` (Hypothesis), `test_pricing_architecture.py` (purity + integer money),
  `tests/integration/test_cart_pricing.py` (rules on Postgres, parity with validate),
  `tests/integration/test_cart_pricing_queries.py` (statement budget, 9 paths x 1 / 30 lines)

## Context
GET /cart must show the price a customer will pay, and 5b checkout must charge exactly that price. Prices depend
on the catalog, outlet overrides, the attached coupon, the delivery zone, the outlet's hours, the tax configuration
and several settings. If the computation is spread over services and repositories, three things go wrong: the cart
and the checkout disagree, the number of queries grows with the number of lines, and the arithmetic cannot be tested
without a database.

## Decision

### 1. Two halves: load once, price purely
* **Loader** (`CartPricingLoader`): reads every amount-deciding input in a fixed set of statements and freezes it into
  a `PricingSnapshot` (frozen dataclasses, tuples, ints, no ORM objects).
* **Engine** (`PricingEngine.price(snapshot) -> PriceBreakdown`): a pure function. Same snapshot, same breakdown,
  same hash.
* **Enforced by tests:** the `app/pricing` import closure, checked in a fresh interpreter, loads none of sqlalchemy,
  redis, httpx, aiokafka or asyncpg. The package contains no float literal, no `float()` and no `/` division (AST
  scan). Both are mutation-checked.
* **Never priced from a cache:** the loader reads Postgres on every call. The catalog's Redis cache (Phase 3a) is
  for menus only.

### 2. Decorator pipeline; the order lives in one place
`BasePriceCalculator` is the component; each `PriceStep` wraps the previous one, runs it, then writes its own part.
`pricing/pipeline.py` is the ONLY place the order is written:

    line subtotals -> coupon -> packaging fee -> delivery fee -> tax -> totals

Why this order:
* **Coupon before fees:** a free-delivery coupon needs the zone fee, and the free-delivery threshold reads the
  discounted subtotal.
* **Tax after every discount and fee:** GST is charged on the transaction value after discount, and each fee is a
  taxable line of its own.
* **Totals last.**

Each step calls `builder.require(...)` for the steps it reads, so a misordered pipeline fails loudly (tested).

### 3. Builder + Director
* `PriceBreakdownBuilder` collects the parts; `build()` refuses a breakdown with any step missing, naming every
  missing step. A forgotten tax step is an exception, not a silent 0 on an invoice.
* `PriceDirector.construct` runs the pipeline, hashes the inputs, and builds.

### 4. The coupon step reuses the coupon engine
* It calls the same `CouponEngine` as `POST /coupons/validate` (eligibility chain, strategies, largest-remainder
  allocation), on the AVAILABLE lines and the gross zone fee (validate's inputs).
* The rounding strategy is chosen once per request by the same function validate uses (`rounding_for`, flag
  `coupon.rounding_v2`), and it is reported in the breakdown.
* **A coupon that no longer applies stays attached:** `applicable: false` with the reason masked exactly like validate
  (`masking.public_rejection`: uniform reasons become `COUPON_INVALID` with no detail).
* **A separate loader, the same engine.** `CartCouponLoader` loads the attached coupon by id, in one statement:
  scopes, allowlist, and per-user uses across linked identities. Validate loads by code. A parity test runs
  8 outcomes x linked / unlinked identity, plus a per-user use by a linked deleted account, and gets the same reason,
  detail and discount from both.
* **Advisory only:** cart usage counts are advisory. 5b's reserve (under the coupon row lock, ADR 0013) is the
  authority.

### 5. Blocking issues never fail the read
GET /cart always answers 200. `blocking_issues` lists:
* CART_EMPTY;
* MIN_ORDER (with `min_order_paise` and `shortfall_paise`);
* UNAVAILABLE_ITEM (the line stays visible, excluded from every total);
* OUTLET_CLOSED;
* NOT_SERVICEABLE;
* NO_ADDRESS;
* TAX_CONFIG_MISSING.

The flags:
* `checkout_ready` is true only when there are no issues.
* `totals_complete` is false when the totals cannot be final: no address, not serviceable, or tax config missing.
* A dead coupon is not a blocking issue: it simply gives no discount.

### 6. Thresholds (decision 3) and the outlet clock
* **Min order:** the zone's `min_order_paise` against the PRE-discount subtotal of the available lines. A coupon must
  never turn a valid cart invalid.
* **Free delivery:** `FREE_DELIVERY_THRESHOLD_PAISE` against the POST-discount subtotal (margin). The response shows
  `free_delivery_shortfall_paise`.
* Both bases are settings (`MIN_ORDER_BASE`, `FREE_DELIVERY_BASE`) and are part of the hash.
* No available line means no packaging and no delivery fee.
* **Open check:** `is_open_now` in the outlet's timezone on the DATABASE clock (read in statement 1). It handles
  overnight windows and holidays (a holiday yesterday cancels yesterday's overnight window).

### 7. pricing_hash: a staleness check, NOT authentication
* sha256 of canonical JSON: sorted keys, ints and strings only, `hash_schema_version`.
* It covers the CONTENT of every amount-deciding input: prices, quantities, slabs, HSN/SAC, availability, the
  outlet's state and open flag, the address state (only under DESTINATION, where it decides the tax heads), zone fee
  and minimum, fee config, thresholds and their bases, tax mode, place rule, rounding, and the coupon's terms.
* Inputs that depend on time or on other customers enter through their EFFECT: the clock through `outlet_open` and
  the coupon outcome, coupon usage counts through the coupon outcome. Otherwise the hash would change every second
  and every time someone else redeemed the coupon.
* A golden value is pinned. Changing what is hashed means bumping `HASH_SCHEMA_VERSION`.
* **RULE:** a client cannot forge a price with the hash. 5b ALWAYS recomputes from the database and compares hashes
  only to tell the customer "the price changed since you looked".

### 8. Statement budget (decision 8)
Every path stays at or below 6 statements including auth, identical for 1 line and for 30 lines of different
products, nested categories and overrides:

| Path | Statements |
|---|---|
| Customer with address | 3 |
| Customer with a coupon, default address | 5 (4 in 5a-2; 5b adds prior orders) |
| Customer with a coupon, explicit `address_id` | 5 |
| Ineligible coupon | 5 |
| No address | 3 |
| Closed outlet | 3 |
| Unavailable item | 3 |
| Guest | 3 |
| Empty cart | 1 |

The statements are:
1. the cart, its ordered items, the coupon row and the DB clock;
2. every line's price, availability (including combo components), tax class and category ancestry, in one recursive
   statement;
3. the outlet, its windows, nearby holidays, the address (given, which must be the caller's, else the default) and the
   covering zone via `ST_Covers`;
4. the coupon's scopes and usage (only when a coupon is attached);
5. (5b) the identity's prior orders for "first order only" (`orders.ports.OrderHistory`, one index count; only with a
   coupon). Validate gained the same statement on EVERY path (6, still identical for every outcome).

The test reads `X-DB-Query-Count` and the access log's `query_count`. The auth guard's per-token lookup is cached, as
in validate's test.

## Alternatives
* **Price inside the cart service with ORM lazy loads:** rejected. N+1 per line, and no way to price without a DB.
* **One function with an if-ladder:** rejected. Order and steps are invisible, and every new adjustment edits it.
* **Store prices on cart lines:** rejected (5a-1 rule). A stored price goes stale the moment the catalog or a coupon
  changes; the cart is always priced at read time.
* **Sign the breakdown (HMAC) and trust it at checkout:** rejected. It saves one recompute and adds a class of bugs
  (accepting a stale but validly signed price). The hash is only for "changed?".

## Consequences
* 5b reuses `PricingEngine` as is. Wallets (Phase 6) are a new step plus `wallet_applied_paise`.
* Settings move to the DB in Phase 11; the snapshot already carries them as data, so the engine does not change.
* Adding a blocking issue = an enum member + the step that raises it; `checkout_ready` follows automatically.
