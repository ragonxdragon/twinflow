"""Which modes of a sensor catalog a detector's guess stands for."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from twinflow.sensors import SensorCatalog, load_sensor_catalog, sensor_mode_compatibility

REPO_ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture(scope="module")
def shipped() -> SensorCatalog:
    roadmap = yaml.safe_load((REPO_ROOT / "roadmap.yaml").read_text(encoding="utf-8"))
    phases = [phase["id"] for phase in roadmap["phases"]]
    return load_sensor_catalog(REPO_ROOT / "catalog" / "sensors", phases=phases)


def _with_mode(catalog: SensorCatalog, type_id: str, **changes: str) -> SensorCatalog:
    """The catalog with one more mode on an entry: its last one, with `changes`."""
    entries = tuple(
        replace(
            entry,
            failure_modes=(*entry.failure_modes, replace(entry.failure_modes[-1], **changes)),
        )
        if entry.type_id == type_id
        else entry
        for entry in catalog.entries
    )
    return replace(catalog, entries=entries)


def test_the_shipped_catalog_has_one_class_with_two_modes_on_two_types(shipped):
    assert sensor_mode_compatibility(shipped) == {
        "held_at_rail": ("register_stalled",),
        "register_stalled": ("held_at_rail",),
    }
    # No type declares two modes of one class, so on one device a guess that
    # is a mode of the shipped catalog stands for itself alone.
    for entry in shipped.entries:
        classes = [mode.catalog_id for mode in entry.failure_modes]
        assert len(classes) == len(set(classes)), entry.type_id


def test_a_guess_stands_for_every_other_mode_of_its_class(shipped):
    catalog = _with_mode(
        shipped, "rtd_pt100", mode_id="slow_drift", catalog_id="F-DEV-DRIFT", kind="drift"
    )

    rule = sensor_mode_compatibility(catalog)

    assert rule["slow_drift"] == ("excess_drift",)
    assert rule["excess_drift"] == ("slow_drift",)
    assert "calibration_loss" not in rule


def test_a_guess_that_is_no_mode_takes_the_class_its_caller_gives(shipped):
    rule = sensor_mode_compatibility(
        shipped, {"held_value": "F-DEV-STUCK", "mean_shift": "F-DEV-DRIFT"}
    )

    assert rule["held_value"] == ("held_at_rail", "register_stalled")
    assert rule["mean_shift"] == ("excess_drift",)
    assert list(rule) == sorted(rule)
    declared = {guess: modes for guess, modes in rule.items() if guess.endswith(("rail", "led"))}
    assert declared == sensor_mode_compatibility(shipped)


def test_one_mode_id_on_two_types_of_one_class_is_one_mode(shipped):
    catalog = _with_mode(shipped, "rotary_encoder_incremental", mode_id="held_at_rail")

    assert sensor_mode_compatibility(catalog) == sensor_mode_compatibility(shipped)


def test_what_the_rule_refuses(shipped):
    with pytest.raises(ValueError, match="'excess_drift' is a sensor fault mode, of the class"):
        sensor_mode_compatibility(shipped, {"excess_drift": "F-DEV-STUCK"})
    with pytest.raises(ValueError, match="no sensor fault mode of the class 'F-DEV-GHOST'"):
        sensor_mode_compatibility(shipped, {"ghost": "F-DEV-GHOST"})
    # One id for two classes leaves a guess of it with no one class.
    two = _with_mode(shipped, "rotary_encoder_incremental", mode_id="excess_drift")
    with pytest.raises(ValueError, match="'excess_drift' is of two fault classes"):
        sensor_mode_compatibility(two)
