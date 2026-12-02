"""
PURPOSE:    Request/response schemas for feature flags (admin management + explain; customer flag map).
LAYER:      modules / flags (API contract)
DEPENDS ON: pydantic, static_data.feature_flags, modules.flags.rules
USED BY:    modules.flags.router_admin, router_customer

RULE: kill-switch state changes ONLY through POST /{key}/kill and /{key}/unkill. FlagUpdateRequest has
      `extra="forbid"`, so a PATCH carrying `kill_switch` is a 422, never silently applied or ignored.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, StringConstraints

from app.common.static_data.feature_flags import BPS_DENOMINATOR, Audience, FlagReason, SubjectKind
from app.modules.flags.rules import FlagRules

Reason = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=3, max_length=500),
]
Version = Annotated[StrictInt, Field(ge=1, description="The `version` you read (optimistic lock; 409 when stale)")]
RolloutBps = Annotated[StrictInt, Field(ge=0, le=BPS_DENOMINATOR, description="0..10000 (2500 = 25 %)")]


class _Request(BaseModel):
    model_config = ConfigDict(extra="forbid")


class FlagCreateRequest(_Request):
    """Store state for a REGISTERED flag (created disabled, 0 %)."""

    key: Annotated[str, StringConstraints(max_length=64)]
    reason: Reason


class FlagUpdateRequest(_Request):
    """Partial update. Kill state is NOT accepted here (use /kill and /unkill): sending `kill_switch` is a 422."""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "examples": [{"version": 3, "reason": "Ramp to 25 % after a clean 5 % day", "rollout_bps": 2500}]
        },
    )

    version: Version
    reason: Reason
    enabled: StrictBool | None = None
    rollout_bps: RolloutBps | None = None
    rules: FlagRules | None = Field(default=None, description="Replaces ALL rules (allowlist/denylist/audience/outlet)")
    client_visible: StrictBool | None = Field(
        default=None, description="Hide / show a client-visible flag (only flags registered as client_visible)"
    )


class KillRequest(_Request):
    """Emergency: `version` is OPTIONAL (no re-fetch during an incident); if sent, it is still checked."""

    reason: Reason
    version: Version | None = None


class VersionedReasonRequest(_Request):
    version: Version
    reason: Reason


class FlagOut(BaseModel):
    key: str
    description: str
    owner: str
    subject: SubjectKind
    default: bool = Field(description="The SAFE value (served when killed, disabled, unknown or unloaded)")
    public_name: str | None = Field(description="Customer-facing alias (client_visible flags only); an API contract")
    configured: bool = Field(description="false = no stored state yet: every evaluation serves `default`")
    enabled: bool
    kill_switch: bool
    rollout_bps: int
    rules: list[dict[str, Any]]
    client_visible: bool
    version: int | None
    updated_at: datetime | None


class FlagChangeOut(BaseModel):
    action: str
    reason: str
    actor_id: uuid.UUID | None
    actor_audience: str
    before: dict[str, Any] | None
    after: dict[str, Any]
    version_after: int
    created_at: datetime


class FlagDetailOut(FlagOut):
    history: list[FlagChangeOut] = Field(description="Latest changes first (max 20)")


class ExplainOut(BaseModel):
    key: str
    value: bool
    reason: FlagReason
    bucket: int | None = Field(description="0..9999; ON when bucket < rollout_bps (only for percentage outcomes)")
    rollout_bps: int | None
    subject_kind: SubjectKind
    subject_used: str | None
    audience: Audience
    snapshot_version: str | None = Field(description="Redis version this process's snapshot was loaded at")
    snapshot_age_s: float | None


class CustomerFlagsOut(BaseModel):
    """Only client-visible flags, by public alias, sorted by alias. Values only: no rules, percentages or reasons."""

    model_config = ConfigDict(json_schema_extra={"examples": [{"flags": {"show_offers_banner": True}}]})

    flags: dict[str, bool]
