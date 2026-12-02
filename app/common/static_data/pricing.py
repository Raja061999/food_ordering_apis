"""
PURPOSE:    Pricing vocabulary: tax mode, place-of-supply rule, threshold bases, blocking-issue codes.
LAYER:      common / static_data
DEPENDS ON: stdlib only
USED BY:    core.config (typed settings), pricing (engine), modules.cart (priced cart), 5b checkout

Decisions behind these (docs/PROGRESS.md "5a-2 decisions", ADR 0019): inclusive (MRP-style) pricing by default;
place of supply = destination by default (a CA question, so a setting); min order on the PRE-discount item amount,
free delivery on the POST-discount pre-fee amount.
"""

from __future__ import annotations

from enum import StrEnum


class TaxMode(StrEnum):
    INCLUSIVE = "INCLUSIVE"  # listed prices include GST: tax = amount * rate / (100 + rate)
    EXCLUSIVE = "EXCLUSIVE"  # GST is added on top: tax = amount * rate / 100


class PlaceOfSupplyRule(StrEnum):
    DESTINATION = "DESTINATION"  # delivery address state vs outlet state (intra -> CGST + SGST, inter -> IGST)
    OUTLET = "OUTLET"  # where the service is performed: always the outlet's state (intra-state)


class ThresholdBase(StrEnum):
    PRE_DISCOUNT = "PRE_DISCOUNT"
    POST_DISCOUNT = "POST_DISCOUNT"


class SupplyKind(StrEnum):
    INTRA_STATE = "INTRA_STATE"
    INTER_STATE = "INTER_STATE"


class BlockingIssue(StrEnum):
    """Why a priced cart cannot be checked out yet. GET /cart reports them; checkout (5b) refuses them."""

    CART_EMPTY = "CART_EMPTY"
    MIN_ORDER = "MIN_ORDER"
    UNAVAILABLE_ITEM = "UNAVAILABLE_ITEM"  # a line off for a NON-stock reason (manual switch, unpublished, ...)
    OUTLET_CLOSED = "OUTLET_CLOSED"
    NOT_SERVICEABLE = "NOT_SERVICEABLE"
    NO_ADDRESS = "NO_ADDRESS"
    TAX_CONFIG_MISSING = "TAX_CONFIG_MISSING"
    OUT_OF_STOCK = "OUT_OF_STOCK"  # 8c-3b: a line the outlet cannot make in that quantity now (the shared stock rule)


# 8c-3b (decision 7): THE order of blocking issues, used for BOTH the list order (GET /cart, checkout's `errors`) and
# the primary error at checkout. Address / delivery problems first, then the outlet, config, lines, and the minimum
# order last (it can be a CONSEQUENCE of excluded lines). Checkout answers 409 OUT_OF_STOCK only when stock is the
# sole root cause (OUT_OF_STOCK, plus a MIN_ORDER marked `caused_by: OUT_OF_STOCK`); anything else -> 422
# CHECKOUT_BLOCKED, still listing everything in this order.
BLOCKING_PRIORITY: tuple[BlockingIssue, ...] = (
    BlockingIssue.CART_EMPTY,
    BlockingIssue.NO_ADDRESS,
    BlockingIssue.NOT_SERVICEABLE,
    BlockingIssue.OUTLET_CLOSED,
    BlockingIssue.TAX_CONFIG_MISSING,
    BlockingIssue.UNAVAILABLE_ITEM,
    BlockingIssue.OUT_OF_STOCK,
    BlockingIssue.MIN_ORDER,
)
CAUSED_BY_STOCK = "OUT_OF_STOCK"  # the MIN_ORDER detail `caused_by` value: "add more" would be the wrong advice
STOCK_LINE_REASON = "OUT_OF_STOCK"  # LineInput.unavailable_reason of a stock-excluded line (LineUnavailableReason)


HASH_SCHEMA_VERSION = 1  # bump when the set / shape of hashed inputs changes (old hashes then never match)
