"""
PURPOSE:    Customer data access: lookups used by authentication, the customer-row lock every profile / address / cart
            ownership change starts with, and delivery addresses.
LAYER:      modules / customers (persistence)
DEPENDS ON: common.base.repository, modules.customers.models
USED BY:    modules.auth.service_customer, modules.customers (profile / address services), modules.cart (merge)

LOCK ORDER (docs/CONCURRENCY.md): customer row -> carts (id order) -> addresses. `lock_customer` is ALWAYS first.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence

from sqlalchemy import delete, func, select, text, update

from app.common.base.repository import BaseRepository
from app.core.exceptions import NotFoundError
from app.modules.customers.models import Customer, CustomerAddress

LAT = func.ST_Y(func.geometry(CustomerAddress.location)).label("lat")
LNG = func.ST_X(func.geometry(CustomerAddress.location)).label("lng")
POINT_SQL = "CAST(ST_SetSRID(ST_MakePoint(CAST(:lng AS float8), CAST(:lat AS float8)), 4326) AS geography)"


class CustomerRepository(BaseRepository[Customer]):
    """Customers (soft-deleted rows hidden)."""

    model = Customer

    async def get_by_phone(self, phone: str, *, for_update: bool = False) -> Customer | None:
        """PERF: uq_customers_phone (partial, deleted_at IS NULL)."""
        stmt = self._select().where(Customer.phone == phone)
        if for_update:
            stmt = stmt.with_for_update()
        return (await self.session.scalars(stmt)).one_or_none()

    async def get_by_email(self, email: str) -> Customer | None:
        """PERF: uq_customers_email (partial). Emails are stored lower-cased."""
        return (await self.session.scalars(self._select().where(Customer.email == email.lower()))).one_or_none()

    async def email_taken(self, email: str, *, except_id: object = None) -> bool:
        """True if another live customer already uses this email."""
        stmt = select(Customer.id).where(Customer.email == email.lower(), Customer.deleted_at.is_(None))
        if except_id is not None:
            stmt = stmt.where(Customer.id != except_id)
        return (await self.session.scalars(stmt.limit(1))).first() is not None

    async def lock_customer(self, customer_id: uuid.UUID) -> Customer:
        """
        `SELECT ... FOR UPDATE` on the live customer row (PK). SAFETY: the FIRST lock of every profile, address,
        merge and deletion transaction (lock order); serializes them per customer.

        Raises:
            NotFoundError: deleted or unknown customer.
        """
        customer = await self.get(customer_id, for_update=True)
        if customer is None:
            raise NotFoundError("Customer not found")
        return customer


class AddressRepository(BaseRepository[CustomerAddress]):
    """Delivery addresses. Every query is scoped by customer_id (IDOR: another customer's id is simply not found)."""

    model = CustomerAddress

    def _owned(self, customer_id: uuid.UUID):  # type: ignore[no-untyped-def]
        return (
            select(CustomerAddress, LAT, LNG)
            .where(CustomerAddress.customer_id == customer_id, CustomerAddress.deleted_at.is_(None))
            .order_by(CustomerAddress.is_default.desc(), CustomerAddress.created_at.desc())
        )

    async def list_live(self, customer_id: uuid.UUID) -> Sequence[tuple[CustomerAddress, float, float]]:
        """PERF: ix_customer_addresses_customer_live (customer_id, created_at DESC) WHERE live; <= 10 rows."""
        rows = (await self.session.execute(self._owned(customer_id))).all()
        return [(r[0], float(r.lat), float(r.lng)) for r in rows]

    async def get_owned(
        self, customer_id: uuid.UUID, address_id: uuid.UUID
    ) -> tuple[CustomerAddress, float, float] | None:
        """PK lookup that ALSO matches the owner: another customer's address id answers None (-> 404)."""
        row = (await self.session.execute(self._owned(customer_id).where(CustomerAddress.id == address_id))).first()
        return None if row is None else (row[0], float(row.lat), float(row.lng))

    async def count_live(self, customer_id: uuid.UUID) -> int:
        """PERF: index-only count on ix_customer_addresses_customer_live. Call under the customer lock (cap race)."""
        stmt = select(func.count()).where(
            CustomerAddress.customer_id == customer_id, CustomerAddress.deleted_at.is_(None)
        )
        return int(await self.session.scalar(stmt) or 0)

    async def unset_default(self, customer_id: uuid.UUID) -> None:
        """Statement 1 of a default change (uq_customer_addresses_default is checked row by row: never one UPDATE)."""
        await self.session.execute(
            update(CustomerAddress)
            .where(
                CustomerAddress.customer_id == customer_id,
                CustomerAddress.is_default,
                CustomerAddress.deleted_at.is_(None),
            )
            .values(is_default=False)
            .execution_options(synchronize_session=False)
        )

    async def set_default(self, customer_id: uuid.UUID, address_id: uuid.UUID) -> None:
        """Statement 2 of a default change."""
        await self.session.execute(
            update(CustomerAddress)
            .where(CustomerAddress.id == address_id, CustomerAddress.customer_id == customer_id)
            .values(is_default=True)
            .execution_options(synchronize_session=False)
        )

    async def promote_latest(self, customer_id: uuid.UUID) -> uuid.UUID | None:
        """Make the most recently created remaining live address the default (after the default was deleted)."""
        promoted: uuid.UUID | None = await self.session.scalar(
            text(
                "UPDATE customer_addresses SET is_default = true, updated_at = now() WHERE id = ("
                " SELECT id FROM customer_addresses WHERE customer_id = :c AND deleted_at IS NULL"
                " ORDER BY created_at DESC LIMIT 1) RETURNING id"
            ),
            {"c": customer_id},
        )
        return promoted

    async def hard_delete_all(self, customer_id: uuid.UUID) -> int:
        """Account deletion: EVERY address of the customer, live or soft-deleted (erasure; under the customer lock)."""
        result = await self.session.execute(
            delete(CustomerAddress)
            .where(CustomerAddress.customer_id == customer_id)
            .execution_options(synchronize_session=False)
        )
        return int(result.rowcount or 0)  # type: ignore[attr-defined]
