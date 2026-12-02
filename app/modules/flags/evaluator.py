"""
PURPOSE:    Pure feature-flag evaluation: (definition, state, context) -> value + reason. No I/O, no clock, no
            randomness.
LAYER:      modules / flags (domain)
DEPENDS ON: static_data.feature_flags, modules.flags.rules
USED BY:    modules.flags.service (request path, via the in-process snapshot), admin `explain`, tests

Order (first match wins; every result carries a FlagReason):
  kill_switch -> not enabled -> no subject -> denylist -> allowlist -> targeting (audience, outlet) -> percentage
  -> default.   ON = `not definition.default`; every other outcome serves the SAFE default.
Bucketing: int(sha256("{flag_key}:{subject_id}")) mod 10000, compared with rollout_bps. sha256, never Python's
  hash() (randomized per process), so every process, host and language computes the same bucket. The INTERNAL key
  salts the hash: two flags bucket independently, and renaming a customer-facing alias changes nothing.
  Raising rollout_bps only ADDS subjects (bucket < bps is monotonic in bps).
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

from app.common.static_data.feature_flags import (
    BPS_DENOMINATOR,
    Audience,
    FlagDefinition,
    FlagReason,
    SubjectKind,
)
from app.modules.flags.rules import CompiledRules


def bucket(flag_key: str, subject_id: str) -> int:
    """Stable bucket 0..9999 for (flag, subject)."""
    digest = hashlib.sha256(f"{flag_key}:{subject_id}".encode()).hexdigest()
    return int(digest, 16) % BPS_DENOMINATOR


@dataclass(frozen=True, slots=True)
class FlagState:
    """One flag's configuration as loaded from `feature_flags` (rules already validated + compiled)."""

    key: str
    enabled: bool
    kill_switch: bool
    rollout_bps: int
    rules: CompiledRules
    client_visible: bool
    version: int


@dataclass(frozen=True, slots=True)
class FlagContext:
    """
    Who is asking. `subject_id`: customer id (logged in) or the client's stable device id (anonymous); `outlet_id`:
    the outlet in context (the subject of OUTLET flags). Never a random per-request value.
    """

    subject_id: str | None = None
    audience: Audience = Audience.SYSTEM
    outlet_id: str | None = None


@dataclass(frozen=True, slots=True)
class FlagResult:
    value: bool
    reason: FlagReason
    bucket: int | None = None  # admin `explain` only; never shown to customers


def evaluate(  # noqa: PLR0911 - one return per step of the documented evaluation order
    definition: FlagDefinition, state: FlagState | None, ctx: FlagContext
) -> FlagResult:
    """See the module docstring for the order."""
    safe = definition.default
    if state is None:
        return FlagResult(safe, FlagReason.NOT_CONFIGURED)
    if state.kill_switch:
        return FlagResult(safe, FlagReason.KILL_SWITCH)
    if not state.enabled:
        return FlagResult(safe, FlagReason.DISABLED)
    subject = ctx.outlet_id if definition.subject is SubjectKind.OUTLET else ctx.subject_id
    if not subject:
        return FlagResult(safe, FlagReason.NO_SUBJECT)
    rules = state.rules
    if subject in rules.deny:
        return FlagResult(safe, FlagReason.DENYLIST)
    if subject in rules.allow:
        return FlagResult(not safe, FlagReason.ALLOWLIST)
    if rules.audiences is not None and ctx.audience not in rules.audiences:
        return FlagResult(safe, FlagReason.TARGETING_MISS)
    if rules.outlets is not None and (ctx.outlet_id is None or ctx.outlet_id not in rules.outlets):
        return FlagResult(safe, FlagReason.TARGETING_MISS)
    b = bucket(definition.key, subject)
    if b < state.rollout_bps:
        return FlagResult(not safe, FlagReason.ROLLOUT_IN, b)
    return FlagResult(safe, FlagReason.ROLLOUT_OUT, b)
