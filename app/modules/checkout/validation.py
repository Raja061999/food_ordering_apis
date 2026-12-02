"""
PURPOSE:    The checkout validation chain (Chain of Responsibility, SPEC 1B bonus): cheap checks that run BEFORE any
            saga or key is written, each able to stop the request with a specific error:
              CartHasItems -> CheckoutReady (no blocking issue) -> PriceUnchanged (client hash == server hash)
              -> PaymentMethodAvailable (COD; ONLINE when a gateway is configured) -> CodWithinLimit (5c: the
              COD_MAX_ORDER_PAISE cap, the same rule an order modify applies)
LAYER:      modules / checkout (domain)
DEPENDS ON: pricing.breakdown, cart.schemas (PricingOut), static_data, core.exceptions
USED BY:    checkout.facade

RULE: a refused checkout writes NOTHING (no saga, no idempotency row): the same key can be retried after the
      customer fixes the cart. The server's price is always recomputed; the client's hash is only compared.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from app.common.static_data.error_codes import ErrorCode
from app.common.static_data.payment_methods import PaymentMethod
from app.common.static_data.pricing import CAUSED_BY_STOCK, BlockingIssue
from app.core.exceptions import AppError, ConflictError
from app.core.responses import ErrorItem
from app.modules.cart.schemas import PricingOut
from app.modules.cart.service import CartEmptyError
from app.modules.inventory.errors import OutOfStockError
from app.pricing.breakdown import Issue, PriceBreakdown

# COD and WALLET always (6b); ONLINE when a payment gateway is configured (5b-2; PAYMENT_GATEWAY=disabled -> no ONLINE).
COD_ONLY: frozenset[PaymentMethod] = frozenset({PaymentMethod.COD, PaymentMethod.WALLET})
WITH_ONLINE: frozenset[PaymentMethod] = frozenset({PaymentMethod.COD, PaymentMethod.ONLINE, PaymentMethod.WALLET})


class CheckoutBlockedError(AppError):
    code = ErrorCode.CHECKOUT_BLOCKED


class PriceChangedError(ConflictError):
    code = ErrorCode.PRICE_CHANGED


class PaymentMethodUnavailableError(AppError):
    code = ErrorCode.PAYMENT_METHOD_UNAVAILABLE


@dataclass(frozen=True, slots=True)
class CheckoutRequest:
    pricing: PriceBreakdown | None  # None: no cart / no outlet / no lines
    client_pricing_hash: str
    payment_method: PaymentMethod
    available_methods: frozenset[PaymentMethod] = COD_ONLY
    cod_max_paise: int | None = None  # None = no cap
    wallet_paise: int = 0  # 6b: the part the wallet pays (the COD cap applies to the cash part only)


def pricing_payload(b: PriceBreakdown) -> dict[str, Any]:
    """The breakdown as the API shows it (PRICE_CHANGED / CHECKOUT_BLOCKED carry it in `data.pricing`)."""
    return {"pricing": PricingOut.of(b).model_dump(mode="json")}


class CheckoutCheck(ABC):
    """
    PATTERN:      Chain of Responsibility.
    WHY:          Each pre-checkout rule is one small class with one error; the order (cheap and general first) is
                  written once in `default_chain()`. Adding a rule never edits the others, and each is tested alone.
    HOW TO EXTEND: subclass, implement `check()` (raise to stop), insert it in `default_chain()`.
    USED BY:      CheckoutFacade.checkout (before the saga); the coupon eligibility chain uses the same pattern.
    """

    def __init__(self) -> None:
        self._next: CheckoutCheck | None = None

    def then(self, nxt: CheckoutCheck) -> CheckoutCheck:
        self._next = nxt
        return nxt

    def handle(self, req: CheckoutRequest) -> None:
        self.check(req)
        if self._next is not None:
            self._next.handle(req)

    @abstractmethod
    def check(self, req: CheckoutRequest) -> None: ...


class CartHasItems(CheckoutCheck):
    def check(self, req: CheckoutRequest) -> None:
        if req.pricing is None or not req.pricing.lines:
            raise CartEmptyError("Add items to your cart before checking out.")


class CheckoutReady(CheckoutCheck):
    """
    Every blocking issue the priced cart lists stops checkout; `errors` lists ALL of them in BLOCKING_PRIORITY order
    (static_data.pricing, the same order GET /cart shows). The PRIMARY answer (8c-3b, decision 7):
      - 409 OUT_OF_STOCK when stock is the SOLE root cause: the only issues are OUT_OF_STOCK and a MIN_ORDER marked
        `caused_by: OUT_OF_STOCK` (the excluded lines would have met the minimum): the same code as the hold;
      - 422 CHECKOUT_BLOCKED for anything else (an address, the outlet's hours, a manual switch, a real minimum ...).
    """

    def check(self, req: CheckoutRequest) -> None:
        assert req.pricing is not None  # noqa: S101 - CartHasItems ran first
        issues = req.pricing.blocking_issues
        if not issues and req.pricing.checkout_ready:
            return
        errors = [
            ErrorItem(code=str(i.code), detail=", ".join(f"{k}={v}" for k, v in i.detail.items()) or None)
            for i in issues
        ]
        if stock_is_the_sole_cause(issues):
            raise OutOfStockError(
                "One or more items cannot be made right now in that quantity.",
                errors=errors,
                data=pricing_payload(req.pricing),
            )
        raise CheckoutBlockedError(errors=errors, data=pricing_payload(req.pricing))


def stock_is_the_sole_cause(issues: Sequence[Issue]) -> bool:
    """OUT_OF_STOCK is listed, and every other issue is a MIN_ORDER the stock problem caused."""
    roots = [
        i for i in issues if not (i.code == BlockingIssue.MIN_ORDER and i.detail.get("caused_by") == CAUSED_BY_STOCK)
    ]
    return bool(roots) and all(i.code == BlockingIssue.OUT_OF_STOCK for i in roots)


class PriceUnchanged(CheckoutCheck):
    """The customer confirms the price they saw: a different server hash means it changed (show the new one)."""

    def check(self, req: CheckoutRequest) -> None:
        assert req.pricing is not None  # noqa: S101
        if req.pricing.pricing_hash != req.client_pricing_hash:
            raise PriceChangedError(data=pricing_payload(req.pricing))


class PaymentMethodAvailable(CheckoutCheck):
    def check(self, req: CheckoutRequest) -> None:
        if req.payment_method not in req.available_methods:
            names = ", ".join(sorted(m.value for m in req.available_methods))
            raise PaymentMethodUnavailableError(f"{req.payment_method.value} is not available; use one of: {names}.")


class CodLimitExceededError(AppError):
    code = ErrorCode.COD_LIMIT_EXCEEDED


def cod_over_limit(payable_paise: int, cod_max_paise: int | None) -> bool:
    """RULE (5c): a COD order's payable may not exceed COD_MAX_ORDER_PAISE (checkout AND after a modify)."""
    return cod_max_paise is not None and payable_paise > cod_max_paise


class CodWithinLimit(CheckoutCheck):
    def check(self, req: CheckoutRequest) -> None:
        assert req.pricing is not None  # noqa: S101
        cash = req.pricing.payable_paise - req.wallet_paise
        if req.payment_method == PaymentMethod.COD and cod_over_limit(cash, req.cod_max_paise):
            raise CodLimitExceededError(
                f"Cash on delivery is limited to {req.cod_max_paise} paise; pay online or reduce the order."
            )


def default_chain() -> CheckoutCheck:
    head = CartHasItems()
    head.then(CheckoutReady()).then(PriceUnchanged()).then(PaymentMethodAvailable()).then(CodWithinLimit())
    return head
