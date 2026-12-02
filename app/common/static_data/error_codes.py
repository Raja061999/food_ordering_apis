"""
PURPOSE:    Catalogue of machine-readable error codes returned in the `errors[].code` field of the envelope.
LAYER:      common / static_data (immutable reference data, no I/O)
DEPENDS ON: stdlib only
USED BY:    core.exceptions, core.middleware.errors, rate_limit, body_limit, trusted_host, api.health

RULE: clients branch on `code`, never on `message`. Codes are append-only; renaming one is a breaking change.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType


class ErrorCode(StrEnum):
    """Stable error identifiers, grouped by module. RULE: append-only."""

    # ---- generic / transport
    BAD_REQUEST = "BAD_REQUEST"
    VALIDATION_ERROR = "VALIDATION_ERROR"
    UNAUTHORIZED = "UNAUTHORIZED"
    FORBIDDEN = "FORBIDDEN"
    NOT_FOUND = "NOT_FOUND"
    METHOD_NOT_ALLOWED = "METHOD_NOT_ALLOWED"
    CONFLICT = "CONFLICT"
    PAYLOAD_TOO_LARGE = "PAYLOAD_TOO_LARGE"
    RATE_LIMITED = "RATE_LIMITED"
    HOST_NOT_ALLOWED = "HOST_NOT_ALLOWED"
    INTERNAL_ERROR = "INTERNAL_ERROR"
    SERVICE_UNAVAILABLE = "SERVICE_UNAVAILABLE"
    # ---- concurrency / idempotency (SPEC 2.7)
    RESOURCE_LOCKED = "RESOURCE_LOCKED"
    STALE_VERSION = "STALE_VERSION"
    IDEMPOTENCY_KEY_REUSED = "IDEMPOTENCY_KEY_REUSED"
    IDEMPOTENCY_IN_PROGRESS = "IDEMPOTENCY_IN_PROGRESS"
    # ---- auth (Phase 2)
    INVALID_CREDENTIALS = "INVALID_CREDENTIALS"
    ACCOUNT_LOCKED = "ACCOUNT_LOCKED"
    TOKEN_EXPIRED = "TOKEN_EXPIRED"
    TOKEN_INVALID = "TOKEN_INVALID"
    TOKEN_REVOKED = "TOKEN_REVOKED"
    REFRESH_TOKEN_REUSED = "REFRESH_TOKEN_REUSED"
    WRONG_AUDIENCE = "WRONG_AUDIENCE"
    OTP_INVALID = "OTP_INVALID"
    OTP_EXPIRED = "OTP_EXPIRED"
    OTP_ATTEMPTS_EXCEEDED = "OTP_ATTEMPTS_EXCEEDED"
    PERMISSION_DENIED = "PERMISSION_DENIED"
    REFRESH_TOKEN_ROTATED = "REFRESH_TOKEN_ROTATED"
    ACCOUNT_DISABLED = "ACCOUNT_DISABLED"
    ACCOUNT_NOT_VERIFIED = "ACCOUNT_NOT_VERIFIED"
    # ---- RBAC (Phase 2b)
    PRIVILEGE_ESCALATION = "PRIVILEGE_ESCALATION"
    LAST_SUPER_ADMIN = "LAST_SUPER_ADMIN"
    ROLE_NOT_EDITABLE = "ROLE_NOT_EDITABLE"
    ROLE_IN_USE = "ROLE_IN_USE"
    SELF_MODIFICATION = "SELF_MODIFICATION"
    INVITE_INVALID = "INVITE_INVALID"
    INVITE_PENDING = "INVITE_PENDING"
    # ---- outlets / catalog (Phase 3a)
    INVALID_GEOMETRY = "INVALID_GEOMETRY"
    CATEGORY_CYCLE = "CATEGORY_CYCLE"
    CATEGORY_TOO_DEEP = "CATEGORY_TOO_DEEP"
    CATEGORY_NOT_EMPTY = "CATEGORY_NOT_EMPTY"
    PRODUCT_NOT_PUBLISHABLE = "PRODUCT_NOT_PUBLISHABLE"
    # media (3b)
    STORAGE_UNAVAILABLE = "STORAGE_UNAVAILABLE"
    UPLOAD_NOT_ALLOWED = "UPLOAD_NOT_ALLOWED"
    UPLOAD_STATE_CONFLICT = "UPLOAD_STATE_CONFLICT"
    UPLOAD_NOT_READY = "UPLOAD_NOT_READY"
    # coupons (3c-1)
    COUPON_CODE_TAKEN = "COUPON_CODE_TAKEN"
    COUPON_BUSY = "COUPON_BUSY"
    COUPON_REDEMPTION_STATE = "COUPON_REDEMPTION_STATE"
    COUPON_VALIDATION_LOCKED = "COUPON_VALIDATION_LOCKED"
    # feature flags (3c-2)
    FLAG_UNKNOWN = "FLAG_UNKNOWN"
    FLAG_NOT_CONFIGURED = "FLAG_NOT_CONFIGURED"
    FLAG_EXISTS = "FLAG_EXISTS"
    FLAG_ALREADY_KILLED = "FLAG_ALREADY_KILLED"
    FLAG_NOT_KILLED = "FLAG_NOT_KILLED"
    FLAG_NOTHING_TO_REVERT = "FLAG_NOTHING_TO_REVERT"
    UPLOAD_INCOMPLETE = "UPLOAD_INCOMPLETE"
    UPLOAD_REJECTED = "UPLOAD_REJECTED"
    RANGE_NOT_SATISFIABLE = "RANGE_NOT_SATISFIABLE"
    # ---- catalog / outlet
    OUTLET_CLOSED = "OUTLET_CLOSED"
    ADDRESS_NOT_SERVICEABLE = "ADDRESS_NOT_SERVICEABLE"
    PRODUCT_UNAVAILABLE = "PRODUCT_UNAVAILABLE"
    # ---- customer profile / addresses (5a-1)
    ADDRESS_LIMIT_REACHED = "ADDRESS_LIMIT_REACHED"
    REAUTH_REQUIRED = "REAUTH_REQUIRED"
    ACCOUNT_DELETION_BLOCKED = "ACCOUNT_DELETION_BLOCKED"
    # ---- cart / checkout / orders
    CART_EMPTY = "CART_EMPTY"
    OUTLET_MISMATCH = "OUTLET_MISMATCH"
    LOGIN_REQUIRED = "LOGIN_REQUIRED"
    CART_LIMIT_REACHED = "CART_LIMIT_REACHED"
    OUT_OF_STOCK = "OUT_OF_STOCK"
    PRICE_CHANGED = "PRICE_CHANGED"
    COUPON_INVALID = "COUPON_INVALID"
    COUPON_EXPIRED = "COUPON_EXPIRED"
    COUPON_LIMIT_REACHED = "COUPON_LIMIT_REACHED"
    CHECKOUT_IN_PROGRESS = "CHECKOUT_IN_PROGRESS"
    ORDER_NOT_MODIFIABLE = "ORDER_NOT_MODIFIABLE"
    INVALID_STATE_TRANSITION = "INVALID_STATE_TRANSITION"
    # ---- payments / wallet
    PAYMENT_FAILED = "PAYMENT_FAILED"
    PAYMENT_GATEWAY_UNAVAILABLE = "PAYMENT_GATEWAY_UNAVAILABLE"
    INSUFFICIENT_WALLET_BALANCE = "INSUFFICIENT_WALLET_BALANCE"
    REFUND_NOT_ALLOWED = "REFUND_NOT_ALLOWED"
    WEBHOOK_SIGNATURE_INVALID = "WEBHOOK_SIGNATURE_INVALID"
    # ---- uploads
    UPLOAD_TYPE_NOT_ALLOWED = "UPLOAD_TYPE_NOT_ALLOWED"
    UPLOAD_TOO_LARGE = "UPLOAD_TOO_LARGE"
    UPLOAD_CHECKSUM_MISMATCH = "UPLOAD_CHECKSUM_MISMATCH"
    UPLOAD_QUOTA_EXCEEDED = "UPLOAD_QUOTA_EXCEEDED"
    # ---- feedback / tickets
    FEEDBACK_NOT_ALLOWED = "FEEDBACK_NOT_ALLOWED"
    # ---- checkout (5b)
    CHECKOUT_BLOCKED = "CHECKOUT_BLOCKED"
    PAYMENT_METHOD_UNAVAILABLE = "PAYMENT_METHOD_UNAVAILABLE"
    CART_CHANGED = "CART_CHANGED"
    CHECKOUT_FAILED = "CHECKOUT_FAILED"
    PAYMENT_TIMED_OUT = "PAYMENT_TIMED_OUT"
    # ---- order modify / cancel (5c)
    ORDER_TOTAL_INCREASE = "ORDER_TOTAL_INCREASE"
    COUPON_NO_LONGER_APPLIES = "COUPON_NO_LONGER_APPLIES"
    ORDER_MODIFY_WINDOW_CLOSED = "ORDER_MODIFY_WINDOW_CLOSED"
    ORDER_MODIFY_LIMIT_REACHED = "ORDER_MODIFY_LIMIT_REACHED"
    ORDER_NOT_CANCELLABLE = "ORDER_NOT_CANCELLABLE"
    ORDER_BLOCKED = "ORDER_BLOCKED"
    COD_LIMIT_EXCEEDED = "COD_LIMIT_EXCEEDED"
    ORDER_BUSY = "ORDER_BUSY"
    # ---- payments 6a
    WEBHOOK_REJECTED = "WEBHOOK_REJECTED"
    PAYMENT_SIGNATURE_INVALID = "PAYMENT_SIGNATURE_INVALID"
    # ---- wallet 6b
    WALLET_LIMIT_EXCEEDED = "WALLET_LIMIT_EXCEEDED"
    WALLET_BUSY = "WALLET_BUSY"
    ADJUSTMENT_SELF_APPROVAL = "ADJUSTMENT_SELF_APPROVAL"
    ADJUSTMENT_NOT_PENDING = "ADJUSTMENT_NOT_PENDING"
    # ---- kitchen 7a
    KOT_ASSIGNED_TO_OTHER = "KOT_ASSIGNED_TO_OTHER"
    CHEF_PROFILE_REQUIRED = "CHEF_PROFILE_REQUIRED"
    CHEF_NOT_ON_SHIFT = "CHEF_NOT_ON_SHIFT"
    COMMAND_NOT_UNDOABLE = "COMMAND_NOT_UNDOABLE"
    STATION_AT_CAPACITY = "STATION_AT_CAPACITY"  # 7b
    # ---- delivery 9a
    RIDER_PROFILE_REQUIRED = "RIDER_PROFILE_REQUIRED"
    RIDER_KYC_NOT_VERIFIED = "RIDER_KYC_NOT_VERIFIED"
    RIDER_NOT_ON_DUTY = "RIDER_NOT_ON_DUTY"
    RIDER_ALREADY_ON_DUTY = "RIDER_ALREADY_ON_DUTY"
    RIDER_HAS_DELIVERIES = "RIDER_HAS_DELIVERIES"
    RIDER_AT_CAPACITY = "RIDER_AT_CAPACITY"
    OFFER_NOT_PENDING = "OFFER_NOT_PENDING"
    INVALID_DELIVERY_TRANSITION = "INVALID_DELIVERY_TRANSITION"
    ORDER_NOT_READY = "ORDER_NOT_READY"
    DELIVERY_OTP_INVALID = "DELIVERY_OTP_INVALID"
    DELIVERY_OTP_LOCKED = "DELIVERY_OTP_LOCKED"
    DELIVERY_PHOTO_WINDOW_CLOSED = "DELIVERY_PHOTO_WINDOW_CLOSED"  # 9c-3
    DELIVERY_PHOTO_EXISTS = "DELIVERY_PHOTO_EXISTS"  # 9c-3
    NOTIFICATION_NO_DESTINATION = "NOTIFICATION_NO_DESTINATION"  # 10a-1
    DELIVERY_IN_PROGRESS = "DELIVERY_IN_PROGRESS"
    # ---- POS 7c
    POS_SHIFT_REQUIRED = "POS_SHIFT_REQUIRED"
    POS_SHIFT_ALREADY_OPEN = "POS_SHIFT_ALREADY_OPEN"
    POS_BILL_NOT_EDITABLE = "POS_BILL_NOT_EDITABLE"
    POS_DISCOUNT_LIMIT = "POS_DISCOUNT_LIMIT"
    POS_BILL_EMPTY = "POS_BILL_EMPTY"
    POS_BILL_BLOCKED = "POS_BILL_BLOCKED"
    POS_BILL_LIMIT = "POS_BILL_LIMIT"
    POS_BILL_NOT_PAYABLE = "POS_BILL_NOT_PAYABLE"  # 7c-2
    POS_OVERPAYMENT = "POS_OVERPAYMENT"
    POS_PAYMENT_PENDING = "POS_PAYMENT_PENDING"
    POS_BILL_HAS_PAYMENTS = "POS_BILL_HAS_PAYMENTS"
    POS_SHIFT_NOT_CLEAR = "POS_SHIFT_NOT_CLEAR"
    POS_VARIANCE_REASON_REQUIRED = "POS_VARIANCE_REASON_REQUIRED"
    INVOICE_NOT_ISSUED = "INVOICE_NOT_ISSUED"
    INVOICE_SERIES_LOCKED = "INVOICE_SERIES_LOCKED"
    # ---- inventory 8a
    STOCK_BELOW_RESERVED = "STOCK_BELOW_RESERVED"
    RECIPE_INVALID = "RECIPE_INVALID"
    # ---- purchasing 8b-1
    PURCHASE_ORDER_INVALID = "PURCHASE_ORDER_INVALID"
    PURCHASE_SELF_APPROVAL = "PURCHASE_SELF_APPROVAL"
    GRN_INVALID = "GRN_INVALID"
    GRN_OVER_RECEIPT = "GRN_OVER_RECEIPT"
    # ---- wastage / transfers 8b-2
    WASTAGE_INVALID = "WASTAGE_INVALID"
    TRANSFER_INVALID = "TRANSFER_INVALID"
    # ---- stock counts 8c-1
    COUNT_INVALID = "COUNT_INVALID"
    COUNT_ALREADY_OPEN = "COUNT_ALREADY_OPEN"
    COUNT_SELF_APPROVAL = "COUNT_SELF_APPROVAL"
    # ---- par level 8c-2
    PAR_BELOW_REORDER = "PAR_BELOW_REORDER"
    # 9c-1: COD cash (ADR 0043)
    RIDER_CASH_LIMIT = "RIDER_CASH_LIMIT"
    RIDER_CASH_BALANCE_CHANGED = "RIDER_CASH_BALANCE_CHANGED"
    RIDER_CASH_NOTHING_HELD = "RIDER_CASH_NOTHING_HELD"
    RIDER_CASH_SELF_DEPOSIT = "RIDER_CASH_SELF_DEPOSIT"
    RIDER_CASH_VARIANCE_REASON_REQUIRED = "RIDER_CASH_VARIANCE_REASON_REQUIRED"
    RIDER_CASH_NOT_REVERSIBLE = "RIDER_CASH_NOT_REVERSIBLE"
    RIDER_HOLDS_CASH = "RIDER_HOLDS_CASH"
    COD_AMOUNT_MISMATCH = "COD_AMOUNT_MISMATCH"
    PAYMENT_NOT_CAPTURABLE = "PAYMENT_NOT_CAPTURABLE"
    # 9c-2a: rider pay (ADR 0044)
    RIDER_REVIEW_SELF = "RIDER_REVIEW_SELF"
    RIDER_VARIANCE_NOT_OPEN = "RIDER_VARIANCE_NOT_OPEN"
    RIDER_VARIANCE_CHANGED = "RIDER_VARIANCE_CHANGED"
    RIDER_DEDUCTION_CAP = "RIDER_DEDUCTION_CAP"
    RIDER_ADJUSTMENT_INSUFFICIENT = "RIDER_ADJUSTMENT_INSUFFICIENT"
    RIDER_ADJUSTMENT_USE_REVERSAL = "RIDER_ADJUSTMENT_USE_REVERSAL"
    RIDER_RATE_CARD_CONFLICT = "RIDER_RATE_CARD_CONFLICT"
    RIDER_ADJUSTMENT_EXPIRED = "RIDER_ADJUSTMENT_EXPIRED"
    RIDER_ADJUSTMENT_LARGE = "RIDER_ADJUSTMENT_LARGE"
    # 9c-2b-1: rider payouts (ADR 0045)
    RIDER_PAYOUT_DRAFT_EXISTS = "RIDER_PAYOUT_DRAFT_EXISTS"
    RIDER_PAYOUT_NOTHING_TO_PAY = "RIDER_PAYOUT_NOTHING_TO_PAY"
    RIDER_PAYOUT_NOT_DRAFT = "RIDER_PAYOUT_NOT_DRAFT"
    RIDER_PAYOUT_EXPIRED = "RIDER_PAYOUT_EXPIRED"
    RIDER_PAYOUT_SELF_APPROVAL = "RIDER_PAYOUT_SELF_APPROVAL"
    RIDER_PAYOUT_LARGE = "RIDER_PAYOUT_LARGE"
    RIDER_PAYOUT_BANK_UNAVAILABLE = "RIDER_PAYOUT_BANK_UNAVAILABLE"
    RIDER_PAYOUT_ACCOUNT_REJECTED = "RIDER_PAYOUT_ACCOUNT_REJECTED"


@dataclass(frozen=True, slots=True)
class ErrorSpec:
    """HTTP status + safe default message for an error code. Messages never include internals."""

    http_status: int
    message: str


E = ErrorCode
ERROR_SPECS: MappingProxyType[ErrorCode, ErrorSpec] = MappingProxyType(
    {
        E.BAD_REQUEST: ErrorSpec(400, "The request could not be processed."),
        E.VALIDATION_ERROR: ErrorSpec(422, "One or more fields are invalid."),
        E.UNAUTHORIZED: ErrorSpec(401, "Authentication is required."),
        E.FORBIDDEN: ErrorSpec(403, "You do not have permission to perform this action."),
        E.NOT_FOUND: ErrorSpec(404, "The requested resource was not found."),
        E.METHOD_NOT_ALLOWED: ErrorSpec(405, "Method not allowed on this resource."),
        E.CONFLICT: ErrorSpec(409, "The request conflicts with the current state of the resource."),
        E.PAYLOAD_TOO_LARGE: ErrorSpec(413, "Request body is too large."),
        E.RATE_LIMITED: ErrorSpec(429, "Too many requests. Please retry later."),
        E.HOST_NOT_ALLOWED: ErrorSpec(400, "Invalid host header."),
        E.INTERNAL_ERROR: ErrorSpec(500, "An unexpected error occurred."),
        E.SERVICE_UNAVAILABLE: ErrorSpec(503, "Service temporarily unavailable."),
        E.RESOURCE_LOCKED: ErrorSpec(409, "Resource is locked by another operation. Please retry."),
        E.STALE_VERSION: ErrorSpec(409, "The resource was modified by someone else. Reload and retry."),
        E.IDEMPOTENCY_KEY_REUSED: ErrorSpec(409, "Idempotency-Key was already used with a different request."),
        E.IDEMPOTENCY_IN_PROGRESS: ErrorSpec(409, "A request with this Idempotency-Key is still being processed."),
        E.INVALID_CREDENTIALS: ErrorSpec(401, "Invalid credentials."),
        E.ACCOUNT_LOCKED: ErrorSpec(423, "Account temporarily locked after repeated failures."),
        E.TOKEN_EXPIRED: ErrorSpec(401, "Token has expired."),
        E.TOKEN_INVALID: ErrorSpec(401, "Token is invalid."),
        E.TOKEN_REVOKED: ErrorSpec(401, "Token has been revoked."),
        E.REFRESH_TOKEN_REUSED: ErrorSpec(401, "Session revoked. Please sign in again."),
        E.WRONG_AUDIENCE: ErrorSpec(401, "Token is not valid for this API."),
        E.OTP_INVALID: ErrorSpec(400, "The code is incorrect."),
        E.OTP_EXPIRED: ErrorSpec(400, "The code has expired."),
        E.OTP_ATTEMPTS_EXCEEDED: ErrorSpec(429, "Too many incorrect attempts. Request a new code."),
        E.PERMISSION_DENIED: ErrorSpec(403, "Missing required permission."),
        E.REFRESH_TOKEN_ROTATED: ErrorSpec(
            409, "This refresh token was just rotated by a concurrent request. Retry with the newest token."
        ),
        E.ACCOUNT_DISABLED: ErrorSpec(403, "This account is disabled."),
        E.ACCOUNT_NOT_VERIFIED: ErrorSpec(403, "Verify your phone number to activate this account."),
        E.PRIVILEGE_ESCALATION: ErrorSpec(403, "You can only grant permissions you hold yourself."),
        E.LAST_SUPER_ADMIN: ErrorSpec(409, "The last active SUPER_ADMIN cannot be removed or deactivated."),
        E.ROLE_NOT_EDITABLE: ErrorSpec(409, "This role cannot be changed through the API."),
        E.ROLE_IN_USE: ErrorSpec(409, "The role is still assigned to users."),
        E.SELF_MODIFICATION: ErrorSpec(403, "You cannot change your own roles, overrides or permissions."),
        E.INVITE_INVALID: ErrorSpec(400, "This invitation link is invalid, already used or expired."),
        E.INVITE_PENDING: ErrorSpec(403, "Accept your invitation (link in your email) to activate this account."),
        E.INVALID_GEOMETRY: ErrorSpec(422, "The polygon is not a valid, closed, non-self-intersecting shape."),
        E.CATEGORY_CYCLE: ErrorSpec(409, "A category cannot be moved under itself or one of its descendants."),
        E.CATEGORY_TOO_DEEP: ErrorSpec(422, "The category tree would exceed the maximum depth."),
        E.CATEGORY_NOT_EMPTY: ErrorSpec(409, "The category still has subcategories or products."),
        E.PRODUCT_NOT_PUBLISHABLE: ErrorSpec(422, "The product is not ready to publish."),
        E.STORAGE_UNAVAILABLE: ErrorSpec(503, "File storage is temporarily unavailable. Please retry."),
        E.UPLOAD_NOT_ALLOWED: ErrorSpec(422, "This file type, size or category is not allowed here."),
        E.UPLOAD_STATE_CONFLICT: ErrorSpec(409, "The upload is not in a state that allows this action."),
        E.UPLOAD_NOT_READY: ErrorSpec(409, "The file is still being processed (or failed processing); retry later."),
        E.COUPON_CODE_TAKEN: ErrorSpec(409, "A coupon with this code already exists."),
        E.COUPON_BUSY: ErrorSpec(503, "This coupon is in high demand right now. Please retry in a moment."),
        E.COUPON_REDEMPTION_STATE: ErrorSpec(409, "The coupon reservation is not in a state that allows this."),
        E.COUPON_VALIDATION_LOCKED: ErrorSpec(429, "Too many unsuccessful coupon attempts. Try again later."),
        E.FLAG_UNKNOWN: ErrorSpec(404, "No such feature flag in the registry."),
        E.FLAG_NOT_CONFIGURED: ErrorSpec(404, "The flag has no stored state yet; create it first."),
        E.FLAG_EXISTS: ErrorSpec(409, "The flag already has stored state."),
        E.FLAG_ALREADY_KILLED: ErrorSpec(409, "The flag's kill switch is already on."),
        E.FLAG_NOT_KILLED: ErrorSpec(409, "The flag's kill switch is not on."),
        E.FLAG_NOTHING_TO_REVERT: ErrorSpec(409, "There is no earlier version of this flag to revert to."),
        E.UPLOAD_INCOMPLETE: ErrorSpec(422, "Not every part of the file was uploaded correctly."),
        E.UPLOAD_REJECTED: ErrorSpec(422, "The uploaded file was rejected."),
        E.RANGE_NOT_SATISFIABLE: ErrorSpec(416, "The requested byte range is not satisfiable."),
        E.OUTLET_CLOSED: ErrorSpec(409, "The outlet is closed right now."),
        E.ADDRESS_NOT_SERVICEABLE: ErrorSpec(422, "We do not deliver to this address yet."),
        E.PRODUCT_UNAVAILABLE: ErrorSpec(409, "This item is currently unavailable."),
        E.CART_EMPTY: ErrorSpec(422, "Your cart is empty."),
        E.OUTLET_MISMATCH: ErrorSpec(
            409, "Your cart has items from another outlet. Send replace_cart=true to start a new cart."
        ),
        E.LOGIN_REQUIRED: ErrorSpec(401, "Please log in to use coupons."),
        E.CART_LIMIT_REACHED: ErrorSpec(422, "Your cart has reached the maximum number of different items."),
        E.ADDRESS_LIMIT_REACHED: ErrorSpec(409, "You have reached the maximum number of saved addresses."),
        E.REAUTH_REQUIRED: ErrorSpec(401, "Please confirm your password or a fresh code to continue."),
        E.ACCOUNT_DELETION_BLOCKED: ErrorSpec(
            409, "The account cannot be deleted while it has open orders or a wallet balance."
        ),
        E.OUT_OF_STOCK: ErrorSpec(409, "One or more items are out of stock."),
        E.PRICE_CHANGED: ErrorSpec(409, "Prices changed since you last viewed the cart. Please review."),
        E.COUPON_INVALID: ErrorSpec(422, "This coupon cannot be applied."),
        E.COUPON_EXPIRED: ErrorSpec(422, "This coupon has expired."),
        E.COUPON_LIMIT_REACHED: ErrorSpec(409, "This coupon has reached its usage limit."),
        E.CHECKOUT_IN_PROGRESS: ErrorSpec(409, "A checkout is already in progress for this cart."),
        E.ORDER_NOT_MODIFIABLE: ErrorSpec(409, "Orders can only be modified while PENDING."),
        E.INVALID_STATE_TRANSITION: ErrorSpec(409, "This status change is not allowed."),
        E.PAYMENT_FAILED: ErrorSpec(402, "Payment failed."),
        E.PAYMENT_GATEWAY_UNAVAILABLE: ErrorSpec(503, "Payment provider unavailable. Please retry shortly."),
        E.INSUFFICIENT_WALLET_BALANCE: ErrorSpec(409, "Insufficient wallet balance."),
        E.REFUND_NOT_ALLOWED: ErrorSpec(409, "This order is not eligible for a refund."),
        E.WEBHOOK_SIGNATURE_INVALID: ErrorSpec(401, "Invalid webhook signature."),
        E.UPLOAD_TYPE_NOT_ALLOWED: ErrorSpec(422, "File type not allowed for this category."),
        E.UPLOAD_TOO_LARGE: ErrorSpec(413, "File exceeds the size limit for this category."),
        E.UPLOAD_CHECKSUM_MISMATCH: ErrorSpec(422, "Uploaded file does not match its checksum."),
        E.UPLOAD_QUOTA_EXCEEDED: ErrorSpec(429, "Upload quota exceeded."),
        E.FEEDBACK_NOT_ALLOWED: ErrorSpec(409, "Feedback is allowed only after the order is DELIVERED."),
        E.CHECKOUT_BLOCKED: ErrorSpec(422, "The cart cannot be checked out yet. See the listed issues."),
        E.PAYMENT_METHOD_UNAVAILABLE: ErrorSpec(422, "This payment method is not available for this order."),
        E.CART_CHANGED: ErrorSpec(409, "The cart changed during checkout. Please review it and try again."),
        E.CHECKOUT_FAILED: ErrorSpec(409, "The checkout could not be completed. Nothing was charged."),
        E.PAYMENT_TIMED_OUT: ErrorSpec(409, "The payment was not completed in time. Nothing was charged."),
        E.ORDER_TOTAL_INCREASE: ErrorSpec(
            409,
            "This change would cost more than you already paid. Paid orders can only stay the same or get cheaper: "
            "cancel this order and place a new one instead.",
        ),
        E.COUPON_NO_LONGER_APPLIES: ErrorSpec(
            409,
            "Your coupon does not apply to the changed order. Review both prices and resend with drop_coupon=true.",
        ),
        E.ORDER_MODIFY_WINDOW_CLOSED: ErrorSpec(
            409, "The time to change this order has passed. You can still cancel it."
        ),
        E.ORDER_MODIFY_LIMIT_REACHED: ErrorSpec(409, "This order has been changed the maximum number of times."),
        E.ORDER_NOT_CANCELLABLE: ErrorSpec(409, "Orders can only be cancelled while PENDING."),
        E.ORDER_BLOCKED: ErrorSpec(422, "The changed order cannot be placed. See the listed issues."),
        E.COD_LIMIT_EXCEEDED: ErrorSpec(422, "This amount is above the cash-on-delivery limit."),
        E.ORDER_BUSY: ErrorSpec(503, "This order is being updated. Please retry shortly."),
        E.WEBHOOK_REJECTED: ErrorSpec(400, "Webhook refused (too old, malformed or missing its event id)."),
        E.PAYMENT_SIGNATURE_INVALID: ErrorSpec(400, "The payment confirmation could not be verified."),
        E.WALLET_LIMIT_EXCEEDED: ErrorSpec(422, "This would take the wallet above its limit."),
        E.WALLET_BUSY: ErrorSpec(503, "The wallet is being updated. Please retry shortly."),
        E.ADJUSTMENT_SELF_APPROVAL: ErrorSpec(
            403, "An adjustment must be approved by someone other than its requester."
        ),
        E.ADJUSTMENT_NOT_PENDING: ErrorSpec(409, "This adjustment has already been decided."),
        E.KOT_ASSIGNED_TO_OTHER: ErrorSpec(409, "This ticket is assigned to another chef."),
        E.CHEF_PROFILE_REQUIRED: ErrorSpec(403, "You need a chef profile at this outlet for this action."),
        E.CHEF_NOT_ON_SHIFT: ErrorSpec(409, "The chef is not on shift."),
        E.COMMAND_NOT_UNDOABLE: ErrorSpec(409, "This command can no longer be undone."),
        E.STATION_AT_CAPACITY: ErrorSpec(409, "This station is cooking as many tickets as it can. Finish one first."),
        E.RIDER_PROFILE_REQUIRED: ErrorSpec(403, "You need a rider profile for this action."),
        E.RIDER_KYC_NOT_VERIFIED: ErrorSpec(409, "The rider's documents are not verified yet."),
        E.RIDER_NOT_ON_DUTY: ErrorSpec(409, "The rider is not on duty."),
        E.RIDER_ALREADY_ON_DUTY: ErrorSpec(409, "You are already on duty."),
        E.RIDER_HAS_DELIVERIES: ErrorSpec(409, "Finish or hand over your deliveries first."),
        E.RIDER_AT_CAPACITY: ErrorSpec(409, "The rider is carrying as many deliveries as allowed."),
        E.OFFER_NOT_PENDING: ErrorSpec(409, "This offer is no longer open."),
        E.INVALID_DELIVERY_TRANSITION: ErrorSpec(409, "The delivery cannot do that in its current state."),
        E.ORDER_NOT_READY: ErrorSpec(409, "The order is not ready for pickup yet."),
        E.DELIVERY_OTP_INVALID: ErrorSpec(422, "That delivery code is not right."),
        E.DELIVERY_OTP_LOCKED: ErrorSpec(409, "Too many wrong codes. Ask the dispatcher to confirm the handover."),
        E.DELIVERY_PHOTO_WINDOW_CLOSED: ErrorSpec(
            409, "A photo can be added from pickup until shortly after the delivery ends; that time has passed."
        ),
        E.DELIVERY_PHOTO_EXISTS: ErrorSpec(409, "This delivery already has a photo."),
        E.NOTIFICATION_NO_DESTINATION: ErrorSpec(
            422, "Your account has no destination for this channel (add a phone or email first)."
        ),
        E.DELIVERY_IN_PROGRESS: ErrorSpec(409, "A rider is delivering this order; only the rider can finish it."),
        E.POS_SHIFT_REQUIRED: ErrorSpec(409, "Open your shift at this outlet first."),
        E.POS_SHIFT_ALREADY_OPEN: ErrorSpec(409, "You already have an open shift at this outlet."),
        E.POS_BILL_NOT_EDITABLE: ErrorSpec(409, "This bill can no longer be changed."),
        E.POS_DISCOUNT_LIMIT: ErrorSpec(403, "This discount is above what you may give."),
        E.POS_BILL_EMPTY: ErrorSpec(422, "The bill has no items."),
        E.POS_BILL_BLOCKED: ErrorSpec(422, "The bill cannot be sent yet. See the listed issues."),
        E.POS_BILL_LIMIT: ErrorSpec(422, "Too many lines or too large a quantity on this bill."),
        E.POS_BILL_NOT_PAYABLE: ErrorSpec(409, "This bill cannot take a payment now (send it first; not paid yet)."),
        E.POS_OVERPAYMENT: ErrorSpec(422, "That is more than the bill still owes."),
        E.POS_PAYMENT_PENDING: ErrorSpec(409, "A UPI payment is still pending on this bill. Check or cancel it first."),
        E.POS_BILL_HAS_PAYMENTS: ErrorSpec(409, "This bill has payments; it can no longer be voided."),
        E.POS_SHIFT_NOT_CLEAR: ErrorSpec(409, "The shift still has open or unpaid bills, or a pending payment."),
        E.POS_VARIANCE_REASON_REQUIRED: ErrorSpec(
            422, "The counted cash differs from the expected cash: give a reason."
        ),
        E.INVOICE_NOT_ISSUED: ErrorSpec(404, "No invoice has been issued for this order yet."),
        E.INVOICE_SERIES_LOCKED: ErrorSpec(409, "The invoice series cannot change once the outlet has invoices."),
        E.STOCK_BELOW_RESERVED: ErrorSpec(409, "That would leave less stock than open orders have reserved."),
        E.RECIPE_INVALID: ErrorSpec(422, "The recipe is not valid (unknown or inactive ingredient, duplicate line)."),
        E.PURCHASE_ORDER_INVALID: ErrorSpec(
            422, "The purchase order is not valid (inactive supplier or ingredient, duplicate or missing lines)."
        ),
        E.PURCHASE_SELF_APPROVAL: ErrorSpec(
            403, "A purchase order must be approved or rejected by someone other than who raised it."
        ),
        E.GRN_INVALID: ErrorSpec(422, "The goods receipt is not valid (unknown line, missing or past expiry date)."),
        E.GRN_OVER_RECEIPT: ErrorSpec(409, "That is more than the purchase order still has outstanding."),
        E.WASTAGE_INVALID: ErrorSpec(422, "The wastage is not valid (unknown batch, or more than the batch holds)."),
        E.TRANSFER_INVALID: ErrorSpec(
            422, "The transfer is not valid (same or unknown outlet, inactive or repeated ingredient, bad quantity)."
        ),
        E.COUNT_INVALID: ErrorSpec(
            422, "The stock count is not valid (an item not on the count, a line not counted yet, bad quantity)."
        ),
        E.COUNT_ALREADY_OPEN: ErrorSpec(409, "This outlet already has a stock count open or waiting for review."),
        E.COUNT_SELF_APPROVAL: ErrorSpec(
            403, "A count with this large a difference must be posted by someone who did not open, count or submit it."
        ),
        E.PAR_BELOW_REORDER: ErrorSpec(422, "The par level must be at least the reorder level (or empty: not set)."),
        E.RIDER_CASH_LIMIT: ErrorSpec(
            409, "This rider is carrying as much cash-on-delivery as allowed; hand cash in at the outlet first."
        ),
        E.RIDER_CASH_BALANCE_CHANGED: ErrorSpec(
            409, "The rider's cash balance changed since you looked (a delivery finished meanwhile). Check it again."
        ),
        E.RIDER_CASH_NOTHING_HELD: ErrorSpec(409, "This rider is not holding any cash."),
        E.RIDER_CASH_SELF_DEPOSIT: ErrorSpec(403, "You cannot take your own cash deposit; another cashier must."),
        E.RIDER_CASH_VARIANCE_REASON_REQUIRED: ErrorSpec(
            422, "The counted cash differs from the rider's balance: choose a reason."
        ),
        E.RIDER_CASH_NOT_REVERSIBLE: ErrorSpec(
            409, "This entry cannot be reversed here (already reversed, not a deposit, or its shift is closed)."
        ),
        E.RIDER_HOLDS_CASH: ErrorSpec(
            409, "This person still holds cash-on-delivery or owes a shortfall; settle it first (or override)."
        ),
        E.COD_AMOUNT_MISMATCH: ErrorSpec(409, "The cash to collect does not match what the order still owes."),
        E.PAYMENT_NOT_CAPTURABLE: ErrorSpec(409, "This order's payment cannot be marked as collected."),
        E.RIDER_REVIEW_SELF: ErrorSpec(
            403, "You counted this cash (or it is yours): another person must decide on it."
        ),
        E.RIDER_VARIANCE_NOT_OPEN: ErrorSpec(
            409, "This variance is not open for a decision (already resolved, reversed, or not a variance)."
        ),
        E.RIDER_VARIANCE_CHANGED: ErrorSpec(
            409, "The open amount of this shortfall changed since you looked. Check it again."
        ),
        E.RIDER_DEDUCTION_CAP: ErrorSpec(
            409, "That is more than can be deducted from this rider's earnings now; deduct less or waive the rest."
        ),
        E.RIDER_ADJUSTMENT_INSUFFICIENT: ErrorSpec(409, "This adjustment would take the rider's balance below zero."),
        E.RIDER_ADJUSTMENT_USE_REVERSAL: ErrorSpec(
            409, "That entry's POS shift is still open: reverse the deposit instead of adjusting it."
        ),
        E.RIDER_RATE_CARD_CONFLICT: ErrorSpec(409, "A rate card already starts at that instant for this outlet."),
        E.RIDER_ADJUSTMENT_EXPIRED: ErrorSpec(409, "This adjustment expired undecided. Request it again if needed."),
        E.RIDER_ADJUSTMENT_LARGE: ErrorSpec(
            403, "This adjustment is above the large-amount threshold: head office must approve it."
        ),
        E.RIDER_PAYOUT_DRAFT_EXISTS: ErrorSpec(
            409, "This outlet already has a payout draft waiting: approve or cancel it first."
        ),
        E.RIDER_PAYOUT_NOTHING_TO_PAY: ErrorSpec(
            409, "No rider of this outlet can be paid now (balance below the minimum, or no usable payout account)."
        ),
        E.RIDER_PAYOUT_NOT_DRAFT: ErrorSpec(409, "This payout batch has already been decided."),
        E.RIDER_PAYOUT_EXPIRED: ErrorSpec(409, "This payout draft expired; its money went back to the riders."),
        E.RIDER_PAYOUT_SELF_APPROVAL: ErrorSpec(403, "You drafted this payout: another person must approve it."),
        E.RIDER_PAYOUT_LARGE: ErrorSpec(
            403, "This payout batch is above the large-amount threshold: head office must approve it."
        ),
        E.RIDER_PAYOUT_BANK_UNAVAILABLE: ErrorSpec(
            503, "The payout bank is not reachable right now. Nothing was saved: please enter the account again later."
        ),
        E.RIDER_PAYOUT_ACCOUNT_REJECTED: ErrorSpec(
            422, "The bank did not accept this account. Check the IFSC and the account number with the rider."
        ),
    }
)

# Maps raw HTTP statuses (e.g. Starlette's HTTPException) to a code when no explicit code was given.
# Only generic codes participate, so e.g. 409 maps to CONFLICT, never to a module-specific code.
_GENERIC_CODES = (
    E.BAD_REQUEST,
    E.UNAUTHORIZED,
    E.FORBIDDEN,
    E.NOT_FOUND,
    E.METHOD_NOT_ALLOWED,
    E.CONFLICT,
    E.PAYLOAD_TOO_LARGE,
    E.VALIDATION_ERROR,
    E.RATE_LIMITED,
    E.INTERNAL_ERROR,
    E.SERVICE_UNAVAILABLE,
)
STATUS_TO_CODE: MappingProxyType[int, ErrorCode] = MappingProxyType(
    {ERROR_SPECS[code].http_status: code for code in _GENERIC_CODES}
)
