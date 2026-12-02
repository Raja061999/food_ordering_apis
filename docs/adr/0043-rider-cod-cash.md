# 0043. Rider COD cash: one capture path, an append-only cash ledger, an exposure-based limit, deposits into the POS drawer (9c-1)

* Status: Accepted · Date: 2026-11-20 · Phase 9c-1 (after 9a dispatch, ADR 0040; the drawer is 7c-2's, ADR 0032)
* Migration: 0045.
* Code:
  * `payments/capture.py`: the ONE capture path (`capture_values`, `apply_capture`);
  * `delivery/cash.py`: `collect_cod`, `check_cash_limit`, `RiderCashDesk` (deposit, reverse, reads), `my_cash`;
  * `delivery/cash_jobs.py`: the aging job and the verifier;
  * `pos/drawer.py`: the ONE drawer formula (`drawer_lines`), the cashier's open shift;
  * `delivery/handover.py`, `dispatch.py`, `strategies.py`, `commands.py`: the collection and the limit;
  * `orders/outlet.py`: a COD hand move without a rider leg; `admin_users/service.py`: the deactivation guard.
* Routes:
  * `GET /admin/rider/cash` (the rider's own; no id);
  * `GET /admin/outlets/{o}/rider-cash`, `.../riders/{r}/cash/entries`, `.../riders/{r}/cash/shifts`;
  * `POST /admin/outlets/{o}/riders/{r}/cash/deposits` (Idempotency-Key), `POST .../rider-cash/entries/{e}/reverse`.
* Tests: `test_rider_cash.py` (16), `test_rider_cash_concurrency.py` (5, with SIGKILL), `test_rider_cash_units.py` (6).
* Script: `scripts/verify_rider_cash.py`. Jobs: `delivery.cash_aging` (hourly), `delivery.cash_verify` (daily).

## Context
* A COD order reached DELIVERED with its payment still PENDING: nothing recorded that the rider took the cash, and
  nothing tracked it until it reached the outlet.
* Part 0 found:
  * no shared capture path: ONLINE / WALLET orders are CREATED captured; only the POS settle and the refund settle
    change an existing order's payment status; there is no single payment-transaction table (online money is
    `payment_intents`, counter money `pos_payments`, wallet money `ledger_entries`);
  * one rider works for exactly ONE outlet (`home_outlet_id`, enforced), so the cash belongs to that outlet;
  * the POS drawer allowed only CASH_IN / CASH_OUT, 8 characters wide, positive amounts, no source link.

## Decision

### 1. One capture path, and no new payment table
* `payments.capture.capture_values(order, amount)` is the only code that moves an existing order's payment to
  collected: PENDING -> CAPTURED (a COD order whose wallet part was refunded while PENDING stays PARTIALLY_REFUNDED).
  It adds the amount to `captured_paise`, so refunds after delivery work for COD (to the wallet, as REFUND_DESTINATION
  already says). Anything else (CAPTURED again, FAILED, VOIDED) is 409 PAYMENT_NOT_CAPTURABLE.
* Three callers: the POS settle (amount 0: a paid counter bill is never refunded, 7c-2), the COD collection at
  DELIVERED, a COD hand move without a rider leg. An architecture test refuses any other `payment_status = CAPTURED`.
* The capture values ride the order's status UPDATE (the state machine's `also_set`): no extra statement.
* COD's money record is its `COLLECTION` row, as `pos_payments` is the counter's. A single cross-channel
  `payment_transactions` table would rework 5b / 6b / 7c and is left as its own step.

### 2. The rider cash ledger: rows are effects, the rider row stores the sums
| Kind | `amount_paise` (cash in hand) | `shortfall_paise` | Links |
|---|---|---|---|
| COLLECTION | + cod_due | 0 | delivery, order, proof (CODE / DISPATCHER), settlement HELD -> DEPOSITED |
| DEPOSIT | - counted | 0 | the cashier's POS shift; its drawer movement |
| VARIANCE | counted - balance (SETTLE) | the short part | its DEPOSIT (`related_id`), a reason code, `needs_review` |
| REVERSAL | - original | - original | `reverses_id` (UNIQUE: once), its drawer movement |

* `riders.cash_in_hand_paise`, `shortfall_open_paise`, `cash_held_since` change ONLY under the rider row lock, in the
  transaction that writes the rows; CHECKs keep them >= 0 and "held since" set exactly while cash is held.
* Append-only by trigger: DELETE refused; TRUNCATE refused to anyone but the table owner (the app role has no TRUNCATE
  privilege anyway); an UPDATE only if it (a) flips a COLLECTION's settlement (HELD <-> DEPOSITED + settled_by_id) or
  (b) blanks `note` (erasure: the note is on the PII allowlist). Nothing else.
* A collection happens in the DELIVERED transaction (rider leg: code or dispatcher confirmation). Prepaid or zero
  `cod_due`: no row. `cod_due` must equal the order's remaining payable (the wallet part excluded), else 409
  COD_AMOUNT_MISMATCH. UNIQUE (delivery) for COLLECTION: a replayed deliver cannot collect twice.
* A dispatcher's confirmed handover now needs a reason code (CODE_LOCKED / CUSTOMER_CANNOT_SEE_CODE / OTHER); its
  collection row carries proof DISPATCHER, the dispatcher as actor, the reason and the note. The cash is the rider's.

### 3. Deposits: SETTLE or PARTIAL, under the rider lock, into the cashier's own drawer
* Request: `counted_paise`, `expected_balance_paise` (what the cashier saw), `mode`, `reason_code` (a variance),
  `note`; `Idempotency-Key` REQUIRED (scope rider_cash, subject = the rider, owner = the cashier: `idempotency_keys`
  generalised with an admin owner).
* Order of work: LOCK rider -> the key (under the lock: twenty taps with one key serialise and nineteen replay) ->
  four eyes (the cashier is not the rider: 403) -> the cashier's OPEN shift at this outlet FOR SHARE (409) -> the
  balance (409 RIDER_CASH_BALANCE_CHANGED with the current balance if a delivery finished meanwhile).
* SETTLE: DEPOSIT + VARIANCE rows, balance -> 0, a shortfall added to `shortfall_open_paise` (9c-2 resolves or deducts
  it), an overage recorded and flagged (never credited), every HELD collection -> DEPOSITED. A variance above
  `RIDER_CASH_VARIANCE_REVIEW_PAISE` (or any overage) is `needs_review`; the review workflow is 9c-2.
* PARTIAL: 0 < counted < balance, no variance, collections stay HELD (the drawer's DEPOSIT rows show what came in).
* One transaction: ledger rows, the collections' flip, the drawer movement, the rider's balances, the key, the
  events, the audit row. A SIGKILL before COMMIT leaves nothing; after it, everything (tested).

### 4. The drawer: its own line, in expected cash, never sales
* New movement kinds RIDER_CASH_DEPOSIT, RIDER_CASH_REVERSAL (subtracted; amounts stay positive) and COD_HANDOVER, each
  linked to its source (ledger row / order, UNIQUE). The manual cash endpoint accepts only CASH_IN / CASH_OUT.
* `pos.drawer.drawer_lines` is the ONE formula (live drawer, X / Z report):
  expected = float + cash sales + CASH_IN - CASH_OUT + rider deposits - reversals + COD handovers.
* The Z-report shows rider cash as its own lines; it is NOT in sales or `collected_paise` (that money is the COD
  orders', invoiced at delivery). The shift close reconciles against it (tested).
* A COD order handed over WITHOUT a rider (counter pickup, own fleet) goes into the staff member's open drawer
  (COD_HANDOVER; 409 POS_SHIFT_REQUIRED without one), captured through the same path.

### 5. Reversal, not editing
* Only a DEPOSIT (with its VARIANCE) or a SETTLE's standalone VARIANCE, once, `rider_cash:reverse` and a reason, while
  the deposit's POS shift is still OPEN, if the drawer still holds the cash and the shortfall was not resolved since.
  The exact negative rows, the collections it settled back to HELD, a RIDER_CASH_REVERSAL out of the drawer. After the
  shift closes it is an adjustment (9c-2).

### 6. The cash limit is on EXPOSURE, checked under the rider lock
* Exposure = cash in hand + COD due on the rider's ACCEPTED / PICKED_UP deliveries + this delivery's cod_due. A COD
  delivery is refused when exposure >= the outlet's limit (`RIDER_COD_CASH_LIMIT_PAISE`, per-outlet override map:
  typed settings now, DB settings in Phase 11). Prepaid deliveries are never limited.
* The candidate search pre-filters (one indexed sum over <= max_active rows per candidate, inside the SAME statement).
  The binding check runs under the rider row lock at accept, assign, reassign and undo, where in-flight COD actually
  grows; offers do not add exposure (a rider has at most one pending offer). Two simultaneous assigns serialise on the
  rider row (tested: never past the limit).
* A dispatcher may override with `dispatch:override_cash_limit` and a reason: recorded in the command's params (the
  `delivery.command` audit row carries it). An undo never overrides.
* Consequence: a single COD order at or above the limit can only go out by override.

### 7. Lifecycle
* Ending a shift with cash is allowed (a dead phone must not trap a rider on duty); the response carries the balance
  and a warning.
* `delivery.cash_aging` (hourly): riders holding cash longer than `RIDER_CASH_MAX_HOLD_HOURS` are flagged once per
  holding (`cash_hold_alerted_at`, cleared at 0) and alerted as ONE capped `RiderCashHeldTooLong` event per outlet
  (ids only); gauges `riders_holding_cash`, `riders_cash_held_too_long`.
* Deactivating a staff account whose rider holds cash or a shortfall: 409 RIDER_HOLDS_CASH, unless
  `rider_cash:override` and a reason (its own audit row; the balances stay to be settled).
* `delivery.cash_verify` / `scripts/verify_rider_cash.py` (read-only, the scheduler's per-job lock): balances = ledger,
  collection = cash due, deposit = its drawer movement, reversal = the exact negative, no HELD collection at 0, every
  delivered COD delivery collected (since `RIDER_CASH_VERIFY_FROM`); gauge `rider_cash_drift`.

### 8. Lock order
* deliver / confirm: order -> delivery -> offer -> rider (unchanged; the collection rides the rider lock).
* deposit / reversal: rider -> POS shift (FOR SHARE). They never lock orders or deliveries; no path locks a shift
  before a rider. A COD hand move: order -> POS shift FOR SHARE; a shift close takes the shift FOR UPDATE and no order.

## Consequences
* deliver: +1 statement for COD (the collection INSERT), 0 for prepaid; accept: +1 for COD (the in-flight sum).
* Deposits cost 12-14 statements (PARTIAL / SETTLE / with a variance); a replay 3.
* Events `RiderCashDeposited`, `RiderCashVariance`, `RiderCashReversed` (aggregate rider, version = the rider row's),
  `RiderCashHeldTooLong` (aggregate outlet) on the delivery topic; the live relay ignores them (no stream shows cash).
* Open: the accounting treatment of COD cash and bank deposits (confirm with a CA); COD refunds go to the wallet, not
  cash; the shortfall policy (deduct from earnings? when?) is a legal / HR question for 9c-2.
