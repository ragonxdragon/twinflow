"""The physics-versus-device rule scored against faults injected with their cause recorded.

Section 5.25 of docs/design/iot-fleet.md asks for the rule as code and for its
measured accuracy. `tools/measure_rf_diagnosis.py` is the measurement, and this
file runs it: ten kinds of fault, sixty doors each, and the verdict of
`twinflow.sensors.diagnose` on every door whose read rate fell under its
chart's lower limit.

What falsifies it: a fault that carries a hardware reading and is not put down
to the device, a fault that arrives with a change of load and is not put down
to physics, a published score that is not this code's output, or a fault that
writes a channel it has no business writing.

One miss is held here on purpose. A cable that loses power without reflecting
it changes nothing the rule can read but the link, and the rule takes it for a
physics problem. The test that says so fails on the day that stops being true.
"""

from __future__ import annotations

import dataclasses
import importlib.util
import json
import sys
from pathlib import Path

import pytest

from twinflow.rng import generator_for
from twinflow.sensors import (
    Cause,
    Orientation,
    TagPose,
    Vec3,
    check_zone,
    mismatch_loss_db,
    reflection_from_vswr,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
TOOL = REPO_ROOT / "tools" / "measure_rf_diagnosis.py"
ARTIFACT = REPO_ROOT / "artifacts" / "measured" / "rf_diagnosis_accuracy.json"

PHYSICS_FAULTS = (
    "antenna_knocked",
    "pallet_build_changed",
    "conveyor_sped_up",
    "rf_noise_raised",
    "tag_stock_changed",
)
DEVICE_FAULTS = (
    "connector_degraded",
    "cable_lossy",
    "reader_overheating",
    "reboot_loop",
    "reader_degraded",
)


def _load():
    spec = importlib.util.spec_from_file_location("measure_rf_diagnosis", TOOL)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


tool = _load()


@pytest.fixture(scope="module")
def record() -> dict:
    return tool.measure()


def row(record: dict, fault: str) -> dict:
    return next(entry for entry in record["faults"] if entry["fault"] == fault)


# ------------------------------------------------------------- the measurement


def test_the_measurement_is_ten_faults_of_sixty_doors_each(record):
    assert [entry["fault"] for entry in record["faults"]] == [*PHYSICS_FAULTS, *DEVICE_FAULTS]
    assert all(entry["cases"] == 60 for entry in record["faults"])
    assert record["cases"] == 600
    assert {entry["fault"]: entry["injected"] for entry in record["faults"]} == {
        **dict.fromkeys(PHYSICS_FAULTS, "physics"),
        **dict.fromkeys(DEVICE_FAULTS, "device"),
    }


def test_the_score_is_the_right_verdicts_over_the_flagged_doors(record):
    assert record["flagged"] == sum(entry["flagged"] for entry in record["faults"])
    assert record["right"] == sum(entry[entry["injected"]] for entry in record["faults"])
    assert record["value"] == round(record["right"] / record["flagged"], 2)
    for entry in record["faults"]:
        assert entry["physics"] + entry["device"] + entry["undetermined"] == entry["flagged"]


def test_every_kind_of_fault_is_flagged_often_enough_to_score(record):
    """A fault the chart never catches would be scored on nothing."""
    assert all(entry["flagged"] >= 30 for entry in record["faults"])


# ---------------------------------------------------------------- what it shows


@pytest.mark.parametrize("fault", ["connector_degraded", "reader_overheating", "reboot_loop"])
def test_a_fault_with_a_hardware_reading_is_always_put_down_to_the_device(record, fault):
    entry = row(record, fault)
    assert entry["device"] == entry["flagged"]


@pytest.mark.parametrize("fault", ["pallet_build_changed", "conveyor_sped_up"])
def test_a_fault_that_arrives_with_a_change_of_load_is_put_down_to_physics(record, fault):
    entry = row(record, fault)
    assert entry["physics"] >= 0.9 * entry["flagged"]


def test_every_physics_fault_is_more_often_right_than_wrong(record):
    for fault in PHYSICS_FAULTS:
        entry = row(record, fault)
        assert entry["physics"] > entry["device"] + entry["undetermined"], fault


def test_a_uniformly_degraded_reader_is_put_down_to_the_device_by_the_link_alone(record):
    entry = row(record, "reader_degraded")
    assert entry["device"] > entry["physics"] + entry["undetermined"]


def test_a_lossy_cable_with_no_reflection_is_the_rules_known_miss(record):
    """Fails when the rule starts catching it, and the documentation is then out of date."""
    entry = row(record, "cable_lossy")
    assert entry["physics"] > entry["device"]
    assert entry["accuracy"] < 0.5


def test_the_list_is_right_more_often_than_a_plain_count_of_the_seven_rows(record):
    assert record["right"] > record["plain_majority_of_seven_rows"]["right"]


def test_no_single_signal_is_right_as_often_as_the_rule(record):
    for entry in record["signals"]:
        if entry["observed"] >= 100:
            assert entry["share"] < record["right"] / record["flagged"], entry["signal"]


def test_both_causes_are_scored_and_neither_is_right_by_default(record):
    by_cause = record["accuracy_by_cause"]
    assert 0.5 < by_cause["physics"] < 1.0
    assert 0.5 < by_cause["device"] < 1.0


# ------------------------------------------------------------------- the faults


def working(seed: int = 3):
    return tool._draw_conditions(generator_for("tests.rf_diagnosis.door", base_seed=seed))


def inject(fault, conditions, seed: int = 3):
    return fault(conditions, generator_for("tests.rf_diagnosis.fault", base_seed=seed))


@pytest.mark.parametrize("name", PHYSICS_FAULTS)
def test_a_physics_fault_writes_no_hardware_channel(name):
    fault = next(entry[2] for entry in tool.FAULTS if entry[0] == name)
    before = working()
    after = inject(fault, before)
    assert after != before
    assert after.vswr == before.vswr
    assert after.temperature_c == before.temperature_c
    assert (after.fault_reboots, after.downtime, after.round_multiplier) == (0, 0.0, 1.0)
    assert [antenna.cable_loss_db for antenna in after.zone.antennas] == [
        antenna.cable_loss_db for antenna in before.zone.antennas
    ]
    assert after.zone.inventory_round_rate_hz == before.zone.inventory_round_rate_hz


@pytest.mark.parametrize("name", DEVICE_FAULTS)
def test_a_device_fault_leaves_the_air_and_the_load_alone(name):
    fault = next(entry[2] for entry in tool.FAULTS if entry[0] == name)
    before = working()
    after = inject(fault, before)
    assert after != before
    assert after.poses == before.poses
    assert after.tag == before.tag
    assert (after.speed_mps, after.build) == (before.speed_mps, before.build)
    assert after.zone.noise_floor_dbm == before.zone.noise_floor_dbm
    assert [antenna.boresight for antenna in after.zone.antennas] == [
        antenna.boresight for antenna in before.zone.antennas
    ]


def test_a_degraded_connector_costs_the_power_its_own_reflection_implies():
    before = working()
    after = inject(tool.connector_degraded, before)
    ports = [
        port
        for port, (was, now) in enumerate(zip(before.vswr, after.vswr, strict=True))
        if now != was
    ]
    assert len(ports) == 1
    port = ports[0]
    assert 1.85 < after.vswr[port] < 9.01
    lost = after.zone.antennas[port].cable_loss_db - before.zone.antennas[port].cable_loss_db
    expected = mismatch_loss_db(reflection_from_vswr(after.vswr[port])) - mismatch_loss_db(
        reflection_from_vswr(before.vswr[port])
    )
    assert lost == pytest.approx(expected)
    assert lost > 0


def test_a_lossy_cable_moves_no_reading_but_the_link():
    before = working()
    after = inject(tool.cable_lossy, before)
    lost = [
        now.cable_loss_db - was.cable_loss_db
        for was, now in zip(before.zone.antennas, after.zone.antennas, strict=True)
    ]
    assert sorted(lost)[-1] >= 3.0
    assert sum(1 for loss in lost if loss) == 1
    assert after.vswr == before.vswr
    assert after.temperature_c == before.temperature_c


def test_the_two_reader_faults_move_the_reading_they_are_named_for():
    before = working()
    hot = inject(tool.reader_overheating, before)
    assert 15.0 <= hot.temperature_c - before.temperature_c <= 30.0
    assert hot.zone.inventory_round_rate_hz < 0.5 * before.zone.inventory_round_rate_hz + 1e-9
    looping = inject(tool.reboot_loop, before)
    assert 3 <= looping.fault_reboots <= 20
    assert 0.2 <= looping.downtime <= 0.6


def test_every_door_drawn_is_one_a_site_may_switch_on():
    for seed in range(20):
        zone = working(seed).zone
        assert all(verdict.compliant for verdict in check_zone(zone))


# --------------------------------------------------------------- the observation


def test_a_tag_is_banded_by_the_angle_of_its_dipole_to_the_lane():
    def band(azimuth_deg: float, elevation_deg: float = 0.0) -> int:
        return tool.orientation_band(
            TagPose(
                position_m=Vec3(5.0, 0.0, 1.0),
                orientation=Orientation(azimuth_deg=azimuth_deg, elevation_deg=elevation_deg),
            )
        )

    assert [band(azimuth) for azimuth in (0.0, 29.0, 31.0, 59.0, 61.0, 90.0)] == [0, 0, 1, 1, 2, 2]
    assert band(180.0) == 0
    assert band(0.0, elevation_deg=90.0) == 2


def test_a_window_counts_every_tag_of_every_pallet_and_a_down_reader_reads_nothing():
    conditions = working()
    seen = tool.observe(conditions, generator_for("tests.rf_diagnosis.window", base_seed=1))
    assert sum(band.passes for band in seen.window.bands) == tool.WINDOW_PASSES * tool.PALLET_TAGS
    assert len(seen.window.port_reads) == len(conditions.zone.antennas)
    assert len(seen.pass_read_rates) == tool.WINDOW_PASSES

    down = dataclasses.replace(conditions, downtime=1.0)
    dark = tool.observe(down, generator_for("tests.rf_diagnosis.window", base_seed=1))
    assert dark.window.read_rate == 0.0
    assert dark.window.port_reads == tuple(0 for _ in conditions.zone.antennas)
    assert dark.window.rssi_mean_dbm is None


def test_the_lower_limit_is_three_standard_errors_under_the_rate():
    assert tool.lower_control_limit(0.8, 2400) == pytest.approx(0.8 - 3 * (0.16 / 2400) ** 0.5)


def test_the_load_correlation_is_taken_over_chart_points_of_twenty_passes():
    assert tool._chart_points([1.0] * 20 + [0.0] * 20) == [1.0, 0.0]
    conditions = working()
    before = tool.observe(conditions, generator_for("tests.rf_diagnosis.before", base_seed=1))
    faster = tool.conveyor_sped_up(
        conditions, generator_for("tests.rf_diagnosis.fault", base_seed=1)
    )
    after = tool.observe(faster, generator_for("tests.rf_diagnosis.after", base_seed=1))
    assert tool.load_correlation(before, before) is not None
    assert tool.load_correlation(before, after) is not None


# -------------------------------------------------------------- the publication


def test_the_committed_artifact_is_what_this_code_measures(record):
    published = json.loads(ARTIFACT.read_text(encoding="utf-8"))
    assert published["tool"] == "tools/measure_rf_diagnosis.py"
    for key in ("value", "run_id", "seed", "cases", "flagged", "right", "faults", "signals"):
        assert published[key] == record[key], key


def test_one_seed_is_one_measurement_and_another_seed_is_another():
    first = tool.measure(seed=7, cases_per_fault=2)
    again = tool.measure(seed=7, cases_per_fault=2)
    other = tool.measure(seed=8, cases_per_fault=2)
    assert first == again
    assert first["run_id"] != other["run_id"]


def test_the_tool_writes_the_record_it_measured(record, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(tool, "measure", lambda **_: record)
    out = tmp_path / "nested" / "rf_diagnosis.json"

    assert tool.main(["--out", str(out)]) == 0

    assert json.loads(out.read_text(encoding="utf-8")) == record
    printed = capsys.readouterr().out
    assert f"{tool.METRIC} = {record['value']}" in printed
    assert f"{record['right']} of {record['flagged']} flagged" in printed

    assert tool.main(["--out", str(out), "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == record


def test_a_negative_seed_is_refused():
    with pytest.raises(SystemExit) as stopped:
        tool.main(["--seed", "-1"])
    assert stopped.value.code == 2


def test_the_published_cause_names_are_the_packages():
    assert {cause.value for cause in Cause} == {"physics", "device", "undetermined"}


def test_the_readme_table_is_the_measured_table(record):
    """The numbers beside the marker cannot outlive a change to the rule or the faults."""
    readme = (REPO_ROOT / "packages" / "twinflow-sensors" / "README.md").read_text(encoding="utf-8")
    for entry in record["faults"]:
        cells = next(
            [cell.strip() for cell in line.strip().strip("|").split("|")]
            for line in readme.splitlines()
            if line.startswith(f"| `{entry['fault']}`")
        )
        assert cells[1].lower() == entry["injected"]
        assert int(cells[2]) == entry["flagged"]
        assert int(cells[3]) == entry[entry["injected"]]
    plain = record["plain_majority_of_seven_rows"]["right"]
    assert f"right on {record['right']} of {record['flagged']} flagged doors" in readme
    assert f"is right on {plain}." in readme
