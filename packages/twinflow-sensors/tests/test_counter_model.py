"""The counter signal model: a register that accumulates a rate and wraps.

docs/design/iot-fleet.md 3.2 gives the kind as a "monotone non-decreasing
accumulator with rollover". Every channel here is declared in a catalog
written for the test and loaded by the loader.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from twinflow.rng import generator_for
from twinflow.sensors import (
    SIGNAL_MODELS,
    BoundChannel,
    CatalogDevice,
    CatalogEntry,
    Disposition,
    SampleContext,
    SignalModelError,
    SparkplugIds,
    bind_channel,
    load_sensor_catalog,
)

REGISTRY = """\
capabilities:
  - id: anything
    realised_by: "twinflow.sensors.bind_channel"
"""

ENTRY = """\
- type_id: test_counter
  display_name: A counter written for a test
  category: industrial_equipment
  status: implemented
  phase: P3
  attaches_to: "*.*.*.motor"
  edge_tier_default: 0
  capability_unlocks:
    - anything
  channels:
    - channel_id: register
      measurand: count
      unit: "1"
      datatype: Double
      uns_parameter: pulse_count
      publish_policy: { kind: periodic, interval_s: 60 }
      resolution: 1
      signal_model:
        kind: counter
        params: { rollover: 1000 }
        baseline: { kind: by_state, running: 300.0, idle: 0.0 }
        noise: { kind: none }
      drift: { kind: none, why: "a register does not drift" }
      msa:
        msa_note: "no gauge study reads this channel"
  device_faults:
    - link_flap
"""

PARAMS = "params: { rollover: 1000 }"
BASELINE = "baseline: { kind: by_state, running: 300.0, idle: 0.0 }"
RESOLUTION = "      resolution: 1\n"


class NoDraws:
    """A generator that fails the test if anything draws from it."""

    def normal(self, loc: float, scale: float) -> float:
        raise AssertionError("a draw was taken from a counter, which declares no noise")


def _entry(root: Path, *edits: tuple[str, str]) -> CatalogEntry:
    """The test entry, with each `(old, new)` piece of its YAML replaced."""
    text = ENTRY
    for old, new in edits:
        assert text.count(old) == 1, old
        text = text.replace(old, new)
    sensors = root / "catalog" / "sensors"
    sensors.mkdir(parents=True, exist_ok=True)
    (root / "catalog" / "capabilities.yaml").write_text(REGISTRY, encoding="utf-8")
    (sensors / "industrial_equipment.yaml").write_text(text, encoding="utf-8")
    return load_sensor_catalog(sensors).entry("test_counter")


def _bound(root: Path, *edits: tuple[str, str]) -> BoundChannel:
    return bind_channel(_entry(root, *edits), "register")


def _read(channel: BoundChannel, at_s: float, state: str = "running", load: float = 0.0) -> float:
    return channel.sample(SampleContext(at_s=at_s, state=state, load=load), NoDraws()).level


def test_the_counter_is_the_fourth_kind_with_a_model():
    assert SIGNAL_MODELS.kinds() == ("steady_state", "first_order_lag", "duty_cycled", "counter")


# What the register holds.


def test_a_register_starts_at_zero_and_its_first_sample_counts_nothing(tmp_path):
    channel = _bound(tmp_path)

    assert _read(channel, 500.0) == 0.0


def test_a_register_starts_at_its_start_value(tmp_path):
    channel = _bound(tmp_path, (PARAMS, "params: { rollover: 1000, start: 250 }"))

    assert _read(channel, 0.0) == 250.0
    assert _read(channel, 1.0) == 550.0


def test_a_register_accumulates_its_rate_over_the_gap_between_samples(tmp_path):
    channel = _bound(tmp_path, (PARAMS, "params: {}"))

    assert [_read(channel, at_s) for at_s in (0.0, 0.5, 2.0, 12.0)] == [0.0, 150.0, 600.0, 3600.0]


def test_a_constant_baseline_is_one_rate_whatever_the_state(tmp_path):
    channel = _bound(tmp_path, (BASELINE, "baseline: { kind: constant, value: 2.0 }"))

    assert _read(channel, 0.0, state="idle") == 0.0
    assert _read(channel, 10.0, state="anything") == 20.0
    assert _read(channel, 20.0, state="running") == 40.0


def test_the_rate_of_the_later_sample_holds_over_the_gap_that_ends_at_it(tmp_path):
    channel = _bound(tmp_path)

    assert _read(channel, 0.0, state="running") == 0.0
    # The motor is idle at the second sample, so the gap counts at the idle rate.
    assert _read(channel, 1.0, state="idle") == 0.0
    assert _read(channel, 2.0, state="running") == 300.0
    assert _read(channel, 3.0, state="idle") == 300.0


def test_load_adds_its_share_to_the_rate(tmp_path):
    channel = _bound(tmp_path, (PARAMS, "params: { rate_per_load: 2.0 }"))

    assert _read(channel, 0.0, state="idle", load=50.0) == 0.0
    assert _read(channel, 1.0, state="idle", load=50.0) == 100.0
    assert _read(channel, 2.0, state="running", load=50.0) == 500.0


def test_a_register_shows_whole_counts_only(tmp_path):
    channel = _bound(tmp_path, (BASELINE, "baseline: { kind: constant, value: 0.4 }"))

    assert [_read(channel, float(at_s)) for at_s in range(6)] == [0.0, 0.0, 0.0, 1.0, 1.0, 2.0]


def test_ten_tenths_of_a_count_are_one_count(tmp_path):
    channel = _bound(tmp_path, (BASELINE, "baseline: { kind: constant, value: 0.1 }"))

    readings = [_read(channel, float(at_s)) for at_s in range(11)]

    # Added one at a time, as the register adds them, ten tenths fall short of 1.
    total = 0.0
    for _ in range(10):
        total += 0.1
    assert total < 1.0
    assert readings[9:] == [0.0, 1.0]


def test_a_count_is_the_size_of_the_resolution(tmp_path):
    channel = _bound(
        tmp_path,
        (RESOLUTION, "      resolution: 0.01\n"),
        (PARAMS, "params: {}"),
        (BASELINE, "baseline: { kind: constant, value: 0.0025 }"),
    )

    readings = [_read(channel, at_s) for at_s in (0.0, 10.0, 20.0, 30.0)]

    assert readings == [0.0, 0.02, 0.05, 0.07]
    assert [channel.quantize(reading) for reading in readings] == readings


# Rollover.


def test_a_register_wraps_to_zero_at_its_rollover(tmp_path):
    channel = _bound(tmp_path)

    assert [_read(channel, float(at_s)) for at_s in range(6)] == [
        0.0,
        300.0,
        600.0,
        900.0,
        200.0,
        500.0,
    ]


def test_a_gap_that_spans_several_rollovers_leaves_what_is_over(tmp_path):
    channel = _bound(tmp_path)
    _read(channel, 0.0)

    assert _read(channel, 11.0) == 300.0


def test_a_register_with_no_rollover_does_not_wrap(tmp_path):
    channel = _bound(tmp_path, (PARAMS, "params: {}"))
    _read(channel, 0.0)

    assert _read(channel, 86400.0 * 365) == 300.0 * 86400.0 * 365


@settings(max_examples=60, deadline=None)
@given(
    steps=st.lists(
        st.tuples(
            st.floats(min_value=0.0, max_value=3.0),
            st.sampled_from(["running", "idle"]),
        ),
        min_size=1,
        max_size=40,
    )
)
def test_a_register_never_goes_down_except_where_it_wraps(tmp_path_factory, steps):
    channel = _bound(tmp_path_factory.mktemp("counter"))
    at_s = 0.0
    last = _read(channel, at_s)
    total = 0.0

    for gap, state in steps:
        at_s += gap
        reading = _read(channel, at_s, state=state)
        total += (300.0 if state == "running" else 0.0) * gap
        # A gap of 3 s at 300 a second is under one rollover, so the step
        # the register took is its difference modulo the rollover.
        step = (reading - last) % 1000.0
        assert 0.0 <= reading < 1000.0
        assert reading == int(reading)
        assert step <= 300.0 * gap + 1.0
        last = reading

    # The register holds the whole counts of the total, give or take the one
    # count a sum of floats can be out by.
    assert (last - math.floor(total)) % 1000.0 in (0.0, 1.0, 999.0)


@given(
    gap=st.floats(min_value=0.0, max_value=3.0),
    part=st.floats(min_value=0.0, max_value=1.0),
)
def test_two_parts_of_a_gap_count_as_much_as_the_whole_gap(tmp_path_factory, gap, part):
    root = tmp_path_factory.mktemp("counter")
    whole = _bound(root, (PARAMS, "params: {}"))
    halves = bind_channel(_entry(root, (PARAMS, "params: {}")), "register")
    _read(whole, 0.0)
    _read(halves, 0.0)

    _read(halves, gap * part)

    assert abs(_read(halves, gap) - _read(whole, gap)) <= 1.0


# Time order, and what a counter draws.


def test_a_second_sample_at_the_same_instant_does_not_move_the_register(tmp_path):
    channel = _bound(tmp_path)
    _read(channel, 0.0)

    assert _read(channel, 1.0) == 300.0
    assert _read(channel, 1.0) == 300.0


def test_a_sample_before_the_last_one_is_refused(tmp_path):
    channel = _bound(tmp_path)
    _read(channel, 10.0)

    with pytest.raises(SignalModelError, match="samples go in time order"):
        _read(channel, 9.0)


def test_a_counter_takes_no_draw(tmp_path):
    channel = _bound(tmp_path)

    sample = channel.sample(SampleContext(at_s=0.0, state="running"), NoDraws())
    later = channel.sample(SampleContext(at_s=2.0, state="running"), NoDraws())

    assert (sample.clean_value, sample.noise, sample.drift, sample.unit_offset) == (
        0.0,
        0.0,
        0.0,
        0.0,
    )
    assert later.clean_value == later.level == 600.0
    assert not channel.drifts


# What a counter refuses.


def test_a_state_with_no_rate_is_refused_with_the_states_that_have_one(tmp_path):
    channel = _bound(tmp_path)

    with pytest.raises(SignalModelError, match="no rate for the state 'faulted'") as caught:
        _read(channel, 0.0, state="faulted")

    assert "its states are idle, running" in str(caught.value)


def test_a_load_that_makes_the_rate_negative_is_refused(tmp_path):
    channel = _bound(tmp_path, (PARAMS, "params: { rate_per_load: 2.0 }"))
    _read(channel, 0.0, state="idle")

    with pytest.raises(SignalModelError, match="a counter does not count down"):
        _read(channel, 1.0, state="idle", load=-1.0)


@pytest.mark.parametrize(
    ("old", "new", "words"),
    [
        (BASELINE, "baseline: { kind: environment }", "constant or by_state"),
        (BASELINE, "baseline: { kind: by_state }", "names no state"),
        (BASELINE, "baseline: { kind: constant, value: -1.0 }", "rate of -1; a counter"),
        (
            BASELINE,
            "baseline: { kind: by_state, running: 300.0, reverse: -5.0 }",
            "rate of -5 in the state 'reverse'",
        ),
        (BASELINE, "baseline: { kind: by_state, running: fast }", "needs a number for 'running'"),
        (BASELINE, "baseline: { kind: constant, value: 1.0, rate: 2 }", "'rate'"),
        (PARAMS, "params: { rollover: 1000, rollovr: 3 }", "did you mean 'rollover'?"),
        (PARAMS, "params: { rate_per_load: -0.5 }", "rate_per_load of -0.5"),
        (PARAMS, "params: { rollover: 0 }", "rollover of 0"),
        (PARAMS, "params: { rollover: 999.5 }", "whole number of counts of 1"),
        (PARAMS, "params: { rollover: 1000, start: -1 }", "start of -1"),
        (PARAMS, "params: { rollover: 1000, start: 1000 }", "not below its rollover of 1000"),
        (
            "noise: { kind: none }",
            "noise: { kind: gaussian, sigma: 0.5 }",
            "noise of kind 'gaussian'",
        ),
        (
            'drift: { kind: none, why: "a register does not drift" }',
            "drift: { kind: wiener, per_day: 0.1, sigma_per_sqrt_day: 0.0 }",
            "drift of kind 'wiener'",
        ),
        (RESOLUTION, "", "resolution of None"),
        (
            "noise: { kind: none }",
            "noise: { kind: none }\n        unit_offset_sigma: 0.2",
            "unit_offset_sigma of 0.2",
        ),
    ],
)
def test_a_channel_a_counter_cannot_be_is_refused_at_bind(tmp_path, old, new, words):
    entry = _entry(tmp_path, (old, new))

    with pytest.raises(SignalModelError) as caught:
        bind_channel(entry, "register", unit_offset=0.1 if "unit_offset" in new else None)

    assert "test_counter.register" in str(caught.value)
    assert words in str(caught.value)


# A counter channel on a device.


def test_a_catalog_device_publishes_the_register_of_a_counter_channel(tmp_path):
    entry = _entry(tmp_path, (BASELINE, "baseline: { kind: constant, value: 7.5 }"))
    ids = SparkplugIds(
        group_id="twinflow:dc-01:conveyance", edge_node_id="line-01", device_id="enc-01"
    )

    def streams(stream: str) -> Any:
        return generator_for(stream, base_seed=3)

    device = CatalogDevice(entry, ids, streams)

    readings = []
    for step in range(5):
        (outcome,) = device.sample(SampleContext(at_s=step * 60.0, state="running"))
        assert outcome.disposition is Disposition.PUBLISHED
        assert outcome.reading is not None
        readings.append(outcome.reading["observed_value"])

    # 450 counts a minute on a register that wraps at 1,000.
    assert readings == [0.0, 450.0, 900.0, 350.0, 800.0]
    assert device.published("register") == 5
