"""
PURPOSE:    Authentication enums: account status, OTP purposes, JWT token types.
LAYER:      common / static_data
DEPENDS ON: stdlib only
USED BY:    modules/auth, modules/customers, modules/admin_users, core.security.jwt
"""

from __future__ import annotations

from enum import StrEnum


class AccountStatus(StrEnum):
    """Lifecycle of a customer or admin account."""

    PENDING_VERIFICATION = "PENDING_VERIFICATION"  # registered, phone OTP not yet verified
    INVITED = "INVITED"  # staff account created by an admin; becomes ACTIVE when the invite is accepted
    ACTIVE = "ACTIVE"
    DISABLED = "DISABLED"  # blocked by an admin; every token is rejected


class OtpPurpose(StrEnum):
    """What an OTP authorizes. RULE: an OTP is only valid for the purpose it was issued for."""

    REGISTER = "REGISTER"
    LOGIN = "LOGIN"
    RESET_PASSWORD = "RESET_PASSWORD"
    ADMIN_RESET_PASSWORD = "ADMIN_RESET_PASSWORD"
    ADMIN_2FA = "ADMIN_2FA"
    CHANGE_CONTACT = "CHANGE_CONTACT"  # sent to the NEW phone / email; bound to that destination (5a-1)
    REAUTH = "REAUTH"  # fresh proof of identity for a destructive action (account deletion, 5a-1)
    POS_WALLET = "POS_WALLET"  # 7c-2: the customer allows a wallet payment at the counter (sent to their phone)


class TokenType(StrEnum):
    """JWT `typ` claim. RULE: an endpoint accepts exactly one type (a refresh token is never an access token)."""

    ACCESS = "access"
    REFRESH = "refresh"
    TWO_FACTOR = "2fa"  # short-lived admin login challenge


class SessionRevokeReason(StrEnum):
    """Why a session ended (auth_sessions.revoked_reason)."""

    LOGOUT = "LOGOUT"
    REFRESH_REUSE = "REFRESH_REUSE"
    REVOKED_BY_USER = "REVOKED_BY_USER"
    ALL_SESSIONS = "ALL_SESSIONS"  # password change / reset, force logout, deactivation


class ActionTokenPurpose(StrEnum):
    """Single-use link tokens (action_tokens.purpose). RULE: a token is valid only for its own purpose."""

    ADMIN_INVITE = "admin_invite"
