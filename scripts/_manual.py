"""
PURPOSE:    Shared output for the manual job scripts: print the outcome, map it to an exit code.
LAYER:      scripts
DEPENDS ON: scheduler.jobs
USED BY:    scripts/{cleanup_uploads,reap_processing,release_expired_coupons,resume_sagas,prune}.py

Exit codes: 0 succeeded, 1 failed / timed out / lock lost, 2 skipped (the scheduler or another run holds the job lock).
"""

from __future__ import annotations

import json

from app.scheduler.jobs import Outcome
from app.scheduler.models import RunStatus


def report(outcome: Outcome) -> int:
    print(f"status={outcome.status.value}")
    if outcome.result:
        print(json.dumps(outcome.result, indent=2, default=str))
    if outcome.error:
        print(f"error={outcome.error}")
    if outcome.status is RunStatus.SUCCEEDED:
        return 0
    return 2 if outcome.status is RunStatus.SKIPPED else 1
