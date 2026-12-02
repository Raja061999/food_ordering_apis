"""
PURPOSE:    Authentication / authorization errors. Each maps to a stable error code and, for 401s, carries the
            `WWW-Authenticate: Bearer` header (RFC 6750) so clients know to (re-)authenticate.
LAYER:      core / security
DEPENDS ON: core.exceptions, static_data.error_codes
USED BY:    core.security.jwt, modules/auth/*
"""

from __future__ import annotations

from app.common.static_data.error_codes import ErrorCode
from app.core.exceptions import AppError, ConflictError, ForbiddenError, UnauthorizedError


class _BearerChallengeError(UnauthorizedError):
    """401 with a Bearer challenge header."""

    def __init__(self, message: str | None = None) -> None:
        super().__init__(message, headers={"WWW-Authenticate": 'Bearer realm="food-api"'})


class AuthenticationRequiredError(_BearerChallengeError):
    """No credentials supplied."""

    code = ErrorCode.UNAUTHORIZED


class TokenInvalidError(_BearerChallengeError):
    """Bad signature, unknown kid, wrong typ/iss/alg, malformed, missing claims."""

    code = ErrorCode.TOKEN_INVALID


class TokenExpiredError(_BearerChallengeError):
    """`exp` passed (beyond the leeway)."""

    code = ErrorCode.TOKEN_EXPIRED


class TokenRevokedError(_BearerChallengeError):
    """Logged out, session revoked, password changed (token_version bumped) or account disabled."""

    code = ErrorCode.TOKEN_REVOKED


class WrongAudienceError(_BearerChallengeError):
    """A customer token on the admin API or vice versa."""

    code = ErrorCode.WRONG_AUDIENCE


class RefreshTokenReusedError(_BearerChallengeError):
    """An already-rotated refresh token was presented again: the whole session family is revoked."""

    code = ErrorCode.REFRESH_TOKEN_REUSED


class RefreshTokenRotatedError(ConflictError):
    """Lost a concurrent refresh race inside the grace window: retry with the newest token (no revoke)."""

    code = ErrorCode.REFRESH_TOKEN_ROTATED


class InvalidCredentialsError(_BearerChallengeError):
    """Wrong identifier or password. RULE: never reveal which of the two was wrong."""

    code = ErrorCode.INVALID_CREDENTIALS


class AccountLockedError(AppError):
    """Too many failed logins (423 + Retry-After)."""

    code = ErrorCode.ACCOUNT_LOCKED

    def __init__(self, retry_after_s: int) -> None:
        super().__init__(headers={"Retry-After": str(max(1, retry_after_s))})


class AccountDisabledError(ForbiddenError):
    """Account blocked by an admin."""

    code = ErrorCode.ACCOUNT_DISABLED


class InvitePendingError(ForbiddenError):
    """Staff account still INVITED (invite link not accepted)."""

    code = ErrorCode.INVITE_PENDING


class AccountNotVerifiedError(ForbiddenError):
    """Registered but the phone OTP was never verified."""

    code = ErrorCode.ACCOUNT_NOT_VERIFIED


class OtpInvalidError(AppError):
    """Wrong code, or no active code for this destination/purpose."""

    code = ErrorCode.OTP_INVALID


class OtpExpiredError(AppError):
    """Code older than OTP_TTL_S."""

    code = ErrorCode.OTP_EXPIRED


class OtpAttemptsExceededError(AppError):
    """Attempt cap reached; the code is burned and a new one must be requested."""

    code = ErrorCode.OTP_ATTEMPTS_EXCEEDED


class TooManyRequestsError(AppError):
    """Per-identifier throttle (OTP resend cooldown / hourly cap), with Retry-After."""

    code = ErrorCode.RATE_LIMITED

    def __init__(self, retry_after_s: int, message: str | None = None) -> None:
        super().__init__(message, headers={"Retry-After": str(max(1, retry_after_s))})
