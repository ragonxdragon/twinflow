"""Fault transforms: the faults of one channel, applied to its samples.

docs/design/iot-fleet.md 5.2 step 3 and 5.12. Every failure mode here is
declared in a catalog written for the test and loaded by the loader, so a
test reads the same YAML an author would write. Each transform is held
against the arithmetic its docstring states, on samples built by hand, and
the chain is held against the order the entry declares its modes in.
"""

from __future__ import annotations

import math
import re
from pathlib import Path

import pytest

from twinflow.rng import generator_for
from twinflow.sensors import (
    FAULT_TRANSFORMS,
    CatalogEntry,
    ChannelSample,
    FaultInjector,
    FaultInstance,
    FaultTransformError,
    FaultTransformRegistry,
    SampleContext,
    bind_channel,
    detectable_instant,
    fault_stream,
    load_sensor_catalog,
    noise_stream,
)

DAY = 86400.0

REGISTRY = """\
capabilities:
  - id: anything
    realised_by: "twinflow.sensors.FaultInjector"
"""

ENTRY = """\
- type_id: test_type
  display_name: A type written for a test
  category: industrial_equipment
  status: implemented
  phase: P3
  attaches_to: "*.*.*.motor"
  edge_tier_default: 0
  capability_unlocks:
    - anything
  channels:
    - channel_id: value
      measurand: thing
      unit: "Cel"
      datatype: Double
      uns_parameter: thing_c
      publish_policy: {{ kind: periodic, interval_s: 60 }}
      signal_model:
        kind: steady_state
        baseline: {{ kind: constant, value: 20.0 }}
        noise: {{ kind: gaussian, sigma: 0.5 }}
      drift: {{ kind: none, why: "the test declares none" }}{channel_extra}
      msa:
        msa_note: "no gauge study reads this channel"
    - channel_id: other
      measurand: other
      unit: "Cel"
      datatype: Double
      uns_parameter: other_c
      publish_policy: {{ kind: periodic, interval_s: 60 }}
      signal_model:
        kind: steady_state
        baseline: {{ kind: constant, value: 5.0 }}
        noise: {{ kind: none }}
      drift: {{ kind: none, why: "the test declares none" }}
      msa:
        msa_note: "no gauge study reads this channel"
  failure_modes:
{modes}
"""

MODE = """\
    - mode_id: {mode_id}
      catalog_id: {catalog_id}
      kind: {kind}
      target_channel: {channel}
      params: {params}
      detection_signature: "the test declares none"
"""

CATALOG_IDS = {
    "drift": "F-DEV-DRIFT",
    "stuck_at": "F-DEV-STUCK",
    "calibration": "F-DEV-CALIB",
    "noise_up": "F-DEV-NOISEUP",
    "dropout": "F-DEV-DROP",
}


def _mode(kind: str, params: str = "{}", mode_id: str | None = None, channel: str = "value") -> str:
    return MODE.format(
        mode_id=mode_id or f"a_{kind}",
        catalog_id=CATALOG_IDS.get(kind, "F-DEV-CALIB"),
        kind=kind,
        channel=channel,
        params=params,
    )


def _entry(root: Path, *modes: str, channel_extra: str = "", text: str = ENTRY) -> CatalogEntry:
    sensors = root / "catalog" / "sensors"
    sensors.mkdir(parents=True, exist_ok=True)
    (root / "catalog" / "capabilities.yaml").write_text(REGISTRY, encoding="utf-8")
    filled = text.format(modes="".join(modes), channel_extra=channel_extra)
    (sensors / "industrial_equipment.yaml").write_text(filled, encoding="utf-8")
    return load_sensor_catalog(sensors).entry("test_type")


def _sample(at_s: float, clean: float = 20.0, noise: float = 0.0) -> ChannelSample:
    return ChannelSample(at_s=at_s, level=clean - noise, clean_value=clean, unit="Cel", noise=noise)


def _values(injector: FaultInjector, samples: list[ChannelSample]) -> list[float | None]:
    return [observed.observed_value for observed in injector.series(samples)]


def _reported(injector: FaultInjector, samples: list[ChannelSample]) -> list[float]:
    """The values of a series in which no sample is dropped."""
    values = [value for value in _values(injector, samples) if value is not None]
    assert len(values) == len(samples)
    return values


class Counting:
    """A generator that counts its draws and hands back a scripted sequence."""

    def __init__(self, normals: list[float] | None = None, uniforms: list[float] | None = None):
        self._normals = list(normals or [])
        self._uniforms = list(uniforms or [])
        self.draws = 0

    def normal(self, loc: float, scale: float) -> float:
        self.draws += 1
        return self._normals.pop(0)

    def random(self) -> float:
        self.draws += 1
        return self._uniforms.pop(0)


# The registry.


def test_five_kinds_have_a_transform():
    assert FAULT_TRANSFORMS.kinds() == ("drift", "stuck_at", "calibration", "noise_up", "dropout")


def test_a_kind_has_one_provider_and_the_refusal_names_both():
    registry = FaultTransformRegistry()

    @registry.register("drift")
    def first(context):
        raise AssertionError("not built in this test")

    with pytest.raises(FaultTransformError, match="two providers") as refusal:

        @registry.register("drift")
        def second(context):
            raise AssertionError("not built in this test")

    assert "first" in str(refusal.value) and "second" in str(refusal.value)


def test_a_mode_whose_kind_has_no_transform_is_refused_with_the_kinds_that_have_one(tmp_path):
    # The vibration entry's bearing wear is such a mode: it changes the twin,
    # and the vibration model applies it.
    entry = _entry(tmp_path, _mode("power_law_ramp"))
    instance = FaultInstance("F-1", "a_power_law_ramp", onset_s=0.0)

    with pytest.raises(FaultTransformError) as refusal:
        FaultInjector(entry, "value", [instance])

    assert str(refusal.value) == (
        "test_type.value a_power_law_ramp (F-1) is of kind 'power_law_ramp', which has no "
        "transform; the kinds with one are drift, stuck_at, calibration, noise_up, dropout"
    )


def test_an_injector_reads_the_registry_it_is_handed(tmp_path):
    registry = FaultTransformRegistry()

    @registry.register("power_law_ramp")
    class Doubling:
        draws = False

        def __init__(self, context):
            self.owner = context.owner

        def idle(self, value, sample):
            return None

        def apply(self, value, sample, rng):
            return value * 2

        def detectable_from(self, threshold, level):
            return None

    entry = _entry(tmp_path, _mode("power_law_ramp"))
    injector = FaultInjector(
        entry, "value", [FaultInstance("F-1", "a_power_law_ramp", 0.0)], registry=registry
    )

    assert _values(injector, [_sample(0.0)]) == [40.0]


# An instance and its window.


def test_a_fault_is_active_from_its_onset_and_not_at_its_end():
    instance = FaultInstance("F-1", "any", onset_s=100.0, clear_s=200.0)

    assert [instance.active(at) for at in (99.9, 100.0, 199.9, 200.0)] == [
        False,
        True,
        True,
        False,
    ]
    assert FaultInstance("F-2", "any", onset_s=100.0).active(1e12)


@pytest.mark.parametrize(
    ("onset", "clear", "words"),
    [
        (100.0, 100.0, "clears at 100 s, which is not after its onset at 100 s"),
        (100.0, 50.0, "clears at 50 s, which is not after its onset at 100 s"),
        (math.nan, None, "has an onset of nan"),
        (math.inf, None, "has an onset of inf"),
    ],
)
def test_an_instance_with_no_window_is_refused(onset, clear, words):
    with pytest.raises(FaultTransformError, match=re.escape(words)):
        FaultInstance("F-1", "any", onset_s=onset, clear_s=clear)


# The injector.


def test_with_no_fault_a_sample_is_reported_as_it_was_sampled(tmp_path):
    injector = FaultInjector(_entry(tmp_path, _mode("dropout")), "value", [])

    (observed,) = injector.series([_sample(0.0, clean=20.25)])

    assert observed.observed_value == observed.clean_value == 20.25
    assert (observed.at_s, observed.unit) == (0.0, "Cel")
    assert observed.fault_tags == () and observed.fault_instance_ids == ()


def test_an_injector_takes_the_instances_of_its_channel_and_leaves_the_rest(tmp_path):
    entry = _entry(
        tmp_path,
        _mode("calibration", "{ offset_error: 1.0 }"),
        _mode("calibration", "{ offset_error: 2.0 }", mode_id="elsewhere", channel="other"),
    )
    schedule = [
        FaultInstance("F-1", "a_calibration", 0.0),
        FaultInstance("F-2", "elsewhere", 0.0),
    ]

    here = FaultInjector(entry, "value", schedule)
    there = FaultInjector(entry, "other", schedule)

    assert [instance.instance_id for instance in here.instances] == ["F-1"]
    assert [instance.instance_id for instance in there.instances] == ["F-2"]
    assert _values(here, [_sample(0.0)]) == [21.0]
    assert _values(there, [_sample(0.0, clean=5.0)]) == [7.0]


def test_a_mode_the_entry_does_not_declare_is_refused_with_the_nearest_one(tmp_path):
    entry = _entry(tmp_path, _mode("calibration", "{ offset_error: 1.0 }"))

    with pytest.raises(FaultTransformError) as close:
        FaultInjector(entry, "value", [FaultInstance("F-1", "a_calibraton", 0.0)])
    with pytest.raises(FaultTransformError) as far:
        FaultInjector(entry, "value", [FaultInstance("F-1", "bearing_wear", 0.0)])

    assert str(close.value) == (
        "F-1 is of mode 'a_calibraton', which test_type does not declare; "
        "did you mean 'a_calibration'?"
    )
    assert str(far.value).endswith("its modes are a_calibration")


def test_two_instances_with_one_id_are_refused(tmp_path):
    entry = _entry(tmp_path, _mode("calibration", "{ offset_error: 1.0 }"))
    twice = [FaultInstance("F-1", "a_calibration", 0.0), FaultInstance("F-1", "a_calibration", 9.0)]

    with pytest.raises(FaultTransformError, match="two fault instances named F-1"):
        FaultInjector(entry, "value", twice)


def test_a_sample_before_the_last_one_is_refused(tmp_path):
    injector = FaultInjector(_entry(tmp_path, _mode("dropout")), "value", [])
    injector.apply(_sample(60.0))

    with pytest.raises(FaultTransformError, match="samples go in time order"):
        injector.apply(_sample(59.0))


def test_the_answer_key_names_each_active_fault_by_kind_mode_and_instance(tmp_path):
    entry = _entry(
        tmp_path,
        _mode("calibration", "{ offset_error: 1.0 }", mode_id="loose_reference"),
        _mode("drift", "{ drift_rate_per_day: 1.0 }", mode_id="junction_degradation"),
    )
    injector = FaultInjector(
        entry,
        "value",
        [
            FaultInstance("F-DEV-DRIFT.0007", "junction_degradation", 0.0),
            FaultInstance("F-DEV-CALIB.0001", "loose_reference", 60.0, clear_s=120.0),
        ],
    )

    before, during, after = injector.series([_sample(0.0), _sample(60.0), _sample(120.0)])

    assert before.fault_tags == ("drift:junction_degradation",)
    assert during.fault_tags == ("calibration:loose_reference", "drift:junction_degradation")
    assert during.fault_instance_ids == ("F-DEV-CALIB.0001", "F-DEV-DRIFT.0007")
    assert after.fault_instance_ids == ("F-DEV-DRIFT.0007",)


# drift.


def test_a_drift_is_a_slope_from_the_onset_in_the_direction_of_its_sign(tmp_path):
    entry = _entry(
        tmp_path,
        _mode("drift", "{ drift_rate_per_day: 0.5 }", mode_id="up"),
        _mode("drift", "{ drift_rate_per_day: 0.5, sign: -1 }", mode_id="down"),
    )
    samples = [_sample(at) for at in (0.0, DAY, 2 * DAY, 4 * DAY, 5 * DAY)]

    up = FaultInjector(entry, "value", [FaultInstance("F-1", "up", DAY, clear_s=5 * DAY)])
    down = FaultInjector(entry, "value", [FaultInstance("F-2", "down", DAY)])

    assert _values(up, samples) == [20.0, 20.0, 20.5, 21.5, 20.0]
    assert _values(down, samples) == [20.0, 20.0, 19.5, 18.5, 18.0]


def test_a_random_walk_takes_one_draw_a_sample_from_the_stream_of_its_instance(tmp_path):
    entry = _entry(tmp_path, _mode("drift", "{ sigma_per_sqrt_day: 0.2 }"))
    stream = fault_stream("F-DEV-DRIFT", "F-DEV-DRIFT.0001")
    instance = FaultInstance("F-DEV-DRIFT.0001", "a_drift", onset_s=DAY)
    samples = [_sample(at) for at in (0.0, DAY, 2 * DAY, 6 * DAY)]
    reference = generator_for(stream, base_seed=9)
    draws = [float(reference.normal(0.0, 1.0)) for _ in range(3)]

    injector = FaultInjector(
        entry, "value", [instance], rngs={instance.instance_id: generator_for(stream, base_seed=9)}
    )

    # The sample at the onset has a gap of zero, so its draw moves nothing.
    walk_2 = 0.2 * math.sqrt(1.0) * draws[1]
    walk_6 = walk_2 + 0.2 * math.sqrt(4.0) * draws[2]
    assert stream == "fault.F-DEV-DRIFT.0001.progression"
    assert _values(injector, samples) == [20.0, 20.0, 20.0 + walk_2, 20.0 + walk_6]


def test_the_spread_of_a_fault_walk_at_an_instant_does_not_depend_on_the_sample_period(tmp_path):
    entry = _entry(tmp_path, _mode("drift", "{ sigma_per_sqrt_day: 0.2 }"))

    def spread(steps: int) -> float:
        ends = []
        for index in range(2000):
            name = f"F-{index}"
            rng = generator_for(fault_stream("F-DEV-DRIFT", name), base_seed=steps)
            injector = FaultInjector(
                entry, "value", [FaultInstance(name, "a_drift", 0.0)], rngs={name: rng}
            )
            samples = [_sample(4 * DAY * step / steps) for step in range(steps + 1)]
            ends.append(_reported(injector, samples)[-1] - 20.0)
        return math.sqrt(sum(end**2 for end in ends) / len(ends))

    # Four days of a walk of 0.2 a root day is a spread of 0.4. Over 2,000
    # instances the estimate has a standard error near 1.6%.
    assert spread(1) == pytest.approx(0.4, rel=0.08)
    assert spread(16) == pytest.approx(0.4, rel=0.08)


def test_a_fault_that_draws_needs_the_generator_of_its_stream(tmp_path):
    entry = _entry(tmp_path, _mode("drift", "{ sigma_per_sqrt_day: 0.2 }"))

    with pytest.raises(FaultTransformError) as refusal:
        FaultInjector(entry, "value", [FaultInstance("F-9", "a_drift", 0.0)])

    assert str(refusal.value) == (
        "test_type.value a_drift (F-9) draws, and no generator was given for its stream "
        "fault.F-DEV-DRIFT.F-9.progression"
    )


def test_a_fault_draws_only_while_it_is_active(tmp_path):
    entry = _entry(tmp_path, _mode("drift", "{ sigma_per_sqrt_day: 0.2 }"))
    rng = Counting(normals=[0.0] * 10)
    injector = FaultInjector(
        entry, "value", [FaultInstance("F-1", "a_drift", 120.0, clear_s=300.0)], rngs={"F-1": rng}
    )

    injector.series([_sample(float(at)) for at in range(0, 600, 60)])

    # Samples at 120, 180 and 240 s are inside the window.
    assert rng.draws == 3


# stuck_at.


def test_stuck_at_last_holds_the_value_of_the_last_sample_before_the_onset(tmp_path):
    entry = _entry(tmp_path, _mode("stuck_at", "{ mode: last }"))
    injector = FaultInjector(
        entry, "value", [FaultInstance("F-1", "a_stuck_at", 100.0, clear_s=300.0)]
    )
    samples = [
        _sample(at, clean) for at, clean in ((0, 20.1), (60, 20.7), (120, 19.9), (240, 21.0))
    ]

    assert _values(injector, [*samples, _sample(300.0, 20.4)]) == [20.1, 20.7, 20.7, 20.7, 20.4]


def test_stuck_at_last_with_no_sample_before_the_onset_holds_the_first_one(tmp_path):
    entry = _entry(tmp_path, _mode("stuck_at", "{ mode: last }"))
    injector = FaultInjector(entry, "value", [FaultInstance("F-1", "a_stuck_at", 0.0)])

    assert _values(injector, [_sample(0.0, 20.3), _sample(60.0, 19.2)]) == [20.3, 20.3]


def test_a_fixed_value_a_rail_and_not_a_number_are_each_held_whatever_is_measured(tmp_path):
    entry = _entry(
        tmp_path,
        _mode("stuck_at", "{ mode: fixed, stuck_value: -270.0 }", mode_id="fixed"),
        _mode("stuck_at", "{ mode: rail_high }", mode_id="high"),
        _mode("stuck_at", "{ mode: rail_low }", mode_id="low"),
        _mode("stuck_at", "{ mode: nan }", mode_id="nan"),
        channel_extra="\n      range: { min: -50.0, max: 250.0 }",
    )

    def held(mode_id: str) -> list[float | None]:
        injector = FaultInjector(entry, "value", [FaultInstance("F-1", mode_id, 60.0)])
        return _values(injector, [_sample(0.0, 20.1), _sample(60.0, 20.7), _sample(120.0, 19.9)])

    assert held("fixed") == [20.1, -270.0, -270.0]
    assert held("high") == [20.1, 250.0, 250.0]
    assert held("low") == [20.1, -50.0, -50.0]
    first, *rest = held("nan")
    assert first == 20.1
    assert all(value is not None and math.isnan(value) for value in rest)


def test_an_instance_gives_the_value_a_fixed_mode_holds(tmp_path):
    # The shipped temperature entry declares the mode fixed with no value,
    # and an instance supplies it.
    entry = _entry(tmp_path, _mode("stuck_at", "{ mode: fixed }"))
    instance = FaultInstance("F-1", "a_stuck_at", 0.0, params=(("stuck_value", 850.0),))

    assert _values(FaultInjector(entry, "value", [instance]), [_sample(0.0)]) == [850.0]


# calibration.


def test_a_calibration_fault_scales_the_value_and_shifts_it(tmp_path):
    entry = _entry(
        tmp_path,
        _mode("calibration", "{ gain_error: 0.1 }", mode_id="gain"),
        _mode("calibration", "{ offset_error: -1.5 }", mode_id="offset"),
        _mode("calibration", "{ gain_error: 0.1, offset_error: -1.5 }", mode_id="both"),
    )

    def reported(mode_id: str, clean: float) -> float | None:
        injector = FaultInjector(entry, "value", [FaultInstance("F-1", mode_id, 0.0)])
        return _values(injector, [_sample(0.0, clean)])[0]

    assert reported("gain", 20.0) == pytest.approx(22.0, rel=1e-15)
    assert reported("gain", 40.0) == pytest.approx(44.0, rel=1e-15)
    assert reported("offset", 20.0) == 18.5
    assert reported("both", 20.0) == pytest.approx(20.5, rel=1e-15)


# noise_up.


def test_noise_up_scales_the_noise_of_the_sample_and_leaves_its_level(tmp_path):
    entry = _entry(tmp_path, _mode("noise_up", "{ sigma_multiplier: 3.0 }"))
    injector = FaultInjector(entry, "value", [FaultInstance("F-1", "a_noise_up", 60.0)])
    samples = [_sample(0.0, 20.4, noise=0.4), _sample(60.0, 20.4, noise=0.4)]
    samples.append(_sample(120.0, 19.75, noise=-0.25))

    assert _values(injector, samples) == pytest.approx([20.4, 21.2, 19.25], rel=1e-15)


def test_noise_up_on_a_sampled_channel_multiplies_its_spread_and_keeps_its_mean(tmp_path):
    entry = _entry(tmp_path, _mode("noise_up", "{ sigma_multiplier: 3.0 }"))
    channel = bind_channel(entry, "value")
    rng = generator_for(noise_stream(channel.channel, "dev-1"), base_seed=4)
    samples = channel.series([SampleContext(at_s=60.0 * index) for index in range(20000)], rng)
    injector = FaultInjector(entry, "value", [FaultInstance("F-1", "a_noise_up", 0.0)])

    values = [value for value in _values(injector, list(samples)) if value is not None]

    mean = sum(values) / len(values)
    spread = math.sqrt(sum((value - mean) ** 2 for value in values) / (len(values) - 1))
    # The mean of 20,000 readings of spread 1.5 has a standard error near 0.011.
    assert len(values) == 20000
    assert mean == pytest.approx(20.0, abs=0.05)
    assert spread == pytest.approx(1.5, rel=0.03)


# dropout.


def test_a_dropout_with_no_probability_mutes_the_channel_and_takes_no_draw(tmp_path):
    entry = _entry(tmp_path, _mode("dropout"))
    injector = FaultInjector(
        entry, "value", [FaultInstance("F-1", "a_dropout", 60.0, clear_s=180.0)]
    )

    observed = injector.series([_sample(float(at)) for at in (0, 60, 120, 180)])

    assert [sample.observed_value for sample in observed] == [20.0, None, None, 20.0]
    assert [sample.clean_value for sample in observed] == [20.0] * 4
    assert observed[1].fault_tags == ("dropout:a_dropout",)


def test_a_dropout_with_a_probability_drops_a_sample_when_its_draw_is_below_it(tmp_path):
    entry = _entry(tmp_path, _mode("dropout", "{ probability: 0.3 }"))
    rng = Counting(uniforms=[0.29, 0.3, 0.9, 0.0])
    injector = FaultInjector(
        entry, "value", [FaultInstance("F-1", "a_dropout", 0.0)], rngs={"F-1": rng}
    )

    assert _values(injector, [_sample(float(at)) for at in range(4)]) == [None, 20.0, 20.0, None]
    assert rng.draws == 4


def test_a_dropout_drops_the_share_of_samples_its_probability_states(tmp_path):
    entry = _entry(tmp_path, _mode("dropout", "{ probability: 0.3 }"))
    rng = generator_for(fault_stream("F-DEV-DROP", "F-1"), base_seed=2)
    injector = FaultInjector(
        entry, "value", [FaultInstance("F-1", "a_dropout", 0.0)], rngs={"F-1": rng}
    )

    values = _values(injector, [_sample(float(at)) for at in range(10000)])

    # The share dropped out of 10,000 has a standard error near 0.0046.
    assert values.count(None) / len(values) == pytest.approx(0.3, abs=0.02)


# Intermittent faults: a share of the active samples, alone or in runs.


def _runs(flags: list[bool]) -> list[int]:
    """The length of each run of True, in order."""
    runs: list[int] = []
    length = 0
    for flag in flags:
        if flag:
            length += 1
        elif length:
            runs.append(length)
            length = 0
    if length:
        runs.append(length)
    return runs


def test_a_burst_dropout_starts_a_run_and_continues_it_by_two_different_odds(tmp_path):
    # A share of 0.2 in runs of mean 4 starts a run below 0.0625 and continues one below 0.75.
    entry = _entry(tmp_path, _mode("dropout", "{ probability: 0.2, burst_len_mean: 4 }"))
    rng = Counting(uniforms=[0.0625, 0.06, 0.74, 0.75, 0.7, 0.0])
    injector = FaultInjector(
        entry, "value", [FaultInstance("F-1", "a_dropout", 0.0)], rngs={"F-1": rng}
    )

    values = _values(injector, [_sample(float(at)) for at in range(6)])

    assert values == [20.0, None, None, 20.0, 20.0, None]
    assert rng.draws == 6


def test_a_burst_dropout_keeps_its_share_and_gives_its_runs_the_mean_length(tmp_path):
    entry = _entry(tmp_path, _mode("dropout", "{ probability: 0.2, burst_len_mean: 4 }"))
    rng = generator_for(fault_stream("F-DEV-DROP", "F-1"), base_seed=2)
    injector = FaultInjector(
        entry, "value", [FaultInstance("F-1", "a_dropout", 0.0)], rngs={"F-1": rng}
    )

    values = _values(injector, [_sample(float(at)) for at in range(40000)])
    runs = _runs([value is None for value in values])

    # Runs cluster the drops, so the share out of 40,000 has a standard error near 0.005,
    # and the mean of about 2,000 run lengths has one near 0.08.
    assert values.count(None) / len(values) == pytest.approx(0.2, abs=0.02)
    assert sum(runs) / len(runs) == pytest.approx(4.0, abs=0.3)


def test_a_dropout_decided_sample_by_sample_has_runs_of_the_length_chance_gives(tmp_path):
    """The contrast to the test above: the same share with no burst length.

    Independent drops at a share of 0.2 run for 1 / 0.8 samples on average.
    """
    entry = _entry(tmp_path, _mode("dropout", "{ probability: 0.2 }"))
    rng = generator_for(fault_stream("F-DEV-DROP", "F-1"), base_seed=2)
    injector = FaultInjector(
        entry, "value", [FaultInstance("F-1", "a_dropout", 0.0)], rngs={"F-1": rng}
    )

    values = _values(injector, [_sample(float(at)) for at in range(40000)])
    runs = _runs([value is None for value in values])

    assert values.count(None) / len(values) == pytest.approx(0.2, abs=0.01)
    assert sum(runs) / len(runs) == pytest.approx(1.25, abs=0.05)


def test_a_burst_length_of_one_drops_single_samples_and_never_two_in_a_row(tmp_path):
    entry = _entry(tmp_path, _mode("dropout", "{ probability: 0.3, burst_len_mean: 1 }"))
    rng = generator_for(fault_stream("F-DEV-DROP", "F-1"), base_seed=5)
    injector = FaultInjector(
        entry, "value", [FaultInstance("F-1", "a_dropout", 0.0)], rngs={"F-1": rng}
    )

    values = _values(injector, [_sample(float(at)) for at in range(20000)])
    runs = _runs([value is None for value in values])

    assert set(runs) == {1}
    assert values.count(None) / len(values) == pytest.approx(0.3, abs=0.02)


def test_the_largest_share_a_burst_length_reaches_is_accepted(tmp_path):
    # Runs of mean 4 reach a share of 0.8, where every sample outside a run starts one.
    entry = _entry(tmp_path, _mode("dropout", "{ probability: 0.8, burst_len_mean: 4 }"))
    rng = Counting(uniforms=[0.999, 0.9, 0.999])
    injector = FaultInjector(
        entry, "value", [FaultInstance("F-1", "a_dropout", 0.0)], rngs={"F-1": rng}
    )

    assert _values(injector, [_sample(float(at)) for at in range(3)]) == [None, 20.0, None]


def test_a_burst_starts_off_at_the_onset_and_takes_no_draw_before_it(tmp_path):
    entry = _entry(tmp_path, _mode("dropout", "{ probability: 0.2, burst_len_mean: 4 }"))
    rng = Counting(uniforms=[0.7, 0.01])
    injector = FaultInjector(
        entry, "value", [FaultInstance("F-1", "a_dropout", 120.0)], rngs={"F-1": rng}
    )

    values = _values(injector, [_sample(float(at)) for at in (0, 60, 120, 180)])

    # 0.7 would continue a run and does not start one.
    assert values == [20.0, 20.0, 20.0, None]
    assert rng.draws == 2


def test_noise_up_with_a_duty_cycle_raises_the_noise_on_the_samples_its_draws_pick(tmp_path):
    entry = _entry(tmp_path, _mode("noise_up", "{ sigma_multiplier: 3.0, duty_cycle: 0.25 }"))
    rng = Counting(uniforms=[0.24, 0.25, 0.9, 0.0])
    injector = FaultInjector(
        entry, "value", [FaultInstance("F-1", "a_noise_up", 0.0)], rngs={"F-1": rng}
    )
    samples = [_sample(float(at), 20.4, noise=0.4) for at in range(4)]

    assert _values(injector, samples) == pytest.approx([21.2, 20.4, 20.4, 21.2], rel=1e-15)
    assert rng.draws == 4


def test_noise_up_with_a_duty_cycle_gives_the_spread_of_the_two_states_mixed(tmp_path):
    """A quarter of the samples at three times the noise.

    The variance is the channel's times 1 + 0.25 * (3^2 - 1) = 3, so the
    spread is 0.5 * sqrt(3), and the mean does not move.
    """
    entry = _entry(tmp_path, _mode("noise_up", "{ sigma_multiplier: 3.0, duty_cycle: 0.25 }"))
    channel = bind_channel(entry, "value")
    noise = generator_for(noise_stream(channel.channel, "dev-1"), base_seed=4)
    samples = channel.series([SampleContext(at_s=60.0 * index) for index in range(40000)], noise)
    rng = generator_for(fault_stream("F-DEV-NOISEUP", "F-1"), base_seed=4)
    injector = FaultInjector(
        entry, "value", [FaultInstance("F-1", "a_noise_up", 0.0)], rngs={"F-1": rng}
    )

    values = _reported(injector, list(samples))

    mean = sum(values) / len(values)
    spread = math.sqrt(sum((value - mean) ** 2 for value in values) / (len(values) - 1))
    assert mean == pytest.approx(20.0, abs=0.05)
    assert spread == pytest.approx(0.5 * math.sqrt(3.0), rel=0.03)


def test_noise_up_in_bursts_raises_the_noise_in_runs_of_the_mean_length(tmp_path):
    params = "{ sigma_multiplier: 3.0, duty_cycle: 0.25, burst_len_mean: 5 }"
    entry = _entry(tmp_path, _mode("noise_up", params))
    rng = generator_for(fault_stream("F-DEV-NOISEUP", "F-1"), base_seed=7)
    injector = FaultInjector(
        entry, "value", [FaultInstance("F-1", "a_noise_up", 0.0)], rngs={"F-1": rng}
    )
    samples = [_sample(float(at), 20.4, noise=0.4) for at in range(40000)]

    raised = [value != pytest.approx(20.4) for value in _reported(injector, samples)]
    runs = _runs(raised)

    assert raised.count(True) / len(raised) == pytest.approx(0.25, abs=0.02)
    assert sum(runs) / len(runs) == pytest.approx(5.0, abs=0.35)


def test_an_intermittent_fault_takes_its_draw_on_a_sample_another_fault_dropped(tmp_path):
    """The draws of one instance do not depend on another instance."""
    mute = _mode("dropout", mode_id="mute")
    noisy = _mode("noise_up", "{ sigma_multiplier: 3.0, duty_cycle: 0.5 }")
    entry = _entry(tmp_path, mute, noisy)
    rng = Counting(uniforms=[0.9, 0.1, 0.1])
    schedule = [
        FaultInstance("F-1", "mute", 60.0, clear_s=120.0),
        FaultInstance("F-2", "a_noise_up", 0.0),
    ]
    injector = FaultInjector(entry, "value", schedule, rngs={"F-2": rng})
    samples = [_sample(float(at), 20.4, noise=0.4) for at in (0, 60, 120)]

    assert _values(injector, samples) == [pytest.approx(20.4), None, pytest.approx(21.2)]
    assert rng.draws == 3


def test_two_runs_of_one_seed_drop_the_same_samples(tmp_path):
    entry = _entry(tmp_path, _mode("dropout", "{ probability: 0.2, burst_len_mean: 4 }"))

    def run() -> list[float | None]:
        rng = generator_for(fault_stream("F-DEV-DROP", "F-1"), base_seed=11)
        injector = FaultInjector(
            entry, "value", [FaultInstance("F-1", "a_dropout", 0.0)], rngs={"F-1": rng}
        )
        return _values(injector, [_sample(float(at)) for at in range(500)])

    assert run() == run()
    assert None in run()


# The chain.


def test_faults_run_in_the_order_the_entry_declares_their_modes(tmp_path):
    gain = _mode("calibration", "{ gain_error: 1.0 }", mode_id="gain")
    shift = _mode("calibration", "{ offset_error: 5.0 }", mode_id="shift")
    # The schedule lists the shift first in both cases. The entry decides.
    schedule = [FaultInstance("F-1", "shift", 0.0), FaultInstance("F-2", "gain", 0.0)]

    gain_first = FaultInjector(_entry(tmp_path / "a", gain, shift), "value", schedule)
    shift_first = FaultInjector(_entry(tmp_path / "b", shift, gain), "value", schedule)

    assert _values(gain_first, [_sample(0.0)]) == [20.0 * 2 + 5.0]
    assert _values(shift_first, [_sample(0.0)]) == [(20.0 + 5.0) * 2]
    assert [instance.instance_id for instance in gain_first.instances] == ["F-2", "F-1"]


def test_two_instances_of_one_mode_run_by_onset_then_by_id(tmp_path):
    entry = _entry(tmp_path, _mode("calibration", "{ offset_error: 1.0 }"))
    schedule = [
        FaultInstance("F-3", "a_calibration", 50.0),
        FaultInstance("F-2", "a_calibration", 50.0),
        FaultInstance("F-1", "a_calibration", 90.0),
    ]

    injector = FaultInjector(entry, "value", schedule)

    assert [instance.instance_id for instance in injector.instances] == ["F-2", "F-3", "F-1"]
    assert _values(injector, [_sample(0.0), _sample(60.0), _sample(120.0)]) == [20.0, 22.0, 23.0]


def test_a_dropped_sample_stays_dropped_and_a_later_fault_still_takes_its_draw(tmp_path):
    entry = _entry(
        tmp_path,
        _mode("dropout", mode_id="mute"),
        _mode("drift", "{ sigma_per_sqrt_day: 0.2 }", mode_id="walk"),
    )
    samples = [_sample(at) for at in (0.0, DAY, 2 * DAY, 3 * DAY)]
    walk = FaultInstance("F-walk", "walk", 0.0)
    mute = FaultInstance("F-mute", "mute", DAY, clear_s=2.5 * DAY)

    def run(schedule: list[FaultInstance]) -> tuple[list[float | None], Counting]:
        rng = Counting(normals=[0.3, -1.1, 0.7, 0.4])
        injector = FaultInjector(entry, "value", schedule, rngs={"F-walk": rng})
        return _values(injector, samples), rng

    alone, alone_rng = run([walk])
    muted, muted_rng = run([walk, mute])

    # The walk on the samples the mute lets through is the walk with no mute.
    assert muted == [alone[0], None, None, alone[3]]
    assert alone_rng.draws == muted_rng.draws == 4


def test_a_stuck_channel_after_a_drift_holds_the_drifted_value(tmp_path):
    entry = _entry(
        tmp_path,
        _mode("drift", "{ drift_rate_per_day: 1.0 }", mode_id="creep"),
        _mode("stuck_at", "{ mode: last }", mode_id="freeze"),
    )
    schedule = [FaultInstance("F-1", "creep", 0.0), FaultInstance("F-2", "freeze", 1.5 * DAY)]
    injector = FaultInjector(entry, "value", schedule)

    samples = [_sample(at) for at in (0.0, DAY, 2 * DAY, 3 * DAY)]

    assert _values(injector, samples) == [20.0, 21.0, 21.0, 21.0]


# The detectable instant of variability-and-faults.md C.3. The channel of
# these tests has Gaussian noise of 0.5, so three deviations are 1.5.


def _detectable(root: Path, kind: str, params: str, **options) -> float | None:
    channel_extra = options.pop("channel_extra", "")
    clear_s = options.pop("clear_s", None)
    entry = _entry(root, _mode(kind, params), channel_extra=channel_extra)
    instance = FaultInstance("F-1", f"a_{kind}", 1000.0, clear_s=clear_s)
    rngs = {"F-1": Counting()}
    at_s = FaultInjector(entry, "value", [instance], rngs=rngs).detectable_from("F-1", **options)
    # The function a schedule calls gives the same instant, with no injector
    # and no generator.
    assert detectable_instant(entry, instance, **options) == at_s
    return at_s


def test_a_slope_is_detectable_when_it_alone_has_climbed_k_noise_deviations(tmp_path):
    slope = "{ drift_rate_per_day: 0.5 }"

    assert _detectable(tmp_path / "a", "drift", slope) == 1000.0 + 3 * DAY
    assert _detectable(tmp_path / "b", "drift", slope, k=2.0) == 1000.0 + 2 * DAY
    # A walk on the slope does not move the instant: its mean is zero.
    both = "{ drift_rate_per_day: 0.5, sigma_per_sqrt_day: 0.2 }"
    assert _detectable(tmp_path / "c", "drift", both) == 1000.0 + 3 * DAY


def test_a_walk_with_no_slope_is_detectable_when_its_root_mean_square_gets_there(tmp_path):
    # 0.2 a root day reaches 1.5 after (1.5 / 0.2) squared days.
    at_s = _detectable(tmp_path, "drift", "{ sigma_per_sqrt_day: 0.2 }")

    assert at_s == pytest.approx(1000.0 + 56.25 * DAY, rel=1e-12)


def test_a_fault_that_clears_before_it_is_detectable_is_never_detectable(tmp_path):
    slope = "{ drift_rate_per_day: 0.5 }"

    assert _detectable(tmp_path / "a", "drift", slope, clear_s=1000.0 + 3 * DAY) is None
    assert _detectable(tmp_path / "b", "drift", slope, clear_s=1001.0 + 3 * DAY) == 1000.0 + 3 * DAY


@pytest.mark.parametrize(
    ("kind", "params", "expected"),
    [
        # A held value further than 1.5 from the level of 20 shows at the onset.
        ("stuck_at", "{ mode: fixed, stuck_value: -270.0 }", 1000.0),
        ("stuck_at", "{ mode: fixed, stuck_value: 21.5 }", None),
        ("stuck_at", "{ mode: fixed, stuck_value: 21.6 }", 1000.0),
        ("stuck_at", "{ mode: rail_high }", 1000.0),
        ("stuck_at", "{ mode: nan }", 1000.0),
        # A held last value sits inside the noise.
        ("stuck_at", "{ mode: last }", None),
        # 10% of 20 is 2.0, and 5% of 20 is 1.0.
        ("calibration", "{ gain_error: 0.1 }", 1000.0),
        ("calibration", "{ gain_error: 0.05 }", None),
        ("calibration", "{ gain_error: 0.05, offset_error: 0.6 }", 1000.0),
        ("calibration", "{ gain_error: 0.1, offset_error: -1.0 }", None),
        ("noise_up", "{ sigma_multiplier: 5.0 }", None),
        ("dropout", "{ probability: 0.3 }", 1000.0),
        ("dropout", "{}", 1000.0),
    ],
)
def test_a_step_fault_is_detectable_at_its_onset_or_never(tmp_path, kind, params, expected):
    limits = "\n      range: { min: -50.0, max: 250.0 }"

    at_s = _detectable(tmp_path, kind, params, level=20.0, channel_extra=limits)

    assert at_s == expected


@pytest.mark.parametrize(
    ("kind", "params"),
    [("stuck_at", "{ mode: fixed, stuck_value: 30.0 }"), ("calibration", "{ gain_error: 0.1 }")],
)
def test_a_fault_measured_against_the_level_needs_the_level(tmp_path, kind, params):
    with pytest.raises(FaultTransformError, match="none was given") as refusal:
        _detectable(tmp_path, kind, params)

    assert str(refusal.value).startswith(f"test_type.value a_{kind} (F-1) is measured against")


# A register that holds its last count. It gains 5 counts a second while the
# motor runs and none while it idles, and wraps at 1,000.


NO_NOISE = "{{ kind: none }}"
RESOLUTION = "\n      resolution: 1"


def _register(root: Path, params: str = "{ mode: last }") -> CatalogEntry:
    steady = "kind: steady_state\n        baseline: {{ kind: constant, value: 20.0 }}\n"
    counting = (
        "kind: counter\n        params: {{ rollover: 1000 }}\n"
        "        baseline: {{ kind: by_state, running: 5.0, idle: 0.0 }}\n"
    )
    text = ENTRY.replace(steady, counting).replace("{{ kind: gaussian, sigma: 0.5 }}", NO_NOISE)
    return _entry(root, _mode("stuck_at", params), channel_extra=RESOLUTION, text=text)


def _shows(entry: CatalogEntry, onset_s: float, states: str, clear_s: float | None = None):
    """Samples ten seconds apart from 0, one a letter: r for running and i for idle."""
    contexts = [
        SampleContext(at_s=10.0 * step, state={"r": "running", "i": "idle"}[letter])
        for step, letter in enumerate(states)
    ]
    instance = FaultInstance("F-1", "a_stuck_at", onset_s, clear_s=clear_s)
    injector = FaultInjector(entry, "value", [instance])
    at_s = injector.detectable_from("F-1", contexts=contexts)
    assert detectable_instant(entry, instance, contexts=contexts) == at_s
    # The instant is the first at which a run of the same samples reports a
    # count that is not the true one, and asking for it leaves the injector
    # as it was.
    samples = bind_channel(entry, "value").series(contexts, None)
    apart = [
        seen.at_s for seen in injector.series(samples) if seen.observed_value != seen.clean_value
    ]
    assert at_s == (apart[0] if apart else None)
    return at_s


def test_a_held_register_is_detectable_at_the_first_sample_its_count_falls_behind(tmp_path):
    entry = _register(tmp_path)

    # Running through the onset, the sample at the onset is behind already.
    assert _shows(entry, 20.0, "rrrrr") == 20.0
    # Between two samples, the next one is the first to say anything.
    assert _shows(entry, 21.0, "rrrrr") == 30.0
    # Idle at the onset, it waits for the motor.
    assert _shows(entry, 20.0, "rriiir") == 50.0
    # Held from the first sample on, it is behind at the second.
    assert _shows(entry, 0.0, "rrr") == 10.0


def test_a_held_register_that_never_falls_behind_is_never_detectable(tmp_path):
    entry = _register(tmp_path)

    assert _shows(entry, 20.0, "rriiii") is None
    # It clears in the idle hours, before the motor runs.
    assert _shows(entry, 20.0, "rriiirr", clear_s=50.0) is None
    # No sample comes at or after the onset.
    assert _shows(entry, 90.0, "rrr") is None


def test_a_held_register_needs_the_contexts_of_its_samples(tmp_path):
    entry = _register(tmp_path / "a")
    instance = FaultInstance("F-1", "a_stuck_at", 20.0)

    with pytest.raises(FaultTransformError, match="no contexts of the samples were given"):
        detectable_instant(entry, instance)
    # A fixed value is measured against the level, on a register as elsewhere.
    fixed = _register(tmp_path / "b", "{ mode: fixed, stuck_value: 7.0 }")
    assert detectable_instant(fixed, instance, level=100.0) == 20.0


def test_the_detectable_instant_of_an_instance_the_injector_does_not_apply_is_refused(tmp_path):
    entry = _entry(tmp_path, _mode("dropout"))
    injector = FaultInjector(entry, "value", [FaultInstance("F-1", "a_dropout", 0.0)])

    with pytest.raises(FaultTransformError) as unknown:
        injector.detectable_from("F-2")
    with pytest.raises(FaultTransformError, match="k is 0, which is not above 0"):
        injector.detectable_from("F-1", k=0.0)

    assert str(unknown.value) == "test_type.value applies no instance named F-2; it applies F-1"


# Rule R6: a fault does not move the clean series.


def test_the_clean_series_of_a_channel_is_the_same_with_a_fault_and_without_one(tmp_path):
    entry = _entry(
        tmp_path,
        _mode("noise_up", "{ sigma_multiplier: 3.0 }"),
        _mode("drift", "{ sigma_per_sqrt_day: 0.2 }"),
        _mode("dropout", "{ probability: 0.5 }"),
    )
    contexts = [SampleContext(at_s=60.0 * index) for index in range(200)]

    def clean(with_faults: bool) -> tuple[list[float], float]:
        channel = bind_channel(entry, "value")
        rng = generator_for(noise_stream(channel.channel, "dev-1"), base_seed=6)
        schedule = [
            FaultInstance(f"F-{kind}", f"a_{kind}", 600.0)
            for kind in ("noise_up", "drift", "dropout")
        ]
        rngs = {
            instance.instance_id: generator_for(
                fault_stream("F-DEV-ANY", instance.instance_id), base_seed=6
            )
            for instance in schedule
        }
        injector = FaultInjector(entry, "value", schedule if with_faults else [], rngs=rngs)
        observed = injector.series(channel.series(contexts, rng))
        assert (
            any(sample.observed_value != sample.clean_value for sample in observed) is with_faults
        )
        return [sample.clean_value for sample in observed], float(rng.normal(0.0, 1.0))

    assert clean(with_faults=True) == clean(with_faults=False)


# Refusals.


@pytest.mark.parametrize(
    ("kind", "params", "words"),
    [
        ("drift", "{}", "neither a drift_rate_per_day nor a sigma_per_sqrt_day above 0"),
        ("drift", "{ drift_rate_per_day: -0.5 }", "the direction of a drift is its sign"),
        ("drift", "{ drift_rate_per_day: 0.5, sign: 2 }", "a sign is 1 or -1"),
        ("drift", "{ drift_rate_per_dy: 0.5 }", "did you mean 'drift_rate_per_day'?"),
        (
            "drift",
            "{ rate_multiplier: 12.0 }",
            "it reads: drift_rate_per_day, sigma_per_sqrt_day, sign",
        ),
        (
            "drift",
            '{ drift_rate_per_day: "fast" }',
            "has drift_rate_per_day 'fast', which is not a number",
        ),
        ("drift", "{ drift_rate_per_day: true }", "which is not a number"),
        ("stuck_at", "{}", "has a mode of None; the modes of a stuck-at fault are last, fixed"),
        ("stuck_at", "{ mode: high }", "has a mode of 'high'"),
        ("stuck_at", "{ mode: last, stuck_value: 3.0 }", "stuck_value goes with the mode fixed"),
        ("stuck_at", "{ mode: fixed }", "stuck_value goes with the mode fixed"),
        ("stuck_at", "{ mode: rail_high }", "holds a rail, and the channel declares no range"),
        ("stuck_at", "{ mode: last, duration_s: 60 }", "it reads: mode, stuck_value"),
        ("calibration", "{}", "neither a gain_error nor an offset_error other than 0"),
        ("calibration", "{ gain_eror: 0.1 }", "did you mean 'gain_error'?"),
        ("noise_up", "{}", "needs the parameter sigma_multiplier"),
        ("noise_up", "{ sigma_multiplier: 1.0 }", "a sigma_multiplier of 1, which is not above 1"),
        (
            "noise_up",
            "{ sigma_multiplier: 2.0, period_s: 5 }",
            "it reads: burst_len_mean, duty_cycle, sigma_multiplier",
        ),
        (
            "noise_up",
            "{ sigma_multiplier: 2.0, duty_cycle: 0 }",
            "a duty_cycle of 0, which is not above 0 and at most 1",
        ),
        ("noise_up", "{ sigma_multiplier: 2.0, duty_cycle: 1.2 }", "a duty_cycle of 1.2"),
        (
            "noise_up",
            "{ sigma_multiplier: 2.0, burst_len_mean: 4 }",
            "a burst_len_mean and a duty_cycle of 1, which acts on every sample",
        ),
        (
            "noise_up",
            "{ sigma_multiplier: 2.0, duty_cycle: 0.5 }",
            "draws, and no generator was given for its stream fault.F-DEV-NOISEUP.F-1.progression",
        ),
        ("dropout", "{ probability: 0 }", "a probability of 0, which is not above 0 and at most 1"),
        ("dropout", "{ probability: 1.5 }", "a probability of 1.5"),
        ("dropout", "{ p: 0.5 }", "it reads: burst_len_mean, probability"),
        (
            "dropout",
            "{ probability: 0.2, burst_len_mean: 0.5 }",
            "a burst_len_mean of 0.5, which is below 1 sample",
        ),
        (
            "dropout",
            "{ burst_len_mean: 4 }",
            "a burst_len_mean and a probability of 1, which acts on every sample",
        ),
        (
            "dropout",
            "{ probability: 0.9, burst_len_mean: 4 }",
            "a probability of 0.9 in runs of mean 4, and runs that long reach a share of 0.8 at "
            "most",
        ),
        ("dropout", '{ probability: 0.2, burst_len_mean: "long" }', "which is not a number"),
    ],
)
def test_a_fault_a_transform_cannot_apply_is_refused_when_the_injector_is_built(
    tmp_path, kind, params, words
):
    entry = _entry(tmp_path, _mode(kind, params))

    with pytest.raises(FaultTransformError, match=re.escape(words)) as refusal:
        FaultInjector(entry, "value", [FaultInstance("F-1", f"a_{kind}", 0.0)])

    assert str(refusal.value).startswith(f"test_type.value a_{kind} (F-1) ")


def test_the_parameters_of_an_instance_lie_over_the_ones_the_mode_declares(tmp_path):
    entry = _entry(tmp_path, _mode("calibration", "{ gain_error: 0.5, offset_error: 1.0 }"))
    instance = FaultInstance("F-1", "a_calibration", 0.0, params=(("offset_error", 4.0),))

    assert _values(FaultInjector(entry, "value", [instance]), [_sample(0.0)]) == [34.0]


def test_the_stream_of_an_instance_carries_its_class_id_once():
    # variability-and-faults.md A.2 writes the stream of instance
    # F-MECH-BEARING.0003 as fault.F-MECH-BEARING.0003.progression.
    assert fault_stream("F-MECH-BEARING", "F-MECH-BEARING.0003") == (
        "fault.F-MECH-BEARING.0003.progression"
    )
    assert fault_stream("F-DEV-DRIFT", "F-DEV-DRIFT.0012", "jitter") == (
        "fault.F-DEV-DRIFT.0012.jitter"
    )
    # An id of another shape is carried whole, and so is one of another class.
    assert fault_stream("F-DEV-DRIFT", "F-7") == "fault.F-DEV-DRIFT.F-7.progression"
    assert fault_stream("F-DEV-DRIFT", "F-DEV-DRIFTER") == (
        "fault.F-DEV-DRIFT.F-DEV-DRIFTER.progression"
    )


def test_the_detectable_instant_of_an_instance_in_no_injector_is_refused_for_a_mode_not_declared(
    tmp_path,
):
    entry = _entry(tmp_path, _mode("drift", "{ drift_rate_per_day: 0.5 }"))

    with pytest.raises(FaultTransformError, match="'a_stuck_at', which test_type does not declare"):
        detectable_instant(entry, FaultInstance("F-1", "a_stuck_at", 0.0))
    with pytest.raises(FaultTransformError, match="not above 0"):
        detectable_instant(entry, FaultInstance("F-1", "a_drift", 0.0), k=-1.0)
