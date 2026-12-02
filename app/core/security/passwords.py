"""
PURPOSE:    Argon2id password hashing (OWASP-recommended) run off the event loop, with transparent rehash on login
            and a constant-time path for unknown users.
LAYER:      core / security
DEPENDS ON: argon2-cffi, anyio, core.config
USED BY:    modules/auth services; built once in the AppContainer

PERF: Argon2id with 64 MiB / t=3 costs ~50 ms CPU by design. It runs in a worker thread (anyio.to_thread) so one
login never blocks every other request on the event loop.
"""

from __future__ import annotations

import anyio
from argon2 import PasswordHasher, Type
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from app.core.config import Settings


class PasswordService:
    """
    Hash / verify passwords.

    SAFETY: `verify_or_dummy(None, password)` verifies against a precomputed dummy hash so "unknown user" and
    "wrong password" take the same time (no account enumeration via timing).
    """

    def __init__(self, settings: Settings) -> None:
        self._hasher = PasswordHasher(
            time_cost=settings.ARGON2_TIME_COST,
            memory_cost=settings.ARGON2_MEMORY_KIB,
            parallelism=settings.ARGON2_PARALLELISM,
            type=Type.ID,
        )
        self._dummy_hash = self._hasher.hash("dummy-password-for-timing-equalization")

    async def hash(self, password: str) -> str:
        """Argon2id hash (salt included in the encoded string)."""
        return await anyio.to_thread.run_sync(self._hasher.hash, password)

    async def verify(self, password_hash: str, password: str) -> bool:
        """True if `password` matches. Never raises for a mismatch or a malformed stored hash."""

        def _verify() -> bool:
            try:
                return self._hasher.verify(password_hash, password)
            except (VerifyMismatchError, VerificationError, InvalidHashError):
                return False

        return await anyio.to_thread.run_sync(_verify)

    async def verify_or_dummy(self, password_hash: str | None, password: str) -> bool:
        """Verify, or burn the same CPU against a dummy hash when there is no user / no password set."""
        if password_hash is None:
            await self.verify(self._dummy_hash, password)
            return False
        return await self.verify(password_hash, password)

    def needs_rehash(self, password_hash: str) -> bool:
        """True when the stored hash used weaker/older parameters; rehash after a successful login."""
        return self._hasher.check_needs_rehash(password_hash)
