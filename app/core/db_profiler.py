"""
PURPOSE:    App-side DB profiling (SPEC 2.4): per-query fingerprint/duration/rowcount log, per-request
            query_count + total_db_ms, SLOW QUERY warning with the calling service function, and an
            N+1 detector (same fingerprint > N times in one request).
LAYER:      core / infrastructure
DEPENDS ON: SQLAlchemy core events, core.context, core.logging, core.config
USED BY:    app.main lifespan (DbProfiler.attach on the engine, exactly once),
            core.middleware.access_log (reads the counters this module fills)

How it hooks in:
    `before_cursor_execute` / `after_cursor_execute` on `engine.sync_engine`. With the async engine these
    events still fire, inside SQLAlchemy's greenlet bridge. SQLAlchemy copies the driver task's
    contextvars context into that greenlet, so `get_request_context()` returns the live request here.
"""

from __future__ import annotations

import hashlib
import re
import sys
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from types import FrameType
from typing import Any

import greenlet
from sqlalchemy import event
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.engine.interfaces import DBAPICursor, ExecutionContext

from app.core.config import Settings
from app.core.context import get_request_context
from app.core.logging import LoggerName, get_logger
from app.core.metrics import DB_QUERY_DURATION, sql_operation

log = get_logger(LoggerName.DB_PROFILER)

_START_KEY = "food_api_query_start"
_APP_ROOT = str(Path(__file__).resolve().parents[1])  # .../app
_SKIP_CALLER_DIRS = (str(Path(__file__).resolve().parent),)  # skip app/core when locating the caller

# ---------------------------------------------------------------- SQL fingerprinting
_RE_COMMENT = re.compile(r"--[^\n]*|/\*.*?\*/", re.S)
_RE_STRING = re.compile(r"'(?:[^']|'')*'")
_RE_NUMBER = re.compile(r"(?<![\w$])-?\d+(?:\.\d+)?\b")
# asyncpg `$1`, psycopg `%(name)s` / `%s`, sqlite/qmark `?`, named `:name` (but not `::cast`)
_RE_PARAM = re.compile(r"\$\d+|%\(\w+\)s|%s|(?<!:):\w+|\?")
_RE_IN_LIST = re.compile(r"\(\s*\?(?:\s*,\s*\?)+\s*\)")
_RE_WS = re.compile(r"\s+")


def fingerprint(sql: str) -> str:
    """
    Normalize SQL so that the same statement with different literals/params maps to one string.

    `SELECT * FROM t WHERE id = $1` and `... id = 42` both become `SELECT * FROM t WHERE id = ?`,
    and `IN (?, ?, ?)` of any length becomes `IN (?+)`. This is the key the N+1 detector counts.
    """
    text = _RE_COMMENT.sub(" ", sql)
    text = _RE_STRING.sub("?", text)
    text = _RE_PARAM.sub("?", text)
    text = _RE_NUMBER.sub("?", text)
    text = _RE_IN_LIST.sub("(?+)", text)
    return _RE_WS.sub(" ", text).strip()


def fingerprint_id(fp: str) -> str:
    """Short stable id for a fingerprint (handy for grouping in log search)."""
    return hashlib.sha1(fp.encode(), usedforsecurity=False).hexdigest()[:12]


# ---------------------------------------------------------------- parameter masking
def _mask(value: Any) -> Any:
    # SAFETY: strings/bytes may hold PII or secrets -> only their type and length are logged. Floats are masked too
    # (5a-1): money is integer paise, so a float bound to SQL is in practice a coordinate (address location = PII).
    if value is None or isinstance(value, bool | int):
        return value
    if isinstance(value, float):
        return "<float>"
    if isinstance(value, str):
        return f"<str:{len(value)}>"
    if isinstance(value, bytes | bytearray | memoryview):
        return f"<bytes:{len(value)}>"
    return f"<{type(value).__name__}>"


def mask_params(params: Any, executemany: bool) -> Any:
    """Return a log-safe view of bound parameters."""
    if executemany and isinstance(params, Sequence):
        return f"<executemany rows={len(params)}>"
    if isinstance(params, Mapping):
        return {str(k): _mask(v) for k, v in params.items()}
    if isinstance(params, Sequence) and not isinstance(params, str | bytes):
        return [_mask(v) for v in params]
    return _mask(params)


def _is_app_frame(frame: FrameType) -> bool:
    filename = frame.f_code.co_filename
    return filename.startswith(_APP_ROOT) and not filename.startswith(_SKIP_CALLER_DIRS)


def _describe(frame: FrameType) -> str:
    module = Path(frame.f_code.co_filename).relative_to(Path(_APP_ROOT).parent).with_suffix("")
    return f"{'.'.join(module.parts)}:{frame.f_code.co_name}:{frame.f_lineno}"


def find_caller() -> str | None:
    """
    Locate the app function (service/repository/router) that issued the current query, as `module:func:line`.

    Two strategies, because of how SQLAlchemy's async bridge works:
      1. Walk the current stack. Enough for sync engines.
      2. With AsyncSession the cursor events run inside a child greenlet whose stack starts at SQLAlchemy's
         greenlet entry point: the awaiting app coroutines are NOT on it. They are on the PARENT greenlet,
         suspended inside `greenlet_spawn()`. So walk each ancestor greenlet's suspended frame (`gr_frame`).
    Only called on the slow/N+1 path, so normal queries pay nothing for this.
    """
    frame: FrameType | None = sys._getframe(1)
    while frame is not None:
        if _is_app_frame(frame):
            return _describe(frame)
        frame = frame.f_back

    parent = greenlet.getcurrent().parent
    while parent is not None:
        frame = parent.gr_frame
        while frame is not None:
            if _is_app_frame(frame):
                return _describe(frame)
            frame = frame.f_back
        parent = parent.parent
    return None


class DbProfiler:
    """
    Engine-level query profiler. One instance per engine, attached once in the lifespan.

    Params:
        settings: provides DB_SLOW_MS, DB_N_PLUS_ONE_THRESHOLD and whether to log every query.
    """

    def __init__(self, settings: Settings) -> None:
        self.slow_ms = settings.DB_SLOW_MS
        self.n_plus_one_threshold = settings.DB_N_PLUS_ONE_THRESHOLD
        self.log_queries = settings.profiler_logs_queries

    def attach(self, engine: Engine) -> None:
        """
        Register the cursor-execute listeners on a *sync* Engine (use `async_engine.sync_engine`).

        Idempotent: attaching twice does not double-count.
        """
        if event.contains(engine, "before_cursor_execute", self._before):
            return
        event.listen(engine, "before_cursor_execute", self._before)
        event.listen(engine, "after_cursor_execute", self._after)

    def detach(self, engine: Engine) -> None:
        """Remove listeners (used on shutdown/tests so a disposed engine holds no references)."""
        if event.contains(engine, "before_cursor_execute", self._before):
            event.remove(engine, "before_cursor_execute", self._before)
            event.remove(engine, "after_cursor_execute", self._after)

    # ------------------------------------------------------------ listeners
    def _before(
        self,
        conn: Connection,
        cursor: DBAPICursor,
        statement: str,
        parameters: Any,
        context: ExecutionContext | None,
        executemany: bool,
    ) -> None:
        # A stack, not a single value: savepoints / nested executes can interleave on one connection.
        conn.info.setdefault(_START_KEY, []).append(time.perf_counter())

    def _after(
        self,
        conn: Connection,
        cursor: DBAPICursor,
        statement: str,
        parameters: Any,
        context: ExecutionContext | None,
        executemany: bool,
    ) -> None:
        starts: list[float] = conn.info.get(_START_KEY, [])
        if not starts:
            return
        duration_ms = (time.perf_counter() - starts.pop()) * 1000.0
        DB_QUERY_DURATION.labels(operation=sql_operation(statement)).observe(duration_ms / 1000.0)
        fp = fingerprint(statement)
        fp_id = fingerprint_id(fp)
        rowcount = getattr(cursor, "rowcount", -1)

        # STEP 1: per-request counters (read by the access log + X-DB-* headers).
        ctx = get_request_context()
        repeat = 0
        if ctx is not None:
            stats = ctx.db
            stats.query_count += 1
            stats.total_ms += duration_ms
            stats.fingerprints[fp_id] += 1
            repeat = stats.fingerprints[fp_id]

        # STEP 2: optional per-query log line.
        if self.log_queries:
            log.info(
                "db.query",
                fingerprint=fp[:500],
                fingerprint_id=fp_id,
                duration_ms=round(duration_ms, 2),
                rowcount=rowcount,
                params=mask_params(parameters, executemany),
            )

        # STEP 3: slow query -> WARN with the service function that issued it.
        if duration_ms >= self.slow_ms:
            log.warning(
                "db.slow_query",
                fingerprint=fp[:500],
                fingerprint_id=fp_id,
                duration_ms=round(duration_ms, 2),
                threshold_ms=self.slow_ms,
                rowcount=rowcount,
                caller=find_caller(),
            )

        # STEP 4: N+1 detector. Fires exactly once per fingerprint per request, when it crosses N.
        if ctx is not None and repeat == self.n_plus_one_threshold + 1:
            ctx.db.n_plus_one_suspects.append(fp_id)
            log.warning(
                "db.possible_n_plus_one",
                message=f"possible N+1: same query executed more than {self.n_plus_one_threshold} times",
                fingerprint=fp[:500],
                fingerprint_id=fp_id,
                threshold=self.n_plus_one_threshold,
                caller=find_caller(),
            )
