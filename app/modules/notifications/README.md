# notifications module

Phase 10a-1 (ADR 0048). A notification is asked for with `service.request_notification(uow, NotificationRequest)` in
the caller's transaction: one `notification_deliveries` row (QUEUED) and one `NotificationRequested` command per
channel go into the same commit (Transactional Outbox). The outbox publisher puts the commands on
`foodapp.notifications.commands.v1`; ONE consumer group per channel (`notify-sms`, `notify-email`, `notify-push`,
`notify-whatsapp`, `notify-in_app`) takes its own: claim the row under its lock (SENDING + a lease), read the
destination from the account NOW, then `BaseNotificationSender.deliver` (validate -> render -> send -> log) on the
channel's guarded provider. A slow SMS vendor holds back only the SMS group (Bulkhead). No answer -> retry tiers with
the same key; the last tier fails it on the record and the command goes to the DLQ (a replay re-opens it). A refusal
is an outcome, never retried. Codes and invite links (SECRET_EVENTS) are sent DIRECTLY after COMMIT, logged without
params, and never touch the outbox or Kafka. Locally the provider is simulated (`mock_notify_*`, switches at
`PUT /debug/mock-notify/control`); the cloud family has none yet (SKIPPED, NO_PROVIDER).

```mermaid
sequenceDiagram
    participant API as Request (any module)
    participant PG as Postgres
    participant PUB as Outbox publisher
    participant K as Kafka notifications.commands
    participant SMS as notify-sms group
    participant P as SMS provider (guarded)
    API->>PG: INSERT delivery (QUEUED) + outbox command, ONE commit
    PUB->>PG: SKIP LOCKED batch
    PUB->>K: NotificationRequested {delivery_id, channel}
    K->>SMS: command (other channels' commands: acked, untouched)
    SMS->>PG: claim: FOR UPDATE -> SENDING, attempts+1, lease; destination from the account
    SMS->>P: deliver(key = delivery id) [bulkhead slot, breaker, timeout]
    alt accepted
        SMS->>PG: SENT (guarded by the attempt), masked destination
    else no answer
        SMS->>PG: lease ended (outcome unknown)
        SMS->>K: .retry.5s / .1m / .10m -> last tier: FAILED + DLQ
    else refused
        SMS->>PG: FAILED (PROVIDER_REJECTED, code)
    end
```

| Pattern | Where |
|---|---|
| Factory Method | `senders.py`: `NotificationSenderCreator.create_sender()` per channel (`creator_for`) |
| Template Method | `senders.py`: `BaseNotificationSender.deliver` (validate -> render -> send -> log); `BaseKafkaConsumer` |
| Abstract Factory | `app/infra/factory.py`: `notification_providers()` per infrastructure family |
| Adapter | `providers.py`: `MockNotifyProvider`, `InboxProvider`, `NoProvider` behind `ChannelProvider` |
| Proxy + Bulkhead + Circuit Breaker | `providers.py`: `GuardedProvider` (one per channel per process) |
| Transactional Outbox | `service.py`: the row and its command in one commit |
