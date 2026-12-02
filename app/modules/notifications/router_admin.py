"""
PURPOSE:    Admin notification routes (Phase 10a-1, ADR 0048):
              POST /notifications/test                    queue a test message to YOURSELF on chosen channels
              GET  /notifications/deliveries/{delivery_id} one delivery's log entry (state, outcome, masked destination)
LAYER:      modules / notifications (HTTP)
DEPENDS ON: notifications (service, recipients, schemas, models), rbac.dependencies, api.docs
USED BY:    app.api.admin_app

RULES: both need `notification:manage` (head office: ADMIN, SUPER_ADMIN). A test message goes to the caller's OWN
account only (no free-form destination: this route can never be used to message someone else).
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Depends

from app.api.docs import describe
from app.common.static_data.error_codes import ErrorCode as E
from app.common.static_data.notification_templates import Channel, NotificationEvent
from app.common.static_data.notifications import RecipientKind
from app.common.static_data.permissions_catalogue import Permission as Perm
from app.core.exceptions import AppError, NotFoundError
from app.core.middleware.errors import responses_for
from app.core.responses import Envelope, ok
from app.core.uow import UnitOfWork
from app.modules.auth.dependencies import get_request_uow
from app.modules.notifications.models import NotificationDelivery
from app.modules.notifications.recipients import contact_of, destination_for
from app.modules.notifications.schemas import DeliveryOut, QueuedOut, TestSendIn, TestSendOut
from app.modules.notifications.service import NotificationRequest, request_notification
from app.modules.rbac.dependencies import AdminAccess, require_permissions

router = APIRouter(prefix="/notifications")
TAG = "Admin - Notifications"
AUTH = (E.UNAUTHORIZED, E.TOKEN_INVALID, E.TOKEN_EXPIRED, E.TOKEN_REVOKED, E.WRONG_AUDIENCE)
READ = (*AUTH, E.PERMISSION_DENIED, E.RATE_LIMITED, E.VALIDATION_ERROR)
Uow = Annotated[UnitOfWork, Depends(get_request_uow)]
HEAD_OFFICE = "Head office (ADMIN, SUPER_ADMIN)"


class NoDestinationError(AppError):
    code = E.NOTIFICATION_NO_DESTINATION


@router.post(
    "/test",
    status_code=202,
    tags=[TAG],
    summary="Send a test notification to yourself",
    description=describe(
        "Queue one TEST message per channel to YOUR OWN account (phone for SMS / WhatsApp, email, inbox), to check "
        "that a channel works end to end: outbox -> Kafka -> the channel's consumer group -> its provider. Answers "
        "202 with one delivery id per channel; follow each at GET /notifications/deliveries/{id}.",
        who=HEAD_OFFICE,
        permission=Perm.NOTIFICATION_MANAGE,
        rules="Only to yourself: there is no destination field. A channel your account has no destination for "
        "(no phone for SMS) -> 422 NOTIFICATION_NO_DESTINATION and nothing is queued. Push needs a registered device "
        "(10a-2): it is accepted and ends SKIPPED (NO_DESTINATION). In the cloud family (no provider yet) external "
        "channels end SKIPPED (NO_PROVIDER). A test message expires after 10 minutes (EXPIRED, never sent late).",
        side_effects="One notification_deliveries row (QUEUED) and one NotificationRequested command per channel, "
        "in ONE transaction (outbox); topic foodapp.notifications.commands.v1. Nothing is sent by this request.",
        notes="**PATTERN:** Transactional Outbox -> per-channel consumer groups (Bulkhead) -> BaseNotificationSender "
        "(Template Method) built by a NotificationSenderCreator (Factory Method).",
    ),
    operation_id="admin_notifications_test",
    response_model=Envelope[TestSendOut],
    responses=responses_for(*READ, E.NOTIFICATION_NO_DESTINATION),
)
@require_permissions(Perm.NOTIFICATION_MANAGE)
async def test_send(body: TestSendIn, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """Queue a test message to the caller on each channel."""
    me = access.principal.subject_id
    contact = await contact_of(uow.session, RecipientKind.ADMIN, me)
    if contact is None:
        raise NotFoundError()
    channels = list(dict.fromkeys(body.channels))
    # RULE: push has no device registry before 10a-2: accepted, it ends SKIPPED (NO_DESTINATION) on the record
    missing = [c.value for c in channels if c is not Channel.PUSH and destination_for(contact, c).destination is None]
    if missing:
        raise NoDestinationError(data={"channels": missing})
    queued = await request_notification(
        uow,
        NotificationRequest(
            event=NotificationEvent.TEST,
            recipient_kind=RecipientKind.ADMIN,
            recipient_id=me,
            channels=channels,
            params={"name": contact.name.split(" ")[0][:40] or "there"},
            expires_in=timedelta(minutes=10),
        ),
    )
    await uow.commit()
    out = TestSendOut(queued=[QueuedOut(channel=q.channel, delivery_id=q.delivery_id) for q in queued])
    return ok(out.model_dump(mode="json"), message="Test notification queued")


@router.get(
    "/deliveries/{delivery_id}",
    tags=[TAG],
    summary="Read one delivery",
    description=describe(
        "One message on one channel: its state (QUEUED -> SENDING -> SENT, or FAILED / EXPIRED / SKIPPED), the "
        "reason it ended as it did, attempts, the provider and its message id, and the MASKED destination.",
        who=HEAD_OFFICE,
        permission=Perm.NOTIFICATION_MANAGE,
        rules="Never the body or the template parameters. Direct (secret-bearing) messages appear too, with "
        "`direct: true`. Unknown id -> 404.",
        notes="**PERF:** one primary-key read.",
    ),
    operation_id="admin_notifications_delivery_get",
    response_model=Envelope[DeliveryOut],
    responses=responses_for(*READ, E.NOT_FOUND),
)
@require_permissions(Perm.NOTIFICATION_MANAGE)
async def get_delivery(delivery_id: uuid.UUID, uow: Uow) -> dict[str, Any]:
    """Read one delivery."""
    row = await uow.session.get(NotificationDelivery, delivery_id)
    if row is None:
        raise NotFoundError("No such delivery")
    return ok(DeliveryOut.of(row).model_dump(mode="json"))
