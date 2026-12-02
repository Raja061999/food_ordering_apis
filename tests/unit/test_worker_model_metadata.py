"""
Every worker process can resolve every foreign key it loads (found by the 9c-3 live run): a model whose FK targets
another module's table must import that model, or a process that never imports the target module fails at its first
flush with NoReferencedTableError. The API and the test suite import every module, so only a FRESH interpreter per
worker entry point can see the gap: one subprocess per worker imports the module and resolves every FK in the metadata.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
WORKERS = sorted(f"workers.{p.stem}" for p in (ROOT / "workers").glob("*.py") if p.stem not in {"__init__", "runner"})
PROBE = """
import importlib, sys
importlib.import_module(sys.argv[1])
from app.common.base.models import Base
unresolved = []
for table in Base.metadata.tables.values():
    for fk in table.foreign_keys:
        try:
            fk.column
        except Exception as exc:  # NoReferencedTableError / NoReferencedColumnError
            unresolved.append(f"{table.name}.{fk.parent.name} -> {fk.target_fullname}: {type(exc).__name__}")
print("\\n".join(unresolved))
sys.exit(1 if unresolved else 0)
"""


@pytest.mark.parametrize("module", WORKERS)
def test_a_worker_process_resolves_every_foreign_key_it_loads(module: str) -> None:
    done = subprocess.run(  # noqa: S603 - fixed interpreter and argv
        [sys.executable, "-c", PROBE, module], cwd=ROOT, capture_output=True, text=True, timeout=120, check=False
    )
    assert done.returncode == 0, f"{module}:\n{done.stdout}{done.stderr[-2000:]}"


def test_the_worker_list_is_not_empty() -> None:
    assert "workers.delivery_worker" in WORKERS and len(WORKERS) >= 10
