# Architecture

> **Status:** skeleton. Filled in during Phases 2-12 (kept current as modules land).

## Overview
Modular monolith (FastAPI) + separate worker processes (Kafka consumers, outbox publisher, scheduler).

## Components
- **API** (`app/main.py`): two surfaces mounted on one ASGI app, `/api/v1/customer` and `/api/v1/admin`, each with its own OpenAPI document and (Phase 2) its own JWT audience.
- **Workers** (`workers/`): one process per consumer group (Bulkhead).
- **Data**: PostgreSQL (source of truth), Redis (cache/limits/locks, never a queue), Kafka (only queue), OpenSearch (search read model), S3 (files).

## Request path
`OTel server span -> RequestId -> ServerErrorEnvelope -> AccessLog -> SecurityHeaders -> CORS -> TrustedHost -> HTTPSRedirect -> RateLimit -> BodyLimit -> GZip -> router -> mounted surface`. Rationale in `app/core/middleware/__init__.py`.

## TODO
- C4 diagrams live in `design/03-architecture-c4.md`.
- Module map and dependencies per phase.
