"""QS-001: the quickstart's verdict, and one real run of it.

The real run is marked slow: it exports the commit and installs it into a
fresh environment, which is the thing being measured.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "quickstart", REPO_ROOT / "scripts" / "demo" / "quickstart.py"
)
assert _spec and _spec.loader
quickstart = importlib.util.module_from_spec(_spec)
sys.modules["quickstart"] = quickstart
_spec.loader.exec_module(quickstart)


def test_the_budget_is_the_gates_three_hundred_seconds():
    assert quickstart.BUDGET_S == 300.0


def test_a_run_inside_the_budget_passes():
    passed, line = quickstart.verdict([12.0, 14.0])
    assert passed
    assert "stdev" in line


def test_one_run_over_the_budget_fails_the_set():
    passed, _ = quickstart.verdict([12.0, 301.0])
    assert not passed


def test_one_run_reports_no_deviation_rather_than_zero():
    _, line = quickstart.verdict([12.0])
    assert "not measured" in line


def test_the_published_steps_install_then_run_the_demo():
    assert [name for name, _ in quickstart.STEPS] == ["install", "demo"]
    assert "--frozen" in quickstart.STEPS[0][1]


def test_the_clean_environment_carries_nothing_pointing_at_this_checkout(monkeypatch):
    monkeypatch.setenv("VIRTUAL_ENV", "/somewhere")
    assert "VIRTUAL_ENV" not in quickstart.clean_environment()


@pytest.mark.slow
def test_the_quickstart_clears_its_budget_from_a_clean_export():
    assert quickstart.main([]) == 0
