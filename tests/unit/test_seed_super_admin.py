"""The super-admin seed refuses ENV=prod and accepts the password only from the environment."""

from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "seed_super_admin.py"


def _run(*args: str, **env: str) -> subprocess.CompletedProcess[str]:
    base = {k: v for k, v in os.environ.items() if not k.startswith("SUPER_ADMIN_")}
    return subprocess.run(  # noqa: S603 - fixed argv
        [sys.executable, str(SCRIPT), *args],
        cwd=ROOT,
        env={**base, **env},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_refuses_prod() -> None:
    result = _run(ENV="prod", SUPER_ADMIN_EMAIL="a@example.com", SUPER_ADMIN_PASSWORD="x" * 20)
    assert result.returncode == 2
    assert "refuses to run with ENV=prod" in result.stderr


def test_password_cannot_be_passed_on_the_command_line() -> None:
    result = _run("--password", "hunter2-hunter2", ENV="test", SUPER_ADMIN_EMAIL="a@example.com")
    assert result.returncode == 2
    assert "unrecognized arguments" in result.stderr


def test_missing_env_password_is_an_error() -> None:
    result = _run(ENV="test", SUPER_ADMIN_EMAIL="a@example.com")
    assert result.returncode != 0
    assert "SUPER_ADMIN_PASSWORD is not set" in result.stderr + result.stdout


def test_password_is_read_only_from_the_environment() -> None:
    # Static check: the only source of the password in the script is os.environ (via _required).
    tree = ast.parse(SCRIPT.read_text())
    sources = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and getattr(node.func, "id", "") == "_required"
        and node.args
        and isinstance(node.args[0], ast.Constant)
        and node.args[0].value == "SUPER_ADMIN_PASSWORD"
    ]
    assert len(sources) == 1
    add_args = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and getattr(n.func, "attr", "") == "add_argument"]
    assert all("pass" not in ast.unparse(call).lower() or "reset-password" in ast.unparse(call) for call in add_args)
