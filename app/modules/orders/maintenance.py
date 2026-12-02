"""
PURPOSE:    Order consistency verifier (5c, G8): every invariant a modify / cancel must keep, checked from the rows
            alone. Report-only (a repair is a human decision); `scripts/verify_orders.py` runs it.
              ITEMS_SUBTOTAL / ITEM_DISCOUNT  the lines sum to the order's subtotal and item discount
              GRAND_TOTAL                     line totals + fee totals (breakdown) = grand total
              TAXABLE                         line taxable + fee taxable = the order's taxable value
              REDEMPTION_AMOUNT               a REDEEMED coupon use holds exactly the order's item / delivery discount
              REDEMPTION_STATE                a cancelled order's coupon use is RELEASED; a live one is REDEEMED
              REFUND_DUE                      refund_due_paise = the DERIVED value (orders.money)
              REVISIONS                       revisions 1..modification_count, no gap, no extra
              REFUNDS_ISSUED                  refunds_issued_paise = the order's refunds that are not FAILED (6a)
LAYER:      modules / orders (ops)
DEPENDS ON: SQLAlchemy, orders.money
USED BY:    scripts/verify_orders.py, tests (it must detect injected corruption, test_order_changes.py)

PERF: full scans (orders, order_items, order_revisions, refunds, coupon_redemptions by order): run off-peak or on a
replica. `order_ids` limits every statement to those orders (tests, spot checks).
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import Uuid, bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.static_data.order_status import OrderStatus
from app.modules.orders.money import refund_due_after_cancel, refund_due_after_modify

# every statement: `:ids` NULL = all orders, else only those (tests, spot checks)

_TOTALS = text(
    """
    SELECT o.id, o.items_subtotal_paise, o.item_discount_paise, o.grand_total_paise, o.taxable_paise,
           coalesce(i.gross, 0) AS gross, coalesce(i.discount, 0) AS discount, coalesce(i.total, 0) AS total,
           coalesce(i.taxable, 0) AS taxable,
           coalesce((SELECT sum((f ->> 'total_paise')::int) FROM jsonb_array_elements(o.breakdown -> 'fees') f), 0)
             AS fee_total,
           coalesce((SELECT sum(coalesce((f -> 'tax' ->> 'taxable_paise')::int, 0))
                       FROM jsonb_array_elements(o.breakdown -> 'fees') f), 0) AS fee_taxable
      FROM orders o
      LEFT JOIN LATERAL (
            SELECT sum(gross_paise) AS gross, sum(discount_paise) AS discount, sum(total_paise) AS total,
                   sum(taxable_paise) AS taxable
              FROM order_items WHERE order_id = o.id) i ON true
     WHERE (CAST(:ids AS uuid[]) IS NULL OR o.id = ANY(CAST(:ids AS uuid[])))
       AND jsonb_typeof(o.breakdown -> 'fees') = 'array'
    """
).bindparams(bindparam("ids", type_=ARRAY(Uuid())))

_COUPONS = text(
    """
    SELECT o.id, o.status, o.item_discount_paise, o.delivery_discount_paise, r.state, r.item_discount_paise AS r_item,
           r.delivery_discount_paise AS r_delivery
      FROM orders o JOIN coupon_redemptions r ON r.id = o.coupon_redemption_id
     WHERE (CAST(:ids AS uuid[]) IS NULL OR o.id = ANY(CAST(:ids AS uuid[])))
    """
).bindparams(bindparam("ids", type_=ARRAY(Uuid())))

_MONEY = text(
    """
    SELECT o.id, o.status, o.captured_paise, o.grand_total_paise, o.refunds_issued_paise, o.refund_due_paise,
           o.modification_count, coalesce(v.n, 0) AS revisions, coalesce(v.top, 0) AS top,
           coalesce(f.issued, 0) AS refunded
      FROM orders o
      LEFT JOIN LATERAL (SELECT count(*) AS n, max(revision_no) AS top FROM order_revisions WHERE order_id = o.id) v
        ON true
      LEFT JOIN LATERAL (SELECT sum(amount_paise) AS issued FROM refunds
                          WHERE order_id = o.id AND status <> 'FAILED') f ON true
     WHERE (CAST(:ids AS uuid[]) IS NULL OR o.id = ANY(CAST(:ids AS uuid[])))
    """
).bindparams(bindparam("ids", type_=ARRAY(Uuid())))


@dataclass(frozen=True, slots=True)
class OrderProblem:
    order_id: uuid.UUID
    check: str
    detail: str


async def verify_orders(session: AsyncSession, order_ids: Sequence[uuid.UUID] | None = None) -> list[OrderProblem]:
    """Every broken invariant (see module docstring), in a stable order."""
    params = {"ids": list(order_ids) if order_ids is not None else None}
    problems = [
        *await _totals(session, params),
        *await _coupons(session, params),
        *await _money(session, params),
    ]
    return sorted(problems, key=lambda p: (str(p.order_id), p.check))


async def _totals(session: AsyncSession, params: dict[str, Any]) -> list[OrderProblem]:
    problems: list[OrderProblem] = []
    for r in (await session.execute(_TOTALS, params)).all():
        if r.gross != r.items_subtotal_paise:
            problems.append(OrderProblem(r.id, "ITEMS_SUBTOTAL", f"lines {r.gross} != order {r.items_subtotal_paise}"))
        if r.discount != r.item_discount_paise:
            problems.append(OrderProblem(r.id, "ITEM_DISCOUNT", f"lines {r.discount} != order {r.item_discount_paise}"))
        if r.total + r.fee_total != r.grand_total_paise:
            problems.append(
                OrderProblem(r.id, "GRAND_TOTAL", f"lines {r.total} + fees {r.fee_total} != {r.grand_total_paise}")
            )
        if r.taxable + r.fee_taxable != r.taxable_paise:
            problems.append(
                OrderProblem(r.id, "TAXABLE", f"lines {r.taxable} + fees {r.fee_taxable} != {r.taxable_paise}")
            )
    return problems


async def _coupons(session: AsyncSession, params: dict[str, Any]) -> list[OrderProblem]:
    problems: list[OrderProblem] = []
    for r in (await session.execute(_COUPONS, params)).all():
        cancelled = r.status in (OrderStatus.CANCELLED, OrderStatus.REJECTED)
        expected_state = "RELEASED" if cancelled else "REDEEMED"
        if r.state != expected_state:
            problems.append(OrderProblem(r.id, "REDEMPTION_STATE", f"{r.state} on a {r.status} order"))
        elif not cancelled and (r.r_item, r.r_delivery) != (r.item_discount_paise, r.delivery_discount_paise):
            problems.append(
                OrderProblem(
                    r.id,
                    "REDEMPTION_AMOUNT",
                    f"use {r.r_item}+{r.r_delivery} != order {r.item_discount_paise}+{r.delivery_discount_paise}",
                )
            )
    return problems


async def _money(session: AsyncSession, params: dict[str, Any]) -> list[OrderProblem]:
    problems: list[OrderProblem] = []
    for r in (await session.execute(_MONEY, params)).all():
        if r.status in (OrderStatus.CANCELLED, OrderStatus.REJECTED):
            due = refund_due_after_cancel(r.captured_paise, r.refunds_issued_paise)
        else:
            due = refund_due_after_modify(r.captured_paise, r.grand_total_paise, r.refunds_issued_paise)
        if r.refund_due_paise != due:
            problems.append(OrderProblem(r.id, "REFUND_DUE", f"stored {r.refund_due_paise} != derived {due}"))
        if r.refunded != r.refunds_issued_paise:
            problems.append(
                OrderProblem(r.id, "REFUNDS_ISSUED", f"stored {r.refunds_issued_paise} != refunds {r.refunded}")
            )
        if r.revisions != r.modification_count or r.top != r.modification_count:
            problems.append(
                OrderProblem(
                    r.id, "REVISIONS", f"{r.revisions} rows (max {r.top}) for {r.modification_count} modifications"
                )
            )
    return problems
