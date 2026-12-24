"""The shipped encoder entry: its design rows, its consumer, and its fault.

`catalog/sensors/industrial_equipment.yaml` gives `rotary_encoder_incremental`
a register of pulses and a shaft speed. This file holds the entry to the rows
of the design it states, runs a device of the entry until its register goes
through its rollover, and takes the shaft speed back out of the register
with `twinflow.sensors.CounterRateMeter`. It then stops the register with
the failure mode the entry declares and holds the signature that mode
carries.

Every number the entry gives is a modeling assumption of this repository
but the pulses of a turn, which row 8 of docs/design/sensor-catalog.md B.1
gives.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from twinflow.rng import generator_for
from twinflow.sensors import (
    CatalogDevice,
    CatalogEntry,
    CounterRate,
    CounterRateMeter,
    FaultInstance,
    SampleContext,
    SparkplugIds,
    load_sensor_catalog,
    register_stalled,
    revolutions_per_minute,
    speed_step_rpm,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
IOT_DESIGN = REPO_ROOT / "docs" / "design" / "iot-fleet.md"
CATALOG_DESIGN = REPO_ROOT / "docs" / "design" / "sensor-catalog.md"
FAULT_DESIGN = REPO_ROOT / "docs" / "design" / "variability-and-faults.md"
SEED = 20260101
DAY = 86_400.0
IDS = SparkplugIds(group_id="twinflow:dc-01:conveyance", edge_node_id="line-01", device_id="enc-01")


@pytest.fixture(scope="module")
def encoder() -> CatalogEntry:
    roadmap = yaml.safe_load((REPO_ROOT / "roadmap.yaml").read_text(encoding="utf-8"))
    phases = [phase["id"] for phase in roadmap["phases"]]
    catalog = load_sensor_catalog(REPO_ROOT / "catalog" / "sensors", phases=phases)
    return catalog.entry("rotary_encoder_incremental")


def _row(path: Path, start: str) -> list[str]:
    """The cells of the one table row of a design document that starts with `start`."""
    (row,) = [
        line for line in path.read_text(encoding="utf-8").splitlines() if line.startswith(start)
    ]
    return [cell.strip() for cell in row.strip().strip("|").split("|")]


def _channels(entry: CatalogEntry):
    register, speed = entry.channels
    assert (register.channel_id, speed.channel_id) == ("pulse_count", "speed")
    return register, speed


def _pulses_per_turn(entry: CatalogEntry) -> float:
    """Pulses a turn, from the running levels of the two channels."""
    register, speed = _channels(entry)
    return register.baseline.get("running") * 60.0 / speed.baseline.get("running")


def _state(step: int, steps_per_day: int) -> str:
    """Idle for the first eighth of each day, and running for the rest."""
    return "idle" if step % steps_per_day < steps_per_day // 8 else "running"


def _run(entry: CatalogEntry, days: int, *faults: FaultInstance):
    """One device of the entry, sampled at its own interval for `days` days.

    Returns, for each sample after the first, the state of the shaft, the
    rate the meter takes from the register, and the speed the device reports.
    """
    register, speed = _channels(entry)
    interval = float(register.publish_policy.get("interval_s"))
    assert interval == float(speed.publish_policy.get("interval_s"))
    steps_per_day = int(DAY / interval)
    device = CatalogDevice(
        entry,
        IDS,
        lambda stream: generator_for(stream, base_seed=SEED),
        faults=list(faults),
    )
    meter = CounterRateMeter(rollover=dict(register.signal_params)["rollover"])
    seen: list[tuple[float, str, CounterRate, float]] = []
    for step in range(days * steps_per_day):
        state = _state(step, steps_per_day)
        at_s = step * interval
        count_outcome, speed_outcome = device.sample(SampleContext(at_s=at_s, state=state))
        assert count_outcome.reading is not None and speed_outcome.reading is not None
        rate = meter.observe(at_s, count_outcome.reading["observed_value"])
        if rate is not None:
            seen.append((at_s, state, rate, speed_outcome.reading["observed_value"]))
    return seen


# ---------------------------------------------------------- the design rows


def test_the_entry_has_the_channels_and_the_kinds_the_type_table_gives(encoder):
    row = _row(IOT_DESIGN, "| rotary_encoder_incremental ")

    assert row[1:3] == ["industrial_equipment", "P3"]
    assert (encoder.category, encoder.phase) == ("industrial_equipment", "P3")
    assert len(encoder.channels) == int(row[3])
    assert sorted(channel.signal_kind for channel in encoder.channels) == sorted(
        kind.strip() for kind in row[4].split(",")
    )


def test_the_two_channels_state_the_pulses_of_a_turn_the_design_gives(encoder):
    row = _row(CATALOG_DESIGN, "| 8  | `eq.encoder.quadrature_rpm` ")
    (pulses,) = re.findall(r"^(\d+) PPR ", row[4])
    register, speed = _channels(encoder)

    assert _pulses_per_turn(encoder) == float(pulses)
    assert register.baseline.get("idle") == speed.baseline.get("idle") == 0


def test_the_register_is_of_the_datatype_the_design_gives_a_monotone_counter(encoder):
    row = _row(CATALOG_DESIGN, "| Monotone counter ")
    register, _ = _channels(encoder)

    assert row[1] == f"`{register.datatype}`"
    assert register.datatype == "UInt64"


def test_neither_channel_drifts_as_the_variability_row_gives(encoder):
    row = _row(FAULT_DESIGN, "| Rotary encoder / belt speed ")

    assert row[3] == "quantisation only"
    assert [channel.drift.kind for channel in encoder.channels] == ["none", "none"]


# -------------------------------------------------------------- the consumer


def test_the_speed_from_the_encoder_register_is_the_speed_channel_through_a_wrap(encoder):
    pulses = _pulses_per_turn(encoder)

    seen = _run(encoder, 45)

    wraps = [rate for _, _, rate, _ in seen if rate.wrapped]
    assert len(wraps) == 1
    for _, state, rate, reported in seen:
        assert revolutions_per_minute(rate.rate, counts_per_revolution=pulses) == reported
        assert (reported > 0) is (state == "running")
        assert not register_stalled(rate, reported, counts_per_revolution=pulses)


def test_the_register_never_goes_back_but_at_its_rollover(encoder):
    register, _ = _channels(encoder)
    rollover = dict(register.signal_params)["rollover"]

    seen = _run(encoder, 45)

    gained = sum(rate.counts for _, _, rate, _ in seen)
    running = sum(rate.interval_s for _, state, rate, _ in seen if state == "running")
    assert gained == running * register.baseline.get("running")
    assert gained > rollover


def test_the_speed_step_of_the_entry_is_one_count_in_its_interval(encoder):
    register, _ = _channels(encoder)
    interval = float(register.publish_policy.get("interval_s"))
    pulses = _pulses_per_turn(encoder)

    step = speed_step_rpm(interval, counts_per_revolution=pulses)

    assert step == 60.0 / (pulses * interval)
    assert step < 0.001


# ----------------------------------------------------------------- the fault


def test_a_stalled_register_is_told_from_the_speed_channel_once_the_shaft_turns(encoder):
    """The register stops in the idle hours of the second day. The check has
    nothing to find until the shaft turns, and finds it in the first interval
    after."""
    (mode,) = encoder.failure_modes
    assert (mode.mode_id, mode.kind, mode.target_channel) == (
        "register_stalled",
        "stuck_at",
        "pulse_count",
    )
    pulses = _pulses_per_turn(encoder)
    onset = DAY + 3_600.0
    restart = DAY + DAY / 8

    seen = _run(encoder, 3, FaultInstance("F-DEV-STUCK.0001", mode.mode_id, onset))

    told = [
        at_s
        for at_s, _, rate, reported in seen
        if register_stalled(rate, reported, counts_per_revolution=pulses)
    ]
    assert told[0] == restart
    assert told == [at_s for at_s, state, _, _ in seen if at_s >= onset and state == "running"]
    assert all(rate.counts == 0 for at_s, _, rate, _ in seen if at_s >= onset)


def test_a_healthy_register_is_never_told_stalled(encoder):
    pulses = _pulses_per_turn(encoder)

    seen = _run(encoder, 3)

    assert not any(
        register_stalled(rate, reported, counts_per_revolution=pulses)
        for _, _, rate, reported in seen
    )


def test_a_register_that_stops_and_starts_again_is_told_only_while_it_is_stopped(encoder):
    (mode,) = encoder.failure_modes
    register, _ = _channels(encoder)
    pulses = _pulses_per_turn(encoder)
    onset, clear = DAY + 6 * 3_600.0, DAY + 8 * 3_600.0

    seen = _run(encoder, 2, FaultInstance("F-DEV-STUCK.0001", mode.mode_id, onset, clear))

    told = [
        at_s
        for at_s, _, rate, reported in seen
        if register_stalled(rate, reported, counts_per_revolution=pulses)
    ]
    interval = seen[1][0] - seen[0][0]
    # The sample at the onset reports the count of the sample before it, so
    # the first interval with no gain ends at the onset.
    assert told[0] == onset
    assert told[-1] == clear - interval
    assert len(told) == (clear - onset) / interval
    # The fault holds what the register reports and the count under it goes
    # on, so the first reading after the fault shows the counts of the whole
    # stop in one interval.
    (caught_up,) = [rate for at_s, _, rate, _ in seen if at_s == clear]
    per_interval = register.baseline.get("running") * interval
    assert caught_up.counts == per_interval * ((clear - onset) / interval + 1)
