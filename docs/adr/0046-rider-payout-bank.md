# 0046. Rider payouts, part 2: the payout bank (sending lines, the bank's answers, a simulated bank) (9c-2b-2)

* Status: **Accepted (2026-12-01)**. Written while Docker was down (2026-11-26); verified 2026-11-27 .. 12-01: database,
  concurrency, mutation, real-Kafka and EXPLAIN checks, the Linux replay and a live run with the real processes
  (docs/PROGRESS.md, Phase 9c-2b-2 section). The numbers below are from those runs.
* Date: 2026-11-26 · Phase 9c-2b-2.
* Migration: 0048 (down 0047).
* Code:
  * `delivery/bank.py`: the PayoutBank port, `MockBank` (simulated), `DisabledBank`, `GuardedBank` (breaker + timeout);
  * `delivery/payout_sender.py`: claim -> call -> settle (`send_batch`, `run_payout_sends`, `settle_line`);
  * `delivery/payout_consumer.py`: the `rider-payouts` consumer (in `workers.delivery_worker`);
  * `delivery/payouts.py`: the account PUT registers with the bank; the draft's two new skip reasons;
  * `delivery/bank_dev_router.py`: the simulated bank's switches (dev / test only);
  * `infra/factory.py`: `payout_bank()` per family; `delivery/pay_jobs.py`: the verifier's line / batch checks.
* Job: `delivery.payouts_send` (every 5 min). Alerts: `RiderPayoutStuck`, `RiderPayoutFailures`.
* Tests:
  * `test_rider_payout_bank.py` (12);
  * `test_rider_payout_bank_concurrency.py` (5);
  * `test_rider_payout_bank_db_guards.py` (3, as the app role);
  * `test_rider_payout_bank_units.py` (17).

## Context
* 9c-2b-1 stops at an APPROVED batch: the money has left the riders' balances, nothing has been paid.
* Payments are simulation only (no real provider). The bank is therefore a port with a simulated adapter, the same
  shape as the payment gateway (6a), so a real bank later is an adapter and nothing else.
* Paying through a bank fails in three ways that matter:
  * the answer is lost after the money moved;
  * the bank is down or slow;
  * the bank refuses a transfer (closed or invalid account).
  The first is the one that pays twice if handled carelessly.

## Decision

### 1. Decisions taken with the user (2026-11-26)
* **Registration at the account PUT:** the full number goes to the bank once and only its reference is kept. The bank
  down -> 503, nothing saved. Accounts from 9c-2b-1 (no reference) are skipped by a draft (`ACCOUNT_NOT_REGISTERED`)
  until entered again.
* **A refused transfer:** the line is FAILED; one PAYOUT_REVERSAL gives the money back (the rider's current period);
  the account is flagged and drafts skip it (`ACCOUNT_FAILED`) until a manager enters it again. No automatic retry.
* **A batch is COMPLETED** when every line is PAID or FAILED, with paid / failed counts and sums. No "partly failed"
  status.
* One sub-phase, built on top of the unverified 9c-2a and 9c-2b-1 (the user accepted the stacking risk).

### 2. The port
* `register_beneficiary(ifsc, number, holder) -> ref`, `transfer(key, ref, amount) -> handle` (idempotent on the
  key), `transfer_status(key) -> handle | None` (None: never received).
* Two exceptions:
  * `BankUnavailableError`: no answer, retryable; for a transfer the outcome is UNKNOWN.
  * `BankRejectedError(code)`: an answer, permanent.
  * `BankCircuitOpenError` (a subclass of Unavailable): the call was NOT made.
* `GuardedBank`: a timeout of PAYOUT_BANK_TIMEOUT_S per call; the breaker opens after PAYOUT_BANK_BREAKER_FAILURES
  failures; a refusal counts as the bank being up. Spans name the operation only, never an argument.
* Families: local = `MockBank` on its own pool (the 5b-2 lesson); cloud = `DisabledBank` (no real bank yet, so prod
  holds approved payouts and `RiderPayoutStuck` warns). Prod refuses the local family, so the simulated bank never
  runs in prod.

### 3. Claim -> call -> settle (the refunds pattern)
* **Claim:** APPROVED -> SENDING (sent_at, attempts + 1), `FOR UPDATE SKIP LOCKED`, committed.
* **Call:** with no transaction open.
* **Settle:** in its own transaction:
  * PROCESSED -> PAID (bank_ref);
  * FAILED -> FAILED plus the reversal and the flag;
  * PENDING -> stays SENDING with the bank's reference.
* **The transfer key is the line's id on every attempt.** A retry can never pay twice: the bank answers the same key
  with the same transfer.
* **APPROVED means "the bank never received it".** A line goes back to APPROVED only when the call was never made
  (the breaker was open, the run's budget ran out). Once a call was made, only the bank's answer moves the line.
* **Stuck lines** (SENDING for RIDER_PAYOUT_SEND_STUCK_MINUTES: a timeout, a crash, a PENDING transfer) are claimed
  again by the job, which ASKS the bank first and sends the same key only if the bank never received it.
* A line without a bank reference (drafted before 0048) cannot be sent: the job fails it (`NOT_REGISTERED`) and the
  money goes back.
* The bank reporting PROCESSED for another amount is never settled: the line stays SENDING, logged as an error
  (`mismatch`).

### 4. Who sends
* **The `rider-payouts` consumer** on RiderPayoutApproved: that batch's lines, CHUNK at a time, for at most
  RIDER_PAYOUT_SEND_BUDGET_S (well inside Kafka's poll interval). It has no dedupe marker, because the effect is
  idempotent by the lines' state. It never raises for the bank: the retry tiers would only retry the same outage.
* **The `delivery.payouts_send` job** (every 5 minutes): unsendable lines, stuck lines, unsent lines, at most
  PAYOUT_SEND_MAX_LINES per run. It then sets the gauge `rider_payout_lines_stuck`: lines of batches approved over
  RIDER_PAYOUT_STUCK_ALERT_MINUTES ago with no answer.
* Kafka stays the only queue: the event starts the work, and the database state is the source of truth for what
  is left.

### 5. Completion and the account flag
* A settle locks the batch row first, so answers for one batch take turns. The one that leaves no line APPROVED /
  SENDING completes the batch (`RiderPayoutBatch.complete()`) and writes `RiderPayoutCompleted`, exactly once.
* The flag on FAILED updates the account only if it still has the reference the line was sent to. An account a
  manager entered meanwhile is never flagged by an old line.
* CHECKs (0048) make the database refuse:
  * a PAID line without bank_ref / settled_at;
  * a SENDING / PAID line without a beneficiary;
  * a FAILED line without a code;
  * a COMPLETED batch whose counts do not cover every line;
  * a COMPLETED batch approved by its drafter (four_eyes now covers COMPLETED).

### 6. Lock order
Global: **outlet rate-card advisory -> order -> delivery -> offer -> adjustment -> payout batch -> payout line ->
rider -> variance row -> POS shift; payout account after the rider.**

| Path | Locks |
|---|---|
| claim | payout lines only (SKIP LOCKED), committed |
| bank call | none |
| settle | batch -> line -> rider (FAILED) -> account (FAILED, same reference) |
| account set | the bank call before any write, then the account upsert |

### 7. Privacy
* The full number is handed to the bank once and is not stored by us, nor by the simulated bank. A hash would not
  help: 9 to 18 digits are guessable, so a hash is the number.
* The holder's name is never logged and not in spans.
* Events and logs carry ids, amounts and the bank's codes. The audit snapshot gains `registered` (true / false), never
  the reference.
* The 422 for a refused account returns the bank's code, never the input.

## Consequences
* A registration whose answer is lost leaves an unused beneficiary at the bank. Harmless: nothing points at it.
* The account PUT holds its request connection (no row lock) for up to PAYOUT_BANK_TIMEOUT_S while the bank answers.
* In the cloud family every account PUT answers 503 until a real bank exists: payouts are simulated only.
* An APPROVED batch now changes after approval (counts, COMPLETED). A cancel is still DRAFT-only.

## Measured (2026-11-30, from the real runs)
| What | Value |
|---|---|
| settle statements (app pool; the simulated bank has its own) | PAID **6** (the line's batch id, batch lock, line lock, line UPDATE, batch counts UPDATE, open-lines count); FAILED **10** (+ rider lock, reversal INSERT, balance UPDATE, account flag); the completing settle **+3** (status UPDATE, a refresh SELECT, the outbox INSERT); a claim: 1 per chunk |
| account PUT statements (with the bank call) | 7 (8 the first time) |
| integration (flow 12, db guards 3) | 15 / 15 |
| concurrency file, 20 runs in a row | 5 tests x 20 runs: 20 / 20 |
| migration 0048 up / down / up + `alembic check` | clean; after the downgrade schema and rows identical to 0047; `alembic check` at head: no drift; no invalid index, no unvalidated constraint |
| mutation checks | all caught. A new uuid as the key per attempt: 11 tests (incl. one transfer per line). A release after a real call: 4 (the lost answer, the outage, the stuck gauge, the late sender). The settle without the batch lock: the two-answers race, **3 of 5 runs** (when the race happens the batch's version counter turns it into a StaleDataError, never a double completion). The flag without the reference match: exactly `test_a_refused_line_never_flags_the_account_a_manager_enters_meanwhile` |
| alert rules (promtool: 8 rules in delivery.yml) | `test_alert_rules_are_valid` + `test_alert_rules_unit_tests_pass`: passed |
| Kafka end to end (`test_rider_payouts_kafka.py`) | `kill -9` of the real worker mid-batch: at the kill 1 line PAID, 5 SENDING (a run claims CHUNK lines before calling the bank); the redelivered event sends nothing (nothing APPROVED); the job asks the bank about each SENDING line and sends the same key only where it never arrived: 6 lines, **one transfer each**, one RiderPayoutCompleted; 3 / 3 runs |
| EXPLAIN (`docs/explain/phase9c2_pay.md`, 120,600 lines, 70 open) | every claim, the stuck gauge and the per-settle count read only ix_rider_payout_lines_open: 0.03-3.7 ms |

## Open items
* A real bank adapter (RazorpayX payouts or a bank API) and its webhook (calls `settle_line`), when payments stop
  being simulated.
* TDS on payouts (gross today); notifying riders (Phase 10, from `RiderPayoutCompleted`).
* A breaker-state metric (today an open breaker shows up as `RiderPayoutStuck`).
