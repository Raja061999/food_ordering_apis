"""
PURPOSE:    Builder for a placed order: turns the saga's FROZEN snapshot (the priced breakdown as the customer saw it,
            the customer / address / outlet snapshot, the coupon reservation, the payment method) into an Order and
            its OrderItems, and refuses an incomplete one.
LAYER:      modules / orders (domain)
DEPENDS ON: orders.models, static_data (order_status, payment_methods)
USED BY:    modules.checkout.states (PlaceOrder step), orders.changes (order_item, 5c), pos.service (7c: OrderDirector
            .build_pos_order), tests

RULE: everything comes from the snapshot dict (JSON stored on the saga), never from live catalog / address rows: the
      recovery job can place the order from the database alone, and the order shows exactly what was priced.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

from geoalchemy2.elements import WKTElement

from app.common.ids import uuid7
from app.common.static_data.order_status import OrderStatus
from app.common.static_data.payment_methods import PaymentMethod, PaymentStatus, SalesChannel
from app.common.static_data.pos import Fulfilment
from app.modules.orders.models import Order, OrderItem, OrderStatusLog

INITIAL_PAYMENT_STATUS = {
    PaymentMethod.COD: PaymentStatus.PENDING,  # COD: collected at the door (Phase 9)
    PaymentMethod.ONLINE: PaymentStatus.CAPTURED,  # ONLINE: the order is placed only after the capture (5b-2)
    PaymentMethod.WALLET: PaymentStatus.CAPTURED,  # 6b: the wallet was debited before the placement
}


WALK_IN = "Walk-in customer"


class IncompleteOrderError(RuntimeError):
    """build() called without a required part: a checkout bug, never a customer error."""


@dataclass(slots=True)
class _Parts:
    order_id: uuid.UUID = field(default_factory=uuid7)
    customer: dict[str, Any] | None = None
    address: dict[str, Any] | None = None
    outlet: dict[str, Any] | None = None
    pricing: dict[str, Any] | None = None
    coupon: dict[str, Any] | None = None
    coupon_redemption_id: uuid.UUID | None = None
    payment_method: PaymentMethod | None = None
    saga: tuple[uuid.UUID, uuid.UUID | None] | None = None
    zone: dict[str, Any] | None = None  # optional: sagas started before 5c have none
    wallet_paise: int = 0  # 6b: the part paid from the wallet
    counter: dict[str, Any] | None = None  # 7c: a POS sale (bill id, fulfilment, table, cashier)


class OrderBuilder:
    """
    PATTERN:      Builder.
    WHY:          An order has ~40 snapshot columns + N lines + a first status-log row, coming from four sources
                  (pricing, customer / address, outlet, coupon reservation). Assembling them step by step and freezing
                  them in build() keeps the placement step short, and a forgotten part is an IncompleteOrderError, not
                  a NULL on an invoice.
    HOW TO EXTEND: a new part (5b-2 payment intent, 5c delivery zone, Phase 6 wallet) = a setter + a check in build()
                  (optional parts, like the zone, need no check).
    USED BY:      checkout.states.PlaceOrder; the same pattern prices the cart (pricing.builder).
    """

    def __init__(self, order_id: uuid.UUID) -> None:
        self._p = _Parts(order_id=order_id)

    def for_customer(self, customer_id: uuid.UUID, name: str) -> OrderBuilder:
        self._p.customer = {"id": customer_id, "name": name}
        return self

    def for_walk_in(self, name: str) -> OrderBuilder:
        """7c: a counter customer with no account: a name to call out."""
        self._p.customer = {"id": None, "name": name}
        return self

    def deliver_to(self, address: dict[str, Any]) -> OrderBuilder:
        self._p.address = address
        return self

    def from_outlet(self, outlet_id: uuid.UUID, gstin: str, state: str) -> OrderBuilder:
        self._p.outlet = {"id": outlet_id, "gstin": gstin, "state": state}
        return self

    def priced(self, pricing: dict[str, Any]) -> OrderBuilder:
        self._p.pricing = pricing
        return self

    def with_coupon(self, coupon: dict[str, Any] | None, redemption_id: uuid.UUID | None) -> OrderBuilder:
        self._p.coupon, self._p.coupon_redemption_id = coupon, redemption_id
        return self

    def paid_by(self, method: PaymentMethod) -> OrderBuilder:
        self._p.payment_method = method
        return self

    def from_checkout(self, saga_id: uuid.UUID, cart_id: uuid.UUID | None) -> OrderBuilder:
        self._p.saga = (saga_id, cart_id)
        return self

    def with_wallet(self, paise: int) -> OrderBuilder:
        """6b: the part of the grand total the wallet paid (payable = grand total - wallet)."""
        self._p.wallet_paise = paise
        return self

    def at_counter(
        self, *, bill_id: uuid.UUID, fulfilment: Fulfilment, table_no: str | None, cashier_id: uuid.UUID
    ) -> OrderBuilder:
        """7c: a POS sale (born CONFIRMED: the kitchen gets it at once; paid at the counter in 7c-2)."""
        self._p.counter = {"bill_id": bill_id, "fulfilment": fulfilment, "table_no": table_no, "cashier": cashier_id}
        return self

    def in_zone(self, zone: dict[str, Any] | None) -> OrderBuilder:
        """5c: the delivery zone that priced the fee (id, fee_paise, min_order_paise)."""
        self._p.zone = zone
        return self

    def build(self) -> tuple[Order, list[OrderItem], OrderStatusLog]:
        if self._p.counter is not None:
            return self._build_pos()
        p = self._p
        missing = [
            name
            for name in ("customer", "address", "outlet", "pricing", "payment_method", "saga")
            if getattr(p, name) is None
        ]
        if missing:
            raise IncompleteOrderError(f"incomplete order, missing: {', '.join(missing)}")
        assert p.customer and p.address and p.outlet and p.pricing and p.payment_method and p.saga  # noqa: S101
        pr = p.pricing
        if pr["supply_kind"] is None or pr["place_of_supply_state"] is None:
            raise IncompleteOrderError("a checkout-ready breakdown always has a place of supply")
        fees = {f["kind"]: f for f in pr["fees"]}
        coupon = p.coupon if p.coupon and p.coupon.get("applicable") else None
        address = {k: v for k, v in p.address.items() if k not in ("lat", "lng")}
        zone = p.zone or {}
        zone_id = zone.get("id")
        # ONLINE orders exist only once the money is captured (ADR 0022): the captured amount IS the payable
        wallet = p.wallet_paise
        # captured = everything paid electronically: the ONLINE capture (the rest) + the wallet part (6b). COD: only
        # the wallet part (the cash is collected at the door). The refund-due formula derives from this number.
        online = pr["payable_paise"] - wallet if p.payment_method == PaymentMethod.ONLINE else 0
        captured = online + wallet
        pr = {**pr, "wallet_applied_paise": wallet, "payable_paise": pr["payable_paise"] - wallet}
        order = Order(
            id=p.order_id,
            customer_id=p.customer["id"],
            outlet_id=p.outlet["id"],
            cart_id=p.saga[1],
            checkout_saga_id=p.saga[0],
            status=OrderStatus.PENDING,
            channel=SalesChannel.ONLINE,
            payment_method=p.payment_method,
            payment_status=INITIAL_PAYMENT_STATUS[p.payment_method],
            customer_name=p.customer["name"],
            address=address,
            # SRID 4326, lon lat (WKT order); bound as a string, never logged (PII)
            delivery_location=WKTElement(f"POINT({p.address['lng']} {p.address['lat']})", srid=4326),
            outlet_gstin=p.outlet["gstin"],
            outlet_state=p.outlet["state"],
            place_of_supply_state=pr["place_of_supply_state"],
            supply_kind=pr["supply_kind"],
            tax_mode=pr["tax_mode"],
            items_subtotal_paise=pr["items_subtotal_paise"],
            item_discount_paise=pr["item_discount_paise"],
            packaging_fee_paise=fees["PACKAGING"]["net_paise"],
            delivery_fee_paise=fees["DELIVERY"]["net_paise"],
            delivery_discount_paise=pr["delivery_discount_paise"],
            taxable_paise=pr["taxable_paise"],
            cgst_paise=pr["cgst_paise"],
            sgst_paise=pr["sgst_paise"],
            igst_paise=pr["igst_paise"],
            grand_total_paise=pr["grand_total_paise"],
            wallet_applied_paise=pr["wallet_applied_paise"],
            payable_paise=pr["payable_paise"],
            coupon_id=uuid.UUID(coupon["id"]) if coupon else None,
            coupon_code=coupon["code"] if coupon else None,
            coupon_redemption_id=p.coupon_redemption_id if coupon else None,
            rounding_strategy=pr["rounding_strategy"],
            pricing_hash=pr["pricing_hash"],
            breakdown=pr,
            version=1,
            # = version: OrderPlaced's aggregate_version, decided before the INSERT (a later bump would be a second
            # UPDATE of the new row and a second version; found in 5c: placement left orders at version 2)
            event_version=1,
            captured_paise=captured,
            refunds_issued_paise=0,
            refund_due_paise=0,
            modification_count=0,
            delivery_zone_id=uuid.UUID(zone_id) if zone_id else None,
            zone_fee_paise=zone.get("fee_paise", fees["DELIVERY"]["gross_paise"]),
            zone_min_order_paise=zone.get("min_order_paise"),
        )
        items = [order_item(p.order_id, line) for line in pr["lines"]]
        log = OrderStatusLog(
            order_id=p.order_id,
            from_status=None,
            to_status=OrderStatus.PENDING,
            actor_type="CUSTOMER",
            actor_id=p.customer["id"],
            reason="placed",
        )
        return order, items, log

    def _build_pos(self) -> tuple[Order, list[OrderItem], OrderStatusLog]:
        """7c: a counter sale. No address / saga / payment method yet; the customer is optional (a walk-in)."""
        p = self._p
        missing = [name for name in ("outlet", "pricing") if getattr(p, name) is None]
        if missing:
            raise IncompleteOrderError(f"incomplete POS order, missing: {', '.join(missing)}")
        assert p.outlet and p.pricing and p.counter  # noqa: S101
        pr = p.pricing
        if pr["supply_kind"] is None or pr["place_of_supply_state"] is None:
            raise IncompleteOrderError("a sendable bill always has a place of supply")
        fees = {f["kind"]: f for f in pr["fees"]}
        counter = p.counter
        status = OrderStatus.CONFIRMED  # the cashier IS the outlet: no accept step
        order = Order(
            id=p.order_id,
            customer_id=p.customer["id"] if p.customer else None,
            outlet_id=p.outlet["id"],
            cart_id=None,
            checkout_saga_id=None,
            status=status,
            channel=SalesChannel.POS,
            payment_method=None,  # 7c-2: decided at the counter
            payment_status=PaymentStatus.PENDING,
            customer_name=p.customer["name"] if p.customer else WALK_IN,
            address=None,
            delivery_location=None,
            outlet_gstin=p.outlet["gstin"],
            outlet_state=p.outlet["state"],
            place_of_supply_state=pr["place_of_supply_state"],
            supply_kind=pr["supply_kind"],
            tax_mode=pr["tax_mode"],
            items_subtotal_paise=pr["items_subtotal_paise"],
            item_discount_paise=pr["item_discount_paise"],
            packaging_fee_paise=fees["PACKAGING"]["net_paise"],
            delivery_fee_paise=fees["DELIVERY"]["net_paise"],
            delivery_discount_paise=pr["delivery_discount_paise"],
            taxable_paise=pr["taxable_paise"],
            cgst_paise=pr["cgst_paise"],
            sgst_paise=pr["sgst_paise"],
            igst_paise=pr["igst_paise"],
            grand_total_paise=pr["grand_total_paise"],
            wallet_applied_paise=0,
            payable_paise=pr["grand_total_paise"],
            rounding_strategy=pr["rounding_strategy"],
            pricing_hash=pr["pricing_hash"],
            breakdown={**pr, "wallet_applied_paise": 0, "payable_paise": pr["grand_total_paise"]},
            version=1,
            event_version=1,
            captured_paise=0,
            refunds_issued_paise=0,
            refund_due_paise=0,
            modification_count=0,
            fulfilment=counter["fulfilment"].value,
            table_no=counter["table_no"],
            pos_bill_id=counter["bill_id"],
        )
        items = [order_item(p.order_id, line) for line in pr["lines"]]
        log = OrderStatusLog(
            order_id=p.order_id,
            from_status=None,
            to_status=status,
            actor_type="ADMIN",
            actor_id=counter["cashier"],
            reason="pos",
        )
        return order, items, log


class OrderDirector:
    """
    PATTERN:      Builder Director (SPEC 1A item 4: build_pos_order / build_online_order).
    WHY:          The steps to assemble an order differ by channel; the Director names each recipe once so callers
                  cannot forget a part or mix them (a POS order never gets a saga, an online one never a bill).
    HOW TO EXTEND: a new channel (phone orders, aggregator) = a new build_* method calling the builder's setters.
    USED BY:      pos.service (send to kitchen). The checkout's PlaceOrder step uses the builder directly (5b).
    """

    @staticmethod
    def build_pos_order(
        order_id: uuid.UUID,
        *,
        outlet: dict[str, Any],
        pricing: dict[str, Any],
        bill_id: uuid.UUID,
        fulfilment: Fulfilment,
        table_no: str | None,
        cashier_id: uuid.UUID,
        customer_name: str | None,
    ) -> tuple[Order, list[OrderItem], OrderStatusLog]:
        builder = (
            OrderBuilder(order_id)
            .from_outlet(outlet["id"], outlet["gstin"], outlet["state"])
            .priced(pricing)
            .at_counter(bill_id=bill_id, fulfilment=fulfilment, table_no=table_no, cashier_id=cashier_id)
        )
        if customer_name:
            builder.for_walk_in(customer_name)
        return builder.build()


def order_item(order_id: uuid.UUID, line: dict[str, Any]) -> OrderItem:
    """One priced line (PricingOut JSON) -> an OrderItem snapshot (placement, and a 5c modify's new lines)."""
    tax = line["tax"]
    if not line["available"] or tax is None:
        raise IncompleteOrderError(f"line {line['line_no']} is not orderable (checkout_ready was required)")
    return OrderItem(
        order_id=order_id,
        line_no=line["line_no"],
        variant_id=uuid.UUID(str(line["variant_id"])),
        product_id=uuid.UUID(str(line["product_id"])),
        name=line["name"],
        label=line["label"],
        hsn=line["hsn"],
        qty=line["qty"],
        unit_price_paise=line["unit_price_paise"],
        gross_paise=line["gross_paise"],
        discount_paise=line["discount_paise"],
        net_paise=line["net_paise"],
        tax_rate_bps=tax["rate_bps"],
        taxable_paise=tax["taxable_paise"],
        cgst_paise=tax["cgst_paise"],
        sgst_paise=tax["sgst_paise"],
        igst_paise=tax["igst_paise"],
        total_paise=line["total_paise"],
    )
