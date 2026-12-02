"""
PURPOSE:    Cart use cases for a signed-in customer or a guest token: view (lines + availability + the PRICED breakdown,
            5a-2),
            add (atomic upsert with caps, outlet binding), set quantity (optimistic version), remove, clear, guest-cart
            creation, coupon apply / remove (reference only, NO reservation), and the guest -> customer merge.
LAYER:      modules / cart (application service)
DEPENDS ON: modules.cart (repository, guest), modules.coupons (validate pipeline + masking + throttle),
            modules.customers (customer lock, address ownership), modules.outlets (zone lookup)
USED BY:    modules.cart.router; 5b checkout

RULES:
  - One outlet per cart: adding from another outlet -> 409 OUTLET_MISMATCH unless replace_cart=true (which empties
    the cart and drops its coupon). Caps: CART_MAX_QTY_PER_LINE per line, CART_MAX_LINES distinct lines.
  - Every mutation runs under the cart row lock, bumps `version` and slides `expires_at`.
  - Coupon apply runs the SAME validate pipeline as POST /coupons/validate: the same throttle counters and the same
    masking (`public_rejection`), so it is not a second enumeration oracle. Only the coupon id is stored.
  - Merge: lock order customer row -> carts (id order). Idempotent: a repeat by the SAME customer replays the stored
    report; anyone else gets 404. Coupon: the customer's is kept; a guest cart never has one (guests cannot apply).
  - Coupon apply is STRICT at attach time (the coupon must apply now) and lenient later (5a-2 re-evaluation may mark
    it applicable=false). Evaluate + attach run in ONE transaction holding the cart row FOR UPDATE. Attach is
    ADVISORY: 5b's reserve is authoritative.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from app.common.base.service import BaseService
from app.common.static_data.cart import CartStatus
from app.common.static_data.error_codes import ErrorCode
from app.core.container import AppContainer
from app.core.exceptions import AppError, InvalidInputError, NotFoundError, StaleVersionError
from app.core.metrics import ADD_TO_CART_REJECTED
from app.core.uow import UnitOfWork
from app.modules.cart.guest import GuestCartThrottle, hash_guest_token, new_guest_token
from app.modules.cart.models import Cart
from app.modules.cart.pricing_loader import AddressNotFoundError, CartPricingLoader
from app.modules.cart.repository import CartRepository, LineView
from app.modules.coupons.masking import public_rejection
from app.modules.coupons.validation import CouponValidationService, rounding_for
from app.modules.customers.repository import AddressRepository, CustomerRepository
from app.modules.flags.dependencies import flag_service
from app.modules.inventory.errors import OutOfStockError
from app.pricing.breakdown import PriceBreakdown
from app.pricing.engine import PricingEngine


class OutletMismatchError(AppError):
    code = ErrorCode.OUTLET_MISMATCH


class CartLimitReachedError(AppError):
    code = ErrorCode.CART_LIMIT_REACHED


class ProductUnavailableError(AppError):
    code = ErrorCode.PRODUCT_UNAVAILABLE


class CartEmptyError(AppError):
    code = ErrorCode.CART_EMPTY


class LoginRequiredError(AppError):
    """A guest asked for something only a signed-in customer can do (coupons): fixed answer, no lookup at all."""

    code = ErrorCode.LOGIN_REQUIRED


@dataclass(frozen=True, slots=True)
class Owner:
    """Exactly one of: a signed-in customer, or a guest token's hash."""

    customer_id: uuid.UUID | None = None
    guest_hash: str | None = None

    @classmethod
    def customer(cls, customer_id: uuid.UUID) -> Owner:
        return cls(customer_id=customer_id)

    @classmethod
    def guest(cls, token: str) -> Owner:
        return cls(guest_hash=hash_guest_token(token))


@dataclass(frozen=True, slots=True)
class CartView:
    """What every cart endpoint returns: lines with availability and, once the cart has items, the price breakdown."""

    cart: Cart | None
    lines: list[LineView]
    coupon_code: str | None
    address: dict[str, Any] | None = None
    pricing: PriceBreakdown | None = None


class CartService(BaseService):
    """Cart use cases; each mutation owns its commit."""

    def __init__(self, uow: UnitOfWork, container: AppContainer) -> None:
        super().__init__(uow)
        self.container = container
        self.settings = container.settings

    @property
    def carts(self) -> CartRepository:
        return self.uow.repo(CartRepository)

    # ------------------------------------------------------------------ helpers
    def _expires(self, owner: Owner) -> datetime:
        days = self.settings.CART_CUSTOMER_TTL_DAYS if owner.customer_id else self.settings.CART_GUEST_TTL_DAYS
        return datetime.now(UTC) + timedelta(days=days)

    async def _find(self, owner: Owner, *, for_update: bool = False) -> Cart | None:
        if owner.customer_id is not None:
            return await self.carts.active_for_customer(owner.customer_id, for_update=for_update)
        assert owner.guest_hash is not None  # noqa: S101
        cart = await self.carts.by_guest_hash(owner.guest_hash, for_update=for_update)
        return cart if cart is not None and cart.status == CartStatus.ACTIVE else None  # MERGED token is dead

    async def _lock_or_create(self, owner: Owner) -> Cart:
        if owner.customer_id is not None:
            return await self.carts.ensure_active_for_customer(owner.customer_id, self._expires(owner))
        cart = await self._find(owner, for_update=True)
        if cart is None:
            raise NotFoundError("Cart not found")  # guests create carts explicitly (POST /guest-cart)
        return cart

    async def _lock_existing(self, owner: Owner) -> Cart:
        cart = await self._find(owner, for_update=True)
        if cart is None:
            raise NotFoundError("Cart not found")
        return cart

    def _touch(self, cart: Cart, owner: Owner) -> None:
        cart.expires_at = self._expires(owner)  # an UPDATE of the row: the ORM bumps `version`

    # ------------------------------------------------------------------ view
    async def has_live_cart(self, owner: Owner) -> bool:
        """For guest routes: an unknown, merged or checked-out token has no cart (-> 404)."""
        return await self._find(owner) is not None

    async def view(self, owner: Owner, *, address_id: uuid.UUID | None = None) -> CartView:
        """
        The cart, PRICED (5a-2): statements (1)-(4) of CartPricingLoader + the pure PricingEngine. Never fails because
        of a blocking issue (unavailable line, closed outlet, no address...): those come back in `blocking_issues`.
        `address_id` must be the caller's (404 otherwise); without it the default address is used.
        """
        if address_id is not None and owner.customer_id is None:
            raise NotFoundError("Address not found")
        loader = CartPricingLoader(self.uow.session, self.settings)
        loaded = await loader.load_cart(customer_id=owner.customer_id, guest_hash=owner.guest_hash)
        if loaded is None or loaded.cart is None or loaded.cart.outlet_id is None or not loaded.items:
            cart = loaded.cart if loaded else None
            code = loaded.coupon.code if loaded and loaded.coupon else None
            return CartView(cart, [], code, await self._unpriced_address(owner, address_id))
        outlet_id = loaded.cart.outlet_id
        rounding = rounding_for(flag_service(self.container), owner.customer_id, outlet_id).name
        try:
            priced = await loader.load(loaded, customer_id=owner.customer_id, address_id=address_id, rounding=rounding)
        except AddressNotFoundError:
            raise NotFoundError("Address not found") from None  # IDOR: another customer's address is "not found"
        assert priced is not None  # noqa: S101 - the cart has an outlet and items
        breakdown = PricingEngine().price(priced.snapshot)
        address = None
        if priced.address_id is not None:
            address = {"id": priced.address_id, "serviceable": priced.snapshot.delivery.serviceable}
        code = loaded.coupon.code if loaded.coupon else None
        return CartView(loaded.cart, priced.lines, code, address, breakdown)

    async def _unpriced_address(self, owner: Owner, address_id: uuid.UUID | None) -> dict[str, Any] | None:
        """No outlet yet: only check that a given address is the caller's (nothing to deliver from)."""
        if address_id is None or owner.customer_id is None:
            return None
        if await self.uow.repo(AddressRepository).get_owned(owner.customer_id, address_id) is None:
            raise NotFoundError("Address not found")
        return {"id": address_id, "serviceable": None}

    # ------------------------------------------------------------------ mutations
    async def add_item(
        self, owner: Owner, *, outlet_id: uuid.UUID, variant_id: uuid.UUID, qty: int, replace_cart: bool
    ) -> CartView:
        cap = self.settings.CART_MAX_QTY_PER_LINE
        if not 1 <= qty <= cap:
            raise InvalidInputError(f"qty must be between 1 and {cap}")
        cart = await self._lock_or_create(owner)  # LOCK: the cart row (serializes adds; makes the line cap exact)
        items = await self.carts.items(cart.id)
        if cart.outlet_id is not None and cart.outlet_id != outlet_id and items:
            if not replace_cart:
                raise OutletMismatchError()
            await self.carts.clear(cart.id)
            cart.applied_coupon_id = None
            items = {}
        facts = await self.carts.orderable(outlet_id, variant_id, cart.id if items else None)
        if not facts.outlet_ok:
            raise NotFoundError("Outlet not found")
        if facts.reason is not None:
            ADD_TO_CART_REJECTED.labels(reason=facts.reason.value).inc()
            raise ProductUnavailableError(f"This item cannot be ordered here ({facts.reason.value}).")
        self._stock_check(facts.portions, min(facts.in_cart + qty, cap), facts.in_cart)
        if variant_id not in items and len(items) >= self.settings.CART_MAX_LINES:
            raise CartLimitReachedError()
        cart.outlet_id = outlet_id
        await self.carts.upsert_add(cart.id, variant_id, qty, cap)
        self._touch(cart, owner)
        await self.uow.commit()
        return await self.view(owner)

    async def set_qty(self, owner: Owner, *, variant_id: uuid.UUID, qty: int, version: int) -> CartView:
        cap = self.settings.CART_MAX_QTY_PER_LINE
        if not 1 <= qty <= cap:
            raise InvalidInputError(f"qty must be between 1 and {cap}")
        cart = await self._lock_existing(owner)
        if cart.version != version:
            raise StaleVersionError("The cart changed since you loaded it. Reload and try again.")
        if cart.outlet_id is not None:
            facts = await self.carts.orderable(cart.outlet_id, variant_id, cart.id)
            if qty > facts.in_cart > 0:  # 8c-3a: only a RAISE is checked (a cart is never forced to shrink)
                self._stock_check(facts.portions, qty, facts.in_cart)
        if not await self.carts.set_qty(cart.id, variant_id, qty):
            raise NotFoundError("Item not in cart")
        self._touch(cart, owner)
        await self.uow.commit()
        return await self.view(owner)

    def _stock_check(self, portions: int | None, line_qty: int, current: int) -> None:
        """
        8c-3a COURTESY check, per LINE (checkout's hold stays authoritative and judges the whole cart): the line's
        resulting quantity must be makeable now (the shared rule variant_portions; None = untracked). 409 OUT_OF_STOCK
        with `max_line_qty` (the most this LINE may hold in total now, capped at CART_STOCK_DISPLAY_MAX so rivals never
        read exact stock) and `current_line_qty` (what it holds now; 0 = not in the cart).
        """
        if portions is not None and line_qty > portions:
            ADD_TO_CART_REJECTED.labels(reason="OUT_OF_STOCK").inc()
            shown = max(0, min(portions, self.settings.CART_STOCK_DISPLAY_MAX))
            raise OutOfStockError(
                "Not enough of this item can be made right now for that quantity.",
                data={"max_line_qty": shown, "current_line_qty": current},
            )

    async def remove_item(self, owner: Owner, *, variant_id: uuid.UUID) -> CartView:
        cart = await self._lock_existing(owner)
        if not await self.carts.delete_item(cart.id, variant_id):
            raise NotFoundError("Item not in cart")
        if not await self.carts.items(cart.id):
            cart.outlet_id = None  # an empty cart is not bound to an outlet any more
        self._touch(cart, owner)
        await self.uow.commit()
        return await self.view(owner)

    async def clear(self, owner: Owner) -> CartView:
        cart = await self._find(owner, for_update=True)
        if cart is not None:
            await self.carts.clear(cart.id)
            cart.outlet_id, cart.applied_coupon_id = None, None
            self._touch(cart, owner)
            await self.uow.commit()
        return await self.view(owner)

    # ------------------------------------------------------------------ guest carts
    async def create_guest(self, ip: str) -> tuple[str, CartView]:
        """A new guest cart; the token is returned ONCE (only its sha256 is stored)."""
        await GuestCartThrottle(self.container.redis, self.settings).check_and_count(ip)
        token = new_guest_token()
        owner = Owner.guest(token)
        cart = Cart(guest_token_hash=owner.guest_hash, status=CartStatus.ACTIVE, expires_at=self._expires(owner))
        await self.carts.add(cart)
        await self.uow.commit()
        return token, CartView(cart, [], None)

    # ------------------------------------------------------------------ coupon (reference only)
    async def apply_coupon(self, customer_id: uuid.UUID, *, code: str, ip: str) -> dict[str, Any]:
        """
        Validate `code` against this cart with the validate pipeline (same throttle, same masking) and attach it, in ONE
        transaction holding the cart row FOR UPDATE (a concurrent item change waits, so it cannot slip between the
        check and the attach). A success replaces the attached coupon (one coupon per cart for now) and bumps the
        version; re-applying the attached coupon changes nothing; a rejection leaves the attached coupon untouched.
        Always the same response shape: {applied, coupon, rejection, version}.
        """
        owner = Owner.customer(customer_id)
        cart = await self._find(owner, for_update=True)  # LOCK: cart row, held until commit / rollback
        lines = [] if cart is None else [ln for ln in await self.carts.lines(cart.id, cart.outlet_id) if ln.available]
        if cart is None or cart.outlet_id is None or not lines:
            raise CartEmptyError("Add available items before applying a coupon.")
        service = CouponValidationService(
            self.uow, self.container.redis, self.settings, flags=flag_service(self.container)
        )
        outcome = await service.validate(
            customer_id=customer_id,
            ip=ip,
            outlet_id=cart.outlet_id,
            items=[(ln.variant_id, ln.qty) for ln in lines],
            codes=[code],
        )
        applied = outcome.result.applied
        if applied:
            coupon = applied[0]
            if cart.applied_coupon_id != coupon.coupon_id:  # idempotent: the same coupon again is a no-op
                cart.applied_coupon_id = coupon.coupon_id
                self._touch(cart, owner)
            await self.uow.commit()
            return {"applied": True, "coupon": {"code": coupon.code}, "rejection": None, "version": cart.version}
        version = cart.version
        await self.uow.rollback()  # nothing to write: the attached coupon (if any) stays as it was
        if not outcome.result.rejected:  # defensive: one code is either applied or rejected
            raise CartEmptyError("The coupon could not be evaluated for this cart.")
        rejection = public_rejection(outcome.result.rejected[0])  # the SHARED masking function (same as validate)
        return {"applied": False, "coupon": None, "rejection": rejection, "version": version}

    async def remove_coupon(self, customer_id: uuid.UUID) -> CartView:
        owner = Owner.customer(customer_id)
        cart = await self._find(owner, for_update=True)
        if cart is not None and cart.applied_coupon_id is not None:
            cart.applied_coupon_id = None
            self._touch(cart, owner)
            await self.uow.commit()
        return await self.view(owner)

    # ------------------------------------------------------------------ merge
    async def merge(self, customer_id: uuid.UUID, guest_token: str) -> tuple[dict[str, Any], CartView]:
        """Fold a guest cart into the customer's ACTIVE cart (see module docstring for the rules)."""
        owner = Owner.customer(customer_id)
        await self.uow.repo(CustomerRepository).lock_customer(customer_id)  # LOCK 1: customer row
        guest_hash = hash_guest_token(guest_token)
        guest = await self.carts.by_guest_hash(guest_hash)
        if guest is None:
            raise NotFoundError("Guest cart not found")
        if guest.status != CartStatus.ACTIVE:
            return await self._replay(guest, customer_id)
        target = await self.carts.ensure_active_for_customer(customer_id, self._expires(owner), lock=False)
        locked = await self.carts.lock_in_id_order([guest.id, target.id])  # LOCK 2: both carts, ONLY in id order
        guest, target = locked[guest.id], locked[target.id]
        if guest.status != CartStatus.ACTIVE:  # merged by someone else while we waited
            await self.uow.rollback()
            # SAFETY: the rollback expired every loaded object; re-read instead of lazy-loading (async: MissingGreenlet)
            reread = await self.carts.by_guest_hash(guest_hash)
            if reread is None:
                raise NotFoundError("Guest cart not found")
            return await self._replay(reread, customer_id)

        report = await self._fold(guest, target)
        guest.status = CartStatus.MERGED  # its token is dead for every guest route
        guest.merged_into_cart_id = target.id
        guest.merge_report = report
        self._touch(target, owner)
        await self.uow.commit()
        return report, await self.view(owner)

    async def _fold(self, guest: Cart, target: Cart) -> dict[str, Any]:
        cap, max_lines = self.settings.CART_MAX_QTY_PER_LINE, self.settings.CART_MAX_LINES
        guest_items = await self.carts.items(guest.id)
        target_items = await self.carts.items(target.id)
        report: dict[str, Any] = {
            "adopted": False,
            "added_lines": 0,
            "summed_lines": 0,
            "capped_lines": 0,
            "skipped_outlet_mismatch": 0,
            "skipped_line_cap": 0,
            "coupon": "kept_customer" if target.applied_coupon_id else "none",
        }
        if target_items and guest.outlet_id is not None and target.outlet_id != guest.outlet_id:
            report["skipped_outlet_mismatch"] = len(guest_items)  # keep the customer's cart as it is
        else:
            if not target_items:
                report["adopted"] = True
                target.outlet_id = guest.outlet_id
            lines = len(target_items)
            for variant_id, qty in guest_items.items():
                if variant_id not in target_items and lines >= max_lines:
                    report["skipped_line_cap"] += 1
                    continue
                if variant_id in target_items:
                    report["summed_lines"] += 1
                    report["capped_lines"] += int(target_items[variant_id] + qty > cap)
                else:
                    report["added_lines"] += 1
                    lines += 1
                await self.carts.upsert_add(target.id, variant_id, qty, cap)
        # Coupon: the customer's only. Guests cannot apply coupons, so a guest cart never carries one; re-add an
        # "adopt the guest's coupon" branch only if guest coupons are ever allowed (PROGRESS).
        return report

    async def _replay(self, guest: Cart, customer_id: uuid.UUID) -> tuple[dict[str, Any], CartView]:
        """Repeat merge: only the customer it was merged into gets the same result; anyone else 404."""
        if guest.status != CartStatus.MERGED or guest.merged_into_cart_id is None:
            raise NotFoundError("Guest cart not found")
        target = await self.carts.get(guest.merged_into_cart_id)
        if target is None or target.customer_id != customer_id:
            raise NotFoundError("Guest cart not found")
        return dict(guest.merge_report or {}), await self.view(Owner.customer(customer_id))
