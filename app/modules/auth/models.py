"""
PURPOSE:    auth_sessions (ONE row per login: sid is the primary key), refresh_tokens (one row per rotation of that
            session's refresh token) and otp_codes (hashed one-time codes with TTL and attempt cap).
LAYER:      modules / auth (persistence)
DEPENDS ON: common.base.models
USED BY:    modules.auth.sessions, guard, otp, repository; app.db_models

Session model (Phase 2a patch):
  login        -> INSERT auth_sessions (id = sid, the JWT `sid` claim) + INSERT refresh_tokens (first token)
  refresh      -> claim the presented refresh_tokens row (used_at, replaced_by) + INSERT the next one;
                  `sid` never changes, auth_sessions.expires_at slides forward
  revoke       -> ONE UPDATE of auth_sessions.revoked_at kills every refresh token AND access token of the session
  admin auth   -> PK lookup of auth_sessions by sid on every request (no Redis dependency)
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, String, func, text
from sqlalchemy.orm import Mapped, mapped_column

from app.common.base.models import Base, UUIDPrimaryKeyMixin
from app.common.static_data.auth import OtpPurpose
from app.core.surfaces import Surface

_AUDIENCE_CHECK = "audience IN ('" + "', '".join(Surface) + "')"
_PURPOSE_CHECK = "purpose IN ('" + "', '".join(OtpPurpose) + "')"


class AuthSession(UUIDPrimaryKeyMixin, Base):
    """
    One login on one device. `id` IS the JWT `sid`.

    No FK on subject_id: subjects live in two tables (customers, admin_users), discriminated by `audience`.
    """

    __tablename__ = "auth_sessions"

    audience: Mapped[str] = mapped_column(String(16), nullable=False)
    subject_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    device_name: Mapped[str | None] = mapped_column(String(120), default=None)
    ip: Mapped[str | None] = mapped_column(String(45), default=None)
    user_agent: Mapped[str | None] = mapped_column(String(400), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    refreshed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    # Slides forward on every refresh (= expiry of the current refresh token).
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    revoked_reason: Mapped[str | None] = mapped_column(String(32), default=None)

    __table_args__ = (
        CheckConstraint(_AUDIENCE_CHECK, name="audience"),
        # PERF: "my active sessions" list and revoke-all (password change / force logout / deactivation).
        Index(
            "ix_auth_sessions_subject_active",
            "audience",
            "subject_id",
            postgresql_where=text("revoked_at IS NULL"),
        ),
    )


class RefreshToken(UUIDPrimaryKeyMixin, Base):
    """
    One refresh-token generation of a session. `id` is the refresh JWT's `jti`.

    `family_id` equals `session_id` (one family per login); kept as an explicit column so reuse-detection
    queries and logs speak the usual "token family" vocabulary.
    """

    __tablename__ = "refresh_tokens"

    session_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("auth_sessions.id", ondelete="CASCADE"), nullable=False)
    family_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    # SAFETY: only the SHA-256 of the token is stored; a DB leak does not leak usable tokens.
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    # DEFERRABLE: the claim UPDATE sets replaced_by before the successor row is INSERTed (same transaction).
    replaced_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("refresh_tokens.id", ondelete="SET NULL", deferrable=True, initially="DEFERRED"), default=None
    )

    __table_args__ = (
        # PERF: every refresh looks its token up by hash (and the atomic claim UPDATE filters on it).
        Index("uq_refresh_tokens_token_hash", "token_hash", unique=True),
        # PERF: FK index: cascade delete of a session's tokens, "tokens of this session" in investigations.
        Index("ix_refresh_tokens_session_id", "session_id"),
        # PERF: FK index for the self-reference (ON DELETE SET NULL must find referencing rows quickly).
        Index("ix_refresh_tokens_replaced_by", "replaced_by", postgresql_where=text("replaced_by IS NOT NULL")),
    )


class OtpCode(UUIDPrimaryKeyMixin, Base):
    """A one-time code. SAFETY: neither the code nor the destination is stored in plaintext."""

    __tablename__ = "otp_codes"

    purpose: Mapped[str] = mapped_column(String(32), nullable=False)
    channel: Mapped[str] = mapped_column(String(16), nullable=False)
    # HMAC(pepper, channel, destination): lookups by destination without storing the phone/email again.
    destination_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    subject_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    # Which OTP_PEPPER_KEYS entry hashed this row (rotation without stranding in-flight codes).
    key_id: Mapped[str] = mapped_column(String(32), nullable=False)
    # HMAC(pepper[key_id], key_id|otp_id|purpose|channel|destination|code): useless for any other purpose/destination,
    # and a stolen table cannot be brute-forced offline without the pepper.
    code_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)

    __table_args__ = (
        CheckConstraint(_PURPOSE_CHECK, name="purpose"),
        CheckConstraint("attempts >= 0 AND attempts <= max_attempts", name="attempts_bounded"),
        # PERF: "latest active code for this destination + purpose" (verify, and superseding on resend).
        Index(
            "ix_otp_codes_active_lookup",
            "destination_hash",
            "purpose",
            text("created_at DESC"),
            postgresql_where=text("consumed_at IS NULL"),
        ),
    )


class ActionToken(UUIDPrimaryKeyMixin, Base):
    """
    Single-use link token (e.g. admin invite). Only the SHA-256 of the token is stored.

    RULE: usable once (`used_at`), before `expires_at`, for its own `purpose` only. Issuing a new token for the
    same (purpose, subject) consumes the previous unused ones (resend invalidates older links).
    """

    __tablename__ = "action_tokens"

    purpose: Mapped[str] = mapped_column(String(32), nullable=False)
    subject_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    created_by: Mapped[uuid.UUID | None] = mapped_column(default=None)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)

    __table_args__ = (
        CheckConstraint("purpose IN ('admin_invite')", name="purpose"),
        # PERF: accept-invite looks the token up by hash (atomic claim UPDATE filters on it).
        Index("uq_action_tokens_token_hash", "token_hash", unique=True),
        # PERF: resend consumes the subject's pending tokens of that purpose.
        Index(
            "ix_action_tokens_pending",
            "purpose",
            "subject_id",
            postgresql_where=text("used_at IS NULL"),
        ),
    )
