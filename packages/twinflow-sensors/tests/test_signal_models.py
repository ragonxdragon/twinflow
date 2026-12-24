"""Signal models: a catalog channel sampled by the model of its kind.

docs/design/iot-fleet.md 5.2 step 2 and 5.3. Every channel here is declared
in a catalog written for the test and loaded by the loader, so a test reads
the same YAML an author would write.

The two kinds with dynamics are held three ways: against the closed form at a
chosen instant, against the property that two half steps equal one whole
step, and, for the lag, against the differential equation integrated in
small steps.
"""

from __future__ import annotations

import math
import sys
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

from twinflow.rng import generator_for
from twinflow.sensors import (
    SIGNAL_MODELS,
    BoundChannel,
    CatalogChannel,
    CatalogEntry,
    SampleContext,
    SignalModelError,
    SignalModelRegistry,
    bind_channel,
    drift_stream,
    load_sensor_catalog,
    noise_stream,
)

REGISTRY = """\
capabilities:
  - id: anything
    realised_by: "twinflow.sensors.bind_channel"
"""

ENTRY = """\
- type_id: {type_id}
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
{signal}
      drift: {{ kind: none, why: "the test declares none" }}
      msa:
        msa_note: "no gauge study reads this channel"
  device_faults:
    - link_flap
"""

STEADY = """\
        kind: steady_state
        baseline: { kind: constant, value: 20.0 }
        noise: { kind: gaussian, sigma: 0.5 }
"""

DUTY = """\
        kind: duty_cycled
        params: { settling_s: 30 }
        baseline: { kind: by_state, running: 5.0, idle: 1.0 }
        noise: { kind: none }
"""

LAG = """\
        kind: first_order_lag
        params: { tau_s: 600, gain_per_load: 0.01 }
        baseline: { kind: environment }
        noise: { kind: none }
"""


def _entry(root: Path, signal: str, type_id: str = "test_type") -> CatalogEntry:
    sensors = root / "catalog" / "sensors"
    sensors.mkdir(parents=True, exist_ok=True)
    (root / "catalog" / "capabilities.yaml").write_text(REGISTRY, encoding="utf-8")
    text = ENTRY.format(type_id=type_id, signal=signal)
    (sensors / "industrial_equipment.yaml").write_text(text, encoding="utf-8")
    return load_sensor_catalog(sensors).entry(type_id)


def _bound(root: Path, signal: str) -> BoundChannel:
    return bind_channel(_entry(root, signal), "value")


class NoDraws:
    """A generator that fails the test if anything draws from it."""

    def normal(self, loc: float, scale: float) -> float:
        raise AssertionError("a draw was taken from a channel that declares no noise")


def _levels(channel: BoundChannel, contexts: list[SampleContext]) -> list[float]:
    return [sample.level for sample in channel.series(contexts, NoDraws())]


# The registry.


def test_the_kinds_built_here_are_registered_in_the_order_the_design_lists_them():
    assert SIGNAL_MODELS.kinds() == ("steady_state", "first_order_lag", "duty_cycled")


def test_a_kind_has_one_provider_and_the_refusal_names_both():
    registry = SignalModelRegistry()

    @registry.register("counter")
    def first(channel: CatalogChannel, owner: str):
        raise NotImplementedError

    with pytest.raises(SignalModelError) as caught:

        @registry.register("counter")
        def second(channel: CatalogChannel, owner: str):
            raise NotImplementedError

    assert "'counter' has two providers" in str(caught.value)
    assert "first" in str(caught.value) and "second" in str(caught.value)


def test_a_name_outside_the_twelve_kinds_cannot_be_registered():
    with pytest.raises(SignalModelError, match="'thermal_blob' is not a signal-model kind"):
        SignalModelRegistry().register("thermal_blob")


def test_a_kind_with_no_model_is_refused_with_the_kinds_that_have_one(tmp_path):
    signal = STEADY.replace("kind: steady_state", "kind: counter")
    entry = _entry(tmp_path, signal)

    with pytest.raises(SignalModelError) as caught:
        bind_channel(entry, "value")

    assert "test_type.value uses the kind 'counter', which has no model" in str(caught.value)
    assert "steady_state, first_order_lag, duty_cycled" in str(caught.value)


def test_bind_reads_the_registry_it_is_handed(tmp_path):
    registry = SignalModelRegistry()

    class Ramp:
        def level(self, ctx: SampleContext) -> float:
            return 2.0 * ctx.at_s

    @registry.register("counter")
    def build(channel: CatalogChannel, owner: str) -> Ramp:
        return Ramp()

    signal = STEADY.replace("kind: steady_state", "kind: counter").replace(
        "{ kind: gaussian, sigma: 0.5 }", "{ kind: none }"
    )
    channel = bind_channel(_entry(tmp_path, signal), "value", registry=registry)

    assert channel.sample(SampleContext(at_s=3.0), NoDraws()).level == 6.0
    assert registry.kinds() == ("counter",)


def test_a_channel_the_entry_does_not_have_is_a_key_error(tmp_path):
    with pytest.raises(KeyError, match="test_type has no channel 'nope'"):
        bind_channel(_entry(tmp_path, STEADY), "nope")


# Noise.


def test_gaussian_noise_is_one_draw_a_sample_on_top_of_the_level(tmp_path):
    channel = _bound(tmp_path, STEADY)
    stream = noise_stream(channel.channel, "dev-1")
    contexts = [SampleContext(at_s=60.0 * i) for i in range(5)]

    samples = channel.series(contexts, generator_for(stream, base_seed=11))

    reference = generator_for(stream, base_seed=11)
    draws = [float(reference.normal(0.0, 0.5)) for _ in contexts]
    assert [sample.level for sample in samples] == [20.0] * 5
    assert [sample.clean_value for sample in samples] == [20.0 + draw for draw in draws]
    assert [sample.at_s for sample in samples] == [0.0, 60.0, 120.0, 180.0, 240.0]
    assert {sample.unit for sample in samples} == {"Cel"}


def test_a_channel_that_declares_no_noise_takes_no_draw(tmp_path):
    channel = _bound(tmp_path, DUTY)

    sample = channel.sample(SampleContext(at_s=0.0, state="running"), NoDraws())

    assert sample.clean_value == sample.level == 5.0


def test_the_noise_stream_is_named_for_the_measurand_and_the_device(tmp_path):
    channel = _bound(tmp_path, STEADY)

    assert noise_stream(channel.channel, "conv-02-motor") == "sensor.thing.conv-02-motor.noise"


def test_the_same_seed_gives_the_same_series_and_another_seed_does_not(tmp_path):
    contexts = [SampleContext(at_s=60.0 * i) for i in range(20)]

    def run(seed: int) -> list[float]:
        channel = _bound(tmp_path, STEADY)
        rng = generator_for("sensor.thing.dev-1.noise", base_seed=seed)
        return [sample.clean_value for sample in channel.series(contexts, rng)]

    assert run(5) == run(5)
    assert run(5) != run(6)


# steady_state.


def test_a_steady_channel_holds_its_baseline_whatever_the_twin_reports(tmp_path):
    channel = _bound(tmp_path, STEADY.replace("{ kind: gaussian, sigma: 0.5 }", "{ kind: none }"))
    contexts = [
        SampleContext(at_s=0.0),
        SampleContext(at_s=100.0, state="running", load=9.0, environment=80.0),
        SampleContext(at_s=1e6, state="idle"),
    ]

    assert _levels(channel, contexts) == [20.0, 20.0, 20.0]


# duty_cycled.


def test_a_duty_cycled_channel_starts_at_the_level_of_its_first_state(tmp_path):
    channel = _bound(tmp_path, DUTY)

    assert _levels(channel, [SampleContext(at_s=500.0, state="idle")]) == [1.0]


def test_with_no_settling_time_the_level_switches_with_the_state(tmp_path):
    channel = _bound(tmp_path, DUTY.replace("        params: { settling_s: 30 }\n", ""))
    states = ["idle", "running", "running", "idle"]
    contexts = [SampleContext(at_s=10.0 * i, state=state) for i, state in enumerate(states)]

    assert _levels(channel, contexts) == [1.0, 5.0, 5.0, 1.0]


def test_with_a_settling_time_the_level_closes_the_gap_exponentially(tmp_path):
    channel = _bound(tmp_path, DUTY)
    half_life = 30.0 * math.log(2.0)
    contexts = [
        SampleContext(at_s=0.0, state="idle"),
        SampleContext(at_s=half_life, state="running"),
        SampleContext(at_s=2 * half_life, state="running"),
    ]

    levels = _levels(channel, contexts)

    # The state of a sample is taken to have held since the sample before it.
    assert levels[0] == 1.0
    assert levels[1] == pytest.approx(3.0, rel=1e-12)
    assert levels[2] == pytest.approx(4.0, rel=1e-12)


def test_a_state_the_baseline_does_not_name_is_refused_with_the_ones_it_does(tmp_path):
    channel = _bound(tmp_path, DUTY)

    with pytest.raises(SignalModelError) as caught:
        channel.sample(SampleContext(at_s=0.0, state="faulted"), NoDraws())

    assert "no level for the state 'faulted'" in str(caught.value)
    assert "its states are idle, running" in str(caught.value)


@pytest.mark.parametrize("signal", [DUTY, LAG])
def test_a_sample_before_the_last_one_is_refused(tmp_path, signal):
    channel = _bound(tmp_path, signal)
    channel.sample(SampleContext(at_s=100.0, state="idle", environment=20.0), NoDraws())

    with pytest.raises(SignalModelError, match="samples go in time order"):
        channel.sample(SampleContext(at_s=99.0, state="idle", environment=20.0), NoDraws())


@pytest.mark.parametrize("signal", [DUTY, LAG])
def test_a_second_sample_at_the_same_instant_does_not_move_the_level(tmp_path, signal):
    channel = _bound(tmp_path, signal)
    first = SampleContext(at_s=100.0, state="idle", environment=20.0)
    again = SampleContext(at_s=100.0, state="running", environment=90.0, load=3.0)

    levels = _levels(channel, [first, again])

    assert levels[1] == levels[0]


_GAPS = st.floats(min_value=0.0, max_value=5000.0, allow_nan=False)
_SPLITS = st.floats(min_value=0.0, max_value=1.0, allow_nan=False)


@given(gap=_GAPS, split=_SPLITS)
def test_two_parts_of_a_gap_settle_a_duty_cycled_level_as_far_as_the_whole_gap(
    tmp_path_factory, gap, split
):
    # Fails when the step is not the exact solution, such as an Euler step,
    # whose result depends on how the gap is cut.
    root = tmp_path_factory.mktemp("duty")
    start = SampleContext(at_s=0.0, state="idle")
    middle = SampleContext(at_s=gap * split, state="running")
    end = SampleContext(at_s=gap, state="running")

    whole = _levels(_bound(root / "whole", DUTY), [start, end])[-1]
    parts = _levels(_bound(root / "parts", DUTY), [start, middle, end])[-1]

    assert parts == pytest.approx(whole, rel=1e-12, abs=1e-12)


# first_order_lag.


def test_a_lagged_channel_starts_where_its_first_inputs_would_settle_it(tmp_path):
    channel = _bound(tmp_path, LAG)

    levels = _levels(channel, [SampleContext(at_s=0.0, environment=20.0, load=4.0)])

    # x_env + k * load * tau = 20 + 0.01 * 4 * 600.
    assert levels == [pytest.approx(44.0, rel=1e-12)]


def test_a_lagged_channel_closes_all_but_one_over_e_of_a_step_in_one_time_constant(tmp_path):
    channel = _bound(tmp_path, LAG)
    contexts = [
        SampleContext(at_s=0.0, environment=20.0),
        SampleContext(at_s=600.0, environment=30.0),
        SampleContext(at_s=1e9, environment=30.0),
    ]

    levels = _levels(channel, contexts)

    assert levels[0] == 20.0
    assert levels[1] == pytest.approx(30.0 - 10.0 / math.e, rel=1e-12)
    assert levels[2] == pytest.approx(30.0, rel=1e-12)


def test_load_raises_where_a_lagged_channel_settles_by_gain_times_load_times_tau(tmp_path):
    channel = _bound(tmp_path, LAG)
    contexts = [
        SampleContext(at_s=0.0, environment=20.0, load=0.0),
        SampleContext(at_s=1e9, environment=20.0, load=5.0),
    ]

    assert _levels(channel, contexts) == [20.0, pytest.approx(50.0, rel=1e-12)]


def test_the_lag_is_the_solution_of_the_equation_the_design_writes(tmp_path):
    # dx/dt = (x_env - x) / tau + k * load, integrated in steps of 0.01 s.
    tau, gain, environment, load = 600.0, 0.01, 35.0, 2.0
    x, step = 20.0, 0.01
    for _ in range(int(900.0 / step)):
        x += step * ((environment - x) / tau + gain * load)
    channel = _bound(tmp_path, LAG)
    contexts = [
        SampleContext(at_s=0.0, environment=20.0),
        SampleContext(at_s=900.0, environment=environment, load=load),
    ]

    levels = _levels(channel, contexts)

    assert levels[1] == pytest.approx(x, abs=1e-3)
    assert abs(levels[1] - levels[0]) > 10.0


@given(gap=_GAPS, split=_SPLITS)
def test_two_parts_of_a_gap_move_a_lagged_level_as_far_as_the_whole_gap(
    tmp_path_factory, gap, split
):
    root = tmp_path_factory.mktemp("lag")
    start = SampleContext(at_s=0.0, environment=20.0)
    middle = SampleContext(at_s=gap * split, environment=60.0, load=1.5)
    end = SampleContext(at_s=gap, environment=60.0, load=1.5)

    whole = _levels(_bound(root / "whole", LAG), [start, end])[-1]
    parts = _levels(_bound(root / "parts", LAG), [start, middle, end])[-1]

    assert parts == pytest.approx(whole, rel=1e-12, abs=1e-12)


def test_a_lagged_channel_that_follows_the_environment_needs_one(tmp_path):
    channel = _bound(tmp_path, LAG)

    with pytest.raises(SignalModelError, match="follows the environment, and the sample at 0 s"):
        channel.sample(SampleContext(at_s=0.0), NoDraws())


def test_a_constant_baseline_is_the_environment_of_a_lagged_channel(tmp_path):
    signal = LAG.replace("{ kind: environment }", "{ kind: constant, value: 22.0 }")
    channel = _bound(tmp_path, signal)

    levels = _levels(channel, [SampleContext(at_s=0.0, environment=90.0)])

    assert levels == [22.0]


def test_a_level_that_is_not_finite_is_refused(tmp_path):
    channel = _bound(tmp_path, LAG)

    with pytest.raises(SignalModelError, match=r"test_type\.value has a level of inf at 0"):
        channel.sample(SampleContext(at_s=0.0, environment=math.inf), NoDraws())


# A model refuses a channel it cannot sample as declared.


@pytest.mark.parametrize(
    ("signal", "old", "new", "words"),
    [
        (
            STEADY,
            "{ kind: constant, value: 20.0 }",
            "{ kind: by_state, on: 1 }",
            "constant baseline",
        ),
        (STEADY, "value: 20.0", "valu: 20.0", "did you mean 'value'?"),
        (STEADY, "value: 20.0", "value: warm", "needs a number for 'value', got 'warm'"),
        (STEADY, "value: 20.0", "value: true", "needs a number for 'value', got True"),
        (STEADY, "{ kind: constant, value: 20.0 }", "{ kind: constant }", "needs 'value'"),
        (STEADY, "        baseline:", "        params: { tau_s: 1 }\n        baseline:", "'tau_s'"),
        (STEADY, "sigma: 0.5", "sigma: -0.5", "sigma of -0.5, which is below zero"),
        (STEADY, "sigma: 0.5", "sigm: 0.5", "did you mean 'sigma'?"),
        (STEADY, "{ kind: gaussian, sigma: 0.5 }", "{ kind: gaussian }", "needs 'sigma'"),
        (STEADY, "{ kind: gaussian, sigma: 0.5 }", "{ kind: none, sigma: 0.5 }", "'sigma'"),
        (STEADY, "{ kind: gaussian, sigma: 0.5 }", "{ kind: delegated, to: rf }", "nothing here"),
        (
            DUTY,
            "{ kind: by_state, running: 5.0, idle: 1.0 }",
            "{ kind: constant, value: 1 }",
            "by_state",
        ),
        (
            DUTY,
            "{ kind: by_state, running: 5.0, idle: 1.0 }",
            "{ kind: by_state }",
            "names no state",
        ),
        (DUTY, "running: 5.0", "running: fast", "needs a number for 'running'"),
        (DUTY, "settling_s: 30", "settling_s: -1", "settling_s of -1, below zero"),
        (DUTY, "settling_s: 30", "settling: 30", "did you mean 'settling_s'?"),
        (LAG, "tau_s: 600, ", "", "needs 'tau_s'"),
        (LAG, "tau_s: 600", "tau_s: 0", "tau_s of 0, which is not above 0"),
        (LAG, "gain_per_load: 0.01", "gain_per_lod: 0.01", "did you mean 'gain_per_load'?"),
        (LAG, "gain_per_load: 0.01", "gain: 0.01", "it reads: gain_per_load, tau_s"),
        (LAG, "{ kind: environment }", "{ kind: ambient }", "constant, or environment"),
        (LAG, "{ kind: environment }", "{ kind: environment, value: 3 }", "'value'"),
    ],
)
def test_a_channel_a_model_cannot_sample_is_refused_at_bind(tmp_path, signal, old, new, words):
    assert signal.count(old) == 1
    entry = _entry(tmp_path, signal.replace(old, new))

    with pytest.raises(SignalModelError) as caught:
        bind_channel(entry, "value")

    assert words in str(caught.value)
    assert str(caught.value).startswith("test_type.value ")


@pytest.mark.parametrize(
    ("old", "new", "words"),
    [
        (
            '      drift: { kind: none, why: "the test declares none" }\n',
            "      drift: { kind: arrhenius, activation_ev: 0.7 }\n",
            "declares a drift of kind 'arrhenius', which nothing here samples",
        ),
        (
            "      msa:\n",
            "      degradation: { kind: random_walk, rate_per_day: 0.01 }\n      msa:\n",
            "declares a degradation rate of 0.01 a day, which nothing here applies",
        ),
    ],
)
def test_a_channel_with_a_term_nothing_samples_is_refused_and_not_sampled_without_it(
    tmp_path, old, new, words
):
    # variability-and-faults.md B.10 adds drift to every reading. Sampling a
    # drifting channel with no drift would give a series its entry does not
    # describe, and nothing downstream could tell.
    text = ENTRY.format(type_id="test_type", signal=STEADY)
    assert text.count(old) == 1
    sensors = tmp_path / "catalog" / "sensors"
    sensors.mkdir(parents=True)
    (tmp_path / "catalog" / "capabilities.yaml").write_text(REGISTRY, encoding="utf-8")
    (sensors / "industrial_equipment.yaml").write_text(text.replace(old, new), encoding="utf-8")
    entry = load_sensor_catalog(sensors).entry("test_type")

    with pytest.raises(SignalModelError) as caught:
        bind_channel(entry, "value")

    assert words in str(caught.value)


def test_a_degradation_block_with_a_limit_and_no_rate_binds(tmp_path):
    text = (
        ENTRY.format(type_id="test_type", signal=STEADY)
        .replace(
            "      msa:\n",
            "      degradation: { kind: fault_only, alarm_limit: 30.0 }\n      msa:\n",
        )
        .replace("  channels:\n", '  limit_source: "a test"\n  channels:\n')
    )
    sensors = tmp_path / "catalog" / "sensors"
    sensors.mkdir(parents=True)
    (tmp_path / "catalog" / "capabilities.yaml").write_text(REGISTRY, encoding="utf-8")
    (sensors / "industrial_equipment.yaml").write_text(text, encoding="utf-8")

    assert bind_channel(load_sensor_catalog(sensors).entry("test_type"), "value")


# Drift and colored noise, the families of variability-and-faults.md B.1.

NO_DRIFT = '      drift: { kind: none, why: "the test declares none" }\n'
QUIET = STEADY.replace("{ kind: gaussian, sigma: 0.5 }", "{ kind: none }")
DAY = 86400.0


def _drifting_entry(root: Path, drift: str, signal: str = QUIET) -> CatalogEntry:
    text = ENTRY.format(type_id="test_type", signal=signal)
    assert text.count(NO_DRIFT) == 1
    sensors = root / "catalog" / "sensors"
    sensors.mkdir(parents=True, exist_ok=True)
    (root / "catalog" / "capabilities.yaml").write_text(REGISTRY, encoding="utf-8")
    text = text.replace(NO_DRIFT, f"      drift: {drift}\n")
    (sensors / "industrial_equipment.yaml").write_text(text, encoding="utf-8")
    return load_sensor_catalog(sensors).entry("test_type")


def _drifting(root: Path, drift: str, signal: str = QUIET) -> BoundChannel:
    return bind_channel(_drifting_entry(root, drift, signal), "value")


WIENER = "{ kind: wiener, per_day: 0.03, sigma_per_sqrt_day: 0.015 }"


def test_a_wiener_drift_is_a_signed_slope_with_a_walk_on_it_zero_at_the_first_sample(tmp_path):
    channel = _drifting(tmp_path, WIENER)
    stream = drift_stream(channel.channel, "dev-1")
    times = [0.0, 0.5 * DAY, 2.0 * DAY, 2.0 * DAY, 9.0 * DAY]
    contexts = [SampleContext(at_s=at) for at in times]

    samples = channel.series(contexts, NoDraws(), generator_for(stream, base_seed=3))

    reference = generator_for(stream, base_seed=3)
    draws = [float(reference.normal(0.0, 1.0)) for _ in times]
    sign = 1.0 if draws[0] >= 0.0 else -1.0
    walk, expected = 0.0, [0.0]
    for index in range(1, len(times)):
        gap_days = (times[index] - times[index - 1]) / DAY
        walk += 0.015 * math.sqrt(gap_days) * draws[index]
        expected.append(sign * 0.03 * times[index] / DAY + walk)
    assert stream == "sensor.thing.dev-1.drift"
    assert channel.drifts
    assert [sample.drift for sample in samples] == expected
    assert [sample.level for sample in samples] == [20.0] * 5
    assert [sample.clean_value for sample in samples] == [20.0 + drift for drift in expected]
    # Two samples at one instant: the walk does not move in no time.
    assert samples[3].drift == samples[2].drift


def test_with_no_walk_the_drift_is_a_straight_slope_whose_sign_holds(tmp_path):
    channel = _drifting(tmp_path, "{ kind: wiener, per_day: 0.5, sigma_per_sqrt_day: 0 }")
    rng = generator_for("sensor.thing.dev-1.drift", base_seed=1)
    contexts = [SampleContext(at_s=day * DAY) for day in range(5)]

    drifts = [sample.drift for sample in channel.series(contexts, NoDraws(), rng)]

    sign = 1.0 if drifts[1] > 0 else -1.0
    assert drifts == [sign * 0.5 * day for day in range(5)]


def test_the_sign_of_the_slope_is_drawn_per_device(tmp_path):
    # B.10: the drift sign is drawn per device. Twenty devices that all
    # drifted one way would make a fleet-wide bias out of a per-device term.
    signs = []
    entry = _drifting_entry(tmp_path, "{ kind: wiener, per_day: 1.0, sigma_per_sqrt_day: 0 }")
    for device in range(20):
        channel = bind_channel(entry, "value")
        rng = generator_for(f"sensor.thing.dev-{device}.drift", base_seed=1)
        contexts = [SampleContext(at_s=0.0), SampleContext(at_s=DAY)]
        signs.append(channel.series(contexts, NoDraws(), rng)[1].drift)

    assert sorted(set(signs)) == [-1.0, 1.0]
    assert 5 <= signs.count(1.0) <= 15


def test_the_spread_of_the_walk_at_an_instant_does_not_depend_on_the_sample_period(
    tmp_path_factory,
):
    # The increment over a gap has variance sigma^2 * gap_in_days, so ten
    # steps to day 4 spread as wide as one. 2,000 devices each way; the
    # standard error of a variance estimate at that count is about 3%.
    drift = "{ kind: wiener, per_day: 0, sigma_per_sqrt_day: 0.5 }"
    entry = _drifting_entry(tmp_path_factory.mktemp("walk"), drift)

    def variance(steps: int) -> float:
        contexts = [SampleContext(at_s=4.0 * DAY * step / steps) for step in range(steps + 1)]
        ends = []
        for device in range(2000):
            channel = bind_channel(entry, "value")
            rng = generator_for(f"sensor.thing.dev-{device}.drift", base_seed=steps)
            ends.append(channel.series(contexts, NoDraws(), rng)[-1].drift)
        mean = sum(ends) / len(ends)
        return sum((end - mean) ** 2 for end in ends) / (len(ends) - 1)

    # sigma^2 * days = 0.25 * 4.
    assert variance(1) == pytest.approx(1.0, rel=0.12)
    assert variance(10) == pytest.approx(1.0, rel=0.12)


def test_a_channel_that_drifts_needs_the_generator_of_its_drift_stream(tmp_path):
    channel = _drifting(tmp_path, WIENER)

    with pytest.raises(SignalModelError, match="drifts, and no generator was given"):
        channel.sample(SampleContext(at_s=0.0), NoDraws())


def test_a_channel_with_no_drift_takes_no_drift_draw(tmp_path):
    channel = _bound(tmp_path, QUIET)

    sample = channel.sample(SampleContext(at_s=0.0), NoDraws(), NoDraws())

    assert not channel.drifts
    assert sample.drift == 0.0


def test_a_drift_sampled_before_its_last_sample_is_refused(tmp_path):
    channel = _drifting(tmp_path, WIENER)
    rng = generator_for("sensor.thing.dev-1.drift", base_seed=1)
    channel.sample(SampleContext(at_s=100.0), NoDraws(), rng)

    with pytest.raises(SignalModelError, match="samples go in time order"):
        channel.sample(SampleContext(at_s=50.0), NoDraws(), rng)


AR1 = STEADY.replace("{ kind: gaussian, sigma: 0.5 }", "{ kind: ar1, phi: 0.72, sigma: 0.11 }")


def test_ar1_noise_is_the_recurrence_started_from_its_stationary_distribution(tmp_path):
    channel = _bound(tmp_path, AR1)
    stream = noise_stream(channel.channel, "dev-1")
    contexts = [SampleContext(at_s=60.0 * i) for i in range(6)]

    samples = channel.series(contexts, generator_for(stream, base_seed=9))

    reference = generator_for(stream, base_seed=9)
    noise = [float(reference.normal(0.0, 0.11 / math.sqrt(1.0 - 0.72**2)))]
    for _ in contexts[1:]:
        noise.append(0.72 * noise[-1] + float(reference.normal(0.0, 0.11)))
    assert [sample.clean_value for sample in samples] == [20.0 + value for value in noise]


def test_ar1_noise_has_the_variance_and_the_lag_one_correlation_the_family_states(tmp_path):
    # B.1: stationary variance s^2 / (1 - phi^2). Over 40,000 samples the
    # standard error of the lag-one correlation is about 0.0035.
    channel = _bound(tmp_path, AR1)
    rng = generator_for("sensor.thing.dev-1.noise", base_seed=4)
    contexts = [SampleContext(at_s=float(i)) for i in range(40000)]

    noise = [sample.clean_value - 20.0 for sample in channel.series(contexts, rng)]

    mean = sum(noise) / len(noise)
    variance = sum((value - mean) ** 2 for value in noise) / len(noise)
    lagged = sum((a - mean) * (b - mean) for a, b in zip(noise, noise[1:], strict=False)) / len(
        noise
    )
    assert variance == pytest.approx(0.11**2 / (1.0 - 0.72**2), rel=0.05)
    assert lagged / variance == pytest.approx(0.72, abs=0.02)


@pytest.mark.parametrize(
    ("drift", "words"),
    [
        ("{ kind: wiener, sigma_per_sqrt_day: 0.01 }", "needs 'per_day'"),
        ("{ kind: wiener, per_day: 0.03 }", "needs 'sigma_per_sqrt_day'"),
        (
            "{ kind: wiener, per_day: 0.03, sigma_per_sqrt_day: -1 }",
            "sigma_per_sqrt_day of -1, which is below zero",
        ),
        (
            "{ kind: wiener, per_day: 0.03, sigma_per_sqrt_day: 0.01, per_hour: 1 }",
            "'per_hour'",
        ),
        ("{ kind: wiener, per_day: fast, sigma_per_sqrt_day: 0.01 }", "needs a number"),
    ],
)
def test_a_drift_block_a_channel_cannot_be_sampled_with_is_refused_at_bind(tmp_path, drift, words):
    with pytest.raises(SignalModelError) as caught:
        _drifting(tmp_path, drift)

    assert words in str(caught.value)
    assert str(caught.value).startswith("test_type.value drift ")


@pytest.mark.parametrize(
    ("noise", "words"),
    [
        ("{ kind: ar1, sigma: 0.1 }", "needs 'phi'"),
        ("{ kind: ar1, phi: 0.5 }", "needs 'sigma'"),
        ("{ kind: ar1, phi: 1.0, sigma: 0.1 }", "phi of 1; an ar1 with phi outside -1 to 1"),
        ("{ kind: ar1, phi: -1.2, sigma: 0.1 }", "phi of -1.2"),
        ("{ kind: ar1, phi: 0.5, sigma: -0.1 }", "sigma of -0.1, which is below zero"),
        ("{ kind: ar1, phi: 0.5, sigma: 0.1, lag: 2 }", "'lag'"),
        ("{ kind: ou, reversion: 0.5, sigma: 0.4 }", "the kinds are gaussian, ar1, and none"),
    ],
)
def test_a_noise_block_a_channel_cannot_be_sampled_with_is_refused_at_bind(tmp_path, noise, words):
    signal = STEADY.replace("{ kind: gaussian, sigma: 0.5 }", noise)
    entry = _entry(tmp_path, signal)

    with pytest.raises(SignalModelError) as caught:
        bind_channel(entry, "value")

    assert words in str(caught.value)


# State belongs to a bound channel, and a new type needs no code.


def test_two_bindings_of_one_channel_do_not_share_state(tmp_path):
    entry = _entry(tmp_path, DUTY)
    one, other = bind_channel(entry, "value"), bind_channel(entry, "value")
    one.sample(SampleContext(at_s=0.0, state="running"), NoDraws())

    # A shared model would start the second device part way to the first's level.
    assert other.sample(SampleContext(at_s=1.0, state="idle"), NoDraws()).level == 1.0


def test_a_type_written_at_run_time_is_sampled_with_no_new_module(tmp_path):
    # The claim of section 3.2: a type that reuses a kind is a catalog entry
    # and no code.
    before = sorted(sys.modules)

    entry = _entry(tmp_path, LAG, type_id="oven_wall_temp_type_k")
    channel = bind_channel(entry, "value")
    levels = _levels(
        channel,
        [
            SampleContext(at_s=0.0, environment=25.0),
            SampleContext(at_s=600.0, environment=180.0),
        ],
    )

    assert levels[1] == pytest.approx(180.0 - 155.0 / math.e, rel=1e-12)
    assert [name for name in sorted(sys.modules) if name not in before] == []
