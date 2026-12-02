"""
PURPOSE:    Feature-flag administration: create state for a registered flag, update (rollout / rules / enabled /
            visibility), kill, unkill, revert, history, explain.
LAYER:      modules / flags (application service)
DEPENDS ON: modules.flags (models, service, evaluator), modules.audit (@audit_log)
USED BY:    modules.flags.router_admin

RULES:
  - only REGISTERED keys can be created / changed (404 FLAG_UNKNOWN otherwise).
  - kill state changes ONLY via kill (turn ON; feature_flag:kill) and unkill (turn OFF; feature_flag:update). Kill
    takes an OPTIONAL version (emergency: no re-fetch; a supplied version is still checked); killing a killed flag is
    409 and writes nothing. Unkill / update / revert require the current version (409 STALE_VERSION).
  - every write: optimistic version check under a row lock, one append-only flag_changes row + @audit_log in the SAME
    transaction, then AFTER COMMIT: apply to this process's snapshot immediately, bump + publish for the others.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select

from app.common.base.service import BaseService
from app.common.retry import retry_on_transient_db
from app.common.static_data.error_codes import ErrorCode
from app.common.static_data.feature_flags import FlagDefinition, definition
from app.core.exceptions import AppError, InvalidInputError, StaleVersionError
from app.core.uow import UnitOfWork
from app.modules.audit.decorator import audit_log
from app.modules.auth.principal import Principal
from app.modules.flags.evaluator import FlagContext, FlagResult
from app.modules.flags.models import FeatureFlag, FlagChange
from app.modules.flags.rules import FlagRules
from app.modules.flags.service import FlagService, state_from_row

STATE_FIELDS = ("enabled", "kill_switch", "rollout_bps", "rules", "client_visible")


class FlagUnknownError(AppError):
    code = ErrorCode.FLAG_UNKNOWN


class FlagNotConfiguredError(AppError):
    code = ErrorCode.FLAG_NOT_CONFIGURED


class FlagExistsError(AppError):
    code = ErrorCode.FLAG_EXISTS


class FlagAlreadyKilledError(AppError):
    code = ErrorCode.FLAG_ALREADY_KILLED


class FlagNotKilledError(AppError):
    code = ErrorCode.FLAG_NOT_KILLED


class FlagNothingToRevertError(AppError):
    code = ErrorCode.FLAG_NOTHING_TO_REVERT


def flag_state_dict(row: FeatureFlag) -> dict[str, Any]:
    return {f: getattr(row, f) for f in STATE_FIELDS} | {"version": row.version}


class FlagAdminService(BaseService):
    """Flag use cases for one admin (route-level permissions already checked)."""

    def __init__(self, uow: UnitOfWork, flags: FlagService, actor: Principal) -> None:
        super().__init__(uow)
        self.flags = flags
        self.actor = actor

    # ------------------------------------------------------------ reads
    @staticmethod
    def registered(key: str) -> FlagDefinition:
        spec = definition(key)
        if spec is None:
            raise FlagUnknownError()
        return spec

    async def rows(self) -> dict[str, FeatureFlag]:
        return {r.key: r for r in (await self.uow.session.scalars(select(FeatureFlag))).all()}

    async def row(self, key: str, *, lock: bool = False) -> FeatureFlag | None:
        stmt = select(FeatureFlag).where(FeatureFlag.key == key)
        if lock:
            stmt = stmt.with_for_update().execution_options(populate_existing=True)
        return (await self.uow.session.scalars(stmt)).one_or_none()

    async def history(self, key: str, limit: int = 20) -> list[FlagChange]:
        stmt = (
            select(FlagChange)
            .where(FlagChange.flag_key == key)
            .order_by(FlagChange.created_at.desc(), FlagChange.id.desc())
            .limit(limit)
        )
        return list((await self.uow.session.scalars(stmt)).all())

    def explain(self, key: str, ctx: FlagContext) -> tuple[FlagDefinition, FlagResult]:
        """What THIS process's snapshot answers for (flag, subject): value, reason, bucket."""
        return self.registered(key), self.flags.evaluate(key, ctx)

    # ------------------------------------------------------------ writes
    @retry_on_transient_db()  # version-guarded: re-running after a deadlock is safe
    @audit_log("feature_flag.create", entity="feature_flag", entity_arg="key", snapshot="_snapshot")
    async def create(self, *, key: str, reason: str) -> FeatureFlag:
        spec = self.registered(key)
        if await self.row(key) is not None:
            raise FlagExistsError()
        row = FeatureFlag(
            key=key,
            description=spec.description,
            enabled=False,
            kill_switch=False,
            rollout_bps=0,
            rules=[],
            client_visible=spec.client_visible,
            created_by=self.actor.subject_id,
        )
        self.uow.session.add(row)
        await self.uow.session.flush()
        self._record(row, "create", reason, before=None)
        return row

    @retry_on_transient_db()  # version-guarded: re-running after a deadlock is safe
    @audit_log("feature_flag.update", entity="feature_flag", entity_arg="key", snapshot="_snapshot")
    async def update(self, *, key: str, version: int, reason: str, changes: dict[str, Any]) -> FeatureFlag:
        spec = self.registered(key)
        row = await self._locked(key)
        self._check_version(row, version)
        if changes.get("client_visible") and not spec.client_visible:
            raise InvalidInputError("This flag is not registered as client_visible; it cannot be exposed.")
        if "rules" in changes:
            changes["rules"] = FlagRules.model_validate(changes["rules"]).model_dump(mode="json")
        before = flag_state_dict(row)
        for name, value in changes.items():
            setattr(row, name, value)
        return await self._commit_change(row, "update", reason, before)

    @retry_on_transient_db()  # version-guarded: re-running after a deadlock is safe
    @audit_log("feature_flag.kill", entity="feature_flag", entity_arg="key", snapshot="_snapshot")
    async def kill(self, *, key: str, reason: str, version: int | None) -> FeatureFlag:
        """Turn the kill switch ON (safe value for everyone). One-directional; version optional."""
        spec = self.registered(key)
        row = await self.row(key, lock=True)
        if row is None:  # no stored state yet: store it KILLED (safe, and visible in history)
            row = FeatureFlag(
                key=key,
                description=spec.description,
                enabled=False,
                kill_switch=True,
                rollout_bps=0,
                rules=[],
                client_visible=spec.client_visible,
                created_by=self.actor.subject_id,
            )
            self.uow.session.add(row)
            await self.uow.session.flush()
            self._record(row, "kill", reason, before=None)
            return row
        if version is not None:
            self._check_version(row, version)
        if row.kill_switch:
            raise FlagAlreadyKilledError()  # nothing written, nothing audited
        before = flag_state_dict(row)
        row.kill_switch = True
        return await self._commit_change(row, "kill", reason, before)

    @retry_on_transient_db()  # version-guarded: re-running after a deadlock is safe
    @audit_log("feature_flag.unkill", entity="feature_flag", entity_arg="key", snapshot="_snapshot")
    async def unkill(self, *, key: str, reason: str, version: int) -> FeatureFlag:
        self.registered(key)
        row = await self._locked(key)
        self._check_version(row, version)
        if not row.kill_switch:
            raise FlagNotKilledError()
        before = flag_state_dict(row)
        row.kill_switch = False
        return await self._commit_change(row, "unkill", reason, before)

    @retry_on_transient_db()  # version-guarded: re-running after a deadlock is safe
    @audit_log("feature_flag.revert", entity="feature_flag", entity_arg="key", snapshot="_snapshot")
    async def revert(self, *, key: str, reason: str, version: int) -> FeatureFlag:
        """Back to the state BEFORE the latest change (a revert is itself a change: reverting twice re-applies)."""
        self.registered(key)
        row = await self._locked(key)
        self._check_version(row, version)
        latest = await self.history(key, limit=1)
        if not latest or latest[0].before is None:
            raise FlagNothingToRevertError()
        before = flag_state_dict(row)
        for name in STATE_FIELDS:
            setattr(row, name, latest[0].before[name])
        return await self._commit_change(row, "revert", reason, before)

    # ------------------------------------------------------------ internals
    async def _locked(self, key: str) -> FeatureFlag:
        row = await self.row(key, lock=True)
        if row is None:
            raise FlagNotConfiguredError()
        return row

    @staticmethod
    def _check_version(row: FeatureFlag, version: int) -> None:
        if row.version != version:
            raise StaleVersionError()

    async def _commit_change(self, row: FeatureFlag, action: str, reason: str, before: dict[str, Any]) -> FeatureFlag:
        row.updated_by = self.actor.subject_id
        await self.uow.session.flush()  # the ORM version counter moves here (UPDATE ... WHERE version = :seen)
        self._record(row, action, reason, before=before)
        return row

    def _record(self, row: FeatureFlag, action: str, reason: str, *, before: dict[str, Any] | None) -> None:
        after = flag_state_dict(row)
        self.uow.session.add(
            FlagChange(
                flag_key=row.key,
                action=action,
                actor_id=self.actor.subject_id,
                actor_audience=self.actor.audience.value,
                reason=reason,
                before=before,
                after=after,
                version_after=row.version,
            )
        )
        state = state_from_row(row)
        flags = self.flags

        async def propagate() -> None:
            flags.apply_local(state)  # this process: immediately after COMMIT
            await flags.announce()  # other processes: version bump + pub/sub nudge

        self.uow.after_commit(propagate)

    async def _snapshot(self, key: str) -> dict[str, Any] | None:
        row = await self.row(key)
        return None if row is None else {"key": key, **flag_state_dict(row)}
