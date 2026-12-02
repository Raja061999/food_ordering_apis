"""
PURPOSE:    Customer authentication use cases: register + verify phone OTP, password login, OTP login, refresh, logout,
            forgot / reset / change password.
LAYER:      modules / auth (application service)
DEPENDS ON: core.uow, core.security (passwords, errors), modules.auth (otp, lockout, sessions),
            modules.customers.repository
USED BY:    modules.auth.router_customer

RULE: responses never reveal whether an account exists (OTP request and forgot-password always answer 202 with
      the same body; login failures are a generic INVALID_CREDENTIALS). Registration is the exception: a verified
      phone gets 409, which is unavoidable for a sign-up form.
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy.exc import IntegrityError

from app.common.base.service import BaseService
from app.common.static_data.auth import AccountStatus, OtpPurpose
from app.common.static_data.notification_templates import Channel
from app.core.container import AppContainer
from app.core.exceptions import ConflictError, NotFoundError
from app.core.logging import LoggerName, get_logger
from app.core.security.errors import (
    AccountDisabledError,
    AccountLockedError,
    AccountNotVerifiedError,
    InvalidCredentialsError,
    OtpInvalidError,
)
from app.core.security.hashing import mask_identifier
from app.core.surfaces import Surface
from app.core.uow import UnitOfWork
from app.modules.auth.lockout import LoginLockout
from app.modules.auth.otp import OtpDispatch, OtpService
from app.modules.auth.principal import Principal
from app.modules.auth.sessions import DeviceInfo, SessionManager, TokenPair
from app.modules.customers.identity import link_previous_accounts
from app.modules.customers.models import Customer
from app.modules.customers.repository import CustomerRepository

security_log = get_logger(LoggerName.SECURITY)
AUDIENCE = Surface.CUSTOMER


class CustomerAuthService(BaseService):
    """Customer auth. Each public method is one use case and owns its commit."""

    def __init__(self, uow: UnitOfWork, container: AppContainer) -> None:
        super().__init__(uow)
        self.container = container
        self.settings = container.settings
        self.passwords = container.passwords
        self.otp = OtpService(uow, container)
        self.lockout = LoginLockout(container.redis, container.settings)
        self.sessions = SessionManager(uow, container)

    @property
    def customers(self) -> CustomerRepository:
        return self.uow.repo(CustomerRepository)

    # ------------------------------------------------------------ registration
    async def register(self, *, phone: str, name: str, email: str | None, password: str | None) -> OtpDispatch:
        """
        Create (or refresh) a PENDING account and send a REGISTER OTP to the phone.

        RULE: a phone that is already verified cannot register again (409). Re-registering a still-pending phone
              updates the details and re-sends the code (throttled).
        """
        existing = await self.customers.get_by_phone(phone, for_update=True)
        if existing is not None and existing.status != AccountStatus.PENDING_VERIFICATION:
            raise ConflictError("This phone number is already registered.")
        if email and await self.customers.email_taken(email, except_id=existing.id if existing else None):
            raise ConflictError("This email is already registered.")
        await self.otp.throttle(OtpPurpose.REGISTER, Channel.SMS, phone)

        password_hash = await self.passwords.hash(password) if password else None
        if existing is None:
            existing = Customer(
                phone=phone,
                name=name,
                email=email,
                password_hash=password_hash,
                status=AccountStatus.PENDING_VERIFICATION,
            )
            self.uow.session.add(existing)
        else:
            existing.name, existing.email, existing.password_hash = name, email, password_hash
        try:
            await self.uow.session.flush()
        except IntegrityError as exc:  # SAFETY: concurrent sign-up with the same phone/email loses on the unique index
            raise ConflictError("This phone number or email is already registered.") from exc

        dispatch = await self.otp.issue(OtpPurpose.REGISTER, Channel.SMS, phone, existing.id)
        await self.uow.commit()
        return dispatch

    async def verify_registration(self, *, phone: str, code: str, device: DeviceInfo) -> TokenPair:
        """Verify the REGISTER OTP, activate the account and log the customer in."""
        customer = await self.customers.get_by_phone(phone, for_update=True)
        if customer is None or customer.status != AccountStatus.PENDING_VERIFICATION:
            raise OtpInvalidError()
        await self.otp.verify(OtpPurpose.REGISTER, Channel.SMS, phone, code)
        now = datetime.now(UTC)
        customer.status, customer.phone_verified_at, customer.last_login_at = AccountStatus.ACTIVE, now, now
        # 5a-1: the verified phone (and email) may have belonged to a deleted account: link it for coupon limits
        await link_previous_accounts(self.uow.session, self.settings, customer, verified=frozenset({"PHONE"}))
        pair = await self.sessions.start(AUDIENCE, customer.id, customer.token_version, device)
        await self.uow.commit()
        return pair

    # ------------------------------------------------------------ login
    async def login_with_password(self, *, identifier: str, password: str, device: DeviceInfo) -> TokenPair:
        """
        Password login by phone or email.

        SAFETY: lockout checked first; unknown identifiers still cost one Argon2 verify (constant time); account
        status is revealed only after a correct password.
        """
        await self.lockout.ensure_not_locked(AUDIENCE, identifier)
        customer = await self._find(identifier)
        ok = await self.passwords.verify_or_dummy(customer.password_hash if customer else None, password)
        if customer is None or not ok:
            await self._login_failed(identifier, "unknown_account" if customer is None else "bad_password")
        assert customer is not None  # noqa: S101 - _login_failed raises
        self._ensure_can_login(customer)
        await self.lockout.reset(AUDIENCE, identifier)
        if customer.password_hash and self.passwords.needs_rehash(customer.password_hash):
            customer.password_hash = await self.passwords.hash(password)
        return await self._start_session(customer, device)

    async def request_login_otp(self, *, phone: str) -> OtpDispatch:
        """Send a LOGIN OTP if an active account exists. Same answer either way (no enumeration)."""
        await self.otp.throttle(OtpPurpose.LOGIN, Channel.SMS, phone)
        customer = await self.customers.get_by_phone(phone)
        if customer is None or customer.status != AccountStatus.ACTIVE:
            return self.otp.dispatch_info(phone)
        dispatch = await self.otp.issue(OtpPurpose.LOGIN, Channel.SMS, phone, customer.id)
        await self.uow.commit()
        return dispatch

    async def login_with_otp(self, *, phone: str, code: str, device: DeviceInfo) -> TokenPair:
        """OTP login (attempt-capped per code; codes are throttled per phone)."""
        customer = await self.customers.get_by_phone(phone)
        if customer is None:
            raise OtpInvalidError()
        await self.otp.verify(OtpPurpose.LOGIN, Channel.SMS, phone, code)
        self._ensure_can_login(customer)
        return await self._start_session(customer, device)

    async def refresh(self, *, refresh_token: str, device: DeviceInfo) -> TokenPair:
        """Rotate a refresh token (reuse detection lives in SessionManager)."""
        return await self.sessions.rotate(AUDIENCE, refresh_token, device)

    async def logout(self, principal: Principal) -> None:
        """Revoke this session and blacklist the presented access token."""
        await self.sessions.end(principal)

    # ------------------------------------------------------------ passwords
    async def forgot_password(self, *, identifier: str) -> OtpDispatch:
        """Send a RESET_PASSWORD OTP to the account's phone (or email, if the identifier is an email)."""
        channel, destination = (Channel.EMAIL, identifier) if "@" in identifier else (Channel.SMS, identifier)
        await self.otp.throttle(OtpPurpose.RESET_PASSWORD, channel, destination)
        customer = await self._find(identifier)
        if customer is None or customer.status != AccountStatus.ACTIVE:
            return self.otp.dispatch_info(destination)
        dispatch = await self.otp.issue(OtpPurpose.RESET_PASSWORD, channel, destination, customer.id)
        await self.uow.commit()
        return dispatch

    async def reset_password(self, *, identifier: str, code: str, new_password: str) -> None:
        """
        Set a new password with a RESET_PASSWORD OTP.

        RULE: bumps token_version and revokes every session (a reset usually means a compromised password).
        """
        customer = await self._find(identifier)
        if customer is None or customer.status != AccountStatus.ACTIVE:
            raise OtpInvalidError()
        channel = Channel.EMAIL if "@" in identifier else Channel.SMS
        await self.otp.verify(OtpPurpose.RESET_PASSWORD, channel, identifier, code)
        customer.password_hash = await self.passwords.hash(new_password)
        await self.sessions.end_all(AUDIENCE, customer.id)
        await self.lockout.reset(AUDIENCE, identifier)
        await self.uow.commit()

    async def change_password(
        self, principal: Principal, *, current_password: str, new_password: str, device: DeviceInfo
    ) -> TokenPair:
        """
        Change password while logged in.

        RULE: every OTHER session dies (token_version bump + revoke all); this device gets a fresh session.
        """
        customer = await self.customers.get_or_raise(principal.subject_id, for_update=True)
        if not await self.passwords.verify_or_dummy(customer.password_hash, current_password):
            security_log.warning(
                "security.password_change_failed", audience=AUDIENCE.value, subject_id=str(customer.id)
            )
            raise InvalidCredentialsError("Current password is incorrect.")
        customer.password_hash = await self.passwords.hash(new_password)
        new_version = await self.sessions.end_all(AUDIENCE, customer.id)
        pair = await self.sessions.start(AUDIENCE, customer.id, new_version, device)
        await self.uow.commit()
        return pair

    async def me(self, principal: Principal) -> Customer:
        """The caller's account."""
        customer = await self.customers.get(principal.subject_id)
        if customer is None:
            raise NotFoundError("Customer not found")
        return customer

    # ------------------------------------------------------------ helpers
    async def _find(self, identifier: str) -> Customer | None:
        if "@" in identifier:
            return await self.customers.get_by_email(identifier)
        return await self.customers.get_by_phone(identifier)

    async def _login_failed(self, identifier: str, reason: str) -> None:
        locked = await self.lockout.record_failure(AUDIENCE, identifier)
        security_log.warning(
            "security.login_failed", audience=AUDIENCE.value, identifier=mask_identifier(identifier), reason=reason
        )
        if locked:
            raise AccountLockedError(retry_after_s=self.settings.LOGIN_LOCKOUT_S)
        raise InvalidCredentialsError()

    @staticmethod
    def _ensure_can_login(customer: Customer) -> None:
        if customer.status == AccountStatus.PENDING_VERIFICATION:
            raise AccountNotVerifiedError()
        if customer.status == AccountStatus.DISABLED:
            raise AccountDisabledError()

    async def _start_session(self, customer: Customer, device: DeviceInfo) -> TokenPair:
        customer.last_login_at = datetime.now(UTC)
        pair = await self.sessions.start(AUDIENCE, customer.id, customer.token_version, device)
        await self.uow.commit()
        return pair
