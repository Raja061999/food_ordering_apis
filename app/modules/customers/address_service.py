"""
PURPOSE:    Delivery-address use cases: list, create (cap), update, set default, delete (promote a new default),
            serviceability (which outlets deliver here).
LAYER:      modules / customers (application service)
DEPENDS ON: modules.customers (repository, models), modules.outlets (zone lookup)
USED BY:    modules.customers.router, modules.cart (address_id ownership on GET /cart)

CONCURRENCY (docs/CONCURRENCY.md): every write starts with the CUSTOMER-row lock, which serializes per customer:
  - the cap: count + insert under the lock, so 20 concurrent inserts at count 9 -> exactly one succeeds;
  - the default: `uq_customer_addresses_default` is checked ROW BY ROW, so a single "flip" UPDATE could fail
    halfway; a change is TWO statements (unset the old, set the new) in ONE transaction under the lock;
  - deleting the default promotes the most recently created remaining address in the same transaction.
IDOR: every lookup is scoped by the caller's customer id; another customer's address id answers 404 (never 403).
"""

from __future__ import annotations

import uuid
from typing import Any

from app.common.base.service import BaseService
from app.common.static_data.error_codes import ErrorCode
from app.core.config import Settings
from app.core.exceptions import AppError, NotFoundError
from app.core.uow import UnitOfWork
from app.modules.customers.models import CustomerAddress
from app.modules.customers.repository import AddressRepository, CustomerRepository
from app.modules.outlets.geo import point_ewkt
from app.modules.outlets.repository import OutletRepository, ServiceableZone

AddressView = tuple[CustomerAddress, float, float]
_FIELDS = ("label", "line1", "line2", "landmark", "city", "pincode", "state_code")


class AddressLimitReachedError(AppError):
    code = ErrorCode.ADDRESS_LIMIT_REACHED


class AddressService(BaseService):
    """Address use cases for the calling customer; each write owns its commit."""

    def __init__(self, uow: UnitOfWork, settings: Settings) -> None:
        super().__init__(uow)
        self.settings = settings

    @property
    def addresses(self) -> AddressRepository:
        return self.uow.repo(AddressRepository)

    async def list_for(self, customer_id: uuid.UUID) -> list[dict[str, Any]]:
        return [_view(row) for row in await self.addresses.list_live(customer_id)]

    async def get(self, customer_id: uuid.UUID, address_id: uuid.UUID) -> dict[str, Any]:
        return _view(await self._owned(customer_id, address_id))

    async def create(self, customer_id: uuid.UUID, data: dict[str, Any]) -> dict[str, Any]:
        await self.uow.repo(CustomerRepository).lock_customer(customer_id)  # LOCK: customer row (cap + default)
        count = await self.addresses.count_live(customer_id)
        if count >= self.settings.ADDRESS_MAX_PER_CUSTOMER:
            raise AddressLimitReachedError(f"At most {self.settings.ADDRESS_MAX_PER_CUSTOMER} addresses.")
        make_default = bool(data.get("is_default")) or count == 0  # the first address is the default
        if make_default:
            await self.addresses.unset_default(customer_id)  # statement 1
        address = CustomerAddress(
            customer_id=customer_id,
            location=point_ewkt(data["lat"], data["lng"]),
            is_default=make_default,  # statement 2 (the INSERT)
            **{k: data.get(k) for k in _FIELDS},
        )
        await self.addresses.add(address)
        await self.uow.commit()
        return _view((address, float(data["lat"]), float(data["lng"])))

    async def update(self, customer_id: uuid.UUID, address_id: uuid.UUID, changes: dict[str, Any]) -> dict[str, Any]:
        await self.uow.repo(CustomerRepository).lock_customer(customer_id)
        address, lat, lng = await self._owned(customer_id, address_id)
        for key in _FIELDS:
            if key in changes:
                setattr(address, key, changes[key])
        if changes.get("lat") is not None:
            lat, lng = float(changes["lat"]), float(changes["lng"])
            address.location = point_ewkt(lat, lng)
        await self.uow.commit()
        return _view((address, lat, lng))

    async def set_default(self, customer_id: uuid.UUID, address_id: uuid.UUID) -> dict[str, Any]:
        await self.uow.repo(CustomerRepository).lock_customer(customer_id)
        address, lat, lng = await self._owned(customer_id, address_id)
        await self.addresses.unset_default(customer_id)  # statement 1
        await self.addresses.set_default(customer_id, address_id)  # statement 2
        await self.uow.commit()
        address.is_default = True
        return _view((address, lat, lng))

    async def delete(self, customer_id: uuid.UUID, address_id: uuid.UUID) -> uuid.UUID | None:
        """Soft delete; if it was the default, the most recently created remaining address becomes the default."""
        await self.uow.repo(CustomerRepository).lock_customer(customer_id)
        address, _, _ = await self._owned(customer_id, address_id)
        was_default = address.is_default
        address.is_default = False
        address.mark_deleted()
        await self.uow.session.flush()
        promoted = await self.addresses.promote_latest(customer_id) if was_default else None
        await self.uow.commit()
        return promoted

    async def serviceability(self, customer_id: uuid.UUID, address_id: uuid.UUID) -> list[ServiceableZone]:
        """Zones covering the address point (ST_Covers on the ZONES' GiST index; 1 query)."""
        _, lat, lng = await self._owned(customer_id, address_id)
        return await OutletRepository(self.uow.session).serviceable(lat=lat, lng=lng)

    async def _owned(self, customer_id: uuid.UUID, address_id: uuid.UUID) -> AddressView:
        found = await self.addresses.get_owned(customer_id, address_id)
        if found is None:
            raise NotFoundError("Address not found")  # also for another customer's address (no IDOR oracle)
        return found


def _view(row: AddressView) -> dict[str, Any]:
    address, lat, lng = row
    return {
        "id": address.id,
        "label": address.label,
        "line1": address.line1,
        "line2": address.line2,
        "landmark": address.landmark,
        "city": address.city,
        "pincode": address.pincode,
        "state_code": address.state_code,
        "lat": lat,
        "lng": lng,
        "is_default": address.is_default,
        "created_at": address.created_at,
    }
