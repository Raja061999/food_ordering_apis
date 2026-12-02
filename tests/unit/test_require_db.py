"""REQUIRE_DB=1 turns "Postgres unavailable" from a skip into a FAILURE, so CI cannot go green by skipping db tests."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TARGET = "tests/integration/test_auth_admin.py::test_admin_route_without_token_is_401"
DEAD_DB = "postgresql+asyncpg://nobody:nobody@127.0.0.1:1/none"  # port 1: nothing listens


def _run(require_db: bool) -> subprocess.CompletedProcess[str]:
    # The nested run must not inherit CI-only switches (the CI Kafka guard would judge the nested 1-test session).
    inherited = {k: v for k, v in os.environ.items() if k not in {"GITHUB_ACTIONS", "REQUIRE_KAFKA", "REQUIRE_CLAMAV"}}
    env = {**inherited, "DATABASE_URL": DEAD_DB, "MIGRATION_DATABASE_URL": DEAD_DB}
    env.pop("REQUIRE_DB", None)
    if require_db:
        env["REQUIRE_DB"] = "1"
    return subprocess.run(  # noqa: S603 - fixed argv
        [sys.executable, "-m", "pytest", "-q", "-rs", "-p", "no:cacheprovider", TARGET],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def test_unreachable_db_is_skipped_on_a_dev_machine() -> None:
    result = _run(require_db=False)
    assert result.returncode == 0, result.stdout
    assert "SKIPPED" in result.stdout and "Postgres unavailable" in result.stdout


def test_unreachable_db_fails_the_run_when_required() -> None:
    result = _run(require_db=True)
    assert result.returncode != 0
    assert "REQUIRE_DB=1 but Postgres is unavailable" in result.stdout
