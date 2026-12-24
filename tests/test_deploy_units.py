"""Deployment units: the web process owns the background jobs, not systemd timers."""

from __future__ import annotations

import configparser
import os
import pwd
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _unit(name: str) -> configparser.ConfigParser:
    parser = configparser.ConfigParser(strict=False)
    parser.read(ROOT / "deploy" / name)
    return parser


def test_web_unit_has_no_periodic_maintenance_hook():
    web = _unit("strength-coach-web.service")["Service"]
    assert "ExecStartPost" not in web
    assert web["ExecStart"].endswith("tools/start_web.sh")


@pytest.mark.parametrize(
    "unit",
    (
        "strength-analytics-maintenance.service",
        "strength-analytics-maintenance.timer",
        "strength-cardio-link.service",
        "strength-cardio-link.timer",
        "strength-plan-pregeneration.service",
        "strength-plan-pregeneration.timer",
        "10-strength-coach-maintenance.rules",
    ),
)
def test_periodic_strength_job_units_are_not_shipped(unit):
    assert not (ROOT / "deploy" / unit).exists()


def test_mcp_unit_passes_the_database_before_the_subcommand():
    service = _unit("strength-intelligence-mcp.service")["Service"]
    start = service["ExecStart"]
    # --db is a global CLI option. After the subcommand argparse rejects it and the unit exits.
    assert start.index("--db") < start.index("intelligence serve")
    assert start.endswith("intelligence.local.yaml")


INSTALLER = ROOT / "deploy" / "install-intelligence-mcp.sh"


def _run_installer(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(INSTALLER), *args], capture_output=True, text=True, check=False
    )


def test_mcp_installer_renders_the_host_unit():
    result = _run_installer("--print")
    assert result.returncode == 0, result.stderr
    unit = result.stdout
    assert "ExecStart=" in unit
    # A wrong option order makes argparse reject the unit at startup.
    assert unit.index("--db") < unit.index("intelligence serve")
    assert f"WorkingDirectory={ROOT}" in unit
    assert "NoNewPrivileges=true" in unit
    assert "ProtectHome=read-only" in unit
    expected_user = os.environ.get("SUDO_USER") or pwd.getpwuid(
        os.stat(ROOT).st_uid
    ).pw_name
    assert f"User={expected_user}" in unit


def test_mcp_installer_refuses_without_root():
    if os.geteuid() == 0:
        pytest.skip("running as root; the refusal path cannot be exercised")
    result = _run_installer()
    assert result.returncode != 0
    assert "root" in (result.stdout + result.stderr).lower()
