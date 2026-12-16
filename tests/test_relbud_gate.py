"""RELBUD-001: the ritual measurement and the ceiling it is held to."""

from __future__ import annotations

import importlib.util
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "relbud_gate", REPO_ROOT / "scripts" / "checks" / "relbud-gate.py"
)
assert _spec and _spec.loader
gate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gate)

MEASURED = {"measured_sum_s": 100.0, "ceiling_s": 125.0, "steps": {}}


def test_a_measurement_inside_its_ceiling_passes():
    assert gate.check({"release": {"ceiling_s": 125.0}}, MEASURED) == []


def test_no_measurement_fails():
    assert gate.check({"release": {"ceiling_s": 125.0}}, None)


def test_a_null_ceiling_fails_rather_than_passing_vacuously():
    assert gate.check({"release": {"ceiling_s": None}}, MEASURED)


def test_a_ritual_over_its_ceiling_fails():
    over = {**MEASURED, "measured_sum_s": 130.0}
    assert gate.check({"release": {"ceiling_s": 125.0}}, over)


def test_the_newest_measurement_is_read(tmp_path: Path):
    (tmp_path / "release-ritual-v0.2.0.json").write_text("{}")
    (tmp_path / "release-ritual-v0.10.0.json").write_text("{}")
    assert gate.latest_measurement(tmp_path).name == "release-ritual-v0.10.0.json"
