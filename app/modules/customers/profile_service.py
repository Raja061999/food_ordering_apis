"""
PURPOSE:    Customer profile use cases: view / update, change phone or email through an OTP sent to the NEW contact,
            re-authentication code, and account deletion.
LAYER:      modules / customers (application service)
DEPENDS ON: modules.auth (OtpService, SessionManager, passwords), modules.customers (repository, ports, tombstones),
            modules.cart (deleting the customer's carts)
USED BY:    modules.customers.router

RULES:
  - Contact change: the response is IDENTICAL whether or not the new contact is already registered (no enumeration);
    uniqueness is decided at CONFIRM time, after the OTP proved control of the new contact (unique index ->
    IntegrityError -> 409). The code goes to the NEW contact, is bound to purpose + destination (OTP HMAC) and to
    the requesting customer, and is throttled per destination AND per customer. A successful change revokes every
    OTHER session (token_version bump) and returns a fresh pair for this device; security log `contact_changed`.
  - Deletion ERASES identity in the same transaction: tombstones first, then the row is scrubbed (name "Deleted
    user", phone / email / password / preferences cleared), addresses HARD-deleted, carts deleted, device data of the
    sessions cleared, every session revoked. Kept: id, deleted_at, tombstone hashes, links (ADR 0020).
  - Deletion needs RECENT re-authentication in the request itself (current password or a fresh REAUTH code): an
    access token alone is not enough. Refused (409) with open orders or a wallet balance (ports). Phone / email are
    freed (partial unique indexes) but a keyed-HMAC TOMBSTONE of each is kept, so delete + re-register cannot reset
    per-user coupon limits or first-order rules (5b consults it).
  - Lock order: customer row -> carts (id order) -> addresses (docs/CONCURRENCY.md).
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy.exc import IntegrityError

from app.common.base.service import BaseService
from app.common.static_data.auth import OtpPurpose
from app.common.static_data.error_codes import ErrorCode
from app.common.static_data.notification_templates import Channel
from app.core.container import AppContainer
from app.core.exceptions import AppError, ConflictError, NotFoundError
from app.core.logging import LoggerName, get_logger
from app.core.security.errors import OtpInvalidError
from app.core.security.hashing import mask_identifier
from app.core.surfaces import Surface
from app.core.uow import UnitOfWork
from app.modules.auth.otp import OtpDispatch, OtpService
from app.modules.auth.principal import Principal
from app.modules.auth.repository import SessionRepository
from app.modules.auth.sessions import DeviceInfo, SessionManager, TokenPair
from app.modules.cart.repository import CartRepository
from app.modules.customers import ports
from app.modules.customers.identity import link_previous_accounts, write_tombstones
from app.modules.customers.models import Customer
from app.modules.customers.repository import AddressRepository, CustomerRepository
from app.modules.customers.schemas import ContactChannel

security_log = get_logger(LoggerName.SECURITY)
AUDIENCE = Surface.CUSTOMER
DELETED_NAME = "Deleted user"


class ReauthRequiredError(AppError):
    """Deletion without a valid password / fresh code (401)."""

    code = ErrorCode.REAUTH_REQUIRED


class AccountDeletionBlockedError(AppError):
    """Open orders or a wallet balance (409)."""

    code = ErrorCode.ACCOUNT_DELETION_BLOCKED


def _live_phone(customer: Customer) -> str:
    """A live account always has a phone (CHECK phone_present); only a deleted, scrubbed one has none."""
    if customer.phone is None:
        raise NotFoundError("Customer not found")
    return customer.phone


def _channel(channel: ContactChannel) -> Channel:
    return Channel.SMS if channel is ContactChannel.PHONE else Channel.EMAIL


class ProfileService(BaseService):
    """Profile use cases; each public method owns its commit."""

    def __init__(self, uow: UnitOfWork, container: AppContainer) -> None:
        super().__init__(uow)
        self.container = container
        self.settings = container.settings
        self.otp = OtpService(uow, container)
        self.sessions = SessionManager(uow, container)

    @property
    def customers(self) -> CustomerRepository:
        return self.uow.repo(CustomerRepository)

    # ------------------------------------------------------------------ view / update
    async def get(self, principal: Principal) -> Customer:
        return await self.customers.get_or_raise(principal.subject_id)

    async def update(self, principal: Principal, changes: dict[str, Any]) -> Customer:
        customer = await self.customers.lock_customer(principal.subject_id)
        for field in ("name", "diet_preference", "allergens"):
            if field in changes:
                value = changes[field]
                setattr(customer, field, [str(a) for a in value] if field == "allergens" else value)
        customer.updated_by = customer.id
        await self.uow.commit()
        return customer

    # ------------------------------------------------------------------ contact change
    async def request_contact_change(self, principal: Principal, channel: ContactChannel, value: str) -> OtpDispatch:
        """Send a CHANGE_CONTACT code to the NEW contact. Never reveals whether it is taken."""
        ch = _channel(channel)
        # per destination (who gets messages) AND per customer (how many destinations one account may spray)
        await self.otp.throttle(OtpPurpose.CHANGE_CONTACT, ch, value)
        await self.otp.throttle(OtpPurpose.CHANGE_CONTACT, Channel.SMS, f"customer:{principal.subject_id}")
        dispatch = await self.otp.issue(OtpPurpose.CHANGE_CONTACT, ch, value, principal.subject_id)
        await self.uow.commit()
        return dispatch

    async def confirm_contact_change(
        self, principal: Principal, channel: ContactChannel, value: str, code: str, device: DeviceInfo
    ) -> TokenPair:
        """Verify the code, switch the contact (409 if someone else holds it), revoke every other session."""
        customer = await self.customers.lock_customer(principal.subject_id)
        row = await self.otp.verify(OtpPurpose.CHANGE_CONTACT, _channel(channel), value, code)
        if row.subject_id != customer.id:
            raise OtpInvalidError()  # a code requested by ANOTHER account for the same destination
        old = (customer.phone if channel is ContactChannel.PHONE else customer.email) or ""
        if channel is ContactChannel.PHONE:
            customer.phone, customer.phone_verified_at = value, datetime.now(UTC)
        else:
            customer.email = value
        try:
            await self.uow.session.flush()
        except IntegrityError as exc:  # uq_customers_phone / uq_customers_email: decided HERE, after the OTP
            raise ConflictError("This contact is already registered to another account.") from exc
        # silent link: the contact just proven by the OTP may have belonged to a deleted account
        verified = frozenset({"PHONE" if channel is ContactChannel.PHONE else "EMAIL"})
        await link_previous_accounts(self.uow.session, self.settings, customer, verified=verified)
        new_version = await self.sessions.end_all(AUDIENCE, customer.id)  # every OTHER session dies
        pair = await self.sessions.start(AUDIENCE, customer.id, new_version, device)
        await self.uow.commit()
        security_log.warning(
            "security.contact_changed",
            subject_id=str(customer.id),
            channel=channel.value,
            old=mask_identifier(old) if old else None,
            new=mask_identifier(value),
            client_ip=device.ip,
        )
        return pair

    # ------------------------------------------------------------------ deletion
    async def request_reauth_otp(self, principal: Principal) -> OtpDispatch:
        """A fresh REAUTH code to the account's phone (for deletion without a password)."""
        customer = await self.customers.get_or_raise(principal.subject_id)
        phone = _live_phone(customer)
        await self.otp.throttle(OtpPurpose.REAUTH, Channel.SMS, phone)
        dispatch = await self.otp.issue(OtpPurpose.REAUTH, Channel.SMS, phone, customer.id)
        await self.uow.commit()
        return dispatch

    async def delete_account(
        self, principal: Principal, *, password: str | None, otp_code: str | None, ip: str | None
    ) -> None:
        """Re-authenticate, check the ports, tombstone identifiers, delete carts / addresses, soft-delete, revoke."""
        customer = await self.customers.lock_customer(principal.subject_id)  # LOCK 1: customer row
        await self._reauthenticate(customer, password, otp_code, ip)
        orders, wallet = ports.deletion_ports(self.uow.session)
        if await orders.has_open_orders(customer.id) or await wallet.balance_paise(customer.id) > 0:
            raise AccountDeletionBlockedError()

        write_tombstones(self.uow.session, self.settings, customer)  # BEFORE the scrub (needs the identifiers)
        carts = await self.uow.repo(CartRepository).delete_customer_carts(customer.id)  # LOCK 2: carts, id order
        addresses = await self.uow.repo(AddressRepository).hard_delete_all(customer.id)  # LOCK 3: addresses
        await self.uow.repo(SessionRepository).scrub_device_data(AUDIENCE, customer.id)  # ip / user agent / name
        # ERASURE (5a-1): identity leaves the live row in THIS transaction; only id, deleted_at, the tombstone
        # hashes and the links needed for limits stay. Nothing needs the row: 5b orders snapshot name + address.
        customer.name = DELETED_NAME
        customer.phone = None
        customer.email = None
        customer.password_hash = None
        customer.phone_verified_at = None
        customer.diet_preference = None
        customer.allergens = []
        customer.deleted_at = datetime.now(UTC)
        customer.updated_by = customer.id
        await self.sessions.end_all(AUDIENCE, customer.id)
        await self.uow.commit()
        security_log.warning(
            "security.account_deleted",
            subject_id=str(customer.id),
            carts_deleted=carts,
            addresses_deleted=addresses,
            client_ip=ip,
        )

    async def _reauthenticate(
        self, customer: Customer, password: str | None, otp_code: str | None, ip: str | None
    ) -> None:
        if otp_code is not None:
            await self.otp.verify(OtpPurpose.REAUTH, Channel.SMS, _live_phone(customer), otp_code)  # OTP errors
            return
        ok = await self.container.passwords.verify_or_dummy(customer.password_hash, password or "")
        if not ok:
            security_log.warning("security.reauth_failed", subject_id=str(customer.id), client_ip=ip)
            raise ReauthRequiredError()
