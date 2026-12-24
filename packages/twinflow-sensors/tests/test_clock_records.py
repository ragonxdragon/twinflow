"""The time a device believes, and its clock epoch, on the records of a sample.

docs/design/iot-fleet.md 4.4. A reading carries `device_ts`, the device's own
clock, and `clock_epoch_id`, the stretch between two resyncs, and the
readings of a channel are ordered by the device, the clock epoch, and the
device time. This file holds the stamp a `DeviceClock` gives a record, the
two records that take it, an edge node that stamps the records of its
devices, and the order the key gives. The properties at the end hold
INV-CLK-1 and INV-CLK-2 of iot-fleet.md 6 over the records this package
writes.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import jsonschema
import pytest
from hypothesis import given
from hypothesis import strategies as st

from twinflow.kernel import SimClock, SimInstant
from twinflow.rng import generator_for
from twinflow.sensors import (
    CLOCK_DRIFT_MODE_ID,
    CLOCK_STEP_MODE_ID,
    READING_SCHEMA,
    CatalogDevice,
    CatalogEdgeNode,
    ClockStamp,
    ClockTrajectory,
    DeviceClock,
    Disposition,
    FaultInstance,
    MessageType,
    ObservedSample,
    SampleContext,
    SensorCatalog,
    SparkplugIds,
    clock_trajectory,
    ground_truth_record,
    label_leaks,
    load_sensor_catalog,
    reading_order_key,
    reading_record,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
SHIPPED = REPO_ROOT / "catalog" / "sensors"
HOUR = 3600.0
QUARTER = 900.0
DAY = 24 * HOUR
SEED = 11
GROUP = "twinflow:dc-01:conveyance"
NODE = "line-01"
#: 2026-01-01T00:00:00Z.
EPOCH_MS = 1_767_225_600_000
UNS = "twinflow/dc-01/conveyance/line-01/dev-a/value"
INSTANCE = "F-DEV-CLOCKDRIFT.0001"


def _streams(stream: str) -> Any:
    return generator_for(stream, base_seed=SEED)


def _observed(at_s: float = 120.0, value: float | None = 20.25) -> ObservedSample:
    return ObservedSample(
        at_s=at_s,
        observed_value=value,
        clean_value=20.0,
        unit="Cel",
        fault_tags=(),
        fault_instance_ids=(),
    )


@pytest.fixture(scope="module")
def validator() -> Any:
    schema = json.loads((REPO_ROOT / "schemas" / READING_SCHEMA).read_text(encoding="utf-8"))
    jsonschema.Draft202012Validator.check_schema(schema)
    return jsonschema.Draft202012Validator(schema)


@pytest.fixture(scope="module")
def catalog() -> SensorCatalog:
    return load_sensor_catalog(SHIPPED)


def _advance(clock: SimClock, at_s: float) -> None:
    clock.advance_to(SimInstant(round(at_s * 1_000)))


# The stamp.


def test_a_stamp_is_the_reading_of_the_clock_and_the_epoch_under_the_id_of_the_device():
    run = SimClock(tick_hz=1_000)
    believed = DeviceClock(
        run, clock_trajectory(until_s=DAY, skew_ppm=5000.0, resync_interval_s=HOUR)
    )

    _advance(run, 1800.0)
    assert believed.stamp("m01-vib") == ClockStamp(1809.0, "m01-vib:0")
    _advance(run, 2 * HOUR + 1800.0)
    assert believed.stamp("m02-vib") == ClockStamp(2 * HOUR + 1809.0, "m02-vib:2")


def test_the_time_of_a_stamp_is_the_reading_to_the_tick():
    run = SimClock(tick_hz=1_000)
    believed = DeviceClock(run, clock_trajectory(until_s=DAY, skew_ppm=5000.0))

    # 17.999995 s ahead is 18.000 s on a clock of millisecond ticks.
    run.advance_to(SimInstant(3_599_999))
    assert believed.stamp("m01-vib").device_ts == 3617.999
    assert believed.stamp("m01-vib").device_ts * 1_000 == int(believed.now())


# The two records.


def test_a_stamped_reading_carries_the_believed_time_and_its_clock_epoch(validator):
    record = reading_record(
        _observed(),
        device_id="dev-a",
        channel_id="value",
        uns_path=UNS,
        seq=7,
        stamp=ClockStamp(120.6, "dev-a:3"),
    )

    validator.validate(record)
    assert record == {
        "device_id": "dev-a",
        "channel_id": "value",
        "uns_path": UNS,
        "observed_value": 20.25,
        "unit": "Cel",
        "quality": "good",
        "device_ts": 120.6,
        "clock_epoch_id": "dev-a:3",
        "seq": 7,
    }
    # Sim time is the answer key of a clock that is off, and stays out.
    assert 120.0 not in record.values()
    assert label_leaks(record) == ()


def test_a_reading_with_no_stamp_carries_sim_time_and_names_no_clock_epoch(validator):
    record = reading_record(_observed(), device_id="dev-a", channel_id="value", uns_path=UNS, seq=7)

    validator.validate(record)
    assert record["device_ts"] == 120.0
    assert "clock_epoch_id" not in record


def test_a_stamped_answer_key_carries_the_stamp_of_its_reading_and_sim_time():
    stamp = ClockStamp(120.6, "dev-a:3")
    truth = ground_truth_record(
        _observed(), device_id="dev-a", channel_id="value", seq=7, stamp=stamp
    )

    assert (truth["device_ts"], truth["clock_epoch_id"], truth["sim_ts"]) == (
        120.6,
        "dev-a:3",
        120.0,
    )


def test_an_answer_key_with_no_stamp_names_no_clock_epoch_and_no_sim_time():
    truth = ground_truth_record(_observed(), device_id="dev-a", channel_id="value", seq=7)

    assert truth["device_ts"] == 120.0
    assert "clock_epoch_id" not in truth
    assert "sim_ts" not in truth


def test_a_dropped_sample_is_found_by_its_clock_epoch_and_its_device_time():
    stamp = ClockStamp(120.6, "dev-a:3")
    truth = ground_truth_record(
        _observed(value=None),
        device_id="dev-a",
        channel_id="value",
        disposition=Disposition.DROPPED,
        stamp=stamp,
    )

    assert truth["seq"] is None
    assert (truth["clock_epoch_id"], truth["device_ts"], truth["sim_ts"]) == (
        "dev-a:3",
        120.6,
        120.0,
    )


# The key that orders the readings of a channel.


def test_the_order_key_is_the_device_the_count_of_the_epoch_and_the_device_time():
    record = {"device_id": "dev-a", "clock_epoch_id": "dev-a:12", "device_ts": 120.6}

    assert reading_order_key(record) == ("dev-a", 12, 120.6)


def test_a_reading_with_no_clock_epoch_is_in_epoch_zero():
    assert reading_order_key({"device_id": "dev-a", "device_ts": 120.0}) == ("dev-a", 0, 120.0)


def test_the_count_is_what_follows_the_last_colon_of_the_id():
    record = {"device_id": "site:dev-a", "clock_epoch_id": "site:dev-a:4", "device_ts": 1.0}

    assert reading_order_key(record) == ("site:dev-a", 4, 1.0)


@pytest.mark.parametrize("epoch_id", ["dev-a", "dev-a:", "dev-a:x", "dev-a:-1", "dev-a:1.5"])
def test_a_clock_epoch_id_that_ends_in_no_count_is_refused(epoch_id):
    record = {"device_id": "dev-a", "clock_epoch_id": epoch_id, "device_ts": 1.0}

    with pytest.raises(ValueError, match="does not end in the count of its epoch"):
        reading_order_key(record)


# An edge node that stamps the records of its devices.


def _node_day(
    catalog: SensorCatalog, trajectory: ClockTrajectory | None, steps: int = 96
) -> list[tuple[float, dict[str, Any], dict[str, Any], int]]:
    """A day of two vibration sensors: the step, the reading, the answer key, the DDATA stamp."""
    run = SimClock(tick_hz=1_000)
    clock = run if trajectory is None else DeviceClock(run, trajectory)
    devices = [
        CatalogDevice(
            catalog.entry("vibration_velocity_iso"),
            SparkplugIds(group_id=GROUP, edge_node_id=NODE, device_id=f"m{motor:02d}-vib"),
            _streams,
        )
        for motor in (1, 2)
    ]
    node = CatalogEdgeNode(GROUP, NODE, devices, clock=clock, epoch_ms=EPOCH_MS)
    node.session.connect()
    node.births()
    rows = []
    for step in range(1, steps + 1):
        at_s = step * QUARTER
        _advance(run, at_s)
        taken = node.sample(SampleContext(at_s=at_s, state="running", environment=18.0))
        stamps = {
            message.topic.rsplit("/", 1)[1]: message.payload.timestamp for message in taken.messages
        }
        assert all(message.message_type is MessageType.DDATA for message in taken.messages)
        for device_id, outcome in taken.outcomes:
            assert outcome.reading is not None
            rows.append(
                (at_s, dict(outcome.reading), dict(outcome.ground_truth), stamps[device_id])
            )
    return rows


def test_a_node_with_a_device_clock_stamps_its_readings_as_its_session_stamps_the_ddata(
    catalog, validator
):
    trajectory = clock_trajectory(until_s=DAY, skew_ppm=5000.0, resync_interval_s=2 * HOUR)
    rows = _node_day(catalog, trajectory)

    assert len(rows) == 2 * 96
    for at_s, reading, truth, ddata_ms in rows:
        validator.validate(reading)
        # One clock stamps the record and the message.
        assert round(reading["device_ts"] * 1_000) + EPOCH_MS == ddata_ms
        epoch = trajectory.epoch(at_s)
        assert reading["clock_epoch_id"] == f"{reading['device_id']}:{epoch}"
        assert (truth["device_ts"], truth["clock_epoch_id"]) == (
            reading["device_ts"],
            reading["clock_epoch_id"],
        )
        assert truth["sim_ts"] == at_s
        assert label_leaks(reading) == ()
    # A quarter of an hour at 5,000 ppm is 4.5 s, and the first resync is at hour 2.
    first = rows[0][1]
    assert (first["device_ts"], first["clock_epoch_id"]) == (904.5, "m01-vib:0")
    at_the_resync = rows[2 * 7][1]
    assert (at_the_resync["device_ts"], at_the_resync["clock_epoch_id"]) == (7200.0, "m01-vib:1")


def test_a_node_on_the_clock_of_the_run_leaves_its_records_as_they_were(catalog):
    rows = _node_day(catalog, None, steps=8)

    for at_s, reading, truth, _ in rows:
        assert reading["device_ts"] == at_s
        assert "clock_epoch_id" not in reading
        assert "clock_epoch_id" not in truth
        assert "sim_ts" not in truth


def test_a_clock_that_is_off_moves_what_a_record_says_and_not_what_was_measured(catalog):
    fast = clock_trajectory(until_s=DAY, skew_ppm=5000.0, resync_interval_s=2 * HOUR)

    true_rows = _node_day(catalog, None)
    fast_rows = _node_day(catalog, fast)

    assert [row[1]["observed_value"] for row in fast_rows] == [
        row[1]["observed_value"] for row in true_rows
    ]
    assert [row[2]["clean_value"] for row in fast_rows] == [
        row[2]["clean_value"] for row in true_rows
    ]


def _readings_of(rows: list[tuple[float, dict[str, Any], dict[str, Any], int]], device_id: str):
    return [reading for _, reading, _, _ in rows if reading["device_id"] == device_id]


def test_the_key_puts_the_readings_of_a_clock_stepped_back_in_the_order_they_were_taken(catalog):
    stepped = FaultInstance(INSTANCE, CLOCK_STEP_MODE_ID, 6 * HOUR, None, (("jump_s", -1800.0),))
    trajectory = clock_trajectory(until_s=DAY, resync_interval_s=6 * HOUR, faults=[stepped])
    taken = _readings_of(_node_day(catalog, trajectory), "m01-vib")

    # The clock reads half an hour less from hour 6 until the resync at hour
    # 12, so two readings an hour apart carry one time and the device time
    # alone does not order them.
    by_time = sorted(taken, key=lambda reading: reading["device_ts"])
    by_key = sorted(taken, key=reading_order_key)

    assert [reading["seq"] for reading in taken] == list(range(96))
    assert [reading["seq"] for reading in by_key] == list(range(96))
    assert [reading["seq"] for reading in by_time] != list(range(96))
    times = [reading["device_ts"] for reading in taken]
    assert len(set(times)) == 94


def test_the_count_of_an_epoch_orders_as_a_number_and_not_as_text(catalog):
    trajectory = clock_trajectory(until_s=DAY, skew_ppm=18.864, resync_interval_s=HOUR)
    taken = _readings_of(_node_day(catalog, trajectory), "m01-vib")

    as_text = sorted(taken, key=lambda reading: (reading["clock_epoch_id"], reading["device_ts"]))

    assert {reading["clock_epoch_id"] for reading in taken} == {
        f"m01-vib:{epoch}" for epoch in range(24)
    }
    assert [reading["seq"] for reading in sorted(taken, key=reading_order_key)] == list(range(96))
    # As text, epoch 10 comes straight after epoch 1.
    assert [reading["seq"] for reading in as_text] != list(range(96))
    assert as_text[4]["clock_epoch_id"] == "m01-vib:1"
    assert as_text[7]["clock_epoch_id"] == "m01-vib:10"


# INV-CLK-1 and INV-CLK-2, over drawn clocks.


@st.composite
def clocks(draw: st.DrawFn) -> ClockTrajectory:
    until_s = 20_000.0
    faults = []
    free_from = 0.0
    for serial in range(draw(st.integers(0, 3))):
        gap_s = draw(st.floats(0.0, 3000.0))
        onset_s = free_from + gap_s
        clear_s = onset_s + draw(st.floats(1.0, 4000.0))
        free_from = clear_s
        more: list[tuple[str, float]] = []
        if draw(st.booleans()):
            more.append(("resync_interval_s", draw(st.floats(50.0, 3000.0))))
        if draw(st.booleans()):
            params = [("skew_ppm", draw(st.floats(-50_000.0, 50_000.0))), *more]
            mode_id = CLOCK_DRIFT_MODE_ID
        else:
            # A step back is at most a quarter of the time since the fault
            # before it, so the clock never reads an instant before tick
            # zero, which is refused.
            back_s = 0.25 * gap_s
            jump_s = draw(st.floats(-back_s, 60.0).filter(lambda value: abs(value) >= 0.001))
            params = [("jump_s", jump_s), *more]
            mode_id = CLOCK_STEP_MODE_ID
        faults.append(
            FaultInstance(
                f"F-DEV-CLOCKDRIFT.{serial:04d}", mode_id, onset_s, clear_s, tuple(params)
            )
        )
    return clock_trajectory(
        until_s=until_s,
        skew_ppm=draw(st.floats(-500.0, 500.0)),
        resync_interval_s=draw(st.none() | st.floats(100.0, 5000.0)),
        faults=faults,
    )


def _stamped(trajectory: ClockTrajectory, instants: list[int]) -> list[tuple[int, dict[str, Any]]]:
    """A reading at each instant, in milliseconds of sim time, stamped by the clock."""
    run = SimClock(tick_hz=1_000)
    believed = DeviceClock(run, trajectory)
    readings = []
    for seq, at_ms in enumerate(sorted(instants)):
        run.advance_to(SimInstant(at_ms))
        reading = reading_record(
            _observed(at_s=at_ms / 1_000),
            device_id="dev-a",
            channel_id="value",
            uns_path=UNS,
            seq=seq,
            stamp=believed.stamp("dev-a"),
        )
        readings.append((at_ms, reading))
    return readings


@given(clocks(), st.lists(st.integers(0, 20_000_000), min_size=2, max_size=40))
def test_inv_clk_1_device_ts_never_goes_back_inside_a_clock_epoch(trajectory, instants):
    last: dict[str, float] = {}
    for _, reading in _stamped(trajectory, instants):
        epoch_id = reading["clock_epoch_id"]
        assert reading["device_ts"] >= last.get(epoch_id, -1.0)
        last[epoch_id] = reading["device_ts"]


@given(clocks(), st.lists(st.integers(0, 20_000_000), min_size=2, max_size=40))
def test_inv_clk_2_a_step_between_two_readings_puts_them_in_two_clock_epochs(trajectory, instants):
    readings = _stamped(trajectory, instants)
    for (before_ms, before), (after_ms, after) in zip(readings, readings[1:], strict=False):
        stepped = any(
            before_ms / 1_000 < step.at_s <= after_ms / 1_000 for step in trajectory.steps
        )
        assert (before["clock_epoch_id"] != after["clock_epoch_id"]) == stepped


@given(clocks(), st.lists(st.integers(0, 20_000_000), min_size=2, max_size=40, unique=True))
def test_the_key_orders_the_readings_of_any_clock_as_they_were_taken(trajectory, instants):
    readings = [reading for _, reading in _stamped(trajectory, instants)]

    ordered = sorted(readings, key=lambda reading: (*reading_order_key(reading), reading["seq"]))

    assert [reading["seq"] for reading in ordered] == list(range(len(readings)))
