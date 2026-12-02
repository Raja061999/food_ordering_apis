"""
PURPOSE:    Built-in staff roles and their default permission sets, seeded into the DB (editable afterwards).
LAYER:      common / static_data
DEPENDS ON: static_data.permissions_catalogue
USED BY:    seeds (Phase 2), RBAC (Phase 2), tests asserting least privilege

RULE: least privilege. Sensitive actions are split into request/approve pairs held by different roles
      (refunds, wallet adjustments, purchase orders) so no single role can move money alone (except SUPER_ADMIN).
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType

from app.common.static_data.permissions_catalogue import (
    ALL_PERMISSIONS,
    EXPLICIT_ONLY,
    Permission,
    by_module,
    read_only,
)

P = Permission


class Role(StrEnum):
    """Admin-surface roles (SPEC Part 5). Customers have no role; they use the customer surface."""

    SUPER_ADMIN = "SUPER_ADMIN"
    ADMIN = "ADMIN"
    OUTLET_MANAGER = "OUTLET_MANAGER"
    CASHIER = "CASHIER"
    CHEF = "CHEF"
    KITCHEN_MANAGER = "KITCHEN_MANAGER"
    RIDER = "RIDER"
    DELIVERY_MANAGER = "DELIVERY_MANAGER"
    SUPPORT_AGENT = "SUPPORT_AGENT"
    INVENTORY_MANAGER = "INVENTORY_MANAGER"
    ACCOUNTANT = "ACCOUNTANT"


@dataclass(frozen=True, slots=True)
class RoleSpec:
    """Default grant for a role. `outlet_scoped` roles act only on outlets they are assigned to."""

    permissions: frozenset[Permission]
    outlet_scoped: bool
    description: str


_KITCHEN = by_module("kot", "kitchen") | {P.CHEF_READ, P.ORDER_READ, P.ORDER_UPDATE_STATUS}
_POS = by_module("pos") - {P.POS_VOID, P.POS_SHIFT_MANAGE}

DEFAULT_ROLES: MappingProxyType[Role, RoleSpec] = MappingProxyType(
    {
        Role.SUPER_ADMIN: RoleSpec(
            ALL_PERMISSIONS, False, "Platform owner: implicit ALL permissions (bypass). Assigned by the seed only."
        ),
        Role.ADMIN: RoleSpec(
            (ALL_PERMISSIONS - {P.DEBUG_READ, P.ROLE_MANAGE} - EXPLICIT_ONLY)
            # Flags: may READ and KILL (emergency, one-directional); raising a rollout, editing rules or clearing a
            # kill switch needs feature_flag:update (SUPER_ADMIN or an explicit grant). No other role gets any.
            | {P.FEATURE_FLAG_READ, P.FEATURE_FLAG_KILL},
            False,
            "Business admin across all outlets; cannot edit roles; flags: read + kill only.",
        ),
        Role.OUTLET_MANAGER: RoleSpec(
            (
                by_module("outlet", "catalog", "kot", "kitchen", "chef", "pos", "delivery", "feedback")
                | {
                    P.ADMIN_USER_READ,
                    P.ORDER_READ,
                    P.ORDER_UPDATE_STATUS,
                    P.ORDER_CANCEL,
                    P.ORDER_ASSIGN_CHEF,
                    P.ORDER_ASSIGN_RIDER,
                    P.DELIVERY_PHOTO_READ,  # 9c-3: proof of delivery (explicit-only, audited)
                    P.INVENTORY_READ,
                    P.INVENTORY_VALUATION_READ,  # 8c-2: its own outlets' stock value
                    P.PURCHASE_APPROVE,
                    P.REFUND_REQUEST,
                    P.REPORT_SALES,
                    P.REPORT_OPERATIONS,
                    P.COUPON_READ,
                    P.USER_READ,
                    P.EXPENSE_MANAGE,
                    # 9c-1: rider COD cash at their outlets (deactivation overrides stay with ADMIN)
                    P.RIDER_CASH_READ,
                    P.RIDER_CASH_DEPOSIT,
                    P.RIDER_CASH_REVERSE,
                    P.DISPATCH_OVERRIDE_CASH_LIMIT,
                    # 9c-2a: rider pay at their outlets (an adjustment still needs a second person)
                    P.RIDER_CASH_REVIEW,
                    P.RIDER_PAY_READ,
                    P.RIDER_PAY_MANAGE,
                    P.RIDER_PAY_ADJUST_REQUEST,
                    P.RIDER_PAY_ADJUST_APPROVE,
                    # 9c-2b-1: payouts at their outlets (a draft still needs a second person; large: head office)
                    P.RIDER_PAY_PAYOUT_ACCOUNT,
                    P.RIDER_PAY_PAYOUT_DRAFT,
                    P.RIDER_PAY_PAYOUT_APPROVE,
                }
            )
            - {P.CATALOG_BULK_IMPORT, P.OUTLET_CREATE},
            True,
            "Runs one or more outlets end to end.",
        ),
        Role.CASHIER: RoleSpec(
            _POS
            | {P.ORDER_READ, P.CATALOG_READ, P.CUSTOMER_READ, P.COUPON_READ, P.KOT_READ, P.KOT_REPRINT}
            | {P.RIDER_CASH_READ, P.RIDER_CASH_DEPOSIT},  # 9c-1: riders hand COD cash in at the counter
            True,
            "POS billing; discounts within limits; no voids.",
        ),
        Role.CHEF: RoleSpec(
            frozenset({P.KOT_READ, P.KOT_UPDATE, P.ORDER_READ, P.CATALOG_READ}),
            True,
            "Picks up and progresses KOTs at their station.",
        ),
        Role.KITCHEN_MANAGER: RoleSpec(
            _KITCHEN | {P.CHEF_MANAGE, P.ORDER_ASSIGN_CHEF, P.INVENTORY_READ, P.INVENTORY_WASTAGE, P.RECIPE_MANAGE},
            True,
            "Kitchen floor: stations, chefs, KOT priority, wastage.",
        ),
        Role.RIDER: RoleSpec(frozenset({P.RIDER_SELF}), True, "Own deliveries only (accept/reject, location, proof)."),
        Role.DELIVERY_MANAGER: RoleSpec(
            (by_module("delivery", "rider") - {P.RIDER_SELF})
            | {P.ORDER_READ, P.ORDER_ASSIGN_RIDER, P.COD_SETTLE, P.RIDER_CASH_READ, P.DISPATCH_OVERRIDE_CASH_LIMIT}
            | {P.RIDER_PAY_READ, P.RIDER_PAY_ADJUST_REQUEST}  # 9c-2a: sees pay, may ask for a correction
            | {P.DELIVERY_PHOTO_READ},  # 9c-3: proof of delivery (explicit-only, audited)
            True,
            "Zones, slots, rider allocation, COD settlement.",
        ),
        Role.SUPPORT_AGENT: RoleSpec(
            by_module("ticket", "feedback")
            | {P.CUSTOMER_READ, P.ORDER_READ, P.REFUND_REQUEST, P.PAYMENT_READ, P.WALLET_READ}
            | {P.DELIVERY_PHOTO_READ},  # 9c-3: "was it delivered?" disputes (explicit-only, audited)
            False,
            "Tickets and feedback; can request (not approve) refunds.",
        ),
        Role.INVENTORY_MANAGER: RoleSpec(
            by_module("inventory", "supplier", "recipe") | {P.PURCHASE_MANAGE, P.CATALOG_READ, P.REPORT_OPERATIONS},
            True,
            "Stock, suppliers, purchase orders (approval by outlet manager).",
        ),
        Role.ACCOUNTANT: RoleSpec(
            by_module("payment", "settlement", "expense")
            | {
                P.REFUND_APPROVE,
                P.WALLET_READ,
                P.WALLET_ADJUST_APPROVE,
                P.REPORT_FINANCE,
                P.REPORT_SALES,
                P.REPORT_EXPORT,
                P.AUDIT_READ,
                P.COD_SETTLE,
                P.INVENTORY_VALUATION_READ,  # 8c-2: not a ":read", so read_only() does not sweep it in
                P.RIDER_CASH_REVIEW,  # 9c-2a: shortfall decisions and adjustment approvals (never their own)
                P.RIDER_PAY_ADJUST_APPROVE,
                P.RIDER_PAY_ADJUST_APPROVE_LARGE,  # 9c-2a: large adjustments are head office's (not outlet managers')
                P.RIDER_PAY_PAYOUT_ACCOUNT,  # 9c-2b-1: payouts (large batches: head office only)
                P.RIDER_PAY_PAYOUT_DRAFT,
                P.RIDER_PAY_PAYOUT_APPROVE,
                P.RIDER_PAY_PAYOUT_APPROVE_LARGE,
            }
            | read_only(ALL_PERMISSIONS),
            False,
            "Finance: approvals, reconciliation, settlement, GST reports.",
        ),
    }
)
