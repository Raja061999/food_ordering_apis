"""
PURPOSE:    The rider leg as the CUSTOMER sees it in their order (9a): status, attempt, the rider's name once one has
            accepted, and the 4-digit handover code ONLY while the food is on its way (PICKED_UP).
LAYER:      modules / delivery (read model)
DEPENDS ON: delivery (models, otp), admin_users (the rider's name), orders.schemas.CustomerDeliveryOut
USED BY:    orders.service.OrderReadService.detail (customer GET /orders/{id})
PERF: ONE statement (uq_deliveries_order_attempt: the newest attempt; riders + admin_users by PK).
"""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.static_data.delivery import DeliveryStatus
from app.core.config import Settings
from app.modules.admin_users.models import AdminUser
from app.modules.delivery.models import Delivery, Rider
from app.modules.delivery.otp import delivery_code
from app.modules.orders.schemas import CustomerDeliveryOut


async def customer_delivery(
    session: AsyncSession, settings: Settings, order_id: uuid.UUID
) -> CustomerDeliveryOut | None:
    row = (
        await session.execute(
            select(Delivery, AdminUser.name)
            .outerjoin(Rider, Rider.id == Delivery.rider_id)
            .outerjoin(AdminUser, AdminUser.id == Rider.admin_user_id)
            .where(Delivery.order_id == order_id)
            .order_by(Delivery.attempt.desc())
            .limit(1)
        )
    ).first()
    if row is None:
        return None
    d, name = row
    carrying = d.status == DeliveryStatus.PICKED_UP
    return CustomerDeliveryOut(
        status=d.status,
        attempt=d.attempt,
        rider_name=name if d.rider_id else None,
        code=delivery_code(settings, d.id, d.attempt) if carrying else None,
        has_photo=d.photo_upload_id is not None,  # 9c-3: from the same row, 0 extra statements
    )
