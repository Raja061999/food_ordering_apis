"""
PURPOSE:    CI guard: fail the job if any REQUIRED test did not actually run (missing from the JUnit report, skipped,
            or deselected). These tests need the runner's Docker CLI (broker restart, promtool) or a real process
            (kill -9 / SIGSTOP); a silent skip would hide that the guarantee is no longer tested.
LAYER:      scripts (CI)
DEPENDS ON: stdlib only
USED BY:    .github/workflows/ci.yml (`uv run python scripts/ci_required_tests.py junit.xml`),
            tests/unit/test_ci_required_tests.py

Exit codes: 0 every required test ran and passed; 1 otherwise (each problem printed).
"""

from __future__ import annotations

import sys
import xml.etree.ElementTree as ET
from pathlib import Path

REQUIRED: tuple[str, ...] = (
    "tests.integration.test_consumer_crash_kafka::test_broker_restart_mid_consume_applies_every_message_exactly_once",
    "tests.integration.test_consumer_crash_kafka::test_kill_9_after_the_side_effect_before_the_commit_gives_exactly_once",
    "tests.infra.test_alert_rules::test_alert_rules_are_valid",
    "tests.infra.test_alert_rules::test_alert_rules_unit_tests_pass",
    "tests.integration.test_scheduler_leader::test_frozen_leader_loses_the_lock_and_runs_nothing_after_resume",
    "tests.integration.test_scheduler_leader::"
    "test_frozen_scheduler_leader_runs_nothing_after_resume_and_the_standby_takes_over",
)


def problems(junit_xml: str, required: tuple[str, ...] = REQUIRED) -> list[str]:
    """Every required test that is missing, skipped, failed or errored in the report."""
    root = ET.fromstring(junit_xml)  # noqa: S314 - trusted input (our own test run)
    outcome: dict[str, str] = {}
    for case in root.iter("testcase"):
        key = f"{case.get('classname')}::{case.get('name')}"
        if case.find("skipped") is not None:
            outcome[key] = "skipped"
        elif case.find("failure") is not None or case.find("error") is not None:
            outcome[key] = "failed"
        else:
            outcome[key] = "passed"
    return [
        f"{test}: {outcome.get(test, 'did not run (missing / deselected)')}"
        for test in required
        if outcome.get(test) != "passed"
    ]


def main(path: str) -> int:
    found = problems(Path(path).read_text())
    for problem in found:
        print(f"REQUIRED TEST NOT RUN: {problem}")
    print(f"required tests: {len(REQUIRED) - len(found)}/{len(REQUIRED)} ran and passed")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
