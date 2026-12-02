"""
PURPOSE:    The provider's outcome as a domain event on foodapp.payments.events.v1 (PaymentCaptured / PaymentFailed),
            written to the outbox by the notification handler (5b-2: the mock's dev endpoint; Phase 6: the signed
            webhook), keyed by the payment intent, carrying the CHECKOUT's trace context.
LAYER:      modules / payments (events)
DEPENDS ON: messaging.outbox, payments.models, static_data
USED BY:    payments.service.record_notification; consumer: payments.consumer.PaymentEventsConsumer
PII: ids, amount and status only.
"""

from __future__ import annotations

from app.common.static_data.checkout import PaymentEventType
from app.common.static_data.kafka_topics import Topic
from app.messaging.outbox import OutboxMessage, next_aggregate_version
from app.modules.payments.models import PaymentIntent

AGGREGATE = "payment"


def payment_outcome(intent: PaymentIntent, event: PaymentEventType, failure_code: str | None) -> OutboxMessage:
    """Call with the intent row LOCKED (its event_version orders the events, ADR 0009 producer rule)."""
    return OutboxMessage(
        topic=Topic.PAYMENTS_EVENTS.value,
        event_type=event.value,
        aggregate_type=AGGREGATE,
        aggregate_id=str(intent.id),
        aggregate_version=next_aggregate_version(intent),
        payload={
            "intent_id": str(intent.id),
            "purpose": intent.purpose,  # 6b: CHECKOUT (saga_id) | TOPUP (topup_id)
            "saga_id": str(intent.checkout_saga_id) if intent.checkout_saga_id else None,
            "topup_id": str(intent.wallet_topup_id) if intent.wallet_topup_id else None,
            "gateway": intent.gateway,
            "gateway_ref": intent.gateway_ref,
            "amount_paise": intent.amount_paise,
            "failure_code": failure_code,
        },
        headers=dict(intent.trace_carrier) or None,
    )
