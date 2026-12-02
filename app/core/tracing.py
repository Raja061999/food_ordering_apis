"""
PURPOSE:    OpenTelemetry setup (SPEC 2.11): TracerProvider + OTLP/HTTP exporter (Jaeger), and instrumentation for
            FastAPI (native telemetry, incl. mounted surfaces), SQLAlchemy, Redis, httpx and the aiokafka producer.
LAYER:      core (observability)
DEPENDS ON: opentelemetry-sdk, opentelemetry-exporter-otlp-proto-http, opentelemetry-instrumentation-*
USED BY:    app.main (API), workers/* and scripts/* (Kafka processes), core.container (engine instrumentation),
            core.logging (trace_id/span_id in every log line)

Exception to the "no globals" rule: the OTel API resolves `trace.get_tracer()` through a process-global provider
and allows setting it ONCE. `setup_tracing()` is therefore idempotent and called once per process, and the
provider is flushed/shut down in the lifespan (or worker) teardown.
"""

from __future__ import annotations

from typing import Any

from fastapi.telemetry import TelemetryConfig
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.aiokafka import AIOKafkaInstrumentor
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.instrumentation.redis import RedisInstrumentor
from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.sdk.trace.sampling import ParentBased, TraceIdRatioBased
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.config import Settings

_provider: TracerProvider | None = None


def setup_tracing(settings: Settings, *, service_name: str | None = None) -> TracerProvider | None:
    """
    Create and register the global TracerProvider and library instrumentations. No-op when OTEL_ENABLED=false.

    Params:
        service_name: overrides OTEL_SERVICE_NAME (workers use e.g. "food-worker-demo").
    Returns:
        The provider, or None when tracing is disabled.
    """
    global _provider  # noqa: PLW0603 - see module docstring: OTel's provider is process-global by design
    if not settings.OTEL_ENABLED:
        return None
    if _provider is not None:
        return _provider

    resource = Resource.create(
        {
            "service.name": service_name or settings.OTEL_SERVICE_NAME,
            "service.version": settings.APP_VERSION,
            "deployment.environment.name": settings.ENV.value,
        }
    )
    # PERF: ParentBased keeps whole traces together: if the caller sampled, we sample; otherwise ratio applies.
    provider = TracerProvider(resource=resource, sampler=ParentBased(TraceIdRatioBased(settings.OTEL_SAMPLE_RATIO)))
    exporter = OTLPSpanExporter(endpoint=f"{settings.OTEL_EXPORTER_OTLP_ENDPOINT.rstrip('/')}/v1/traces", timeout=5)
    # PERF: batch export off the request path; a dead collector drops spans, it never slows requests.
    provider.add_span_processor(BatchSpanProcessor(exporter))
    trace.set_tracer_provider(provider)

    RedisInstrumentor().instrument(tracer_provider=provider)
    HTTPXClientInstrumentor().instrument(tracer_provider=provider)
    # ASYNC: injects W3C `traceparent` into Kafka headers on send; consumers extract it (messaging.base_consumer).
    AIOKafkaInstrumentor().instrument(tracer_provider=provider)
    _provider = provider
    return provider


def fastapi_telemetry(provider: TracerProvider | None) -> TelemetryConfig:
    """
    Config for FastAPI's NATIVE telemetry (FastAPI >= 0.140), passed to the ROOT app only.

    Why native instead of opentelemetry-instrumentation-fastapi: native telemetry is mount-aware. The root app
    opens the SERVER span and mounted surfaces (/api/v1/customer, /api/v1/admin) reuse it, naming it with the
    full route template (`GET /api/v1/admin/orders/{order_id}`). The contrib instrumentor disables native
    tracing on the root only, so every mounted app started a second, disconnected trace (found in Phase 1b).
    Probes are excluded; metrics/logs stay off until a MeterProvider/LoggerProvider is configured.
    """
    return {
        "tracer_provider": provider,
        "tracing": provider is not None,
        "metrics": False,
        "logs": False,
        "exclude": lambda scope: scope.get("path") == "/health/live",
    }


def instrument_engine(engine: AsyncEngine, provider: TracerProvider | None) -> None:
    """Child spans for every SQL statement on this engine (statement text only, never parameters)."""
    if provider is None:
        return
    SQLAlchemyInstrumentor().instrument(engine=engine.sync_engine, tracer_provider=provider)


def current_trace_ids() -> dict[str, Any]:
    """`trace_id` / `span_id` (hex) of the active span, or {} when there is none."""
    ctx = trace.get_current_span().get_span_context()
    if not ctx.is_valid:
        return {}
    return {"trace_id": format(ctx.trace_id, "032x"), "span_id": format(ctx.span_id, "016x")}


def shutdown_tracing() -> None:
    """Flush buffered spans and stop exporting (call once on process shutdown)."""
    if _provider is not None:
        _provider.shutdown()
