"""Every DB script must load the full model registry: a script that imports only some models fails at runtime
with NoReferencedTableError once a cross-module FK exists (found live: seed_super_admin vs user_roles.outlet_id).
Runs in a FRESH interpreter, because inside pytest the app has already imported every model."""

from __future__ import annotations

import subprocess
import sys

import pytest

from tests.conftest import ROOT

SCRIPTS = (
    "seed_super_admin",
    "seed_rbac",
    "cleanup_uploads",
    "s3_setup",
    "reap_processing",
    "verify_coupon_counters",
    "release_expired_coupons",
    "resume_sagas",
)


@pytest.mark.parametrize("script", SCRIPTS)
def test_script_configures_all_mappers_standalone(script: str) -> None:
    code = (
        "import importlib.util, sys\n"
        f"spec = importlib.util.spec_from_file_location('s', r'{ROOT / 'scripts' / (script + '.py')}')\n"
        "module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)\n"
        # sorted_tables resolves every ForeignKey("table.col") string: exactly what a flush does at runtime
        "from app.common.base.models import Base; Base.metadata.sorted_tables; print('ok')\n"
    )
    result = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, check=False)  # noqa: S603
    assert result.returncode == 0 and result.stdout.strip().endswith("ok"), result.stderr[-2000:]
