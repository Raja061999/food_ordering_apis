# 0038. Sold out from stock: one SQL rule, a fresh overlay on the cached menu, a courtesy check before the hold (8c-3a)

* Status: Accepted · Date: 2026-11-12 · Phase 8c-3a (8c-3b: precise cache invalidation on "can still make one")
* Code:
  * migration `0040` (`recipe_per_unit`, `stock_expired_qty`, `stock_free_qty`, `stock_shortage`, `variant_portions`,
    `cart_shortage`); `app/modules/inventory/availability.py` (the Python face);
  * `inventory/stock.py` (free read AFTER the lock), `recipes.py`, `transfers.py`, `expiry.py`;
  * `catalog/stock_overlay.py` + `router_customer.py`; `cart/repository.py` (`orderable`, `cart_short`),
    `cart/service.py` (`_stock_check`), `cart/pricing_loader.py`; `checkout/validation.py` (`CheckoutReady`).
* Tests: `test_sold_out.py` (6), `test_sold_out_parity.py` (3: matrix, race, Hypothesis), `test_sold_out_queries.py`
  (1, pinned), `test_expired_stock.py::...waited_for_the_lock...`, `tests/unit/test_stock_overlay_units.py` (9).

## Context
8a made checkout hold ingredients and refuse what cannot be made, but only at the very end: the menu showed a dish as
available until a customer's checkout failed. 8c-2 defined usable stock (expired excluded). The menu is cached in
Redis with version-bump invalidation (3a), and a sale does not bump a version.

## Decision

### 1. One definition, in SQL, called by every path (parity by construction)
* **What a unit needs** = `recipe_per_unit(variants[])`: the variant's own recipe or, for a combo without one, its
  components' recipes x the component quantity, SUMMED per ingredient (a combo whose two components both use chicken
  needs both portions). Integer base units (the item's unit); there are no unit conversions, yield or waste factors,
  so nothing can round a boundary away. `(variant, item)` is the recipe's PK: an ingredient appears once per recipe.
  No recipe and no tracked component = never sold out from stock.
* **What is free** = `stock_free_qty(outlet, item)` = on_hand - reserved - `stock_expired_qty` (8c-2's
  `inventory_batch_expired`: outlet-local date, DB clock, use-by inclusive). `reserved` is exactly the HELD holds
  (RELEASED / CONSUMED do not count; `verify_inventory` checks it). Holds have no time-based expiry: a hold ends when
  its saga completes or is compensated (recovery job every minute; deadline `CHECKOUT_SAGA_DEADLINE_S`, online
  payment `PAYMENT_TIMEOUT_S`), or its order is cancelled / rejected / cooked.
* **The threshold** is exactly one portion: `free >= need` for EVERY ingredient (the scarcest decides); free == need
  is AVAILABLE. Safety margins are the reorder and par levels' job.
* Built on those two: `variant_portions` (min over ingredients of free / need: the menu, add-to-cart),
  `stock_shortage(items, needs)` (checkout's hold, transfers), `cart_shortage(variants, qtys)` (the cart: every
  line's needs summed, as one checkout would hold them).

### 2. Checkout's hold reads free stock AFTER the lock (Part 0 bug)
In READ COMMITTED a statement that waits for a row lock returns the row's NEW version, but its subqueries keep the
statement's OLD snapshot. 8c-2 read the expired quantity inside the `FOR UPDATE` statement, so a hold that waited
behind a transaction making stock unusable (a corrected use-by date, expired stock added) counted it as free: a test
placed 400 g against 0 g usable (201). Now `lock` only locks, and `stock_shortage` runs as the NEXT statement (a new
snapshot that sees every commit the lock waited for). +1 statement on checkout (40 -> 41), order modify, POS send and
transfers. The checkout hold is the only authoritative decision.

### 3. The menu: a fresh overlay, never inside the cache
* The cached product list / detail / tree keep their manual flags; stock availability is applied AFTER the cache, on
  every request, in ONE set-based statement for every variant and product on the page (`variant_portions` + the
  outlet's open state). A cache HIT costs 1 statement instead of 0, the same for 5 and 200 variants.
* Why not in the cache: nothing invalidates it when stock moves (a sale is not a catalog change), so a sold-out flag
  in the payload would be stale for up to CATALOG_CACHE_TTL_S (300 s), in both directions. 8c-3b adds a precise
  outlet-version bump on "can still make one" crossings; until then correctness comes from computing it fresh.
* Response: `availability: {available, reason}`, reason `OUTLET_CLOSED` > `MANUAL` (kitchen switch, outlet override,
  combo component off) > `OUT_OF_STOCK` > null (an OR of the reasons); `is_available` keeps "manual AND stock" (the
  hours were never in it). No stock numbers. The tree without `include_products` has no product ids: its category
  flags stay manual-only.

### 4. Add-to-cart: a courtesy check, not a guarantee
* Add and a PATCH that RAISES a quantity check the line's resulting quantity against `variant_portions` (folded into
  `orderable`'s one statement): too many -> 409 OUT_OF_STOCK with `data.max_line_qty` (renamed in 8c-3b, + `current_line_qty`) = min(makeable,
  `CART_STOCK_DISPLAY_MAX` = 10), so a competitor cannot read exact stock. A PATCH that lowers is always allowed.
* It is a courtesy: stock can move between the add and checkout (other customers, the kitchen). Checkout's hold
  remains authoritative. A cart is never emptied by a later sold-out: its line shows `available: false, reason:
  OUT_OF_STOCK` (the cart's line view and the priced cart fold `cart_shortage` into their line statement: GET /cart
  stays at 3 statements), the priced cart lists UNAVAILABLE_ITEM, and checkout answers 409 OUT_OF_STOCK: the same code
  as the hold (validation maps a stock-only block to it). Metric `add_to_cart_rejected_total{reason}`.
* An order MODIFY does not judge stock in its repricing (its own hold already counts as reserved): the hold's replace
  checks the increases under the locks, as before.

## Consequences
* Every menu read costs one more statement (fixed). Checkout / modify / transfers one more (fixed).
* Two lines of a cart can share an ingredient: add-to-cart checks one line; the cart line view and checkout check
  the whole cart.
* **8c-3b:** precise invalidation (bump the outlet's catalog version when a stock change crosses "can make one" for
  a recipe using the item; the expiry job bumps on EXPIRED) so the overlay can move into the cache; optionally a
  short per-outlet overlay cache.
* Not here: "only N left" badges, POS changes beyond the send-time hold, re-checking holds at midnight.

## Addendum (2026-11-13, Phase 8c-3b): the 8c-3a decisions as answered
1. **Reason precedence is fixed and documented** (Swagger on the product list / detail / menu, and
   `AvailabilityOut.reason`): OUTLET_CLOSED, then MANUAL, then OUT_OF_STOCK.
   * A closed outlet still stops checkout. It is listed first and the answer is 422 CHECKOUT_BLOCKED, even when the
     cart is also out of stock.
   * Add-to-cart refuses an outlet that is not ACTIVE (404). As since 5a, an outlet closed only by its hours or switch
     still accepts adds.
   * Test: `test_sold_out_decisions.py`.
2. **`max_available_qty` is renamed `max_line_qty`, and `current_line_qty` is added.**
   * `max_line_qty` = the most this LINE may hold in total now, capped at CART_STOCK_DISPLAY_MAX.
   * `current_line_qty` = what the line holds now (0 = not in the cart).
   * The schema, tests and docs changed in one change set (the project has no git repository, so not one commit).
3. **Add-to-cart is a per-LINE courtesy check.** It judges the line it touches. Two lines sharing an ingredient are
   judged together by the cart line view, the priced cart and checkout's hold (`cart_shortage` / the hold), never by
   add-to-cart.
4. **Modify preview = modify.**
   * The hold change is judged on the NET per-ingredient increase over what the order already holds, summed over
     every line (`inventory.stock.net_increases`, used by `_set_hold` under the stock row locks taken in item-id
     order).
   * The preview runs the same rule read-only through `StockPort.replace_shortage`, which has the same branches as
     `replace`, and lists OUT_OF_STOCK exactly when modify would answer 409.
   * A line whose quantity does not grow is never refused for stock (the order already holds it). The 5c
     manual / catalog unavailability rules are unchanged.
   * Test: two lines sharing chicken, where each +1 fits alone and +1 on both does not.
5. **The menu tree's category flags ignore stock** without `include_products`. This is stated in the API description.
6. **The overlay stays fresh,** pending 8c-3b's measured, flag-gated cache (ADR 0039).
7. **One priority order** (`static_data.pricing.BLOCKING_PRIORITY`): CART_EMPTY, NO_ADDRESS, NOT_SERVICEABLE,
   OUTLET_CLOSED, TAX_CONFIG_MISSING, UNAVAILABLE_ITEM, OUT_OF_STOCK, MIN_ORDER.
   * It orders GET /cart's `blocking_issues` and checkout's `errors`.
   * OUT_OF_STOCK is its own blocking issue: stock-excluded lines. UNAVAILABLE_ITEM keeps the non-stock reasons.
   * A MIN_ORDER that the stock-excluded lines (gross value) would have covered carries `caused_by: OUT_OF_STOCK`.
   * Checkout answers **409 OUT_OF_STOCK only when stock is the sole root cause** (OUT_OF_STOCK, plus such a
     MIN_ORDER). Anything else answers 422 CHECKOUT_BLOCKED. Both list every issue in the fixed order.
