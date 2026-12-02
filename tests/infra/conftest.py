"""
PURPOSE:    Infra tests run against the docker-compose services (not testcontainers: the dev machine cannot run a
            second stack). Each test module declares the services it needs; missing services -> skipped, not failed.
LAYER:      tests
DEPENDS ON: running compose profiles (core for Postgres/Redis, messaging for Kafka)
USED BY:    `uv run pytest -m infra`
"""

from __future__ import annotations

import os
import socket
from urllib.parse import urlparse

import pytest

from app.core.config import Settings


def reachable(host: str, port: int) -> bool:
    """TCP connect probe (0.5 s)."""
    try:
        with socket.create_connection((host, port), timeout=0.5):
            return True
    except OSError:
        return False


@pytest.fixture(scope="session")
def live_settings() -> Settings:
    """Settings from the developer's .env (real compose endpoints)."""
    return Settings()


def require_postgres(settings: Settings) -> None:
    """Skip unless the compose Postgres answers."""
    url = urlparse(settings.DATABASE_URL.get_secret_value().replace("+asyncpg", ""))
    if not reachable(url.hostname or "localhost", url.port or 5432):
        pytest.skip("Postgres not reachable (docker compose --profile core up -d)")


REQUIRE_KAFKA = os.environ.get("REQUIRE_KAFKA") == "1"


def require_kafka(settings: Settings) -> None:
    """
    Skip unless the compose Kafka answers. With REQUIRE_KAFKA=1 (CI) an unreachable broker FAILS the test instead,
    so a green run can never mean "the Kafka tests silently did not run".
    """
    host, _, port = settings.KAFKA_BOOTSTRAP_SERVERS.split(",")[0].partition(":")
    if not reachable(host, int(port or 9092)):
        if REQUIRE_KAFKA:
            pytest.fail(f"Kafka not reachable at {settings.KAFKA_BOOTSTRAP_SERVERS} (REQUIRE_KAFKA=1)")
        pytest.skip("Kafka not reachable (docker compose --profile messaging up -d)")
