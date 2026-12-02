# 0005. FastAPI native telemetry instead of opentelemetry-instrumentation-fastapi

* Status: Accepted · Date: 2026-10-01 · Code: `app/core/tracing.py::fastapi_telemetry`

## Context
FastAPI >= 0.140 ships native OpenTelemetry server spans. With the contrib `FastAPIInstrumentor` on the root
app, native tracing switched off on the root only, and each mounted surface (`/api/v1/admin`, `/api/v1/customer`)
opened its own SERVER span, parented from HTTP headers, i.e. a **new trace**. Request traces contained no DB spans,
and the root span was named after the mount (`GET /api/v1/admin`). Found with an in-memory span exporter.

## Decision
Use native telemetry on the root (`FastAPI(telemetry=...)`); drop the contrib FastAPI instrumentor. Keep contrib
instrumentors for SQLAlchemy, Redis, httpx and aiokafka. Pin SQLAlchemy to 2.0.x, the range the SQLAlchemy
instrumentor supports (2.1 is silently skipped).

## Consequences
One trace per request, span named with the full route template, `fastapi.dependencies/endpoint/serialization`
child spans, and every SQL/Redis span inside it.
