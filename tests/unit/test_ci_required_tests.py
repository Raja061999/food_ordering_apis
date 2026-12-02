"""The CI guard fails on a skipped, missing or failed required test, and passes when all of them ran."""

from __future__ import annotations

from scripts.ci_required_tests import REQUIRED, problems


def _report(cases: dict[str, str]) -> str:
    body = []
    for key, state in cases.items():
        classname, name = key.split("::")
        inner = {"skipped": "<skipped/>", "failed": "<failure/>", "passed": ""}[state]
        body.append(f'<testcase classname="{classname}" name="{name}">{inner}</testcase>')
    return f"<testsuites><testsuite>{''.join(body)}</testsuite></testsuites>"


def test_all_required_ran() -> None:
    assert problems(_report(dict.fromkeys(REQUIRED, "passed"))) == []


def test_skipped_missing_and_failed_are_reported() -> None:
    cases = dict.fromkeys(REQUIRED, "passed")
    cases[REQUIRED[0]] = "skipped"
    cases[REQUIRED[2]] = "failed"
    del cases[REQUIRED[3]]
    found = problems(_report(cases))
    assert [f.split(": ")[1] for f in found] == ["skipped", "failed", "did not run (missing / deselected)"]
