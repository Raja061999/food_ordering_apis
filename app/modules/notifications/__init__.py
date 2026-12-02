"""
PURPOSE:    Notifications (Phase 10a-1, ADR 0048): requests queued through the outbox to
            foodapp.notifications.commands.v1, one consumer group per channel, the Template Method senders built by
            Factory Method creators on guarded (bulkhead + breaker + timeout) providers, the delivery log; and the
            DIRECT path for secret-bearing messages (OTP, invite links), logged but never queued.
LAYER:      modules / notifications
"""
