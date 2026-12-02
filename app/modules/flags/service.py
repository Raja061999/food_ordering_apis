"""
PURPOSE:    FlagService: evaluates feature flags from an IN-PROCESS snapshot (0 DB queries, 0 Redis calls per
            evaluation) and keeps that snapshot fresh in the background; works in the API, in workers and in scripts.
LAYER:      modules / flags (application)
DEPENDS ON: Postgres (feature_flags, loaded whole), Redis (version key + pub/sub nudge; NEVER a queue),
            static_data.feature_flags (registry), modules.flags.evaluator
USED BY:    app.main lifespan (API), workers.runner (workers), modules.coupons.validation, flags routers, scripts

Freshness (ADR 0014):
  - every admin write commits, then INCRs `{env}:flag:v`, PUBLISHes `{env}:flag:changed`, and APPLIES the committed
    state to the handling process's own snapshot immediately (no wait for pub/sub or the poll).
  - other processes: the pub/sub nudge triggers a reload (normal case: milliseconds); a poll of the version key every
    FLAG_POLL_INTERVAL_S catches a lost nudge; an unconditional reload every FLAG_RESYNC_S catches a lost bump or a
    Redis outage. Staleness bound: pub/sub latency normally; <= FLAG_POLL_INTERVAL_S + reload time if a nudge is
    lost; <= FLAG_RESYNC_S while Redis is down.
  - the version is read BEFORE the Postgres load, so a change committed during a load leaves the snapshot "older"
    than the key and the next poll reloads (never a newer state stamped with an older version that hides a change).
Failure policy: Redis or Postgres unreachable -> keep the LAST-KNOWN-GOOD snapshot indefinitely (WARN once per
  failure streak, `feature_flag_refresh_failures_total`, `feature_flag_snapshot_age_seconds` keeps growing). Coded
  defaults ONLY if no snapshot ever loaded. `evaluate()` never raises.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

from pydantic import ValidationError
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.common.static_data.cache_keys import KeyPurpose, infra_key
from app.common.static_data.feature_flags import REGISTRY, FlagDefinition, FlagKey, FlagReason, definition
from app.core.config import Settings
from app.core.logging import get_logger
from app.core.metrics import FEATURE_FLAG_EVALUATIONS, FEATURE_FLAG_REFRESH_FAILURES, FEATURE_FLAG_SNAPSHOT_AGE
from app.modules.auth.revocation import REDIS_ERRORS
from app.modules.flags.evaluator import FlagContext, FlagResult, FlagState, evaluate
from app.modules.flags.models import FeatureFlag
from app.modules.flags.rules import RULES_ADAPTER, compile_rules

log = get_logger()
_UNREGISTERED = "unregistered"


@dataclass(frozen=True, slots=True)
class FlagSnapshot:
    """Immutable: a refresh swaps the whole object (readers never see a half-updated map)."""

    states: Mapping[str, FlagState]
    version: str | None  # value of the Redis version key read BEFORE the load (None: key unset or Redis down)
    loaded_at: float  # time.monotonic()


def state_from_row(row: Any) -> FlagState:
    """DB row -> FlagState. Raises pydantic.ValidationError on invalid rules (the caller skips the row)."""
    return FlagState(
        key=row.key,
        enabled=row.enabled,
        kill_switch=row.kill_switch,
        rollout_bps=row.rollout_bps,
        rules=compile_rules(RULES_ADAPTER.validate_python(row.rules)),
        client_visible=row.client_visible,
        version=row.version,
    )


@dataclass
class _Streak:
    """Log a failure once per streak (not every poll), and the recovery once."""

    failing: dict[str, bool] = field(default_factory=dict)

    def fail(self, source: str, exc: BaseException) -> None:
        FEATURE_FLAG_REFRESH_FAILURES.labels(source=source).inc()
        if not self.failing.get(source):
            self.failing[source] = True
            log.warning(
                "feature_flags.refresh_failed", source=source, error=type(exc).__name__, policy="last_known_good"
            )

    def ok(self, source: str) -> None:
        if self.failing.pop(source, False):
            log.info("feature_flags.refresh_recovered", source=source)


class FlagService:
    """
    PATTERN: Proxy (a local, always-available stand-in for the flag store) + Observer (pub/sub nudge -> reload).

    WHY: flags are read on hot paths (every validate, every app start) and must never add latency or a failure mode:
        evaluation is a dict lookup + a sha256 on an immutable snapshot. Freshness is a background concern.

    HOW TO EXTEND: register the flag in static_data.feature_flags.REGISTRY, then call
        `flags.evaluate(FlagKey.X, FlagContext(subject_id=..., audience=..., outlet_id=...))` where it is needed.
        Evaluate ONCE per business decision and record the outcome when it must stay stable (see coupons validate).

    USED BY: API lifespan, workers.runner, coupons validation, flags routers, scripts (`load_once`).
    """

    def __init__(self, settings: Settings, factory: async_sessionmaker[AsyncSession], redis: Redis) -> None:
        self.settings = settings
        self.factory = factory
        self.redis = redis
        self._snapshot: FlagSnapshot | None = None
        self._reload_lock = asyncio.Lock()
        self._tasks: list[asyncio.Task[None]] = []
        self._streak = _Streak()
        self._unknown_keys: frozenset[str] = frozenset()
        env = settings.ENV.value
        self.version_key = infra_key(env, KeyPurpose.FEATURE_FLAG, "v")
        self.channel = infra_key(env, KeyPurpose.FEATURE_FLAG, "changed")

    # ------------------------------------------------------------ evaluation (request path: no I/O)
    def evaluate(self, key: FlagKey | str, ctx: FlagContext) -> FlagResult:
        """Never raises. Unregistered key -> False (UNREGISTERED); no snapshot ever loaded -> coded default."""
        label = str(key)
        try:
            spec = definition(str(key))
            if spec is None:
                label = _UNREGISTERED
                result = FlagResult(False, FlagReason.UNREGISTERED)
            elif self._snapshot is None:
                result = FlagResult(spec.default, FlagReason.NO_SNAPSHOT)
            else:
                result = evaluate(spec, self._snapshot.states.get(spec.key.value), ctx)
        except Exception as exc:  # noqa: BLE001 - a flag must never break the caller
            log.error("feature_flags.evaluate_failed", flag=label, error=type(exc).__name__)
            spec = definition(str(key))
            result = FlagResult(spec.default if spec else False, FlagReason.ERROR)
        FEATURE_FLAG_EVALUATIONS.labels(flag=label, reason=result.reason.value).inc()
        return result

    def is_on(self, key: FlagKey, ctx: FlagContext) -> bool:
        return self.evaluate(key, ctx).value

    def state(self, key: str) -> FlagState | None:
        return None if self._snapshot is None else self._snapshot.states.get(key)

    @property
    def snapshot(self) -> FlagSnapshot | None:
        return self._snapshot

    def snapshot_age_s(self) -> float | None:
        return None if self._snapshot is None else time.monotonic() - self._snapshot.loaded_at

    # ------------------------------------------------------------ refresh
    async def refresh(self, *, cause: str) -> bool:
        """Reload from Postgres (version read FIRST). Failure keeps the last-known-good snapshot. Never raises."""
        async with self._reload_lock:
            version = await self._read_version()
            try:
                async with self.factory() as session:
                    rows = (await session.execute(select(FeatureFlag))).scalars().all()
            except (SQLAlchemyError, OSError, TimeoutError) as exc:
                self._streak.fail("postgres", exc)
                self._update_age()
                return False
            self._streak.ok("postgres")
            self._snapshot = FlagSnapshot(self._states(rows), version, time.monotonic())
            self._update_age()
            log.debug("feature_flags.reloaded", cause=cause, flags=len(self._snapshot.states), version=version)
            return True

    def apply_local(self, state: FlagState) -> None:
        """
        The process that committed a change applies it AT ONCE (no wait for pub/sub / poll). The snapshot keeps its
        old Redis version, so this process's next poll sees the bumped key and reloads once from Postgres: any change
        made elsewhere in between is picked up, never masked.
        """
        current = self._snapshot
        if current is None:
            return  # never loaded: do not fake a one-flag snapshot; the poll's cold retry loads everything
        states = dict(current.states)
        states[state.key] = state
        self._snapshot = FlagSnapshot(MappingProxyType(states), current.version, current.loaded_at)

    async def announce(self) -> str | None:
        """After COMMIT of a change: bump the version key and nudge every process. Returns the new version."""
        try:
            version = str(await self.redis.incr(self.version_key))
            await self.redis.publish(self.channel, version)
            return version
        except REDIS_ERRORS as exc:
            # Other processes converge through FLAG_RESYNC_S; this process already applied the change locally.
            self._streak.fail("redis_announce", exc)
            return None

    def _states(self, rows: Any) -> Mapping[str, FlagState]:
        states: dict[str, FlagState] = {}
        unknown: set[str] = set()
        for row in rows:
            if definition(row.key) is None:
                unknown.add(row.key)
                continue
            try:
                states[row.key] = state_from_row(row)
            except ValidationError as exc:
                log.warning("feature_flags.invalid_rules", flag=row.key, errors=exc.error_count(), served="default")
        if frozenset(unknown) != self._unknown_keys:  # WARN when the set changes, not on every reload
            self._unknown_keys = frozenset(unknown)
            if unknown:
                log.warning("feature_flags.unregistered_rows_ignored", keys=sorted(unknown))
        return MappingProxyType(states)

    async def _read_version(self) -> str | None:
        try:
            raw = await self.redis.get(self.version_key)
        except REDIS_ERRORS as exc:
            self._streak.fail("redis_poll", exc)
            return None
        self._streak.ok("redis_poll")
        return raw.decode() if isinstance(raw, bytes) else raw

    def _update_age(self) -> None:
        age = self.snapshot_age_s()
        FEATURE_FLAG_SNAPSHOT_AGE.set(-1 if age is None else age)

    # ------------------------------------------------------------ background lifecycle
    async def start(self) -> None:
        """First load (bounded; failure = coded defaults until a later refresh succeeds) + background tasks."""
        try:
            await asyncio.wait_for(self.refresh(cause="startup"), timeout=self.settings.FLAG_STARTUP_LOAD_TIMEOUT_S)
        except TimeoutError as exc:
            self._streak.fail("postgres", exc)
        self._tasks.append(asyncio.create_task(self._poll_loop(), name="flags-poll"))
        if self.settings.FLAG_PUBSUB_ENABLED:
            self._tasks.append(asyncio.create_task(self._pubsub_loop(), name="flags-pubsub"))

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._tasks.clear()

    async def _poll_loop(self) -> None:
        while True:
            await asyncio.sleep(self.settings.FLAG_POLL_INTERVAL_S)
            await self.poll_once()

    async def poll_once(self) -> None:
        """One poll tick: reload if never loaded, if the version moved, or if the resync interval elapsed."""
        snap = self._snapshot
        if snap is None:
            await self.refresh(cause="retry_cold")
            return
        if time.monotonic() - snap.loaded_at >= self.settings.FLAG_RESYNC_S:
            await self.refresh(cause="resync")
            return
        version = await self._read_version()
        if version is not None and version != snap.version:
            await self.refresh(cause="poll")
        self._update_age()

    async def _pubsub_loop(self) -> None:
        backoff = 0.5
        while True:
            try:
                pubsub = self.redis.pubsub()
                await pubsub.subscribe(self.channel)
                self._streak.ok("redis_pubsub")
                backoff = 0.5
                try:
                    while True:
                        message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
                        if message is not None:
                            await self.refresh(cause="pubsub")
                finally:
                    with contextlib.suppress(Exception):
                        await pubsub.aclose()  # type: ignore[no-untyped-call]  # redis-py stub gap
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - reconnect with backoff; the poll covers the gap
                self._streak.fail("redis_pubsub", exc)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30.0)

    # ------------------------------------------------------------ scripts / workers without the lifecycle
    @classmethod
    async def load_once(
        cls, settings: Settings, factory: async_sessionmaker[AsyncSession], redis: Redis
    ) -> FlagService:
        """A loaded service with no background tasks (scripts, one-shot jobs)."""
        service = cls(settings, factory, redis)
        await service.refresh(cause="one_shot")
        return service


def registry_items() -> list[FlagDefinition]:
    """Registry in a stable order (by key)."""
    return sorted(REGISTRY.values(), key=lambda d: d.key.value)
