"""
PURPOSE:    structlog configuration: JSON to stdout (console renderer optional in dev), request context injected
            into every line, PII/secret redaction, and the named loggers from SPEC 2.3.
LAYER:      core
DEPENDS ON: structlog, core.context, core.config
USED BY:    app.main (configure_logging at startup), everything that logs (get_logger)

Stdlib logging (uvicorn, sqlalchemy, asyncio) is routed through the same processor chain via
ProcessorFormatter, so third-party lines are JSON with request_id too.
"""

from __future__ import annotations

import logging
import re
import sys
from enum import StrEnum
from typing import Any

import orjson
import structlog
from opentelemetry import trace
from structlog.types import EventDict, Processor, WrappedLogger

from app.core.config import LogFormat, Settings
from app.core.context import get_request_context


class LoggerName(StrEnum):
    """Named loggers (SPEC 2.3). Separate names let ops route/sample/retain them independently."""

    APP = "app"
    ACCESS = "access"
    AUDIT = "audit"
    SECURITY = "security"
    DB_PROFILER = "db.profiler"
    INTEGRATION = "integration"
    CONSUMER = "consumer"


REDACTED = "***"
# SAFETY: never log tokens, passwords, OTPs (SPEC 2.1). Matched against dict keys, case-insensitive.
_SENSITIVE_KEY = re.compile(
    r"pass(word)?|secret|token|otp|authorization|cookie|api[_-]?key|card|cvv|pin\b|signature|private",
    re.IGNORECASE,
)
# SAFETY (5a-1): address PII and the guest-cart token, matched as EXACT key names (so `address_id`, a plain id, stays).
_PII_KEYS = frozenset(
    {
        "line1",
        "line2",
        "landmark",
        "pincode",
        "lat",
        "lng",
        "latitude",
        "longitude",
        "location",
        "guest_token",
        "x-guest-cart",
    }
)


def _sensitive(key: object) -> bool:
    text = str(key)
    return text.lower() in _PII_KEYS or _SENSITIVE_KEY.search(text) is not None


# SAFETY: catch credentials embedded in free text, e.g. a DSN in an exception message.
_URL_CREDENTIALS = re.compile(r"(?P<scheme>[a-z][a-z0-9+.-]*://)(?P<user>[^:/@\s]*):(?P<pw>[^@/\s]+)@", re.I)
_BEARER = re.compile(r"(bearer\s+)[A-Za-z0-9._~+/-]+=*", re.IGNORECASE)


def _redact_value(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: (REDACTED if _sensitive(k) else _redact_value(v)) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_redact_value(v) for v in value]
    if isinstance(value, str):
        value = _URL_CREDENTIALS.sub(r"\g<scheme>\g<user>:" + REDACTED + "@", value)
        return _BEARER.sub(r"\1" + REDACTED, value)
    return value


def redact_sensitive(_: WrappedLogger, __: str, event_dict: EventDict) -> EventDict:
    """Processor: mask values whose key looks sensitive and scrub credentials out of strings."""
    return {key: (REDACTED if _sensitive(key) else _redact_value(value)) for key, value in event_dict.items()}


def add_request_context(_: WrappedLogger, __: str, event_dict: EventDict) -> EventDict:
    """
    Processor: attach request_id/trace_id/span_id/user_id/audience/route/outlet_id.

    trace_id/span_id come from the active OpenTelemetry span when tracing is on (so a log line links straight to
    its Jaeger trace), else from the incoming W3C `traceparent` header captured by RequestIdMiddleware.
    Works outside HTTP requests too (Kafka consumers have a span but no RequestContext).
    """
    span_ctx = trace.get_current_span().get_span_context()
    if span_ctx.is_valid:
        event_dict.setdefault("trace_id", format(span_ctx.trace_id, "032x"))
        event_dict.setdefault("span_id", format(span_ctx.span_id, "016x"))
    ctx = get_request_context()
    if ctx is not None:
        for key, value in ctx.log_fields().items():
            event_dict.setdefault(key, value)
    return event_dict


def _orjson_dumps(obj: Any, default: Any = None) -> str:
    return orjson.dumps(obj, default=default or str).decode()


def configure_logging(settings: Settings) -> None:
    """
    Configure structlog + stdlib logging once per process.

    Params:
        settings: drives level and renderer (JSON vs console).
    """
    shared: list[Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_logger_name,
        structlog.stdlib.add_log_level,
        structlog.processors.TimeStamper(fmt="iso", utc=True, key="ts"),
        add_request_context,
        structlog.processors.StackInfoRenderer(),
        redact_sensitive,
    ]
    renderer: Processor
    if settings.LOG_FORMAT is LogFormat.CONSOLE:
        renderer = structlog.dev.ConsoleRenderer()
    else:
        renderer = structlog.processors.JSONRenderer(serializer=_orjson_dumps)

    # SAFETY: keep the processor LIST IDENTITY stable across reconfigurations. Loggers cached on first use hold a
    # reference to this list; replacing its contents in place means they always run the current chain (and
    # structlog.testing.capture_logs, which also mutates it in place, reaches them too).
    processors = structlog.get_config()["processors"]
    processors[:] = [*shared, structlog.stdlib.ProcessorFormatter.wrap_for_formatter]
    structlog.configure(
        processors=processors,
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,  # PERF: resolve each logger's chain once
    )

    formatter = structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=shared,
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            structlog.processors.format_exc_info,
            renderer,
        ],
    )
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(formatter)

    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(settings.LOG_LEVEL.upper())

    # Our access log replaces uvicorn's; keep uvicorn's error logger but through our formatter.
    for name in ("uvicorn", "uvicorn.error"):
        logging.getLogger(name).handlers = []
        logging.getLogger(name).propagate = True
    logging.getLogger("uvicorn.access").handlers = []
    logging.getLogger("uvicorn.access").propagate = False
    # SQLAlchemy's own echo would duplicate (and leak params past) the profiler.
    logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)


def get_logger(name: LoggerName | str = LoggerName.APP) -> structlog.stdlib.BoundLogger:
    """Return a named structlog logger. Prefer the LoggerName enum over raw strings."""
    logger: structlog.stdlib.BoundLogger = structlog.get_logger(str(name))
    return logger
