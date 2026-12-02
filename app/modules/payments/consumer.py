"""
PURPOSE:    The `checkout-payments` consumer of foodapp.payments.events.v1: applies the provider's outcome to the
            checkout saga (or, 6b, credits a wallet top-up) exactly once (dedupe marker + intent + saga state in ONE
            transaction), then runs the saga on (place the order after a capture, compensate after a failure).
LAYER:      modules / payments (consumer)
DEPENDS ON: messaging.idempotent (IdempotentDbConsumer), payments.service, checkout.saga, payments.dependencies
USED BY:    workers.payments_worker

ORDERING: COMMUTATIVE with an explicit rule instead of a version skip: CAPTURE WINS (payments.service). A FAILED that
          arrives after a CAPTURED is ignored; a CAPTURED after the saga gave up is kept and flagged needs_refund.
"""

from __future__ import annotations

import uuid
from typing import Any, ClassVar

from app.common.static_data.checkout import PaymentEventType
from app.common.static_data.kafka_topics import Topic
from app.common.static_data.wallet import IntentPurpose
from app.core.logging import get_logger
from app.core.uow import UnitOfWork
from app.messaging.base_consumer import ConsumerOrdering, InboundRecord
from app.messaging.envelope import EventEnvelope
from app.messaging.idempotent import IdempotentDbConsumer
from app.messaging.retry_policy import NonRetryableError
from app.modules.checkout.saga import CheckoutSagaRunner
from app.modules.payments.dependencies import build_gateway
from app.modules.payments.service import Applied, apply_outcome
from app.modules.wallet.topups import apply_topup_outcome

log = get_logger()


class PaymentEventsConsumer(IdempotentDbConsumer):
    """Provider outcome -> saga (exactly-once effect on at-least-once delivery)."""

    topics: ClassVar[tuple[str, ...]] = (Topic.PAYMENTS_EVENTS.value,)
    group_id: ClassVar[str] = "checkout-payments"
    ordering: ClassVar[ConsumerOrdering] = ConsumerOrdering.COMMUTATIVE

    def __init__(self, settings: Any, publisher: Any, **kw: Any) -> None:
        super().__init__(settings, publisher, **kw)
        self.gateway = build_gateway(settings)  # lives as long as the worker process
        self.runner = CheckoutSagaRunner(self.session_factory, settings, gateway=self.gateway)
        self._applied: dict[str, Applied] = {}

    async def prepare(self, envelope: EventEnvelope, record: InboundRecord) -> Any:
        try:
            event = PaymentEventType(envelope.event_type)
            intent_id = uuid.UUID(envelope.payload["intent_id"])
            purpose = IntentPurpose(envelope.payload.get("purpose") or IntentPurpose.CHECKOUT)
            saga_id = uuid.UUID(envelope.payload["saga_id"]) if purpose is IntentPurpose.CHECKOUT else None
        except (ValueError, KeyError, TypeError) as exc:
            raise NonRetryableError(f"bad payment event: {type(exc).__name__}") from exc  # poison -> DLQ
        return event, saga_id, intent_id, envelope.payload.get("failure_code")

    async def apply(self, uow: UnitOfWork, envelope: EventEnvelope, prepared: Any) -> None:
        event, saga_id, intent_id, failure_code = prepared
        if saga_id is None:  # 6b: a wallet top-up: credit it in THIS (dedupe) transaction; no saga to run
            await apply_topup_outcome(uow, self.settings, intent_id, event, failure_code)
            return
        self._applied[str(envelope.event_id)] = await apply_outcome(uow, saga_id, intent_id, event, failure_code)

    async def after_commit(self, envelope: EventEnvelope, prepared: Any) -> None:
        applied = self._applied.pop(str(envelope.event_id), None)
        if applied is None or not applied.run_saga:
            return
        try:
            await self.runner.run(applied.saga_id)  # place the order / compensate now (recovery covers a crash here)
        except Exception as exc:  # noqa: BLE001 - the outcome is committed; the recovery job finishes the saga
            log.warning("payment.saga_run_deferred", saga_id=str(applied.saga_id), error=type(exc).__name__)
