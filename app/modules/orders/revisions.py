"""
PURPOSE:    Order revisions (Memento, ADR 0025): before each modification the order's state is captured (lines, totals,
            pricing breakdown, address snapshot, coupon amount, who and why) into order_revisions; the history is
            read back as a list and as one revision with a COMPUTED diff against the state that followed it (the
            next revision, or the live order for the latest).
LAYER:      modules / orders (domain + persistence)
DEPENDS ON: SQLAlchemy, orders.models
USED BY:    orders.changes (capture inside the modify transaction), orders.service / router (reads), tests

PII: `address` and `delivery_location` are personal data (app.common.pii.ERASURE_ALLOWLIST). The point is copied in
     SQL (order row -> revision row) and never leaves the database; reads return the address text only.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.orders.models import Order, OrderItem, OrderRevision

TOTAL_COLUMNS = (
    "items_subtotal_paise",
    "item_discount_paise",
    "packaging_fee_paise",
    "delivery_fee_paise",
    "delivery_discount_paise",
    "taxable_paise",
    "cgst_paise",
    "sgst_paise",
    "igst_paise",
    "grand_total_paise",
    "wallet_applied_paise",
    "payable_paise",
)
ITEM_COLUMNS = (
    "line_no",
    "variant_id",
    "product_id",
    "name",
    "label",
    "hsn",
    "qty",
    "unit_price_paise",
    "gross_paise",
    "discount_paise",
    "net_paise",
    "tax_rate_bps",
    "taxable_paise",
    "cgst_paise",
    "sgst_paise",
    "igst_paise",
    "total_paise",
)


def _item_dict(item: OrderItem) -> dict[str, Any]:
    out = {c: getattr(item, c) for c in ITEM_COLUMNS}
    out["variant_id"], out["product_id"] = str(item.variant_id), str(item.product_id)
    return out


@dataclass(frozen=True, slots=True)
class OrderMemento:
    """
    PATTERN:      Memento.
    WHY:          A modification replaces lines, totals, address and coupon amount in place (the order row stays the
                  ONE live state that the outlet, invoices and reports read). The state BEFORE each change is an
                  opaque, immutable snapshot taken by the order's own code (`capture`) and handed to a caretaker
                  (RevisionHistory) that stores it without interpreting it: history and audit without event sourcing,
                  and without a second "current" to keep in sync.
    HOW TO EXTEND: a new modifiable field = add it to capture() and to the revision table (+ state_view for the diff).
                  An admin edit (Phase 7) captures with actor_type ADMIN and its reason.
    USED BY:      orders.changes.OrderChangeService.modify; RevisionHistory
    """

    order_id: uuid.UUID
    order_version: int
    items: tuple[dict[str, Any], ...]
    totals: dict[str, int]
    breakdown: dict[str, Any]
    pricing_hash: str
    address: dict[str, Any]
    place_of_supply_state: str
    coupon_id: uuid.UUID | None
    coupon_code: str | None
    coupon_item_discount_paise: int
    coupon_delivery_discount_paise: int
    payable_paise: int
    refund_due_paise: int
    actor_type: str
    actor_id: uuid.UUID | None
    reason: str

    @classmethod
    def capture(
        cls, order: Order, items: Sequence[OrderItem], *, actor_type: str, actor_id: uuid.UUID | None, reason: str
    ) -> OrderMemento:
        has_coupon = order.coupon_redemption_id is not None
        return cls(
            order_id=order.id,
            order_version=order.version,
            items=tuple(_item_dict(i) for i in items),
            totals={c: int(getattr(order, c)) for c in TOTAL_COLUMNS},
            breakdown=dict(order.breakdown),
            pricing_hash=order.pricing_hash,
            address=dict(order.address or {}),  # a modify is online-only: an address is always there
            place_of_supply_state=order.place_of_supply_state,
            coupon_id=order.coupon_id,
            coupon_code=order.coupon_code,
            coupon_item_discount_paise=order.item_discount_paise if has_coupon else 0,
            coupon_delivery_discount_paise=order.delivery_discount_paise if has_coupon else 0,
            payable_paise=order.payable_paise,
            refund_due_paise=order.refund_due_paise,
            actor_type=actor_type,
            actor_id=actor_id,
            reason=reason,
        )


class RevisionHistory:
    """The caretaker: stores mementos as order_revisions rows and reads them back. Never updates a revision."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def store(self, memento: OrderMemento, revision_no: int) -> OrderRevision:
        """
        INSERT in the modify's transaction, BEFORE the order row changes: the point is copied from the order row in
        SQL (a scalar subquery), so it must still be the OLD point (flushed here, explicitly, for that reason).
        """
        row = OrderRevision(
            order_id=memento.order_id,
            revision_no=revision_no,
            order_version=memento.order_version,
            actor_type=memento.actor_type,
            actor_id=memento.actor_id,
            reason=memento.reason,
            items=list(memento.items),
            totals=memento.totals,
            breakdown=memento.breakdown,
            pricing_hash=memento.pricing_hash,
            address=memento.address,
            delivery_location=select(Order.delivery_location).where(Order.id == memento.order_id).scalar_subquery(),
            place_of_supply_state=memento.place_of_supply_state,
            coupon_id=memento.coupon_id,
            coupon_code=memento.coupon_code,
            coupon_item_discount_paise=memento.coupon_item_discount_paise,
            coupon_delivery_discount_paise=memento.coupon_delivery_discount_paise,
            payable_paise=memento.payable_paise,
            refund_due_paise=memento.refund_due_paise,
        )
        self.session.add(row)
        await self.session.flush()
        return row

    async def all_for(self, order_id: uuid.UUID) -> list[OrderRevision]:
        """PERF: uq_order_revisions_order_no range (order_id leading)."""
        stmt = select(OrderRevision).where(OrderRevision.order_id == order_id).order_by(OrderRevision.revision_no)
        return list((await self.session.scalars(stmt)).all())

    async def pair(self, order_id: uuid.UUID, revision_no: int) -> tuple[OrderRevision | None, OrderRevision | None]:
        """Revision n and n + 1 (the state that followed it; None = the live order). PERF: one index range read."""
        stmt = (
            select(OrderRevision)
            .where(OrderRevision.order_id == order_id, OrderRevision.revision_no.in_([revision_no, revision_no + 1]))
            .order_by(OrderRevision.revision_no)
        )
        rows = {r.revision_no: r for r in (await self.session.scalars(stmt)).all()}
        return rows.get(revision_no), rows.get(revision_no + 1)


# ---------------------------------------------------------------- the diff (computed, never stored)
def state_of_revision(rev: OrderRevision) -> dict[str, Any]:
    return _state(
        rev.items,
        rev.totals,
        rev.address,
        rev.coupon_code,
        rev.coupon_item_discount_paise,
        rev.coupon_delivery_discount_paise,
    )


def state_of_order(order: Order, items: Sequence[OrderItem]) -> dict[str, Any]:
    has_coupon = order.coupon_redemption_id is not None
    return _state(
        [_item_dict(i) for i in items],
        {c: int(getattr(order, c)) for c in TOTAL_COLUMNS},
        order.address or {},
        order.coupon_code,
        order.item_discount_paise if has_coupon else 0,
        order.delivery_discount_paise if has_coupon else 0,
    )


def _state(
    items: Sequence[dict[str, Any]],
    totals: dict[str, Any],
    address: dict[str, Any],
    coupon_code: str | None,
    coupon_item: int,
    coupon_delivery: int,
) -> dict[str, Any]:
    return {
        "lines": [
            {k: i[k] for k in ("variant_id", "name", "label", "qty", "unit_price_paise", "total_paise")} for i in items
        ],
        "totals": dict(totals),
        "address": {k: v for k, v in address.items() if k not in ("lat", "lng")},
        "coupon": None
        if coupon_code is None
        else {"code": coupon_code, "item_discount_paise": coupon_item, "delivery_discount_paise": coupon_delivery},
    }


def diff(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    """What a modification changed: lines added / removed / changed, money deltas, address, coupon."""
    old = {line["variant_id"]: line for line in before["lines"]}
    new = {line["variant_id"]: line for line in after["lines"]}
    changed = [
        {
            "variant_id": v,
            "name": new[v]["name"],
            "qty": [old[v]["qty"], new[v]["qty"]],
            "unit_price_paise": [old[v]["unit_price_paise"], new[v]["unit_price_paise"]],
        }
        for v in old.keys() & new.keys()
        if (old[v]["qty"], old[v]["unit_price_paise"]) != (new[v]["qty"], new[v]["unit_price_paise"])
    ]
    totals = {
        k: {
            "before": before["totals"][k],
            "after": after["totals"][k],
            "delta": after["totals"][k] - before["totals"][k],
        }
        for k in before["totals"]
        if before["totals"][k] != after["totals"].get(k)
    }
    return {
        "lines_added": [new[v] for v in new.keys() - old.keys()],
        "lines_removed": [old[v] for v in old.keys() - new.keys()],
        "lines_changed": sorted(changed, key=lambda c: str(c["variant_id"])),
        "totals": totals,
        "address_changed": before["address"] != after["address"],
        "coupon": None
        if before["coupon"] == after["coupon"]
        else {"before": before["coupon"], "after": after["coupon"]},
    }
