"""
PURPOSE:    Principal: the authenticated caller as seen by route handlers (no ORM object, no DB round-trip).
LAYER:      modules / auth
DEPENDS ON: core.surfaces
USED BY:    modules.auth.guard (creates), routers (consume via get_current_customer / get_current_admin)
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from app.core.surfaces import Surface


@dataclass(frozen=True, slots=True)
class Principal:
    """Who is calling, from a fully verified and revocation-checked access token."""

    subject_id: uuid.UUID
    audience: Surface
    session_id: uuid.UUID  # JWT sid = auth_sessions.id (PK, stable across refreshes)
    token_id: str  # JWT jti (for the logout blacklist)
    expires_at: int  # JWT exp (unix seconds)
    token_version: int
