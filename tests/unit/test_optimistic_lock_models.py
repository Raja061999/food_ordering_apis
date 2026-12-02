"""Every model using OptimisticLockMixin must really be versioned by the ORM. A subclass that declares its own plain
`__mapper_args__` shadows the mixin's directive and silently disables optimistic locking (happened to Coupon in 3c-1:
PATCH returned the same `version` forever, so concurrent admin edits could overwrite each other)."""

from __future__ import annotations

import app.db_models  # noqa: F401 - register every model
from app.common.base.models import Base, OptimisticLockMixin


def test_every_optimistic_lock_model_has_a_version_counter() -> None:
    versioned = {m.class_.__name__: m for m in Base.registry.mappers if issubclass(m.class_, OptimisticLockMixin)}
    assert {"Coupon", "Role", "OutletVariantOverride"} <= set(versioned)
    missing = [name for name, m in versioned.items() if m.version_id_col is None or m.version_id_col.name != "version"]
    assert missing == []
