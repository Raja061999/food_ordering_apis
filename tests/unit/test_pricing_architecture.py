"""
Architecture rules of app/pricing (5a-2): pure (no DB / cache / HTTP / broker client anywhere in its import
closure) and integer money only (no float literal, no float(), no true division `/`). Mutation-checked: adding
`x = 0.5` or `import redis` to any pricing module fails these tests.
"""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import pytest

PRICING = Path(__file__).resolve().parents[2] / "app" / "pricing"
FORBIDDEN = ("sqlalchemy", "redis", "httpx", "aiokafka", "asyncpg", "fakeredis")
FILES = sorted(PRICING.glob("*.py"))


def test_package_has_modules() -> None:
    assert {p.name for p in FILES} >= {"snapshot.py", "calculators.py", "pipeline.py", "builder.py", "tax.py"}


@pytest.mark.parametrize("path", FILES, ids=lambda p: p.name)
def test_no_forbidden_import_in_source(path: Path) -> None:
    tree = ast.parse(path.read_text())
    for node in ast.walk(tree):
        names: list[str] = []
        if isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module:
            names = [node.module]
        for name in names:
            assert name.split(".")[0] not in FORBIDDEN, f"{path.name} imports {name}"


def test_import_closure_is_pure() -> None:
    """Importing the engine in a FRESH interpreter must not load any I/O client, even transitively."""
    code = (
        "import sys, app.pricing.engine, app.pricing.hashing;"
        f"bad = sorted(m for m in sys.modules if m.split('.')[0] in {FORBIDDEN!r});"
        "print(','.join(bad))"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)  # noqa: S603
    assert out.stdout.strip() == "", f"pricing pulls in: {out.stdout.strip()}"


@pytest.mark.parametrize("path", FILES, ids=lambda p: p.name)
def test_integer_money_only(path: Path) -> None:
    tree = ast.parse(path.read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, float):
            pytest.fail(f"{path.name}:{node.lineno} float literal {node.value!r}")
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "float":
            pytest.fail(f"{path.name}:{node.lineno} float() call")
        if isinstance(node, (ast.BinOp, ast.AugAssign)) and isinstance(node.op, ast.Div):
            pytest.fail(f"{path.name}:{node.lineno} true division `/` (use // with explicit rounding)")
