"""
PURPOSE:    Coupon administration: create (server-generated or vanity code), update (optimistic version), activate /
            deactivate, soft delete, scopes, customer allowlist, usage report.
LAYER:      modules / coupons (application service)
DEPENDS ON: modules.coupons (repository, models, schemas rules), modules.audit (@audit_log), modules.rbac (scopes)
USED BY:    modules.coupons.router_admin

RULE: outlet scoping. A coupon with `outlet_id = X` is managed with a grant that covers outlet X (global or for X);
      a GLOBAL coupon (`outlet_id = NULL`) needs a GLOBAL grant. Routes pass with the permission held anywhere
      (`any_outlet=True`); this service then checks the coupon's own outlet:
        - cannot READ the coupon's outlet -> 404 (do not reveal it exists)
        - can read but lacks the write permission there -> 403 PERMISSION_DENIED
RULE: every write goes through @audit_log and publishes CouponsChanged AFTER COMMIT (list cache version bump).
RULE: `type` and `outlet_id` are fixed at creation (a different discount or outlet is a different coupon).
"""

from __future__ import annotations

import secrets
import uuid
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import ColumnElement, delete, func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError

from app.common.base.service import BaseService
from app.common.retry import retry_on_transient_db
from app.common.static_data.coupons import (
    CODE_ALPHABET,
    GENERATED_CODE_LENGTH,
    CouponStatus,
    ScopeType,
)
from app.common.static_data.permissions_catalogue import Permission as Perm
from app.core.container import AppContainer
from app.core.exceptions import InvalidInputError, NotFoundError, StaleVersionError
from app.core.security.hashing import mask_phone
from app.core.uow import UnitOfWork
from app.modules.audit.decorator import audit_log
from app.modules.auth.principal import Principal
from app.modules.catalog.models import Category, Product, ProductVariant
from app.modules.coupons.errors import CouponCodeTakenError
from app.modules.coupons.events import CouponsChanged
from app.modules.coupons.models import Coupon, CouponCustomer, CouponScope
from app.modules.coupons.repository import CouponRepository
from app.modules.coupons.schemas import type_value_problem
from app.modules.customers.models import Customer
from app.modules.outlets.models import Outlet
from app.modules.rbac.dependencies import PermissionDeniedError
from app.modules.rbac.effective import EffectivePermissions

_EDITABLE = (
    "code",
    "name",
    "description",
    "percent_bps",
    "flat_paise",
    "max_discount_paise",
    "min_order_paise",
    "valid_from",
    "valid_to",
    "total_usage_limit",
    "per_user_limit",
    "stackable",
    "priority",
    "targeted",
    "first_order_only",
)
_NULLABLE = frozenset({"percent_bps", "flat_paise", "max_discount_paise", "total_usage_limit", "per_user_limit"})
_SCOPE_TARGETS: dict[str, Any] = {
    ScopeType.CATEGORY: Category,
    ScopeType.PRODUCT: Product,
    ScopeType.VARIANT: ProductVariant,
}


def generate_code() -> str:
    """10 characters from a 25-symbol unambiguous alphabet: 25^10 ~ 9.5e13 codes (unguessable at 10 tries/10 min)."""
    return "".join(secrets.choice(CODE_ALPHABET) for _ in range(GENERATED_CODE_LENGTH))


def outlet_filter(permissions: EffectivePermissions, permission: str) -> ColumnElement[bool] | None:
    """SQL filter on coupons.outlet_id for what `permission` covers (None = no restriction)."""
    scope = permissions.outlet_scope(permission)
    if scope.only is None:
        if not scope.exclude:
            return None
        excluded = [uuid.UUID(o) for o in scope.exclude]
        return or_(Coupon.outlet_id.is_(None), Coupon.outlet_id.notin_(excluded))
    return Coupon.outlet_id.in_([uuid.UUID(o) for o in scope.only] or [uuid.UUID(int=0)])


class CouponAdminService(BaseService):
    """Coupon use cases for one admin."""

    def __init__(
        self, uow: UnitOfWork, container: AppContainer, actor: Principal, permissions: EffectivePermissions
    ) -> None:
        super().__init__(uow)
        self.container = container
        self.actor = actor
        self.permissions = permissions

    @property
    def coupons(self) -> CouponRepository:
        return self.uow.repo(CouponRepository)

    # ------------------------------------------------------------ access
    def _allows(self, permission: str, outlet_id: uuid.UUID | None) -> bool:
        return self.permissions.allows(permission, str(outlet_id) if outlet_id else None)

    def _require(self, permission: str, outlet_id: uuid.UUID | None) -> None:
        if not self._allows(permission, outlet_id):
            where = "globally" if outlet_id is None else "for this coupon's outlet"
            raise PermissionDeniedError(f"Missing required permission: {permission} ({where})")

    async def _load(self, coupon_id: uuid.UUID, write: str | None = None, *, lock: bool = False) -> Coupon:
        """Visible coupon (or 404), with the write permission checked at its outlet when `write` is set."""
        coupon = await self.coupons.get(coupon_id, for_update=lock)
        if coupon is None or not self._allows(Perm.COUPON_READ, coupon.outlet_id):
            raise NotFoundError("Coupon not found")
        if write is not None:
            self._require(write, coupon.outlet_id)
        return coupon

    @staticmethod
    def _check_version(coupon: Coupon, version: int) -> None:
        if coupon.version != version:
            raise StaleVersionError()

    # ------------------------------------------------------------ reads
    async def get(self, coupon_id: uuid.UUID) -> Coupon:
        return await self._load(coupon_id)

    async def list_coupons(self, *, status: str | None, limit: int, before_id: uuid.UUID | None) -> list[Coupon]:
        return await self.coupons.admin_page(
            outlet_scope=outlet_filter(self.permissions, Perm.COUPON_READ),
            status=status,
            limit=limit,
            before_id=before_id,
        )

    async def scopes(self, coupon_id: uuid.UUID) -> list[tuple[str, uuid.UUID]]:
        await self._load(coupon_id)
        return (await self.coupons.scopes_for([coupon_id])).get(coupon_id, [])

    async def allowlist(
        self, coupon_id: uuid.UUID, *, limit: int, after: uuid.UUID | None
    ) -> list[tuple[uuid.UUID, str, datetime]]:
        """Keyset page by customer id. PERF: PK (coupon_id, customer_id)."""
        await self._load(coupon_id)
        stmt = (
            select(CouponCustomer.customer_id, Customer.phone, CouponCustomer.created_at)
            .join(Customer, Customer.id == CouponCustomer.customer_id)
            .where(CouponCustomer.coupon_id == coupon_id)
            .order_by(CouponCustomer.customer_id)
            .limit(min(limit, 100))
        )
        if after is not None:
            stmt = stmt.where(CouponCustomer.customer_id > after)
        rows = (await self.uow.session.execute(stmt)).all()
        return [(cid, mask_phone(phone), added) for cid, phone, added in rows]

    async def report(self, *, since: datetime | None, until: datetime | None) -> dict[str, Any]:
        until = until or await self._db_now()
        since = since or until - timedelta(days=30)
        if since >= until or until - since > timedelta(days=366):
            raise InvalidInputError("The report window must be positive and at most 366 days.")
        by_day, top, (count, total) = await self.coupons.report(
            since=since, until=until, outlet_scope=outlet_filter(self.permissions, Perm.COUPON_READ)
        )
        return {
            "since": since,
            "until": until,
            "total_redemptions": count,
            "total_discount_paise": total,
            "by_day": [
                {"day": day.date().isoformat(), "redemptions": int(n), "discount_paise": int(amount or 0)}
                for day, n, amount in by_day
            ],
            "top_coupons": [
                {"code": code, "redemptions": int(n), "discount_paise": int(amount or 0), "any_over_limit": bool(over)}
                for code, n, amount, over in top
            ],
        }

    # ------------------------------------------------------------ writes
    @audit_log("coupon.create", entity="coupon", entity_arg=None, snapshot="_snapshot")
    async def create(self, *, data: dict[str, Any]) -> Coupon:
        """New DRAFT coupon. No code -> a generated one (retried on the rare collision)."""
        outlet_id: uuid.UUID | None = data.get("outlet_id")
        self._require(Perm.COUPON_CREATE, outlet_id)
        if (
            outlet_id is not None
            and await self.uow.session.scalar(
                select(Outlet.id).where(Outlet.id == outlet_id, Outlet.deleted_at.is_(None))
            )
            is None
        ):
            raise InvalidInputError("outlet_id does not exist")
        code = data.pop("code", None)
        if code is None:
            for _ in range(5):
                code = generate_code()
                if not await self.coupons.code_taken(code):
                    break
        elif await self.coupons.code_taken(code):
            raise CouponCodeTakenError()
        coupon = Coupon(**data, code=code, status=CouponStatus.DRAFT, created_by=self.actor.subject_id)
        self.uow.session.add(coupon)
        await self._flush_unique()
        self._changed(coupon.id, "create")
        return coupon

    @retry_on_transient_db()  # version-guarded: re-running after a deadlock is safe
    @audit_log("coupon.update", entity="coupon", entity_arg="coupon_id", snapshot="_snapshot")
    async def update(self, *, coupon_id: uuid.UUID, version: int, changes: dict[str, Any]) -> Coupon:
        """Partial update; the merged result must satisfy the per-type rule and the validity window."""
        coupon = await self._load(coupon_id, Perm.COUPON_UPDATE, lock=True)
        self._check_version(coupon, version)
        cleared = [k for k, v in changes.items() if v is None and k not in _NULLABLE]
        if cleared:
            raise InvalidInputError(f"These fields cannot be null: {', '.join(sorted(cleared))}")
        merged = {k: changes.get(k, getattr(coupon, k)) for k in _EDITABLE}
        problem = type_value_problem(coupon.type, merged["percent_bps"], merged["flat_paise"])
        if problem:
            raise InvalidInputError(problem)
        if merged["valid_to"] <= merged["valid_from"]:
            raise InvalidInputError("valid_to must be after valid_from")
        same_code = "code" in changes and changes["code"].upper() == coupon.code.upper()
        if "code" in changes and not same_code and await self.coupons.code_taken(changes["code"], exclude_id=coupon.id):
            raise CouponCodeTakenError()
        for key in _EDITABLE:
            if key in changes:
                setattr(coupon, key, changes[key])
        coupon.updated_by = self.actor.subject_id
        await self._flush_unique()
        self._changed(coupon.id, "update")
        return coupon

    @retry_on_transient_db()  # version-guarded: re-running after a deadlock is safe
    @audit_log("coupon.activate", entity="coupon", entity_arg="coupon_id", snapshot="_snapshot")
    async def activate(self, *, coupon_id: uuid.UUID, version: int) -> Coupon:
        coupon = await self._load(coupon_id, Perm.COUPON_UPDATE, lock=True)
        self._check_version(coupon, version)
        if coupon.valid_to <= await self._db_now():
            raise InvalidInputError("The coupon's validity window has already ended; extend valid_to first.")
        return await self._set_status(coupon, CouponStatus.ACTIVE)

    @retry_on_transient_db()  # version-guarded: re-running after a deadlock is safe
    @audit_log("coupon.deactivate", entity="coupon", entity_arg="coupon_id", snapshot="_snapshot")
    async def deactivate(self, *, coupon_id: uuid.UUID, version: int) -> Coupon:
        coupon = await self._load(coupon_id, Perm.COUPON_UPDATE, lock=True)
        self._check_version(coupon, version)
        return await self._set_status(coupon, CouponStatus.INACTIVE)

    @retry_on_transient_db()  # version-guarded: re-running after a deadlock is safe
    @audit_log("coupon.delete", entity="coupon", entity_arg="coupon_id", snapshot="_snapshot")
    async def delete(self, *, coupon_id: uuid.UUID, version: int) -> Coupon:
        """Soft delete: frees the code; existing reservations can still be redeemed or released."""
        coupon = await self._load(coupon_id, Perm.COUPON_DELETE, lock=True)
        self._check_version(coupon, version)
        coupon.status = CouponStatus.INACTIVE
        await self.coupons.soft_delete(coupon, actor_id=self.actor.subject_id)
        self._changed(coupon.id, "delete")
        return coupon

    @retry_on_transient_db()  # version-guarded: re-running after a deadlock is safe
    @audit_log("coupon.scopes.replace", entity="coupon", entity_arg="coupon_id", snapshot="_snapshot")
    async def replace_scopes(
        self, *, coupon_id: uuid.UUID, version: int, scopes: list[tuple[str, uuid.UUID]]
    ) -> Coupon:
        """Replace every scope row (empty = whole cart eligible). Targets must exist."""
        coupon = await self._load(coupon_id, Perm.COUPON_UPDATE, lock=True)
        self._check_version(coupon, version)
        unique = sorted(set(scopes))
        for scope_type in {t for t, _ in unique}:
            model = _SCOPE_TARGETS[scope_type]
            wanted = {target for t, target in unique if t == scope_type}
            found = set((await self.uow.session.scalars(select(model.id).where(model.id.in_(wanted)))).all())
            if wanted - found:
                raise InvalidInputError(f"Unknown {scope_type.lower()} id(s): {', '.join(map(str, wanted - found))}")
        await self.uow.session.execute(delete(CouponScope).where(CouponScope.coupon_id == coupon.id))
        self.uow.session.add_all(CouponScope(coupon_id=coupon.id, scope_type=t, target_id=i) for t, i in unique)
        coupon.updated_by = self.actor.subject_id
        coupon.updated_at = func.now()  # a scope change is a definition change: bumps `version` too
        await self.uow.session.flush()
        self._changed(coupon.id, "scopes")
        return coupon

    @audit_log("coupon.allowlist.add", entity="coupon", entity_arg="coupon_id", snapshot="_snapshot")
    async def allowlist_add(self, *, coupon_id: uuid.UUID, customer_ids: list[uuid.UUID]) -> Coupon:
        coupon = await self._load(coupon_id, Perm.COUPON_UPDATE)
        wanted = set(customer_ids)
        found = set(
            (
                await self.uow.session.scalars(
                    select(Customer.id).where(Customer.id.in_(wanted), Customer.deleted_at.is_(None))
                )
            ).all()
        )
        if wanted - found:
            raise InvalidInputError(f"Unknown customer id(s): {', '.join(sorted(map(str, wanted - found))[:10])}")
        await self.uow.session.execute(
            pg_insert(CouponCustomer)
            .values([{"coupon_id": coupon.id, "customer_id": c} for c in sorted(wanted)])
            .on_conflict_do_nothing()
        )
        self._changed(coupon.id, "allowlist")
        return coupon

    @audit_log("coupon.allowlist.remove", entity="coupon", entity_arg="coupon_id", snapshot="_snapshot")
    async def allowlist_remove(self, *, coupon_id: uuid.UUID, customer_ids: list[uuid.UUID]) -> Coupon:
        coupon = await self._load(coupon_id, Perm.COUPON_UPDATE)
        await self.uow.session.execute(
            delete(CouponCustomer).where(
                CouponCustomer.coupon_id == coupon.id, CouponCustomer.customer_id.in_(customer_ids)
            )
        )
        self._changed(coupon.id, "allowlist")
        return coupon

    # ------------------------------------------------------------ internals
    async def _set_status(self, coupon: Coupon, status: CouponStatus) -> Coupon:
        coupon.status = status
        coupon.updated_by = self.actor.subject_id
        await self.uow.session.flush()
        self._changed(coupon.id, status.lower())
        return coupon

    async def _flush_unique(self) -> None:
        try:
            await self.uow.session.flush()
        except IntegrityError as exc:  # uq_coupons_code_lower under a concurrent create / rename
            if "uq_coupons_code_lower" in str(exc.orig):
                raise CouponCodeTakenError() from exc
            raise

    async def _db_now(self) -> datetime:
        now: datetime = (await self.uow.session.execute(select(func.now()))).scalar_one()
        return now

    def _changed(self, coupon_id: uuid.UUID, reason: str) -> None:
        bus = self.container.events

        async def publish() -> None:
            await bus.publish(CouponsChanged(coupon_id=coupon_id, reason=reason))

        self.uow.after_commit(publish)

    # ------------------------------------------------------------ audit snapshot (no customer PII)
    async def _snapshot(self, coupon_id: uuid.UUID) -> dict[str, Any] | None:
        coupon = await self.coupons.get(coupon_id, include_deleted=True)
        if coupon is None:
            return None
        await self.uow.session.refresh(coupon)
        scopes = (await self.coupons.scopes_for([coupon_id])).get(coupon_id, [])
        allowlisted = await self.uow.session.scalar(
            select(func.count()).select_from(CouponCustomer).where(CouponCustomer.coupon_id == coupon_id)
        )
        return {
            **{k: getattr(coupon, k) for k in ("type", "status", "outlet_id", "version", "deleted_at", *_EDITABLE)},
            "scopes": [{"scope_type": t, "target_id": str(i)} for t, i in sorted(scopes)],
            "allowlist_size": int(allowlisted or 0),
        }
