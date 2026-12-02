"""The Prometheus alert rules parse (promtool check rules) and behave (promtool test rules: no-leader gap, a standby's
default gauge, three failures in a row). Runs promtool from the pinned Prometheus image; needs Docker."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
ALERTS = ROOT / "docker" / "prometheus" / "alerts"
IMAGE = "prom/prometheus:v3.13.4"


def _promtool(*args: str) -> subprocess.CompletedProcess[str]:
    if shutil.which("docker") is None:
        pytest.skip("docker CLI not available")
    return subprocess.run(
        ["docker", "run", "--rm", "-v", f"{ALERTS}:/a:ro", "-w", "/a", "--entrypoint", "promtool", IMAGE, *args],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


# file -> rules (6a: payments, 8c-2: inventory)
RULE_FILES = {
    "scheduler-retention.yml": 11,
    "checkout.yml": 5,
    "payments.yml": 5,
    "inventory.yml": 5,  # 8c-3b: + MenuOverlayDrift
    # 9b-1: RiderLocationPartitionMissing; 9c-1: RiderCashVarianceSpike / HeldTooLong / Drift; 9c-2a: RiderEarningsDrift
    # / RiderEarningsWaitingForCard; 9c-2b-2: RiderPayoutStuck / RiderPayoutFailures
    "delivery.yml": 8,
    "notifications.yml": 2,  # 10a-1: NotificationsStuck / NotificationProviderFailing
}


def test_alert_rules_are_valid() -> None:
    for name, count in RULE_FILES.items():
        result = _promtool("check", "rules", name)
        assert result.returncode == 0, result.stdout + result.stderr
        assert f"SUCCESS: {count} rules found" in result.stdout, (name, result.stdout)


def test_alert_rules_unit_tests_pass() -> None:
    for name in RULE_FILES:
        result = _promtool("test", "rules", name.replace(".yml", ".test.yml"))
        assert result.returncode == 0, (name, result.stdout + result.stderr)
