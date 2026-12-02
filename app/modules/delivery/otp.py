"""
PURPOSE:    The proof-of-delivery code (9a, ADR 0040): 4 digits the CUSTOMER sees once the food is picked up and the
            RIDER types at the door. Derived, not stored: HMAC(pepper, "delivery-otp" | delivery id | attempt) -> 4
            digits, so nothing secret sits in the deliveries table and a reattempt (a new delivery row) gets a new code.
LAYER:      modules / delivery (domain)
DEPENDS ON: core.config (OTP_PEPPER_KEYS: the same rotating key ring as login OTPs), core.security.hashing
USED BY:    delivery.service (verify at deliver), orders customer detail (show while PICKED_UP)

RULES:
  - shown under the ACTIVE pepper; verified against EVERY configured pepper (a key rotation mid-delivery does not
    lock the customer out);
  - wrong codes are counted on the delivery (otp_attempts, under its row lock): DELIVERY_OTP_MAX_ATTEMPTS -> locked,
    a dispatcher confirms the handover instead (audited). 4 digits + 5 tries = a 1-in-2000 guess per delivery;
  - compared in constant time; never logged.
"""

from __future__ import annotations

import hmac
import uuid

from app.common.static_data.delivery import OTP_DIGITS
from app.core.config import Settings
from app.core.security.hashing import hmac_hex


def _code(pepper: str, delivery_id: uuid.UUID, attempt: int) -> str:
    digest = hmac_hex(pepper, "delivery-otp", str(delivery_id), str(attempt))
    return str(int(digest[:12], 16) % 10**OTP_DIGITS).zfill(OTP_DIGITS)


def delivery_code(settings: Settings, delivery_id: uuid.UUID, attempt: int) -> str:
    """The code the customer is shown (active pepper)."""
    _, pepper = settings.active_otp_pepper()
    return _code(pepper, delivery_id, attempt)


def code_matches(settings: Settings, delivery_id: uuid.UUID, attempt: int, typed: str) -> bool:
    """True when `typed` is the code under ANY configured pepper (constant-time compare each)."""
    ok = False
    for pepper in settings.otp_peppers().values():
        ok |= hmac.compare_digest(_code(pepper, delivery_id, attempt), typed)
    return ok
