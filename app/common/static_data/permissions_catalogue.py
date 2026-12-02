"""
PURPOSE:    The complete `module:action` permission catalogue for the admin surface (SPEC Part 5).
LAYER:      common / static_data
DEPENDS ON: stdlib only
USED BY:    @require_permissions + Redis permission cache (Phase 2), default_roles, seeds, Swagger
            ("Required permission: `order:assign_rider`")

RULE: permissions are loaded from the DB (seeded from this file) and cached in Redis; they are NEVER read from the
      JWT, so revoking a role takes effect on the next request.
RULE: outlet-scoped roles get these permissions only for their outlets (scope is checked separately).
"""

from __future__ import annotations

from enum import StrEnum


class Permission(StrEnum):
    """`module:action` strings. RULE: append-only; renaming breaks stored role grants."""

    # ---- access control
    ROLE_READ = "role:read"
    ROLE_MANAGE = "role:manage"
    ROLE_ASSIGN = "role:assign"  # assign/revoke roles and set per-user overrides (Phase 2b)
    ADMIN_USER_CREATE = "admin_user:create"
    ADMIN_USER_READ = "admin_user:read"
    ADMIN_USER_UPDATE = "admin_user:update"  # activate / deactivate
    USER_READ = "user:read"
    USER_MANAGE = "user:manage"
    USER_FORCE_LOGOUT = "user:force_logout"
    # ---- customers
    CUSTOMER_READ = "customer:read"
    CUSTOMER_MANAGE = "customer:manage"
    CUSTOMER_EXPORT_PII = "customer:export_pii"
    # ---- outlets
    OUTLET_CREATE = "outlet:create"  # global only: create / delete outlets
    OUTLET_READ = "outlet:read"
    OUTLET_MANAGE = "outlet:manage"
    OUTLET_ZONE_MANAGE = "outlet:zone_manage"
    OUTLET_TIMINGS_MANAGE = "outlet:timings_manage"
    # ---- catalog
    CATALOG_READ = "catalog:read"
    CATALOG_MANAGE = "catalog:manage"
    CATALOG_PRICE_MANAGE = "catalog:price_manage"
    CATALOG_BULK_IMPORT = "catalog:bulk_import"
    CATALOG_PUBLISH = "catalog:publish"
    # ---- coupons
    COUPON_READ = "coupon:read"
    COUPON_CREATE = "coupon:create"
    COUPON_UPDATE = "coupon:update"  # edit, activate/deactivate, scopes, allowlist
    COUPON_DELETE = "coupon:delete"
    # ---- orders
    ORDER_READ = "order:read"
    ORDER_UPDATE_STATUS = "order:update_status"
    ORDER_CANCEL = "order:cancel"
    ORDER_ASSIGN_CHEF = "order:assign_chef"
    ORDER_ASSIGN_RIDER = "order:assign_rider"
    # ---- POS
    POS_OPERATE = "pos:operate"
    POS_DISCOUNT = "pos:discount"
    POS_VOID = "pos:void"
    POS_SHIFT_MANAGE = "pos:shift_manage"
    POS_Z_REPORT = "pos:z_report"
    # ---- kitchen / KOT / chef
    KOT_READ = "kot:read"
    KOT_UPDATE = "kot:update"
    KOT_REPRINT = "kot:reprint"
    KOT_VOID = "kot:void"
    KITCHEN_MANAGE = "kitchen:manage"
    CHEF_READ = "chef:read"
    CHEF_MANAGE = "chef:manage"
    # ---- inventory / procurement
    INVENTORY_READ = "inventory:read"
    INVENTORY_ADJUST = "inventory:adjust"
    INVENTORY_TRANSFER = "inventory:transfer"
    INVENTORY_WASTAGE = "inventory:wastage"
    # 8c-2: batch costs and stock value; NOT implied by inventory:read (what the kitchen sees is not what it cost)
    INVENTORY_VALUATION_READ = "inventory:valuation_read"
    SUPPLIER_MANAGE = "supplier:manage"
    PURCHASE_MANAGE = "purchase:manage"
    PURCHASE_APPROVE = "purchase:approve"
    RECIPE_MANAGE = "recipe:manage"
    # ---- delivery / riders
    DELIVERY_READ = "delivery:read"
    DELIVERY_MANAGE = "delivery:manage"
    # 9c-3: see a rider's handover / doorstep photo (EXPLICIT_ONLY: a picture of a customer's door is not "just
    # another read"; every view audited)
    DELIVERY_PHOTO_READ = "delivery:photo_read"
    RIDER_MANAGE = "rider:manage"
    RIDER_KYC_REVIEW = "rider:kyc_review"
    RIDER_SELF = "rider:self"  # rider endpoints: own deliveries, accept/reject, location pings
    COD_SETTLE = "cod:settle"
    # 9c-1 (ADR 0043): COD cash. cod:settle above predates it and is not checked by any route.
    RIDER_CASH_READ = "rider_cash:read"  # an outlet's riders holding cash, a rider's entries and shifts
    RIDER_CASH_DEPOSIT = "rider_cash:deposit"  # take a rider's cash into your open POS drawer
    RIDER_CASH_REVERSE = "rider_cash:reverse"  # reverse a deposit while its POS shift is still open
    RIDER_CASH_OVERRIDE = "rider_cash:override"  # deactivate a staff account whose rider holds cash / a shortfall
    DISPATCH_OVERRIDE_CASH_LIMIT = "dispatch:override_cash_limit"  # assign a COD delivery past the cash limit
    # 9c-2a (ADR 0044): rider pay
    RIDER_CASH_REVIEW = "rider_cash:review"  # resolve a deposit variance (DEDUCT / WAIVE / CONFIRM); never your own
    RIDER_PAY_READ = "rider_pay:read"  # riders' earnings, rate cards, the review queue, pending adjustments
    RIDER_PAY_MANAGE = "rider_pay:manage"  # publish an outlet's rate card
    RIDER_PAY_ADJUST_REQUEST = "rider_pay:adjust_request"  # request a cash / earnings correction
    RIDER_PAY_ADJUST_APPROVE = "rider_pay:adjust_approve"  # decide someone else's request
    RIDER_PAY_ADJUST_APPROVE_LARGE = "rider_pay:adjust_approve_large"  # ... above RIDER_ADJUSTMENT_LARGE_PAISE too
    RIDER_PAY_PAYOUT_ACCOUNT = "rider_pay:payout_account"  # 9c-2b-1: set a rider's payout account (never your own)
    RIDER_PAY_PAYOUT_DRAFT = "rider_pay:payout_draft"  # draft / cancel an outlet's payout batch
    RIDER_PAY_PAYOUT_APPROVE = "rider_pay:payout_approve"  # approve someone else's payout draft
    RIDER_PAY_PAYOUT_APPROVE_LARGE = "rider_pay:payout_approve_large"  # ... above RIDER_PAYOUT_LARGE_BATCH_PAISE too
    # ---- money
    PAYMENT_READ = "payment:read"
    PAYMENT_VERIFY = "payment:verify"
    REFUND_REQUEST = "refund:request"
    REFUND_APPROVE = "refund:approve"
    WALLET_READ = "wallet:read"
    WALLET_ADJUST_REQUEST = "wallet:adjust_request"
    WALLET_ADJUST_APPROVE = "wallet:adjust_approve"
    SETTLEMENT_MANAGE = "settlement:manage"
    EXPENSE_MANAGE = "expense:manage"
    # ---- support / engagement
    FEEDBACK_READ = "feedback:read"
    FEEDBACK_MANAGE = "feedback:manage"
    TICKET_READ = "ticket:read"
    TICKET_MANAGE = "ticket:manage"
    TICKET_ESCALATE = "ticket:escalate"
    NOTIFICATION_MANAGE = "notification:manage"
    CMS_MANAGE = "cms:manage"
    # ---- reporting / platform
    REPORT_SALES = "report:sales"
    REPORT_FINANCE = "report:finance"
    REPORT_OPERATIONS = "report:operations"
    REPORT_EXPORT = "report:export"
    SETTINGS_MANAGE = "settings:manage"
    FEATURE_FLAG_READ = "feature_flag:read"
    FEATURE_FLAG_UPDATE = "feature_flag:update"  # rollout, rules, enable/disable, CLEAR a kill switch, revert
    FEATURE_FLAG_KILL = "feature_flag:kill"  # ONLY turn a kill switch ON (on-call); never clears it
    AUDIT_READ = "audit:read"
    MEDIA_MANAGE = "media:manage"
    KYC_READ = "kyc:read"  # sensitive uploads (identity documents); NOT implied by media:manage; reads audited
    DEBUG_READ = "debug:read"  # /admin/debug/* (SUPER_ADMIN only, routes absent in prod)

    @property
    def module(self) -> str:
        """Module part, e.g. `order` for `order:assign_rider`."""
        return self.value.split(":", 1)[0]


ALL_PERMISSIONS: frozenset[Permission] = frozenset(Permission)

# Retired permission codes and what replaced them (migration 0013 remaps role grants and user overrides; a DENY
# override on the old code becomes a DENY on every replacement). Kept so the mapping is documented and testable.
PERMISSION_RENAMES: dict[str, tuple[str, ...]] = {
    "coupon:manage": ("coupon:create", "coupon:read", "coupon:update", "coupon:delete"),
    "feature_flag:manage": ("feature_flag:read", "feature_flag:update", "feature_flag:kill"),  # migration 0014
}

# RULE: permissions that are only ever granted EXPLICITLY (a role that lists them by name, or a user override).
# The broad builders below (`read_only`, `by_module`) and "everything except" roles never sweep them in.
# Feature-flag permissions are explicit-only too: a flag can change prices or switch integrations off for everyone,
# so no "everything readable" role (e.g. ACCOUNTANT's read_only(ALL)) may pick them up by accident (3c-2).
EXPLICIT_ONLY: frozenset[Permission] = frozenset(
    {
        Permission.KYC_READ,
        Permission.DELIVERY_PHOTO_READ,
        Permission.FEATURE_FLAG_READ,
        Permission.FEATURE_FLAG_UPDATE,
        Permission.FEATURE_FLAG_KILL,
    }
)


def by_module(*modules: str) -> frozenset[Permission]:
    """Every permission of the given modules, e.g. `by_module("kot", "kitchen")` (never EXPLICIT_ONLY ones)."""
    return frozenset(p for p in Permission if p.module in modules and p not in EXPLICIT_ONLY)


def read_only(perms: frozenset[Permission]) -> frozenset[Permission]:
    """Subset whose action is `read` (never EXPLICIT_ONLY ones: e.g. kyc:read is not "just another read")."""
    return frozenset(p for p in perms if p.value.endswith(":read") and p not in EXPLICIT_ONLY)


_DESCRIPTIONS: dict[Permission, str] = {
    Permission.INVENTORY_VALUATION_READ: (
        "View stock valuation (batch costs, expired value) for an outlet or across outlets"
    ),
    Permission.ROLE_READ: "View roles, permissions and who holds them",
    Permission.ROLE_MANAGE: "Create, edit and delete custom roles and their permissions",
    Permission.ROLE_ASSIGN: "Assign / revoke roles and set per-user permission overrides",
    Permission.ADMIN_USER_CREATE: "Create staff accounts (they set their own password)",
    Permission.ADMIN_USER_READ: "List and view staff accounts",
    Permission.ADMIN_USER_UPDATE: "Activate / deactivate staff accounts",
    Permission.USER_FORCE_LOGOUT: "Log a staff user or customer out of every session",
    Permission.DEBUG_READ: "Dev-only diagnostic endpoints (never in production)",
    Permission.OUTLET_CREATE: "Create and delete outlets (global scope only)",
    Permission.OUTLET_MANAGE: "Edit an outlet, open/close it",
    Permission.OUTLET_ZONE_MANAGE: "Manage an outlet's delivery zones",
    Permission.OUTLET_TIMINGS_MANAGE: "Manage an outlet's opening hours and holidays",
    Permission.CATALOG_MANAGE: "Create and edit categories, products, variants and combos",
    Permission.CATALOG_PUBLISH: "Publish / unpublish products",
    Permission.DELIVERY_PHOTO_READ: "See a rider's photo of a handover or a doorstep (proof of delivery). Every "
    "view is audited; only the re-encoded copy (no camera metadata) is ever shown",
    Permission.KYC_READ: "Read sensitive uploads (KYC / identity documents). Separate from media:manage; every "
    "download is written to the audit log",
    Permission.COUPON_READ: "View coupons, their scopes, allowlists and the usage report",
    Permission.COUPON_CREATE: "Create coupons (an outlet-scoped grant: only that outlet's; global coupons need a "
    "global grant)",
    Permission.COUPON_UPDATE: "Edit coupons, activate / deactivate, scopes and customer allowlists",
    Permission.COUPON_DELETE: "Delete (soft) coupons",
    Permission.CATALOG_PRICE_MANAGE: "Per-outlet price and availability overrides",
    Permission.FEATURE_FLAG_READ: "View feature flags, their change history and explain an evaluation",
    Permission.FEATURE_FLAG_UPDATE: "Change flag rollout / rules / enabled, clear a kill switch, revert a change",
    Permission.FEATURE_FLAG_KILL: "Turn a flag's kill switch ON (emergency; cannot clear it)",
    Permission.RIDER_CASH_READ: "View riders' cash-on-delivery balances, cash entries and per-shift cash figures",
    Permission.RIDER_CASH_DEPOSIT: "Count a rider's cash-on-delivery into your open POS drawer (never your own)",
    Permission.RIDER_CASH_REVERSE: "Reverse a rider cash deposit while its POS shift is still open (reason required)",
    Permission.RIDER_CASH_OVERRIDE: "Deactivate a staff account whose rider still holds cash or owes a shortfall",
    Permission.DISPATCH_OVERRIDE_CASH_LIMIT: "Assign a cash-on-delivery order to a rider past the cash limit "
    "(reason required, audited)",
    Permission.RIDER_CASH_REVIEW: "Resolve a rider's deposit variance: deduct from earnings, waive, or confirm an "
    "overage (never one you counted)",
    Permission.RIDER_PAY_READ: "View riders' earnings, rate cards, the variance review queue and pending adjustments",
    Permission.RIDER_PAY_MANAGE: "Publish an outlet's rider rate card (a new card from a future instant; cards are "
    "never edited)",
    Permission.RIDER_PAY_ADJUST_REQUEST: "Request a correction of a rider's cash in hand or earnings (another person "
    "approves)",
    Permission.RIDER_PAY_ADJUST_APPROVE: "Approve or reject a rider adjustment someone else requested (never your own)",
    Permission.RIDER_PAY_ADJUST_APPROVE_LARGE: "Approve a rider adjustment above the large-amount threshold (with "
    "rider_pay:adjust_approve; never your own)",
    Permission.RIDER_PAY_PAYOUT_ACCOUNT: "Set a rider's payout bank account (IFSC, holder, last 4 digits kept; the "
    "full number is never stored); never your own",
    Permission.RIDER_PAY_PAYOUT_DRAFT: "Draft or cancel an outlet's rider payout batch (the money is held from the "
    "riders' balances until it is approved or cancelled)",
    Permission.RIDER_PAY_PAYOUT_APPROVE: "Approve a rider payout batch someone else drafted (never your own, never one "
    "that pays you)",
    Permission.RIDER_PAY_PAYOUT_APPROVE_LARGE: "Approve a rider payout batch above the large-amount threshold (with "
    "rider_pay:payout_approve)",
}


def describe(permission: Permission) -> str:
    """Human description for the catalogue (curated where it matters, generated otherwise)."""
    if permission in _DESCRIPTIONS:
        return _DESCRIPTIONS[permission]
    module, _, action = permission.value.partition(":")
    return f"{action.replace('_', ' ').capitalize()} ({module.replace('_', ' ')})"
