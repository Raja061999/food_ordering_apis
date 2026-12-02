"""
PURPOSE:    Schemas for the customer's orders: a summary per order (history) and the full snapshot (detail), rendered
            ONLY from the order's own columns (they still render after the customer is deleted); 5c: the modify /
            preview / cancel requests (full desired state, replace semantics), the preview answer and revisions.
LAYER:      modules / orders (API contract)
DEPENDS ON: pydantic, orders.models
USED BY:    orders.router, orders.changes

SAFETY: requests forbid unknown fields and never carry a price (prices are always read server-side).

PII: the detail shows the customer's own name and delivery address back to them; the point (lat / lng) is never
     returned.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.common.static_data.cancellation_reasons import CancellationReason
from app.modules.orders.models import Order, OrderItem, OrderRevision, OrderStatusLog


class OrderSummaryOut(BaseModel):
    id: uuid.UUID
    status: str = Field(examples=["PENDING"])
    placed_at: datetime
    outlet_id: uuid.UUID
    payment_method: str = Field(examples=["COD"])
    payment_status: str = Field(examples=["PENDING"])
    payable_paise: int
    coupon_code: str | None

    @classmethod
    def of(cls, o: Order) -> OrderSummaryOut:
        return cls(
            id=o.id,
            status=o.status,
            placed_at=o.placed_at,
            outlet_id=o.outlet_id,
            payment_method=o.payment_method,
            payment_status=o.payment_status,
            payable_paise=o.payable_paise,
            coupon_code=o.coupon_code,
        )


class OrderItemOut(BaseModel):
    line_no: int
    variant_id: uuid.UUID
    name: str
    label: str
    hsn: str
    qty: int
    unit_price_paise: int
    discount_paise: int
    tax_rate_bps: int
    taxable_paise: int
    cgst_paise: int
    sgst_paise: int
    igst_paise: int
    total_paise: int


class TimelineOut(BaseModel):
    from_status: str | None
    to_status: str
    at: datetime
    reason: str | None


class CustomerDeliveryOut(BaseModel):
    """9a: the rider leg as the customer sees it (no rider position here; 9b adds live tracking)."""

    status: str = Field(
        examples=["PICKED_UP"],
        description="UNASSIGNED / OFFERED (finding a rider) / ACCEPTED / PICKED_UP / DELIVERED / FAILED / CANCELLED",
    )
    attempt: int
    rider_name: str | None = Field(description="The rider's name once one has accepted")
    code: str | None = Field(
        description="Show this 4-digit code to the rider at the door; only while the food is on its way (PICKED_UP)"
    )
    has_photo: bool = Field(
        default=False,
        description="9c-3: the rider took a handover photo (GET /orders/{id}/delivery/photos, once it is checked)",
    )


class OrderDetailOut(OrderSummaryOut):
    """The order snapshot (prices, tax and address as placed, or as last modified)."""

    version: int = Field(description="Send back as `expected_order_version` to modify (optimistic lock)")
    modification_count: int
    modifiable_until: datetime | None = Field(
        description="Modify allowed until (DB clock); null = not modifiable any more (status, window or limit). "
        "Cancel is allowed whenever the status is PENDING."
    )
    captured_paise: int = Field(description="ONLINE: the amount paid; COD: 0")
    refund_due_paise: int = Field(description="Owed back to the customer (derived; refunds are issued in Phase 6)")
    cancel_reason: str | None
    cancelled_at: datetime | None
    reject_reason: str | None = Field(default=None, description="7a: why the outlet did not accept the order")
    rejected_at: datetime | None = None
    customer_name: str
    address: dict[str, Any] = Field(description="Delivery address text as placed (no coordinates); {} at the counter")
    channel: str = Field(default="ONLINE", examples=["ONLINE"], description="7c: ONLINE | POS")
    fulfilment: str = Field(default="DELIVERY", examples=["DELIVERY"], description="7c: DELIVERY | TAKEAWAY | DINE_IN")
    table_no: str | None = None
    outlet_gstin: str
    place_of_supply_state: str
    supply_kind: str
    tax_mode: str
    items: list[OrderItemOut]
    items_subtotal_paise: int
    item_discount_paise: int
    packaging_fee_paise: int
    delivery_fee_paise: int
    delivery_discount_paise: int
    taxable_paise: int
    cgst_paise: int
    sgst_paise: int
    igst_paise: int
    grand_total_paise: int
    wallet_applied_paise: int
    timeline: list[TimelineOut]
    delivery: CustomerDeliveryOut | None = Field(
        default=None, description="9a: the rider leg (customer view only; null before the kitchen starts it)"
    )

    @classmethod
    def detail(
        cls,
        o: Order,
        items: list[OrderItem],
        log: list[OrderStatusLog],
        *,
        modifiable_until: datetime | None = None,
    ) -> OrderDetailOut:
        summary = OrderSummaryOut.of(o).model_dump()
        return cls(
            **summary,
            version=o.version,
            modification_count=o.modification_count,
            modifiable_until=modifiable_until,
            captured_paise=o.captured_paise,
            refund_due_paise=o.refund_due_paise,
            cancel_reason=o.cancel_reason,
            cancelled_at=o.cancelled_at,
            reject_reason=o.reject_reason,
            rejected_at=o.rejected_at,
            customer_name=o.customer_name,
            address={k: v for k, v in (o.address or {}).items() if k not in ("lat", "lng", "id")},  # POS: {}
            channel=o.channel,
            fulfilment=o.fulfilment,
            table_no=o.table_no,
            outlet_gstin=o.outlet_gstin,
            place_of_supply_state=o.place_of_supply_state,
            supply_kind=o.supply_kind,
            tax_mode=o.tax_mode,
            items=[OrderItemOut.model_validate(i, from_attributes=True) for i in items],
            items_subtotal_paise=o.items_subtotal_paise,
            item_discount_paise=o.item_discount_paise,
            packaging_fee_paise=o.packaging_fee_paise,
            delivery_fee_paise=o.delivery_fee_paise,
            delivery_discount_paise=o.delivery_discount_paise,
            taxable_paise=o.taxable_paise,
            cgst_paise=o.cgst_paise,
            sgst_paise=o.sgst_paise,
            igst_paise=o.igst_paise,
            grand_total_paise=o.grand_total_paise,
            wallet_applied_paise=o.wallet_applied_paise,
            timeline=[
                TimelineOut(from_status=e.from_status, to_status=e.to_status, at=e.created_at, reason=e.reason)
                for e in log
            ],
        )


class OrderPageOut(BaseModel):
    items: list[OrderSummaryOut]
    next_cursor: str | None = Field(description="Pass as `cursor` for the next (older) page; null = last page")


# ---------------------------------------------------------------- 5c: modify / preview / cancel
class _Request(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ModifyLineIn(_Request):
    variant_id: uuid.UUID
    qty: int = Field(ge=1, le=999, examples=[2], description="The per-line cap (setting) is enforced by the service")


class ModifyPreviewIn(_Request):
    """The FULL desired order (replace semantics): every line you want, in order, and the delivery address."""

    lines: list[ModifyLineIn] = Field(min_length=1, max_length=200)
    address_id: uuid.UUID
    expected_order_version: int = Field(ge=1, description="The `version` you last saw (stale -> 409 STALE_VERSION)")
    drop_coupon: bool = Field(
        default=False, description="Remove the order's coupon (required when it no longer applies)"
    )


class ModifyIn(ModifyPreviewIn):
    expected_pricing_hash: str = Field(
        min_length=64, max_length=64, description="`pricing_hash` from the preview of THIS body"
    )


class CancelIn(_Request):
    reason: CancellationReason = Field(
        examples=["CUSTOMER_CHANGED_MIND"],
        description="One of CUSTOMER_CHANGED_MIND, ORDERED_BY_MISTAKE, DELIVERY_TOO_LATE, OTHER",
    )
    refund_to_wallet: bool = Field(
        default=False,
        description="6b: refund everything to the wallet (instant) instead of back to the card / UPI that paid",
    )


class CouponOutcomeOut(BaseModel):
    code: str | None
    outcome: str = Field(examples=["ADJUSTED"], description="NONE | KEPT | ADJUSTED | DROPPED | NO_LONGER_APPLIES")
    before_paise: int = Field(description="Item + delivery discount of the order now")
    after_paise: int = Field(description="Item + delivery discount after this change")


class ModifyPreviewOut(BaseModel):
    """What `POST /orders/{id}/modify` with this body would do. Nothing was written."""

    changes_nothing: bool = Field(description="true: the body is the current order (a modify returns it as is)")
    pricing: dict[str, Any] = Field(description="The new breakdown (PricingOut)")
    pricing_hash: str = Field(description="Send as `expected_pricing_hash` with the SAME body to modify")
    current_payable_paise: int
    new_payable_paise: int
    refund_due_paise: int = Field(description="Owed back after this change (derived)")
    refund_delta_paise: int = Field(description="Change of refund_due_paise (positive = more is owed back)")
    coupon: CouponOutcomeOut
    blocking_issues: list[dict[str, Any]] = Field(
        description="Why a modify with this body would be refused (pricing issues, ORDER_TOTAL_INCREASE, "
        "COUPON_NO_LONGER_APPLIES, COD_LIMIT_EXCEEDED); empty = it would succeed"
    )
    without_coupon: dict[str, Any] | None = Field(
        default=None,
        description="When the coupon no longer applies: the price after dropping it (`pricing`, `pricing_hash`); "
        "resend with drop_coupon=true and that hash",
    )
    modifiable_until: datetime | None


class ModifyOut(BaseModel):
    changed: bool = Field(description="false: the body was the current order (no revision, no version bump)")
    revision_no: int | None = Field(description="The revision that holds the order as it was BEFORE this change")
    order: OrderDetailOut


class RevisionSummaryOut(BaseModel):
    revision_no: int
    created_at: datetime
    actor_type: str
    reason: str
    order_version: int = Field(description="The order version this revision captured")
    payable_paise: int
    lines: int

    @classmethod
    def of(cls, r: OrderRevision) -> RevisionSummaryOut:
        return cls(
            revision_no=r.revision_no,
            created_at=r.created_at,
            actor_type=r.actor_type,
            reason=r.reason,
            order_version=r.order_version,
            payable_paise=r.payable_paise,
            lines=len(r.items),
        )


class RevisionDetailOut(RevisionSummaryOut):
    """The order as it was BEFORE modification n, the state after it, and the computed difference."""

    before: dict[str, Any]
    after: dict[str, Any]
    diff: dict[str, Any]
