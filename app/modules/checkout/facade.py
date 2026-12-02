"""
PURPOSE:    CheckoutFacade: the ONE entry point for `POST /checkout`. It hides the idempotency store, the Redis lock,
            the pricing loader + engine, the validation chain and the saga runner behind
            `checkout(customer, key, body) -> (status, envelope)`.
LAYER:      modules / checkout (application)
DEPENDS ON: checkout (idempotency, validation, saga, models), cart.pricing_loader, pricing.engine, customers
            (address, customer), coupons (rounding), core.locks
USED BY:    checkout.router

FLOW (ADR 0011 / 0021):
  1. Key known and COMPLETED -> replay the stored answer (no lock, no pricing).
  2. Take the per-customer Redis lock (advisory; fail-open if Redis is down: the DB rules below still hold).
       held by another request -> 409 IDEMPOTENCY_IN_PROGRESS (same key) or CHECKOUT_IN_PROGRESS (another key).
  3. Re-check the key inside the lock: COMPLETED -> replay; IN_PROGRESS -> RESUME its saga (a retry after a crash).
  4. New key: price from Postgres, run the validation chain (nothing is written if it refuses), then insert the saga
     (PRICED, with the frozen snapshot) AND the key in ONE transaction. A concurrent insert of the same key loses
     the ON CONFLICT race and is answered from the winner.
  5. Run the saga to a terminal state; answer from the key row (201 + order, or the mapped failure).
     A transient error mid-saga -> 503 "retry with the same key" (the saga is resumed by that retry or by recovery).
"""

from __future__ import annotations

import contextlib
import re
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.common.ids import uuid7
from app.common.static_data.checkout import IdempotencyScope, IdempotencyStatus, PaymentGatewayName, SagaState
from app.common.static_data.coupons import ENGINE_VERSION
from app.common.static_data.error_codes import ErrorCode
from app.common.static_data.payment_methods import PaymentMethod
from app.core.container import AppContainer
from app.core.exceptions import ConflictError, InvalidInputError, NotFoundError, ServiceUnavailableError
from app.core.locks import RedisLock, lock_key
from app.core.logging import get_logger
from app.core.metrics import CHECKOUT_LOCK_UNAVAILABLE
from app.core.uow import UnitOfWork
from app.modules.cart.pricing_loader import AddressNotFoundError, CartPricingLoader, LoadedPricing
from app.modules.cart.schemas import PricingOut
from app.modules.checkout.idempotency import (
    KEY_MAX,
    KEY_MIN,
    Claim,
    IdempotencyInProgressError,
    IdempotencyStore,
    KeyRecord,
    request_hash,
)
from app.modules.checkout.models import CheckoutSaga, IdempotencyKey
from app.modules.checkout.saga import CheckoutSagaRunner, FaultInjector
from app.modules.checkout.stock import StockPort
from app.modules.checkout.validation import COD_ONLY, WITH_ONLINE, CheckoutRequest, default_chain
from app.modules.coupons.validation import rounding_for
from app.modules.customers.repository import AddressRepository, CustomerRepository
from app.modules.flags.dependencies import flag_service
from app.modules.payments.dependencies import payment_gateway
from app.modules.payments.models import PaymentIntent
from app.modules.wallet.ledger import InsufficientWalletBalanceError, Ledger
from app.pricing.breakdown import PriceBreakdown
from app.pricing.engine import PricingEngine

log = get_logger()
SCOPE = IdempotencyScope.CHECKOUT
_KEY_RE = re.compile(rf"^[A-Za-z0-9_\-]{{{KEY_MIN},{KEY_MAX}}}$")


class CheckoutInProgressError(ConflictError):
    code = ErrorCode.CHECKOUT_IN_PROGRESS


class CheckoutFacade:
    """
    PATTERN:      Facade.
    WHY:          Checkout touches six subsystems (idempotency, lock, pricing, validation, coupons, orders) in a fixed
                  order with crash-safety rules between them. The router calls ONE method; the order and the rules
                  live here, and each subsystem stays usable (and testable) on its own.
    HOW TO EXTEND: 5b-2 passes the payment method through to the saga (PAYMENT_PENDING); a 202 answer while the
                  payment is pending is just another stored response.
    USED BY:      checkout.router; tests drive it directly (service-level concurrency + failure injection).
    """

    def __init__(
        self,
        container: AppContainer,
        *,
        stock: StockPort | None = None,
        faults: FaultInjector | None = None,
    ) -> None:
        self.container = container
        self.settings = container.settings
        self.gateway = payment_gateway(container)  # one guarded gateway per process (its breaker sees every call)
        self.runner = CheckoutSagaRunner(
            container.session_factory, self.settings, stock=stock, faults=faults, gateway=self.gateway
        )
        online = self.settings.PAYMENT_GATEWAY is not PaymentGatewayName.DISABLED
        self.methods = WITH_ONLINE if online else COD_ONLY

    # ------------------------------------------------------------------ entry point
    async def checkout(
        self,
        customer_id: uuid.UUID,
        key: str,
        *,
        address_id: uuid.UUID | None,
        payment_method: PaymentMethod,
        pricing_hash: str,
        use_wallet: bool = False,
    ) -> tuple[int, dict[str, Any]]:
        if not _KEY_RE.match(key):
            raise InvalidInputError(f"Idempotency-Key must be {KEY_MIN}-{KEY_MAX} characters of A-Z a-z 0-9 _ -")
        body: dict[str, Any] = {
            "address_id": str(address_id) if address_id else None,
            "payment_method": payment_method.value,
            "pricing_hash": pricing_hash,
        }
        if use_wallet:  # 6b: only when set (the hash of a 5b body is unchanged: keys keep replaying)
            body["use_wallet"] = True
        body_hash = request_hash(SCOPE, body)

        claim = await self._lookup(customer_id, key, body_hash)  # 1. replay without any lock
        if claim.row is not None and claim.row.status == IdempotencyStatus.COMPLETED:
            return self._replay(claim.row)

        async with self._customer_lock(customer_id, key, body_hash):  # 2.
            claim = await self._lookup(customer_id, key, body_hash)  # 3.
            if claim.row is not None:
                if claim.row.status == IdempotencyStatus.COMPLETED:
                    return self._replay(claim.row)
                return await self._run_and_answer(claim.row.resource_id)  # resume after a crash
            saga_id = await self._start(  # 4.
                customer_id, key, body_hash, address_id, payment_method, pricing_hash, use_wallet
            )
            if saga_id is None:  # the same key was inserted concurrently (only possible without the Redis lock)
                claim = await self._lookup(customer_id, key, body_hash)
                if claim.row is not None and claim.row.status == IdempotencyStatus.COMPLETED:
                    return self._replay(claim.row)
                raise IdempotencyInProgressError()
            return await self._run_and_answer(saga_id)  # 5.

    async def saga_view(self, customer_id: uuid.UUID, saga_id: uuid.UUID) -> dict[str, Any]:
        async with UnitOfWork(self.container.session_factory) as uow:
            saga = await uow.session.get(CheckoutSaga, saga_id)
            if saga is None or saga.customer_id != customer_id:
                raise NotFoundError("Checkout not found")  # IDOR: someone else's saga is "not found"
            intent = (
                await uow.session.scalars(select(PaymentIntent).where(PaymentIntent.checkout_saga_id == saga_id))
            ).one_or_none()
            return {
                "saga_id": saga.id,
                "state": saga.state,
                "failure": saga.failure,
                "order_id": saga.order_id,
                "payment": _payment_view(intent),
            }

    # ------------------------------------------------------------------ steps
    async def _lookup(self, customer_id: uuid.UUID, key: str, body_hash: str) -> Claim:
        async with UnitOfWork(self.container.session_factory) as uow:
            return await IdempotencyStore(uow.session).lookup(customer_id, SCOPE, key, body_hash)

    @staticmethod
    def _replay(row: KeyRecord) -> tuple[int, dict[str, Any]]:
        assert row.response_status is not None and row.response_body is not None  # noqa: S101 - CHECK
        return row.response_status, row.response_body

    @contextlib.asynccontextmanager
    async def _customer_lock(self, customer_id: uuid.UUID, key: str, body_hash: str) -> AsyncIterator[None]:
        """
        One checkout at a time per customer (SPEC 2.7). Advisory: if Redis is unreachable we proceed (fail-open,
        logged + counted) because the database rules (unique key, cart row lock + status, unique order per cart)
        already make a double order impossible; the lock only turns races into a clean 409 early.
        """
        lock = RedisLock(
            self.container.redis,
            lock_key(self.settings.ENV.value, "checkout", str(customer_id)),
            ttl_ms=self.settings.CHECKOUT_LOCK_TTL_MS,
            auto_extend=True,
        )
        try:
            acquired = await lock.acquire()
        except (RedisError, OSError) as exc:
            CHECKOUT_LOCK_UNAVAILABLE.inc()
            log.warning("checkout.lock_unavailable", error=type(exc).__name__)
            yield
            return
        if not acquired:
            claim = await self._lookup(customer_id, key, body_hash)
            raise IdempotencyInProgressError() if claim.row is not None else CheckoutInProgressError()
        try:
            yield
        finally:
            try:
                await lock.release()
            except (RedisError, OSError) as exc:  # the TTL frees it anyway
                log.warning("checkout.lock_release_failed", error=type(exc).__name__)

    async def _price(
        self, uow: UnitOfWork, customer_id: uuid.UUID, address_id: uuid.UUID | None
    ) -> tuple[Any, LoadedPricing | None, PriceBreakdown | None]:
        loader = CartPricingLoader(uow.session, self.settings)
        loaded = await loader.load_cart(customer_id=customer_id, guest_hash=None)
        if loaded is None or loaded.cart is None or loaded.cart.outlet_id is None or not loaded.items:
            return loaded, None, None
        rounding = rounding_for(flag_service(self.container), customer_id, loaded.cart.outlet_id).name
        try:
            priced = await loader.load(loaded, customer_id=customer_id, address_id=address_id, rounding=rounding)
        except AddressNotFoundError:
            raise NotFoundError("Address not found") from None
        assert priced is not None  # noqa: S101
        return loaded, priced, PricingEngine().price(priced.snapshot)

    async def _start(
        self,
        customer_id: uuid.UUID,
        key: str,
        body_hash: str,
        address_id: uuid.UUID | None,
        method: PaymentMethod,
        client_hash: str,
        use_wallet: bool = False,
    ) -> uuid.UUID | None:
        """Price, validate, then saga + key in ONE transaction. None = lost the same-key insert race."""
        async with UnitOfWork(self.container.session_factory) as uow:
            loaded, priced, pricing = await self._price(uow, customer_id, address_id)
            method, wallet = await self._wallet_part(uow, customer_id, method, use_wallet, pricing)
            default_chain().handle(  # raises: no writes
                CheckoutRequest(
                    pricing, client_hash, method, self.methods, self.settings.COD_MAX_ORDER_PAISE, wallet_paise=wallet
                )
            )
            assert loaded is not None and priced is not None and pricing is not None  # noqa: S101
            assert priced.address_id is not None  # noqa: S101 - NO_ADDRESS blocks checkout
            snapshot = await self._snapshot(uow, customer_id, loaded, priced, pricing)
            now = datetime.now(UTC)
            saga = CheckoutSaga(
                id=uuid7(),
                customer_id=customer_id,
                cart_id=priced.cart.id,
                cart_version=priced.cart.version,
                state=SagaState.PRICED,
                attempts=0,
                payment_method=method,
                wallet_paise=wallet,
                snapshot=snapshot,
                pricing_hash=pricing.pricing_hash,
                deadline_at=now + timedelta(seconds=self.settings.CHECKOUT_SAGA_DEADLINE_S),
            )
            uow.session.add(saga)
            try:
                await uow.session.flush()
            except IntegrityError as exc:
                if "uq_checkout_sagas_customer_live" not in str(exc.orig):
                    raise
                await uow.rollback()  # another checkout is live (e.g. an ONLINE one waiting for its payment)
                raise CheckoutInProgressError(
                    "Another checkout is still in progress (a payment may be pending). Finish it or wait for it to "
                    "expire; GET /checkout/{saga_id} shows it."
                ) from None
            ttl = timedelta(hours=self.settings.IDEMPOTENCY_KEY_TTL_HOURS)
            if not await IdempotencyStore(uow.session).insert(customer_id, SCOPE, key, body_hash, saga.id, ttl):
                await uow.rollback()
                return None
            await uow.commit()
        log.info("checkout.started", saga_id=str(saga.id), lines=len(pricing.lines), method=method.value)
        return saga.id

    async def _wallet_part(
        self,
        uow: UnitOfWork,
        customer_id: uuid.UUID,
        method: PaymentMethod,
        use_wallet: bool,
        pricing: PriceBreakdown | None,
    ) -> tuple[PaymentMethod, int]:
        """
        6b: how much the wallet pays, decided at pricing from the balance (read WITHOUT a lock: the WALLET step
        re-checks under the wallet row lock and compensates INSUFFICIENT_WALLET_BALANCE if it was spent meanwhile).
        WALLET: all of it or 409 now (nothing written). use_wallet: min(balance, payable); all of it -> WALLET.
        """
        if pricing is None or (method is not PaymentMethod.WALLET and not use_wallet):
            return method, 0  # no balance read: checkouts without a wallet cost what they cost in 5b
        payable = pricing.payable_paise
        balance = await Ledger(uow.session, self.settings).balance(customer_id)
        if method is PaymentMethod.WALLET:
            if balance < payable:
                raise InsufficientWalletBalanceError(f"The wallet holds {balance} paise; the order costs {payable}.")
            return method, payable
        wallet = min(balance, payable)
        return (PaymentMethod.WALLET, wallet) if wallet == payable and wallet > 0 else (method, wallet)

    async def _snapshot(
        self, uow: UnitOfWork, customer_id: uuid.UUID, loaded: Any, priced: LoadedPricing, pricing: PriceBreakdown
    ) -> dict[str, Any]:
        """The frozen inputs of the order (everything the placement step needs, from the DB alone)."""
        assert priced.address_id is not None  # noqa: S101
        found = await uow.repo(AddressRepository).get_owned(customer_id, priced.address_id)
        customer = await uow.repo(CustomerRepository).get(customer_id)
        if found is None or customer is None:
            raise NotFoundError("Address not found")
        address, lat, lng = found
        snap = priced.snapshot
        coupon = None
        if loaded.coupon is not None and pricing.coupon is not None:
            coupon = {
                "id": str(loaded.coupon.id),
                "code": pricing.coupon.code,
                "applicable": pricing.coupon.applicable,
                "item_discount_paise": pricing.coupon.item_discount_paise,
                "delivery_discount_paise": pricing.coupon.delivery_discount_paise,
                "engine_version": ENGINE_VERSION,
                "rounding_strategy": pricing.rounding_strategy,
            }
        assert snap.outlet_state is not None and snap.outlet_gstin is not None  # noqa: S101 - else TAX_CONFIG_MISSING
        return {
            "order_id": str(uuid7()),  # decided once: a retried placement reuses it
            "pricing": PricingOut.of(pricing).model_dump(mode="json"),
            "customer": {"id": str(customer_id), "name": customer.name},
            "address": {
                "id": str(address.id),
                "label": address.label,
                "line1": address.line1,
                "line2": address.line2,
                "landmark": address.landmark,
                "city": address.city,
                "pincode": address.pincode,
                "state_code": address.state_code,
                "lat": lat,
                "lng": lng,
            },
            "outlet": {"id": str(snap.outlet_id), "gstin": snap.outlet_gstin, "state": snap.outlet_state},
            "coupon": coupon,
            # 5c: the zone that priced the delivery fee (a modify keeps the fee while the destination stays in it)
            "zone": {
                "id": str(snap.delivery.zone_id) if snap.delivery.zone_id else None,
                "fee_paise": snap.delivery.zone_fee_paise,
                "min_order_paise": snap.delivery.zone_min_order_paise,
            },
        }

    async def _run_and_answer(self, saga_id: uuid.UUID) -> tuple[int, dict[str, Any]]:
        try:
            await self.runner.run(saga_id)
        except Exception as exc:
            log.warning("checkout.not_finished", saga_id=str(saga_id), error=type(exc).__name__)
            raise ServiceUnavailableError(
                "Your order is still being processed. Retry with the SAME Idempotency-Key to get the result.",
                headers={"Retry-After": "2"},
            ) from exc
        async with UnitOfWork(self.container.session_factory) as uow:
            row = (await uow.session.scalars(select(IdempotencyKey).where(IdempotencyKey.resource_id == saga_id))).one()
            if row.response_status is not None:
                return self._replay(KeyRecord.of(row))
            # not terminal: parked in PAYMENT_PENDING -> 202 with what the client needs to pay (computed, not stored:
            # the key's FINAL answer is stored when the saga ends)
            saga = await uow.session.get(CheckoutSaga, saga_id)
            intent = (
                await uow.session.scalars(select(PaymentIntent).where(PaymentIntent.checkout_saga_id == saga_id))
            ).one_or_none()
            assert saga is not None  # noqa: S101
            return 202, {
                "success": True,
                "message": "Payment pending",
                "data": {"saga_id": str(saga.id), "state": saga.state, "payment": _payment_view(intent, json=True)},
                "meta": {},
                "errors": [],
            }


def _payment_view(intent: PaymentIntent | None, *, json: bool = False) -> dict[str, Any] | None:
    if intent is None:
        return None
    return {
        "intent_id": str(intent.id) if json else intent.id,
        "status": intent.status,
        "amount_paise": intent.amount_paise,
        "pay_url": intent.pay_url,
        "expires_at": intent.expires_at.isoformat() if json else intent.expires_at,
    }
