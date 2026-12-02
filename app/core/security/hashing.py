"""
PURPOSE:    Small hashing helpers with the right primitive for each job:
              - sha256_hex: refresh tokens at rest (high-entropy secrets: a fast hash is enough and indexable)
              - hmac_hex:   OTP codes and identifier keys (low entropy: needs a secret pepper, else a stolen table
                            is brute-forced offline in milliseconds: 10^6 possible codes)
              - constant_time_equals: every secret comparison
              - mask_phone / mask_email: what may appear in logs and responses
LAYER:      core / security
DEPENDS ON: stdlib hashlib/hmac
USED BY:    modules/auth (sessions, otp, lockout), notifications senders
"""

from __future__ import annotations

import hashlib
import hmac


def sha256_hex(value: str) -> str:
    """SHA-256 of a high-entropy secret (refresh token)."""
    return hashlib.sha256(value.encode()).hexdigest()


def hmac_hex(key: str, *parts: str) -> str:
    """HMAC-SHA256(key, parts joined by NUL). NUL separation prevents ('ab','c') == ('a','bc') collisions."""
    return hmac.new(key.encode(), "\x00".join(parts).encode(), hashlib.sha256).hexdigest()


def constant_time_equals(a: str, b: str) -> bool:
    """SAFETY: compare secrets without leaking the mismatch position through timing."""
    return hmac.compare_digest(a.encode(), b.encode())


def mask_phone(phone: str) -> str:
    """`+919876543201` -> `+91******01`."""
    if len(phone) <= 5:
        return "***"
    return f"{phone[:3]}{'*' * (len(phone) - 5)}{phone[-2:]}"


def mask_email(email: str) -> str:
    """`priya@example.com` -> `p***@example.com`."""
    local, at, domain = email.partition("@")
    return f"{local[:1]}***{at}{domain}" if at else "***"


def mask_identifier(identifier: str) -> str:
    """Mask a phone or email for logs."""
    return mask_email(identifier) if "@" in identifier else mask_phone(identifier)
