"""
PURPOSE:    Targeting rules of a feature flag: a closed set of DATA shapes (Pydantic discriminated union), validated on
            every write and on every snapshot load. No expressions, no eval, no code: only membership tests.
LAYER:      modules / flags (domain)
DEPENDS ON: pydantic, static_data.feature_flags
USED BY:    modules.flags (evaluator, service, admin schemas)
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, RootModel, StringConstraints, TypeAdapter

from app.common.static_data.feature_flags import MAX_RULE_IDS, MAX_RULES, Audience

SubjectId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{8,64}$")]


class _Rule(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class AllowlistRule(_Rule):
    """These subjects always get the flag ON (after kill / enabled / denylist)."""

    type: Literal["allowlist"]
    subject_ids: list[SubjectId] = Field(min_length=1, max_length=MAX_RULE_IDS)


class DenylistRule(_Rule):
    """These subjects always get the SAFE default (checked before the allowlist)."""

    type: Literal["denylist"]
    subject_ids: list[SubjectId] = Field(min_length=1, max_length=MAX_RULE_IDS)


class AudienceRule(_Rule):
    """Only these audiences are eligible (e.g. logged-in customers, not anonymous visitors)."""

    type: Literal["audience"]
    audiences: list[Audience] = Field(min_length=1, max_length=len(Audience))


class OutletRule(_Rule):
    """Only requests in the context of these outlets are eligible."""

    type: Literal["outlet"]
    outlet_ids: list[uuid.UUID] = Field(min_length=1, max_length=MAX_RULE_IDS)


Rule = Annotated[AllowlistRule | DenylistRule | AudienceRule | OutletRule, Field(discriminator="type")]


class FlagRules(RootModel[list[Rule]]):
    root: list[Rule] = Field(default_factory=list, max_length=MAX_RULES)


RULES_ADAPTER = TypeAdapter(FlagRules)


@dataclass(frozen=True, slots=True)
class CompiledRules:
    """Rules flattened into sets for O(1) checks at evaluation time. `None` = no rule of that kind (match all)."""

    allow: frozenset[str]
    deny: frozenset[str]
    audiences: frozenset[Audience] | None
    outlets: frozenset[str] | None


def compile_rules(rules: FlagRules) -> CompiledRules:
    allow: set[str] = set()
    deny: set[str] = set()
    audiences: set[Audience] | None = None
    outlets: set[str] | None = None
    for rule in rules.root:
        if isinstance(rule, AllowlistRule):
            allow.update(rule.subject_ids)
        elif isinstance(rule, DenylistRule):
            deny.update(rule.subject_ids)
        elif isinstance(rule, AudienceRule):
            audiences = (audiences or set()) | set(rule.audiences)
        else:
            outlets = (outlets or set()) | {str(o) for o in rule.outlet_ids}
    return CompiledRules(
        allow=frozenset(allow),
        deny=frozenset(deny),
        audiences=frozenset(audiences) if audiences is not None else None,
        outlets=frozenset(outlets) if outlets is not None else None,
    )
