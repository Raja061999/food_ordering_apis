"""The flag registry and flag permissions: public aliases are a separate, valid, unique contract never derived from
the internal key; only ADMIN (read + kill) among default roles holds a flag permission."""

from __future__ import annotations

import re

import pytest
from pydantic import ValidationError

from app.common.static_data.default_roles import DEFAULT_ROLES, Role
from app.common.static_data.feature_flags import REGISTRY, FlagKey, definition
from app.common.static_data.permissions_catalogue import EXPLICIT_ONLY, PERMISSION_RENAMES
from app.common.static_data.permissions_catalogue import Permission as P  # noqa: N817 - project convention
from app.modules.flags.rules import RULES_ADAPTER

ALIAS = re.compile(r"^[a-z][a-z0-9_]{2,40}$")
FLAG_PERMS = {P.FEATURE_FLAG_READ, P.FEATURE_FLAG_UPDATE, P.FEATURE_FLAG_KILL}


def test_every_flag_is_registered_under_its_own_key() -> None:
    assert set(REGISTRY) == set(FlagKey)
    for key, spec in REGISTRY.items():
        assert spec.key is key and spec.owner and spec.description and isinstance(spec.default, bool)
    assert definition("no.such_flag") is None


def test_public_names_are_a_separate_valid_unique_contract() -> None:
    aliases = []
    for spec in REGISTRY.values():
        assert spec.client_visible == (spec.public_name is not None), spec.key
        if spec.public_name is None:
            continue
        alias = spec.public_name
        aliases.append(alias)
        assert ALIAS.fullmatch(alias), alias
        raw = spec.key.value
        derived = {raw, raw.replace(".", "_"), raw.replace(".", ""), raw.split(".")[-1], raw.replace(".", "-")}
        assert alias not in derived, f"{alias} looks derived from {raw}"
        for other in REGISTRY.values():  # no internal key (or its parts) leaks into any alias
            for part in (other.key.value, *other.key.value.split(".")):
                assert part not in alias, (alias, part)
    assert len(aliases) == len(set(aliases))


def test_only_admin_holds_flag_permissions_and_never_update() -> None:
    assert FLAG_PERMS <= EXPLICIT_ONLY  # no broad builder (read_only(ALL), by_module) can sweep them in
    for role, spec in DEFAULT_ROLES.items():
        held = spec.permissions & FLAG_PERMS
        if role is Role.SUPER_ADMIN:
            continue  # implicit ALL (bypass)
        if role is Role.ADMIN:
            assert held == {P.FEATURE_FLAG_READ, P.FEATURE_FLAG_KILL}
        else:
            assert held == set(), role
    assert PERMISSION_RENAMES["feature_flag:manage"] == (
        "feature_flag:read",
        "feature_flag:update",
        "feature_flag:kill",
    )


@pytest.mark.parametrize(
    "rules",
    [
        [{"type": "expression", "expr": "user.age > 18"}],  # no expression rules at all
        [{"type": "allowlist", "subject_ids": ["customer-0001"], "extra": 1}],  # no extra fields
        [{"type": "audience", "audiences": ["everyone"]}],
        [{"type": "allowlist", "subject_ids": ["__import__('os')"]}],  # ids are plain tokens
        [{"type": "allowlist", "subject_ids": []}],
        [{"type": "outlet", "outlet_ids": ["not-a-uuid"]}],
        [{"type": "denylist", "subject_ids": ["c" * 8]}] * 21,  # max 20 rules
        "allowlist",
    ],
)
def test_rules_are_data_only(rules: object) -> None:
    with pytest.raises(ValidationError):
        RULES_ADAPTER.validate_python(rules)
