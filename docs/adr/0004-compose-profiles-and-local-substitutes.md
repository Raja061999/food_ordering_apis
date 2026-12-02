# 0004. Compose profiles and local substitutes (PostGIS image, SeaweedFS)

* Status: Accepted · Date: 2026-10-01 · Code: `docker-compose.yml`, `docker/postgres/Dockerfile`

## Context
The full stack does not fit comfortably on the development laptop at once. The official `postgis/postgis` image
is amd64-only (emulated on Apple Silicon). MinIO no longer publishes community images to Docker Hub.

## Decision
1. Compose **profiles**: `core` (Postgres, Redis, S3), `messaging` (Kafka, UI), `search` (OpenSearch),
   `observability` (Jaeger, Prometheus, Grafana). `COMPOSE_PROFILES=core` by default. RAM per profile in README.
2. Build our own Postgres image: `postgres:15-bookworm` + PGDG `postgresql-15-postgis-3` (native arm64,
   first-party packages).
3. **SeaweedFS** as the local S3-compatible store, accessed only through the `StorageProvider` adapter.

## Consequences
* Each phase states the profiles it needs. Infra tests skip when their services are down.
* SeaweedFS must support what Phase 3 uses (multipart upload, presigned part URLs, ListParts, abort, ranged GET).
  If a gap appears, the adapter isolates it; LocalStack S3 is the fallback.
* Production targets AWS S3 / RDS PostGIS; local substitutes never leak into code.
