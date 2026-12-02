"""
PURPOSE:    OrderChangeService: the customer's changes to a PENDING order (5c, ADR 0024 / 0025):
              preview (writes nothing) -> modify (re-price with the price lock, revision, coupon adjust / drop, derived
              refund due, OrderModified) | cancel (PENDING -> CANCELLED: orders.closing, shared with the 7a staff
              reject / cancel: coupon + stock released, full refund due, OrderCancelled).
LAYER:      modules / orders (application)
DEPENDS ON: orders (states, closing, repricing, revisions, events, money, repository, schemas), coupons.redemption,
            checkout (idempotency store, stock port, validation's COD rule), cart.schemas (PricingOut)
USED BY:    orders.router; tests drive it directly (concurrency, SIGKILL, query counts)

ONE TRANSACTION per modify / cancel (no saga: every participant is in this database). Its order, under the
order row lock taken first:
  1. lock the order row FOR UPDATE + read the DB clock (OrderStateMachine.lock; 503 ORDER_BUSY past the timeout)
  2. the Idempotency-Key, re-checked UNDER the lock (a duplicate that waited finds the winner's answer)
  3. guards: status (State: can_customer_modify / can_customer_cancel), expected_order_version, window (from
     pending_at, DB clock), modification count
  4. re-price (OrderRepricer: price lock) and refuse with the first rule that fails (nothing written)
  5. writes: revision (Memento, BEFORE the order changes) -> lines -> stock (StockPort.replace) -> order row (ORM
     UPDATE ... WHERE version = seen: a compare-and-set) -> outbox event -> coupon row LAST (adjust / release)
  6. the key row with its answer, COMMIT.
LOCK ORDER: order row -> (stock rows, Phase 8, in variant-id order) -> coupon row. Checkout takes the coupon row
before INSERTing a NEW order row, which no other transaction can hold: no cycle (CONCURRENCY.md).
RULES: refusals write nothing (the same key can be retried after fixing the body). A modify that changes nothing
returns the current order: no revision, no version bump. A modify writes NO status-history row (status does not
change); a cancel does (through the state machine).
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, NoReturn

from sqlalchemy import delete, func, select
from sqlalchemy.orm.exc import StaleDataError

from app.common.static_data.checkout import IdempotencyScope, SagaState
from app.common.static_data.coupons import ReleaseReason
from app.common.static_data.error_codes import ErrorCode
from app.common.static_data.order_status import OrderStatus
from app.common.static_data.payment_methods import PaymentMethod
from app.core.container import AppContainer
from app.core.exceptions import InvalidInputError, NotFoundError
from app.core.logging import get_logger
from app.core.responses import ErrorItem, ok
from app.core.uow import UnitOfWork
from app.modules.cart.pricing_loader import AddressNotFoundError, UnknownVariantError
from app.modules.cart.schemas import PricingOut
from app.modules.checkout.idempotency import (
    KEY_MAX,
    KEY_MIN,
    IdempotencyInProgressError,
    IdempotencyStore,
    request_hash,
)
from app.modules.checkout.models import CheckoutSaga
from app.modules.checkout.stock import StockLine, StockPort, StockUnavailableError, stock_port
from app.modules.checkout.validation import CodLimitExceededError, PriceChangedError, cod_over_limit
from app.modules.coupons.redemption import CouponRedemptionService
from app.modules.customers.models import CustomerAddress
from app.modules.orders.builder import order_item
from app.modules.orders.closing import close_unfulfilled
from app.modules.orders.errors import (
    CouponNoLongerAppliesError,
    ModifyLimitReachedError,
    ModifyWindowClosedError,
    OrderBlockedError,
    OrderNotCancellableError,
    OrderNotModifiableError,
    OrderOutOfStockError,
    OrderTotalIncreaseError,
    StaleOrderError,
)
from app.modules.orders.events import order_modified
from app.modules.orders.models import Order, OrderItem
from app.modules.orders.money import refund_due_after_modify
from app.modules.orders.repository import OrderRepository
from app.modules.orders.repricing import ModifyInput, OrderRepricer, Repriced, order_address_id, same_lines
from app.modules.orders.revisions import OrderMemento, RevisionHistory
from app.modules.orders.schemas import CancelIn, ModifyIn, ModifyOut, ModifyPreviewIn, OrderDetailOut
from app.modules.orders.service import modifiable_until
from app.modules.orders.states import OrderStateMachine, state_of
from app.pricing.breakdown import PriceBreakdown

log = get_logger()
SCOPE = IdempotencyScope.ORDER
OP_MODIFY, OP_CANCEL = "modify", "cancel"
REASON_MODIFY = "CUSTOMER_MODIFY"
CUSTOMER = "CUSTOMER"
_KEY_RE = re.compile(rf"^[A-Za-z0-9_\-]{{{KEY_MIN},{KEY_MAX}}}$")

FaultInjector = Callable[[str], Awaitable[None]]  # tests: called at "before_commit" (SIGKILL / crash demos)


async def _no_faults(point: str) -> None:
    return None


@dataclass(frozen=True, slots=True)
class CouponOutcome:
    code: str | None
    outcome: str  # NONE | KEPT | ADJUSTED | DROPPED | NO_LONGER_APPLIES
    before_paise: int
    after_paise: int
    item_discount_paise: int = 0
    delivery_discount_paise: int = 0


@dataclass(frozen=True, slots=True)
class Plan:
    """A modify body evaluated against the order (preview shows it; modify applies it or raises its first refusal)."""

    changes_nothing: bool
    repriced: Repriced | None
    coupon: CouponOutcome
    refund_due_paise: int
    issues: tuple[dict[str, Any], ...]
    without_coupon: Repriced | None = None

    @property
    def breakdown(self) -> PriceBreakdown:
        assert self.repriced is not None  # noqa: S101 - only read when something changes
        return self.repriced.breakdown


def _pricing(b: PriceBreakdown) -> dict[str, Any]:
    return PricingOut.of(b).model_dump(mode="json")


class OrderChangeService:
    """
    PATTERN:      Facade.
    WHY:          A modify touches pricing (with the price lock), coupons (post-redemption mode, adjust / release),
                  stock, revisions, the outbox and the idempotency store, in a fixed lock order inside ONE
                  transaction. The router calls three methods; the order of steps and the refusal rules live here,
                  and every subsystem stays usable on its own (the state machine, the repricer, the memento).
    HOW TO EXTEND: an admin edit (Phase 7) = the same steps with actor ADMIN and its own guard; Phase 6 consumes
                  refund_due_paise from OrderModified / OrderCancelled.
    USED BY:      orders.router; tests (service level: concurrency, crash, query counts)
    """

    def __init__(
        self, container: AppContainer, *, stock: StockPort | None = None, faults: FaultInjector | None = None
    ) -> None:
        self.container = container
        self.settings = container.settings
        self.stock = stock or stock_port()
        self.faults = faults or _no_faults

    # ------------------------------------------------------------------ reads
    def modifiable_until(self, order: Order) -> datetime | None:
        return modifiable_until(order, self.settings)

    async def preview(self, customer_id: uuid.UUID, order_id: uuid.UUID, body: ModifyPreviewIn) -> dict[str, Any]:
        """Evaluate the body exactly like modify would, write nothing. PERF: no lock (a plain read + DB clock)."""
        async with UnitOfWork(self.container.session_factory) as uow:
            row = (
                await uow.session.execute(
                    select(Order, func.now()).where(Order.id == order_id, Order.customer_id == customer_id)
                )
            ).first()
            if row is None:
                await self._missing(uow, customer_id, order_id, OP_MODIFY)
            order, now = row[0], row[1]
            self._guard_modify(order, now, body.expected_order_version)
            items = await uow.repo(OrderRepository).items(order.id)
            plan = await self._plan(uow, order, items, body, now)
            issues = list(plan.issues)
            if plan.changes_nothing:
                pricing, pricing_hash = dict(order.breakdown), order.pricing_hash
            else:
                pricing, pricing_hash = _pricing(plan.breakdown), plan.breakdown.pricing_hash
                # 8c-3b (decision 4): the SAME net per-ingredient rule modify's hold applies, read-only, so preview
                # and modify agree on the same state (lines whose quantity does not grow are never judged)
                new = [StockLine(ln.variant_id, ln.qty) for ln in body.lines]  # one line per variant (validated)
                if await self.stock.replace_shortage(uow.session, order.id, new):
                    issues.append({"code": ErrorCode.OUT_OF_STOCK.value, "detail": {}})
            without = None
            if plan.without_coupon is not None:
                without = {
                    "pricing": _pricing(plan.without_coupon.breakdown),
                    "pricing_hash": plan.without_coupon.breakdown.pricing_hash,
                }
            return {
                "changes_nothing": plan.changes_nothing,
                "pricing": pricing,
                "pricing_hash": pricing_hash,
                "current_payable_paise": order.payable_paise,
                "new_payable_paise": int(pricing["payable_paise"]),
                "refund_due_paise": plan.refund_due_paise,
                "refund_delta_paise": plan.refund_due_paise - order.refund_due_paise,
                "coupon": {
                    "code": plan.coupon.code,
                    "outcome": plan.coupon.outcome,
                    "before_paise": plan.coupon.before_paise,
                    "after_paise": plan.coupon.after_paise,
                },
                "blocking_issues": issues,
                "without_coupon": without,
                "modifiable_until": self.modifiable_until(order),
            }

    # ------------------------------------------------------------------ modify
    async def modify(
        self, customer_id: uuid.UUID, order_id: uuid.UUID, key: str, body: ModifyIn
    ) -> tuple[int, dict[str, Any]]:
        body_hash = self._key_hash(key, OP_MODIFY, order_id, body.model_dump(mode="json"))
        replay = await self._replay(customer_id, key, body_hash)
        if replay is not None:
            return replay
        async with UnitOfWork(self.container.session_factory) as uow:
            locked = await OrderStateMachine(uow.session, self.settings).lock(order_id, customer_id=customer_id)
            if locked is None:
                await self._missing(uow, customer_id, order_id, OP_MODIFY)
            replay = await self._replay_in(uow, customer_id, key, body_hash)  # STEP 2: under the lock
            if replay is not None:
                return replay
            order = locked.order
            self._guard_modify(order, locked.db_now, body.expected_order_version)
            repo = uow.repo(OrderRepository)
            items = await repo.items(order.id)
            plan = await self._plan(uow, order, items, body, locked.db_now)
            revision_no: int | None = None
            if not plan.changes_nothing:
                self._refuse(order, plan, body.expected_pricing_hash)
                revision_no, items = await self._apply(uow, order, items, plan, customer_id)
            detail = OrderDetailOut.detail(
                order, items, await repo.timeline(order.id), modifiable_until=self.modifiable_until(order)
            )
            answer = ModifyOut(changed=revision_no is not None, revision_no=revision_no, order=detail)
            envelope = ok(answer.model_dump(mode="json"), message="Order modified" if revision_no else "No change")
            return await self._finish(uow, customer_id, key, body_hash, 200, envelope)

    # ------------------------------------------------------------------ cancel
    async def cancel(
        self, customer_id: uuid.UUID, order_id: uuid.UUID, key: str, body: CancelIn
    ) -> tuple[int, dict[str, Any]]:
        body_hash = self._key_hash(key, OP_CANCEL, order_id, body.model_dump(mode="json"))
        replay = await self._replay(customer_id, key, body_hash)
        if replay is not None:
            return replay
        async with UnitOfWork(self.container.session_factory) as uow:
            machine = OrderStateMachine(uow.session, self.settings)
            locked = await machine.lock(order_id, customer_id=customer_id)
            if locked is None:
                await self._missing(uow, customer_id, order_id, OP_CANCEL)
            replay = await self._replay_in(uow, customer_id, key, body_hash)
            if replay is not None:
                return replay
            order = locked.order
            if not state_of(order).can_customer_cancel:
                raise OrderNotCancellableError(f"This order is {order.status}; only PENDING orders can be cancelled.")
            items = await close_unfulfilled(  # stock + refund due + CAS + event + coupon (LAST), shared with 7a
                uow,
                self.settings,
                machine,
                order,
                OrderStatus.CANCELLED,
                stock=self.stock,
                actor_type=CUSTOMER,
                actor_id=customer_id,
                reason=body.reason.value,
                refund_to_wallet=body.refund_to_wallet,  # 6b: the customer's choice (D2)
            )
            due = order.refund_due_paise
            repo = uow.repo(OrderRepository)
            detail = OrderDetailOut.detail(order, items, await repo.timeline(order.id), modifiable_until=None)
            envelope = ok(detail.model_dump(mode="json"), message="Order cancelled")
            log.info("order.cancelled", order_id=str(order.id), reason=body.reason.value, refund_due_paise=due)
            return await self._finish(uow, customer_id, key, body_hash, 200, envelope)

    # ------------------------------------------------------------------ steps
    def _guard_modify(self, order: Order, now: datetime, expected_version: int) -> None:
        if not state_of(order).can_customer_modify:
            raise OrderNotModifiableError(f"This order is {order.status}; only PENDING orders can be modified.")
        if order.version != expected_version:
            raise StaleOrderError(f"The order is at version {order.version}; reload it and retry.")
        if now > order.pending_at + timedelta(seconds=self.settings.ORDER_MODIFY_WINDOW_S):
            raise ModifyWindowClosedError()
        if order.modification_count >= self.settings.ORDER_MAX_MODIFICATIONS:
            raise ModifyLimitReachedError()

    def _validate_lines(self, lines: Sequence[tuple[uuid.UUID, int]]) -> None:
        s = self.settings
        if len({v for v, _ in lines}) != len(lines):
            raise InvalidInputError("Each variant may appear only once (send the total quantity).")
        if len(lines) > s.CART_MAX_LINES:
            raise InvalidInputError(f"At most {s.CART_MAX_LINES} different items per order.")
        if any(q > s.CART_MAX_QTY_PER_LINE for _, q in lines):
            raise InvalidInputError(f"At most {s.CART_MAX_QTY_PER_LINE} of one item per order.")

    async def _plan(
        self, uow: UnitOfWork, order: Order, items: Sequence[OrderItem], body: ModifyPreviewIn, now: datetime
    ) -> Plan:
        lines = tuple((ln.variant_id, ln.qty) for ln in body.lines)
        self._validate_lines(lines)
        had = order.coupon_redemption_id is not None
        before = order.item_discount_paise + order.delivery_discount_paise if had else 0
        drop = body.drop_coupon and had
        if same_lines(items, lines) and body.address_id == order_address_id(order) and not drop:
            outcome = CouponOutcome(order.coupon_code, "KEPT" if had else "NONE", before, before)
            return Plan(True, None, outcome, order.refund_due_paise, ())
        try:
            repriced = await OrderRepricer(uow.session, self.settings).price(
                order, items, ModifyInput(lines, body.address_id, drop), now
            )
        except UnknownVariantError as exc:
            raise InvalidInputError(f"Unknown item {exc.variant_id}.") from None
        except AddressNotFoundError:
            raise NotFoundError("Address not found") from None
        b = repriced.breakdown
        issues: list[dict[str, Any]] = [{"code": str(i.code), "detail": dict(i.detail)} for i in b.blocking_issues]
        without = None
        if drop:
            coupon = CouponOutcome(order.coupon_code, "DROPPED", before, 0)
        elif had and b.coupon is not None and b.coupon.applicable:
            after = b.coupon.item_discount_paise + b.coupon.delivery_discount_paise
            coupon = CouponOutcome(
                order.coupon_code,
                "KEPT" if after == before else "ADJUSTED",
                before,
                after,
                b.coupon.item_discount_paise,
                b.coupon.delivery_discount_paise,
            )
        elif had:
            coupon = CouponOutcome(order.coupon_code, "NO_LONGER_APPLIES", before, 0)
            detail = dict(b.coupon.detail) if b.coupon else {}
            issues.append(
                {
                    "code": ErrorCode.COUPON_NO_LONGER_APPLIES.value,
                    "detail": {"reason": b.coupon.reason if b.coupon else None, **detail},
                }
            )
            without = repriced.without_coupon()
        else:
            coupon = CouponOutcome(None, "NONE", 0, 0)
        total = b.grand_total_paise  # what the changed order costs, however it is paid
        wallet = min(order.wallet_applied_paise, total)  # 6b: the wallet part stays (capped at the new total)
        if order.payment_method in (PaymentMethod.ONLINE, PaymentMethod.WALLET):
            paid = order.captured_paise - order.refunds_issued_paise  # everything taken electronically, still held
            if total > paid:
                issues.append(
                    {
                        "code": ErrorCode.ORDER_TOTAL_INCREASE.value,
                        "detail": {"paid_paise": paid, "new_payable_paise": total},
                    }
                )
        elif cod_over_limit(total - wallet, self.settings.COD_MAX_ORDER_PAISE):  # the CASH part
            issues.append(
                {
                    "code": ErrorCode.COD_LIMIT_EXCEEDED.value,
                    "detail": {"cod_max_paise": self.settings.COD_MAX_ORDER_PAISE, "new_payable_paise": total - wallet},
                }
            )
        # DERIVED (5c, now with the wallet): what was paid electronically beyond the new total, minus refunds issued
        due = refund_due_after_modify(order.captured_paise, total, order.refunds_issued_paise)
        return Plan(False, repriced, coupon, due, tuple(issues), without)

    def _refuse(self, order: Order, plan: Plan, expected_hash: str) -> None:
        """Raise the FIRST refusal (pricing issues, coupon, money, then the hash); nothing has been written."""
        b = plan.breakdown
        codes = [i["code"] for i in plan.issues]
        pricing_issues = [i for i in plan.issues if i["code"] in {str(x.code) for x in b.blocking_issues}]
        if pricing_issues:
            raise OrderBlockedError(
                errors=[
                    ErrorItem(code=i["code"], detail=", ".join(f"{k}={v}" for k, v in i["detail"].items()) or None)
                    for i in pricing_issues
                ],
                data={"pricing": _pricing(b)},
            )
        if ErrorCode.COUPON_NO_LONGER_APPLIES.value in codes:
            assert plan.without_coupon is not None  # noqa: S101
            raise CouponNoLongerAppliesError(
                data={
                    "current": {
                        "pricing": order.breakdown,
                        "pricing_hash": order.pricing_hash,
                        "payable_paise": order.payable_paise,
                    },
                    "after_dropping_coupon": {
                        "pricing": _pricing(plan.without_coupon.breakdown),
                        "pricing_hash": plan.without_coupon.breakdown.pricing_hash,
                        "payable_paise": plan.without_coupon.breakdown.payable_paise,
                    },
                }
            )
        if ErrorCode.ORDER_TOTAL_INCREASE.value in codes:
            detail = next(i["detail"] for i in plan.issues if i["code"] == ErrorCode.ORDER_TOTAL_INCREASE.value)
            raise OrderTotalIncreaseError(
                f"The changed order costs {detail['new_payable_paise']} paise but {detail['paid_paise']} were paid. "
                "Paid orders can only stay the same or get cheaper: cancel this order and place a new one instead.",
                data={**detail, "pricing": _pricing(b)},
            )
        if ErrorCode.COD_LIMIT_EXCEEDED.value in codes:
            raise CodLimitExceededError(data={"pricing": _pricing(b)})
        if b.pricing_hash != expected_hash:
            raise PriceChangedError(
                "The price of this change is not the one you previewed. Review it and resend with the new hash.",
                data={"pricing": _pricing(b), "pricing_hash": b.pricing_hash},
            )

    async def _apply(
        self, uow: UnitOfWork, order: Order, items: list[OrderItem], plan: Plan, actor_id: uuid.UUID
    ) -> tuple[int, list[OrderItem]]:
        """STEP 5: every write of a modify, in the lock order (module docstring)."""
        assert plan.repriced is not None  # noqa: S101
        session = uow.session
        revision_no = order.modification_count + 1
        memento = OrderMemento.capture(order, items, actor_type=CUSTOMER, actor_id=actor_id, reason=REASON_MODIFY)
        await RevisionHistory(session).store(memento, revision_no)  # BEFORE the order row changes (old point)

        pr = _pricing(plan.breakdown)
        old_lines = _stock_lines(items)
        await session.execute(delete(OrderItem).where(OrderItem.order_id == order.id))
        new_items = [order_item(order.id, line) for line in pr["lines"]]
        session.add_all(new_items)
        await self._replace_stock(uow, order.id, old_lines, _stock_lines(new_items))  # raises -> all rolls back

        _write_totals(order, pr, plan)
        redemption_id = order.coupon_redemption_id
        if plan.coupon.outcome == "DROPPED":
            order.coupon_id, order.coupon_code, order.coupon_redemption_id = None, None, None
        order.refund_due_paise = plan.refund_due_paise
        order.modification_count = revision_no
        order.event_version = order.version + 1  # = the version this UPDATE produces (aggregate_version)
        try:
            await session.flush()  # ORM UPDATE ... WHERE id AND version = seen: the compare-and-set
        except StaleDataError:
            raise StaleOrderError("The order changed meanwhile. Reload it and retry.") from None
        await session.refresh(order)
        uow.add_event(order_modified(order, new_items, revision_no))

        if redemption_id is not None:  # LOCK: the coupon row LAST
            coupons = CouponRedemptionService(uow, self.settings)
            if plan.coupon.outcome == "DROPPED":
                await coupons.release(redemption_id, ReleaseReason.COUPON_DROPPED)
            elif plan.coupon.outcome == "ADJUSTED":
                await coupons.adjust(
                    redemption_id,
                    item_discount_paise=plan.coupon.item_discount_paise,
                    delivery_discount_paise=plan.coupon.delivery_discount_paise,
                )
        log.info(
            "order.modified",
            order_id=str(order.id),
            revision=revision_no,
            version=order.version,
            coupon=plan.coupon.outcome,
            refund_due_paise=order.refund_due_paise,
        )
        return revision_no, new_items

    async def _replace_stock(
        self, uow: UnitOfWork, order_id: uuid.UUID, old: Sequence[StockLine], new: Sequence[StockLine]
    ) -> None:
        try:
            await self.stock.replace(uow.session, order_id, old, new)
        except StockUnavailableError:
            raise OrderOutOfStockError() from None

    # ------------------------------------------------------------------ idempotency + misc
    def _key_hash(self, key: str, op: str, order_id: uuid.UUID, body: dict[str, Any]) -> str:
        if not _KEY_RE.match(key):
            raise InvalidInputError(f"Idempotency-Key must be {KEY_MIN}-{KEY_MAX} characters of A-Z a-z 0-9 _ -")
        # RULE (G6): the hash covers the operation AND the order: the same key on another one is KEY_REUSED (409)
        return request_hash(SCOPE, {"op": op, "order_id": str(order_id), "body": body})

    async def _replay(self, customer_id: uuid.UUID, key: str, body_hash: str) -> tuple[int, dict[str, Any]] | None:
        """STEP 0: a completed key answers without any lock (PERF: uq_idempotency_keys_customer_scope_key)."""
        async with UnitOfWork(self.container.session_factory) as uow:
            return await self._replay_in(uow, customer_id, key, body_hash)

    @staticmethod
    async def _replay_in(
        uow: UnitOfWork, customer_id: uuid.UUID, key: str, body_hash: str
    ) -> tuple[int, dict[str, Any]] | None:
        claim = await IdempotencyStore(uow.session).lookup(customer_id, SCOPE, key, body_hash)  # mismatch -> 409
        row = claim.row
        if row is None:
            return None
        assert row.response_status is not None and row.response_body is not None  # noqa: S101 - born COMPLETED
        return row.response_status, row.response_body

    async def _finish(
        self, uow: UnitOfWork, customer_id: uuid.UUID, key: str, body_hash: str, status: int, envelope: dict[str, Any]
    ) -> tuple[int, dict[str, Any]]:
        """STEP 6: store the answer on the key in the SAME transaction, then COMMIT."""
        ttl = timedelta(hours=self.settings.IDEMPOTENCY_KEY_TTL_HOURS)
        if not await IdempotencyStore(uow.session).insert_completed(
            customer_id, SCOPE, key, body_hash, status, envelope, ttl
        ):
            await uow.rollback()  # the same key committed elsewhere meanwhile (another order: different lock)
            replay = await self._replay(customer_id, key, body_hash)  # same body -> its answer; else 409 REUSED
            if replay is None:  # pragma: no cover - the conflicting row is committed
                raise IdempotencyInProgressError()
            return replay
        await self.faults("before_commit")
        await uow.commit()
        return status, envelope

    @staticmethod
    async def _missing(uow: UnitOfWork, customer_id: uuid.UUID, order_id: uuid.UUID, op: str) -> NoReturn:
        """
        Not this customer's order. One refinement: the id of an order whose ONLINE payment is still pending (the
        saga holds it in its snapshot, the order does not exist yet) -> 409, not 404. PERF: ix_checkout_sagas_customer.
        """
        pending = await uow.session.scalar(
            select(CheckoutSaga.id).where(
                CheckoutSaga.customer_id == customer_id,
                CheckoutSaga.state == SagaState.PAYMENT_PENDING,
                CheckoutSaga.snapshot["order_id"].astext == str(order_id),
            )
        )
        if pending is not None:
            message = "This order's payment is still pending; it can be changed once the payment is confirmed."
            raise OrderNotModifiableError(message) if op == OP_MODIFY else OrderNotCancellableError(message)
        raise NotFoundError("Order not found")  # IDOR: someone else's order is "not found"


def _write_totals(order: Order, pr: dict[str, Any], plan: Plan) -> None:
    """The new amounts, place of supply, destination and zone (same UPDATE as the rest of the modify)."""
    assert plan.repriced is not None  # noqa: S101
    fees = {f["kind"]: f for f in pr["fees"]}
    order.items_subtotal_paise = pr["items_subtotal_paise"]
    order.item_discount_paise = pr["item_discount_paise"]
    order.packaging_fee_paise = fees["PACKAGING"]["net_paise"]
    order.delivery_fee_paise = fees["DELIVERY"]["net_paise"]
    order.delivery_discount_paise = pr["delivery_discount_paise"]
    order.taxable_paise = pr["taxable_paise"]
    order.cgst_paise = pr["cgst_paise"]
    order.sgst_paise = pr["sgst_paise"]
    order.igst_paise = pr["igst_paise"]
    order.grand_total_paise = pr["grand_total_paise"]
    # 6b: the wallet part stays (capped at the new total); payable = what is left to pay
    wallet = min(order.wallet_applied_paise, pr["grand_total_paise"])
    order.wallet_applied_paise = wallet
    order.payable_paise = pr["grand_total_paise"] - wallet
    order.breakdown = {**pr, "wallet_applied_paise": wallet, "payable_paise": order.payable_paise}
    order.pricing_hash = pr["pricing_hash"]
    order.place_of_supply_state = pr["place_of_supply_state"]
    order.supply_kind = pr["supply_kind"]
    dest = plan.repriced.destination
    if dest.changed:
        assert dest.address is not None  # noqa: S101
        order.address = dest.address
        # the point is copied in SQL (never read into Python: PII)
        order.delivery_location = (
            select(CustomerAddress.location).where(CustomerAddress.id == dest.address_id).scalar_subquery()
        )
    delivery = plan.repriced.snapshot.delivery
    order.delivery_zone_id = dest.zone_id
    order.zone_fee_paise = delivery.zone_fee_paise
    order.zone_min_order_paise = delivery.zone_min_order_paise


def _stock_lines(items: Sequence[OrderItem]) -> list[StockLine]:
    return [StockLine(i.variant_id, i.qty) for i in items]
