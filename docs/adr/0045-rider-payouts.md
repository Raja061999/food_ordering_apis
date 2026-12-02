# 0045. Rider payouts, part 1: payout accounts, maker-checker payout batches, numbered pay periods (9c-2b-1)

* Status: **Accepted (2026-12-01)**. Written while Docker was down (2026-11-25); verified 2026-11-27 .. 12-01: database,
  concurrency, mutation, real-Kafka and EXPLAIN checks, the Linux replay and a live run with the real processes
  (docs/PROGRESS.md, Phase 9c-2b-2 section). The numbers below are from those runs.
* Date: 2026-11-25 · Phase 9c-2b-1. 9c-2b-2 (the bank: a port, a simulated bank behind a circuit breaker, a Kafka
  sender, reconciliation, alerts) is planned after this one is verified.
* Migration: 0047 (down 0046).
* Code:
  * `delivery/payouts.py`: accounts (`set_account`), the draft / approve / cancel desk (`RiderPayouts`), the pure plan
    (`plan_payout`), the expiry (`expire_payouts`), the reads;
  * `delivery/router_payouts.py`, `router_rider.py` (`GET /rider/payouts`), `pay_schemas.py`;
  * `delivery/pay_jobs.py`: the verifier's period-aware `balance` check and the new `payout_line` / `payout_batch`
    checks; `delivery/models.py`: `Rider.pay_period`, the ledger's `pay_period` / `payout_line_id`,
    `RiderPayoutAccount`, `RiderPayoutBatch` (`close()`: the only status writer), `RiderPayoutLine`.
* Routes (admin surface, `/admin/outlets/{o}` unless noted):
  * `PUT/GET /riders/{r}/payout-account`;
  * `POST/GET /rider-payouts`, `GET /rider-payouts/{b}`, `POST /rider-payouts/{b}/approve|cancel` (Idempotency-Key
    on the three writes);
  * `GET /admin/rider/payouts` (the rider's own; no id).
* Job: `delivery.payouts_expire` (hourly). The 9c-2a alert `RiderEarningsDrift` now also covers the payout checks.
* Tests: `test_rider_payouts.py`, `test_rider_payouts_concurrency.py`, `test_rider_payouts_db_guards.py` (as the app
  role), `test_rider_payout_units.py`.

## Context
* 9c-2a records what a rider earns and what is deducted, but the money never leaves: the balance only grows, and the
  "pay period" behind the 50 % deduction cap is "since the rider joined".
* Paying riders moves real money. The usual failures are paying twice, paying the wrong account (an insider or an
  attacker redirects it) and one person paying out on their own. The design has to rule out each of them.
* There is no bank integration yet (payments are simulation only: no real provider). This step builds everything up
  to "approved" so the bank step only has to send.

## Decision

### 1. Decisions taken with the user (2026-11-25)
* Split 9c-2b into 9c-2b-1 (this) and 9c-2b-2 (the bank).
* **The money leaves the balance at the DRAFT**, not at approval: the draft holds it, so a deduction or an adjustment
  in between cannot take it; a cancel gives it back.
* Payout accounts are set by a manager and checked by hand, with a **24-hour hold** after any change; no second
  approver for account changes.
* **Manual batches only** (no weekly job yet). **Minimum payout Rs 100** (`RIDER_PAYOUT_MIN_PAISE`).

### 2. The pay period is a number, stamped by the database
* `riders.pay_period` starts at 1. Every ledger row gets `pay_period` from a **BEFORE INSERT trigger** that reads the
  rider row (`rider_earnings_ledger_period`), whatever the INSERT says. No write path (the consumer, a resolve, an
  approval, a payout) has to remember it, and a raw INSERT cannot put a row in the wrong period.
* A draft closes the period: its PAYOUT row is stamped with the closing number, then the rider moves to the next
  number with `earned_period_paise` and `deducted_period_paise` at 0 (one set-based UPDATE, AFTER the ledger INSERT:
  the order is pinned by a unit test).
* **Why not a timestamp boundary:** `created_at` is the transaction's start (`now()`). A transaction that began
  before a payout but took the rider lock after it would carry an earlier timestamp than the payout while it really
  belongs to the new period. All writers hold the rider lock, so the number the trigger reads cannot move under them.
* Existing rows got period 1 (ADD COLUMN ... DEFAULT 1, metadata-only; then DROP DEFAULT). That is true: no payout
  ever ran.
* Verifier: the period's totals = the rows of the rider's CURRENT period; the period number = 1 + the rider's PAYOUT
  rows; no row from a later period.

### 3. The draft
* LOCK 1: the batch row is INSERTed first. A partial unique index allows **one DRAFT per outlet**; a second draft
  waits on that index until the first commits, then gets 409 RIDER_PAYOUT_DRAFT_EXISTS.
* LOCK 2: the outlet's riders (home outlet) with at least the minimum, `FOR UPDATE` in id order, at most 500. Inactive
  riders are included: a rider who left is still owed their pay.
* A rider is listed only with a payout account unchanged for `RIDER_PAYOUT_ACCOUNT_HOLD_HOURS` (24); the others come
  back in `skipped` with the reason (NO_ACCOUNT / ACCOUNT_ON_HOLD) and keep their balance. Nobody payable -> 409
  RIDER_PAYOUT_NOTHING_TO_PAY with `skipped` (nothing written).
* Each line takes the **whole balance** and snapshots the account (IFSC, last 4, holder, when it last changed), so a
  later account change never redirects a drafted line.
* Set-based writes: the lines, the PAYOUT rows, the riders, the batch's totals. The statement count does not grow
  with the number of riders (tested: 1 rider vs 4).
* The draft EXPIRES unapproved after `RIDER_PAYOUT_DRAFT_EXPIRY_HOURS` (72), fixed on the row as `expires_at`.

### 4. Approval and cancel
* Approve: the batch row locked; DRAFT, not past `expires_at` (DB clock), the version the approver saw.
  * **Four eyes in the database:** CHECK `four_eyes` (`status <> 'APPROVED' OR decided_by <> created_by`), plus the
    API's 403 RIDER_PAYOUT_SELF_APPROVAL.
  * Never a batch that pays the approver (403 RIDER_REVIEW_SELF; each line copies its rider's staff id).
  * A total above `RIDER_PAYOUT_LARGE_BATCH_PAISE` (Rs 2,00,000) also needs `rider_pay:payout_approve_large`
    (ADMIN, ACCOUNTANT: head office) -> 403 RIDER_PAYOUT_LARGE.
  * Nothing moves at approval; the lines become APPROVED. 9c-2b-1 stops here.
* Cancel (a note required): every line's money back through a PAYOUT_REVERSAL row (UNIQUE per line), in the rider's
  CURRENT period. **The closed period's deduction cap is not restored**: the reversal is not "earned", so a cancel can
  only lower what a later DEDUCT may take. That favours the rider and keeps the period arithmetic one-directional.
* Expiry: the hourly job does what a cancel does, with no actor (CHECK `actor_unless_earning` now also allows a
  PAYOUT_REVERSAL without one), each batch in its own transaction, `SKIP LOCKED` on the batch row.
* All three take an **Idempotency-Key** (staff keys, scope `rider_pay`: the subject is the outlet for a draft and the
  batch for a decision). Same key + same body replays the first answer; a new key on a decided batch -> 409.

### 5. Payout accounts: never the full number
* Stored: holder's name, IFSC (CHECK on the RBI format), **last 4 digits** (CHECK `^[0-9]{4}$`: a full number does not
  fit). The account number is validated (9-18 digits) in the request and dropped: not stored, not logged, not
  returned, not in the audit snapshot (IFSC + last 4 + version only). Validation errors never echo the input.
* Set by staff with `rider_pay:payout_account`, **never by the rider** (CHECK `not_the_rider`, plus the API's 403).
* Every set restarts the hold. The number is not stored, so "the same account again" cannot be told from another
  account with the same IFSC and last 4.
* The rider sees the IFSC and last 4 of their own account at `GET /rider/payouts` and can raise a wrong one before a
  draft pays it.
* **9c-2b-2:** the number will be handed once to the bank adapter (beneficiary registration) and the bank's
  reference kept. Accounts entered before 9c-2b-2 will have to be entered again (there is no number to register).

### 6. Lock order
Global: **outlet rate-card advisory -> order -> delivery -> offer -> adjustment -> payout batch -> rider (id order,
all at once) -> variance row -> POS shift.**

| Path | Locks |
|---|---|
| draft | the batch's unique slot (INSERT) -> riders (FOR UPDATE, id order) |
| approve | the batch row |
| cancel / expiry | the batch row -> riders (id order) |
| account set | none (one upsert; a draft reads it under its rider lock and snapshots it) |

No path locks a rider and then a batch.

### 7. Permissions
| Permission | Roles |
|---|---|
| `rider_pay:payout_account` | ADMIN, OUTLET_MANAGER, ACCOUNTANT |
| `rider_pay:payout_draft` (draft, cancel) | ADMIN, OUTLET_MANAGER, ACCOUNTANT |
| `rider_pay:payout_approve` | ADMIN, OUTLET_MANAGER, ACCOUNTANT |
| `rider_pay:payout_approve_large` | ADMIN, ACCOUNTANT |

A rider, a cashier and a delivery manager hold none of them (a delivery manager reads pay with `rider_pay:read`).

## Consequences
* A draft takes the money at once. A forgotten draft holds riders' pay until it expires (72 h), and it blocks the next
  draft of the outlet until then.
* Events (`RiderPayoutDrafted` / `Approved` / `Cancelled`, aggregate `rider_payout_batch`) carry ids and amounts
  only. The future sender reads the lines from the database.
* An insider who controls an account change can still redirect a payout after the hold. What limits that: four eyes
  on every batch, the approver sees "account changed at", the rider sees their account, and every change is audited.
  Telling the rider when their account changes is Phase 10 (notifications).

## Measured (2026-11-30, from the real runs)
| What | Value |
|---|---|
| draft statements (1 rider / 4 riders: equal) | **15** for both (pinned by `test_the_draft_statement_count_does_not_grow_with_the_number_of_riders`) |
| approve / cancel statements | approve 12-13 (a replayed key: 3); cancel 15 |
| `GET /rider/payouts` statements | 4 |
| account PUT statements | 7 (8 the first time); since 9c-2b-2 it includes the bank registration |
| integration (flow 12, db guards 4) | 16 / 16 |
| concurrency file, 20 runs in a row | 5 tests x 20 runs: 20 / 20 |
| migration 0047 up / down / up + `alembic check` | clean; after the downgrade the rows are equal and the schema is equal except how Postgres prints the rebuilt `ck_rider_earnings_ledger_kind` (`kind::text = ANY (ARRAY[...]::text[])` vs `ANY (ARRAY[(...)::text, ...])`: the same three kinds); `alembic check` at head (0048): no drift |
| mutation checks | all caught: the period trigger removed (19 tests fail), four_eyes made `CHECK (true)` in 0048 (the version in force; the app-role guard test fails), the draft-slot index not unique (3 tests incl. the two-drafts race), the ledger INSERT moved after CLOSE_PERIOD (3 tests) |
| EXPLAIN (`docs/explain/phase9c2_pay.md`, 120,600 lines) | PAYABLE 2.2 ms (one outlet's 1,206 riders), `GET /rider/payouts` 0.37 ms, a 1,206-line batch detail 2.5 ms |

Found by the verification: `payouts._native` had the same orjson pattern that made 9c-2a's adjustment requests answer
500 (asyncpg's UUID class after a refresh). It was fixed with `default=str` (ADR 0044) before these tests ran, so a
failure here was never observed, only the same code shape.

## Open items
* CA / HR: TDS on rider payouts (the payout is gross today), the payout schedule.
* Ops: a weekly automatic draft (decided: manual only for now).
* 9c-2b-2: the bank port, the simulated bank, the sender consumer, reconciliation, stuck / failed payout alerts:
  ADR 0046 (accepted 2026-12-01).
