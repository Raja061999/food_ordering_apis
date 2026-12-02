"""
PURPOSE:    Wallet ledger vocabulary (6b, ADR 0028): account kinds and the system accounts, ledger entry kinds,
            top-up and adjustment statuses, refund destinations, payment intent purposes.
LAYER:      common / static_data
DEPENDS ON: stdlib only
USED BY:    modules.wallet (ledger, service, top-ups, adjustments, reconciliation), checkout (wallet step), refunds

RULES (double entry):
  - every ledger entry has >= 2 lines whose signed amounts sum to 0 (a deferred constraint trigger enforces it);
  - a CUSTOMER account's balance is stored (updated under its row lock) and can never go below 0 (CHECK);
  - SYSTEM accounts are never locked and store no balance: theirs is the sum of their lines (reconciliation), so no
    single hot row serializes every wallet payment.
SIGN: a positive line on a customer account = money the customer holds goes UP.
"""

from __future__ import annotations

from enum import StrEnum


class AccountKind(StrEnum):
    CUSTOMER = "CUSTOMER"
    SYSTEM = "SYSTEM"


class SystemAccount(StrEnum):
    """The other side of every customer movement (one row each, seeded by migration 0025)."""

    GATEWAY_CLEARING = "GATEWAY_CLEARING"  # top-ups paid through the payment gateway
    SALES = "SALES"  # orders paid from the wallet (and their reversals)
    REFUNDS = "REFUNDS"  # refunds credited to a wallet
    ADJUSTMENTS = "ADJUSTMENTS"  # approved staff credits / debits


class EntryKind(StrEnum):
    TOPUP = "TOPUP"  # customer +, gateway clearing -
    ORDER_PAYMENT = "ORDER_PAYMENT"  # customer -, sales +  (checkout's wallet step)
    ORDER_PAYMENT_REVERSAL = "ORDER_PAYMENT_REVERSAL"  # customer +, sales -  (the checkout was compensated)
    REFUND = "REFUND"  # customer +, refunds -
    ADJUSTMENT = "ADJUSTMENT"  # customer +/-, adjustments -/+  (maker-checker approved)


ENTRY_SYSTEM_ACCOUNT: dict[EntryKind, SystemAccount] = {
    EntryKind.TOPUP: SystemAccount.GATEWAY_CLEARING,
    EntryKind.ORDER_PAYMENT: SystemAccount.SALES,
    EntryKind.ORDER_PAYMENT_REVERSAL: SystemAccount.SALES,
    EntryKind.REFUND: SystemAccount.REFUNDS,
    EntryKind.ADJUSTMENT: SystemAccount.ADJUSTMENTS,
}


class TopupStatus(StrEnum):
    PENDING = "PENDING"  # an intent exists, waiting for the gateway's outcome
    CREDITED = "CREDITED"  # captured and credited (one TOPUP entry)
    FAILED = "FAILED"  # declined
    EXPIRED = "EXPIRED"  # nothing paid by its deadline (the provider was asked first)


class AdjustmentStatus(StrEnum):
    REQUESTED = "REQUESTED"
    APPROVED = "APPROVED"  # applied: one ADJUSTMENT entry
    REJECTED = "REJECTED"


class RefundDestination(StrEnum):
    GATEWAY = "GATEWAY"  # back to the card / UPI that paid (the payment provider)
    WALLET = "WALLET"  # credited to the customer's wallet (instant)


class IntentPurpose(StrEnum):
    """What a payment intent pays for (6b): a checkout, or a wallet top-up."""

    CHECKOUT = "CHECKOUT"
    TOPUP = "TOPUP"
