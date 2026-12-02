"""
PURPOSE:    Replay the main CI job (`.github/workflows/ci.yml`: `pytest -rs -m "not nightly and not scan"`) locally in
            the Linux CI image, against the local docker-compose services, with NO extra deselects: the container gets
            the host's Docker socket and a Linux Docker CLI, and the repo is mounted at the SAME absolute path (tests
            that `docker run -v <repo path>` then resolve on the host), so the Docker-needing tests (broker restart,
            promtool alert rules) run here too, exactly as on GitHub runners.
LAYER:      scripts (dev tooling)
DEPENDS ON: Docker; the compose services up (Postgres, Redis, Kafka, SeaweedFS)
USED BY:    `uv run python scripts/ci_replay.py` (prints pytest's summary; exit code = pytest's); used for every
            phase's "Linux" numbers since 5c Part 0

Also runs `scripts/ci_required_tests.py` on the junit report, like ci.yml.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
IMAGE = "ghcr.io/astral-sh/uv:python3.12-bookworm-slim"
DOCKER_CLI_IMAGE = "docker:27.3.1-cli"  # pinned; only its static Linux binary is used


def main() -> int:
    docker = shutil.which("docker")
    if docker is None:
        raise SystemExit("docker not found on PATH")
    with tempfile.TemporaryDirectory() as tmp:
        cli = Path(tmp) / "docker"
        subprocess.run(  # noqa: S603 - fixed arguments
            [
                docker,
                "run",
                "--rm",
                "-v",
                f"{tmp}:/out",
                "--entrypoint",
                "cp",
                DOCKER_CLI_IMAGE,
                "/usr/local/bin/docker",
                "/out/docker",
            ],
            check=True,
        )
        script = (
            "uv sync -q --frozen && "
            'uv run pytest -rs -m "not nightly and not scan" --junitxml=/tmp/junit.xml -p no:cacheprovider tests/; '
            "rc=$?; uv run python scripts/ci_required_tests.py /tmp/junit.xml || rc=1; exit $rc"
        )
        cmd = [
            docker,
            "run",
            "--rm",
            "--network",
            "host",
            "-e",
            "UV_PROJECT_ENVIRONMENT=/tmp/venv",
            "-e",
            "UV_LINK_MODE=copy",
            "-e",
            "REQUIRE_DB=1",
            "-e",
            "REQUIRE_KAFKA=1",
            "-e",
            "GITHUB_ACTIONS=true",
            "-v",
            "/var/run/docker.sock:/var/run/docker.sock",
            "-v",
            f"{cli}:/usr/local/bin/docker:ro",
            "-v",
            f"{ROOT}:{ROOT}",
            "-w",
            str(ROOT),
            IMAGE,
            "sh",
            "-c",
            script,
        ]
        return subprocess.run(cmd, check=False).returncode  # noqa: S603 - fixed arguments


if __name__ == "__main__":
    sys.exit(main())
