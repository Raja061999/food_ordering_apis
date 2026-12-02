# 0048. The notification pipeline: outbox -> one consumer group per channel, and a direct path for secrets (10a-1)

* Status: **Proposed (2026-12-02)**: built; verification pending (see "Measured").
* Date: 2026-12-02 · Phase 10a-1 (the first part of Phase 10: notifications, then feedback and tickets).
* Migration: 0050 (down 0049).
* Code:
  * `notifications/service.py`: `request_notification` (row + command in the caller's commit);
  * `notifications/consumer.py`: `dispatch` and one consumer class per channel (`notify-<channel>` groups);
  * `notifications/journal.py`: claim (row lock + lease), the guarded outcome writes, the direct row;
  * `notifications/senders.py`: `BaseNotificationSender` (Template Method), five channel senders,
    `NotificationSenderCreator` (Factory Method) and its direct `notify()`;
  * `notifications/providers.py`: the port, `MockNotifyProvider`, `InboxProvider`, `NoProvider`, `GuardedProvider`;
  * `notifications/recipients.py` (destination at send time), `jobs.py` (stuck gauge), `router_admin.py`,
    `dev_router.py`; `workers/notifications_worker.py`; `app/infra/factory.py` (`notification_providers`).
* Job: `notifications.stuck_check` (5 minutes). Alerts: `NotificationsStuck`, `NotificationProviderFailing`.

## Context
* SPEC flagship flow (d): outbox -> Kafka -> per-channel consumers, retry topics, DLQ, replay; Factory Method +
  Template Method; one consumer group per channel as a Bulkhead; "OTP always sent".
* Before 10a-1 every message (OTP, the POS wallet code, admin invites) was sent synchronously after COMMIT through
  the Phase 2a creators (SMS and email only), with no record of what was sent.
* Payments are simulated (no real gateway); the user chose the same for notifications.

## Decision

### 1. Decisions taken with the user (2026-12-02)
* **OTP stays direct**: sent from the request after COMMIT, with a timeout and a breaker, and now on the record.
  Everything else goes through Kafka. A Kafka outage must not block logins, and the 5 s / 1 m / 10 m retry tiers
  would deliver codes after they expire.
* **Providers are simulated**: one simulated provider for SMS / email / push / WhatsApp locally (its own tables and
  pool, switches per channel, the Redis dev mailbox as before); the cloud family has no provider yet.
* **Recipients**: customers and staff (riders); other staff alerts are out of scope. No marketing messages.

### 2. Found while building: secrets never enter Kafka (a correction to the plan)
* The plan named admin invites as the first Kafka caller. An invite email carries a single-use link token, just as
  an OTP carries a code. Through Kafka it would sit in plaintext in `outbox_events`, in the topic, in its retry
  topics and in the DLQ (kept for the replay window).
* Rule: `SECRET_EVENTS` = OTP, POS wallet OTP, admin invite. `request_notification` refuses them (ValueError);
  `creator.notify` (the direct path) accepts ONLY them. Their row is written with `direct = true` and empty params
  (CHECK `direct_has_no_params`); the body exists only in memory and, with the simulated provider in dev / test,
  in the 10-minute Redis mailbox. The simulated provider keeps a SHA-256 of the body, never the body.
* The first Kafka caller is instead `POST /admin/notifications/test`: a message to the caller's OWN account on the
  chosen channels (no destination field: it cannot message anyone else). Domain events come in 10a-2.

### 3. One row per message per channel
* `notification_deliveries` is the command's state, the delivery log and (in_app) the inbox entry.
* States: QUEUED -> SENDING -> SENT; FAILED, EXPIRED, SKIPPED are final. A FAILED row re-opens only through an
  operator's DLQ replay, and only for a REPLAYABLE reason (RETRIES_EXHAUSTED, RENDER_ERROR).
* No destination is stored before sending: the phone / email is read from the account at SEND time (a changed
  number is honoured, a deleted account is SKIPPED: RECIPIENT_GONE). Only the MASKED destination is kept.
* `params` hold what the template shows (checked: plain names, short strings / numbers); never a secret.
* `dedupe_key` + channel is unique: a job re-run or a redelivered domain event asks once.
* The command carries ids only (`delivery_id`, `channel`, `event`); its event_id IS the delivery id; its
  partition key is the recipient (one person's messages stay in order per channel).

### 4. Exactly one send per command, without a lock across the provider call
* **Claim** (one short transaction, `FOR UPDATE` on the row): settled -> duplicate (acked); SENDING with a running
  lease -> busy (RetryableError: the tier brings it back); past `expires_at` -> EXPIRED; no destination -> SKIPPED;
  else SENDING, attempts + 1, `claimed_until` = DB now + `NOTIFICATION_SEND_LEASE_S`.
* **Send** with NO transaction open: validate -> render -> send (provider key = delivery id).
* **Log**: every write after the claim is guarded by `(id, state = 'SENDING', attempts = the claim's attempt)`: a
  consumer whose lease ran out can never overwrite a newer attempt's outcome.
* Outcomes: accepted -> SENT; refused -> FAILED (PROVIDER_REJECTED + the provider's code), never retried; no
  provider -> SKIPPED (NO_PROVIDER); **never called** (breaker open, bulkhead full) -> back to QUEUED and retried;
  **no answer** -> the lease is ended (outcome UNKNOWN: never back to QUEUED) and the command retried with the SAME
  key; no answer on the last attempt -> FAILED (RETRIES_EXHAUSTED) on the record, then the command to the DLQ.
* No `processed_events` marker: the effect is idempotent by the row (as for rider payouts, ADR 0046).
* Settings refuse a lease shorter than 2 x the send timeout + 5 s (a call may wait one timeout for a bulkhead slot,
  then take one timeout).

### 5. The bulkhead
* One consumer group per channel on ONE topic (as SPEC 2.8 names it). Each group reads every command and acks the
  other channels' without a write. The retry tiers are shared topics read by each group's own tier groups; a
  retried SMS command is skipped the same way by the email tiers (cheap: a header and a JSON parse).
* Per channel per process: `GuardedProvider` = a semaphore (`NOTIFICATION_MAX_IN_FLIGHT`, waited for at most one
  send timeout), a circuit breaker and a per-call timeout. The direct OTP path uses the same guard: a dead SMS vendor
  answers an OTP request in milliseconds once its breaker is open.
* `NOTIFICATION_CHANNELS` lets a deployment run a channel in its own process.

### 6. At-least-once, honestly
* The simulated provider is idempotent on our key: a retry after a lost answer is one message, two calls.
* Real SMS / WhatsApp APIs mostly have no idempotency key. There, the window "the provider accepted it, we did not
  record it" (a crash or a timeout after acceptance) can send a message twice. We accept that for notifications; the
  alternative (asking the provider before re-sending) depends on a status API per vendor.

## Alternatives
* **One topic per channel** (`notifications.sms.v1`, ...): no cross-channel reads, but five topic families and the
  routing decision at the producer. Rejected for now: the shared-topic cost is small and SPEC names one topic.
* **`processed_events` dedupe** (IdempotentDbConsumer): it cannot cover an external call (the call happens outside
  the transaction). The row state is the real guard.
* **OTP through Kafka** with an expiry: rejected with the user (section 1).

## Consequences
* An OTP now costs two small writes (open + outcome) around the provider call.
* `OtpService(uow, container)`: it needs the container for the providers (5 call sites changed).
* `notification_deliveries` grows with every message: BRIN on `created_at`; retention arrives with 10a-2.

## Measured
To be filled after verification.

## Open items
* 10a-2: domain events -> notifications (routing table), preferences, the in-app inbox (read / unread), push
  devices, DB template overrides, the admin log view and resend, retention.
* Real provider adapters (MSG91 / SES / FCM / WhatsApp Cloud) when there is a real deployment.
