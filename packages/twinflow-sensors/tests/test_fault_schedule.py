"""The fault schedule: every fault instance of a run, fixed before the clock starts.

docs/design/variability-and-faults.md C.2 and docs/design/iot-fleet.md 5.12.
The catalog here is written for the test and loaded by the loader. An
explicit schedule is YAML a test writes, held against each rule of the load.
A sampled schedule is held against the distribution its hazard states, and
against the two properties C.2 asks of it: it is fixed by its seed, and it is
the same artifact an explicit file is.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from twinflow.config import ConfigError, Diagnostic
from twinflow.rng import generator_for
from twinflow.sensors import (
    FAULT_SCHEDULE_FORMAT,
    FAULT_SCHEDULE_STREAM,
    ChannelSample,
    FaultGroundTruth,
    FaultInjector,
    FaultInstance,
    FaultTransformError,
    ScheduledFault,
    SensorCatalog,
    SensorFaultSchedule,
    load_fault_schedule,
    load_sensor_catalog,
    materialize_fault_schedule,
)

HOUR = 3600.0
DAY = 86400.0

REGISTRY = """\
capabilities:
  - id: anything
    realised_by: "twinflow.sensors.FaultInjector"
"""

ENTRY = """\
- type_id: {type_id}
  display_name: A type written for a test
  category: industrial_equipment
  status: implemented
  phase: P3
  attaches_to: "*.*.*.{type_id}"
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
      drift: {{ kind: none, why: "the test declares none" }}
      msa:
        msa_note: "no gauge study reads this channel"
  failure_modes:
    - mode_id: a_drift
      catalog_id: F-DEV-DRIFT
      kind: drift
      target_channel: value{drift_hazard}
      params: {{ drift_rate_per_day: 0.5 }}
      detection_signature: "the test declares none"
    - mode_id: a_stuck_at
      catalog_id: F-DEV-STUCK
      kind: stuck_at
      target_channel: value{stuck_hazard}
      params: {{ mode: last }}
      detection_signature: "the test declares none"
    - mode_id: a_calibration
      catalog_id: F-DEV-CALIB
      kind: calibration
      target_channel: value
      params: {{ gain_error: 0.02 }}
      detection_signature: "the test declares none"
"""

EXPONENTIAL = "\n      hazard: { kind: exponential, mtbf_hours: 1000 }"
WEIBULL = "\n      hazard: { kind: weibull, shape: 2.0, scale_hours: 2000 }"

SCHEDULE = """\
format: 1
faults:
  - instance_id: F-DEV-STUCK.0001
    device_id: dev-b
    type_id: test_type
    mode_id: a_stuck_at
    onset_s: 7200
    clear_s: 10800
  - instance_id: F-DEV-DRIFT.0002
    device_id: dev-a
    type_id: test_type
    mode_id: a_drift
    onset_s: 86400
    params: { drift_rate_per_day: 1.0, sign: -1 }
  - instance_id: F-DEV-DRIFT.0001
    device_id: dev-a
    type_id: test_type
    mode_id: a_drift
    onset_s: 86400
"""

FAULT = """\
  - instance_id: {instance_id}
    device_id: {device_id}
    type_id: {type_id}
    mode_id: {mode_id}
    onset_s: {onset_s}
"""


def _catalog(
    root: Path, *, drift_hazard: str = EXPONENTIAL, stuck_hazard: str = WEIBULL
) -> SensorCatalog:
    sensors = root / "catalog" / "sensors"
    sensors.mkdir(parents=True, exist_ok=True)
    (root / "catalog" / "capabilities.yaml").write_text(REGISTRY, encoding="utf-8")
    text = ENTRY.format(type_id="test_type", drift_hazard=drift_hazard, stuck_hazard=stuck_hazard)
    text += ENTRY.format(type_id="other_type", drift_hazard="", stuck_hazard="")
    (sensors / "industrial_equipment.yaml").write_text(text, encoding="utf-8")
    return load_sensor_catalog(sensors)


def _write(root: Path, text: str, name: str = "schedule.yaml") -> Path:
    path = root / name
    path.write_text(text, encoding="utf-8")
    return path


def _fault(
    instance_id: str = "F-DEV-DRIFT.0001",
    device_id: str = "dev-a",
    type_id: str = "test_type",
    mode_id: str = "a_drift",
    onset_s: float = 86400,
    extra: str = "",
) -> str:
    return FAULT.format(
        instance_id=instance_id,
        device_id=device_id,
        type_id=type_id,
        mode_id=mode_id,
        onset_s=onset_s,
    ) + "".join(f"    {line}\n" for line in extra.splitlines())


def _refused(root: Path, text: str, **arguments) -> list[Diagnostic]:
    with pytest.raises(ConfigError) as caught:
        load_fault_schedule(_write(root, text), _catalog(root), **arguments)
    return caught.value.diagnostics


def _fleet(count: int) -> dict[str, str]:
    return {f"dev-{index:04d}": "test_type" for index in range(count)}


def _sampled(root: Path, count: int, seed: int = 11, **arguments) -> SensorFaultSchedule:
    rng = generator_for(FAULT_SCHEDULE_STREAM, base_seed=seed)
    return materialize_fault_schedule(_catalog(root), _fleet(count), rng, **arguments)


# An explicit schedule.


def test_an_explicit_schedule_lists_its_faults_by_onset_and_then_by_instance_id(tmp_path):
    schedule = load_fault_schedule(_write(tmp_path, SCHEDULE), _catalog(tmp_path))

    assert [fault.instance_id for fault in schedule.faults] == [
        "F-DEV-STUCK.0001",
        "F-DEV-DRIFT.0001",
        "F-DEV-DRIFT.0002",
    ]
    assert schedule.faults_in_baseline is False
    assert schedule.faults[0] == ScheduledFault(
        instance_id="F-DEV-STUCK.0001",
        device_id="dev-b",
        type_id="test_type",
        mode_id="a_stuck_at",
        catalog_id="F-DEV-STUCK",
        channel_id="value",
        onset_s=7200.0,
        clear_s=10800.0,
        params=(),
        source="explicit",
    )
    assert schedule.faults[2].params == (("drift_rate_per_day", 1.0), ("sign", -1))


def test_the_faults_of_a_device_are_the_instances_an_injector_takes(tmp_path):
    catalog = _catalog(tmp_path)
    schedule = load_fault_schedule(_write(tmp_path, SCHEDULE), catalog)

    assert schedule.for_device("dev-b") == (
        FaultInstance("F-DEV-STUCK.0001", "a_stuck_at", 7200.0, 10800.0),
    )
    assert schedule.for_device("dev-c") == ()

    # dev-a carries a drift up at 0.5 a day and a drift down at 1.0 a day
    # from the same instant, so two days on the reading is one unit low.
    injector = FaultInjector(catalog.entry("test_type"), "value", schedule.for_device("dev-a"))
    assert [instance.instance_id for instance in injector.instances] == [
        "F-DEV-DRIFT.0001",
        "F-DEV-DRIFT.0002",
    ]
    samples = [
        ChannelSample(at_s=at, level=20.0, clean_value=20.0, unit="Cel")
        for at in (0.0, DAY, 3 * DAY)
    ]
    assert [observed.observed_value for observed in injector.series(samples)] == [20.0, 20.0, 19.0]


def test_two_faults_with_one_instance_id_are_refused(tmp_path):
    text = "format: 1\nfaults:\n" + _fault() + _fault(device_id="dev-b")
    found = _refused(tmp_path, text)

    assert [d.code for d in found] == ["TF-C520"]
    assert found[0].line == 8
    assert found[0].notes == ("the first is on line 3",)


def test_a_fault_on_a_type_the_catalog_does_not_hold_is_refused_with_the_nearest_one(tmp_path):
    found = _refused(tmp_path, "format: 1\nfaults:\n" + _fault(type_id="test_typo"))

    assert [d.code for d in found] == ["TF-C521"]
    assert found[0].suggestion == "did you mean test_type?"
    assert found[0].line == 5


def test_a_fault_of_a_mode_its_entry_does_not_declare_is_refused(tmp_path):
    found = _refused(tmp_path, "format: 1\nfaults:\n" + _fault(mode_id="a_drit"))

    assert [d.code for d in found] == ["TF-C522"]
    assert found[0].suggestion == "did you mean a_drift?"


@pytest.mark.parametrize(
    "instance_id", ["F-1", "F-DEV-STUCK.0001", "F-DEV-DRIFT.1", "F-DEV-DRIFT.000a", "F-DEV-DRIFT"]
)
def test_an_instance_id_that_does_not_carry_its_class_and_a_serial_is_refused(
    tmp_path, instance_id
):
    found = _refused(tmp_path, "format: 1\nfaults:\n" + _fault(instance_id=instance_id))

    assert [d.code for d in found] == ["TF-C523"]
    assert "F-DEV-DRIFT.0001" in (found[0].suggestion or "")


@pytest.mark.parametrize("clear_s", ["86400", "100"])
def test_a_fault_that_clears_at_or_before_its_onset_is_refused(tmp_path, clear_s):
    found = _refused(tmp_path, "format: 1\nfaults:\n" + _fault(extra=f"clear_s: {clear_s}"))

    assert [d.code for d in found] == ["TF-C524"]


@pytest.mark.parametrize("extra", ["clear_s: .inf", "clear_s: .nan"])
def test_a_time_that_is_not_finite_is_refused(tmp_path, extra):
    found = _refused(tmp_path, "format: 1\nfaults:\n" + _fault(extra=extra))

    assert [d.code for d in found] == ["TF-C524"]


def test_a_parameter_the_transform_does_not_read_is_refused_at_load(tmp_path):
    text = "format: 1\nfaults:\n" + _fault(extra="params: { rate_multiplier: 12.0 }")
    found = _refused(tmp_path, text)

    assert [d.code for d in found] == ["TF-C525"]
    assert "rate_multiplier" in found[0].message
    assert found[0].line == 8


def test_an_onset_inside_the_baseline_window_is_refused_unless_the_file_opts_in(tmp_path):
    body = "faults:\n" + _fault(onset_s=3600) + _fault("F-DEV-DRIFT.0002", onset_s=7200)
    catalog = _catalog(tmp_path)

    found = _refused(tmp_path, "format: 1\n" + body, baseline_until_s=7200.0)
    assert [(d.code, d.line) for d in found] == [("TF-C526", 7)]

    plain = load_fault_schedule(_write(tmp_path, "format: 1\n" + body), catalog)
    assert len(plain.faults) == 2

    opted = load_fault_schedule(
        _write(tmp_path, "format: 1\nfaults_in_baseline: true\n" + body),
        catalog,
        baseline_until_s=7200.0,
    )
    assert opted.faults_in_baseline is True
    assert len(opted.faults) == 2


def test_a_fault_on_a_device_the_fleet_does_not_hold_is_refused(tmp_path):
    text = "format: 1\nfaults:\n" + _fault(device_id="dev-x")
    found = _refused(tmp_path, text, devices={"dev-a": "test_type", "pump-07": "test_type"})

    assert [d.code for d in found] == ["TF-C527"]
    assert found[0].suggestion == "did you mean dev-a?"


def test_a_fault_that_states_the_wrong_type_for_its_device_is_refused(tmp_path):
    text = "format: 1\nfaults:\n" + _fault()
    found = _refused(tmp_path, text, devices={"dev-a": "other_type"})

    assert [d.code for d in found] == ["TF-C527"]
    assert found[0].suggestion == "set type_id to other_type"


def test_every_finding_of_a_schedule_is_reported_at_once(tmp_path):
    text = (
        "format: 1\nfaults:\n"
        + _fault(mode_id="nothing_like_it")
        + _fault("F-DEV-DRIFT.0002", extra="clear_s: 5")
        + _fault("F-DEV-DRIFT.0003")
    )
    with pytest.raises(ConfigError) as caught:
        load_fault_schedule(_write(tmp_path, text), _catalog(tmp_path))

    assert [d.code for d in caught.value.diagnostics] == ["TF-C522", "TF-C524"]
    assert "schedule.yaml" in caught.value.rendered


@pytest.mark.parametrize(
    "text",
    [
        "format: 2\nfaults: []\n",
        "faults: []\n",
        "format: 1\nfaults: []\nfault_in_baseline: true\n",
        "format: 1\nfaults:\n" + _fault(extra="duration_s: 60"),
        "format: 1\nfaults:\n" + _fault(device_id="dev.a"),
        "format: 1\nfaults:\n" + _fault(extra="params: { mode: [last] }"),
        "format: 1\nfaults:\n" + _fault(extra="schedule_source: guessed"),
    ],
)
def test_a_file_that_breaks_the_published_schema_is_refused(tmp_path, text):
    found = _refused(tmp_path, text)

    assert found
    assert not any(d.code.startswith("TF-C52") for d in found)


def test_a_schedule_with_no_faults_loads(tmp_path):
    schedule = load_fault_schedule(_write(tmp_path, "format: 1\nfaults: []\n"), _catalog(tmp_path))

    assert schedule == SensorFaultSchedule()
    assert schedule.to_json() == '{"faults":[],"faults_in_baseline":false,"format":1}\n'


# The artifact.


def test_the_artifact_is_one_line_of_json_with_sorted_keys(tmp_path):
    schedule = load_fault_schedule(_write(tmp_path, SCHEDULE), _catalog(tmp_path))
    text = schedule.to_json()

    assert text.endswith("\n") and text.count("\n") == 1
    document = json.loads(text)
    assert document["format"] == FAULT_SCHEDULE_FORMAT
    assert document["faults"][0] == {
        "clear_s": 10800.0,
        "device_id": "dev-b",
        "instance_id": "F-DEV-STUCK.0001",
        "mode_id": "a_stuck_at",
        "onset_s": 7200.0,
        "schedule_source": "explicit",
        "type_id": "test_type",
    }
    assert document["faults"][2]["params"] == {"drift_rate_per_day": 1.0, "sign": -1}
    assert text == json.dumps(document, sort_keys=True, separators=(",", ":")) + "\n"


def test_the_artifact_reads_back_to_an_equal_schedule_with_an_equal_digest(tmp_path):
    catalog = _catalog(tmp_path)
    schedule = load_fault_schedule(_write(tmp_path, SCHEDULE), catalog)

    again = load_fault_schedule(
        _write(tmp_path, schedule.to_json(), "fault_schedule.json"), catalog
    )

    assert again == schedule
    assert again.to_json() == schedule.to_json()
    assert again.digest() == schedule.digest()
    assert len(schedule.digest()) == 64


def test_the_digest_moves_when_an_onset_or_the_opt_in_does(tmp_path):
    catalog = _catalog(tmp_path)
    schedule = load_fault_schedule(_write(tmp_path, SCHEDULE), catalog)
    later = load_fault_schedule(
        _write(tmp_path, SCHEDULE.replace("onset_s: 7200", "onset_s: 7201")), catalog
    )
    opted = load_fault_schedule(
        _write(tmp_path, SCHEDULE.replace("format: 1", "format: 1\nfaults_in_baseline: true")),
        catalog,
    )

    assert len({schedule.digest(), later.digest(), opted.digest()}) == 3


def test_the_order_a_file_lists_its_faults_in_does_not_reach_the_artifact(tmp_path):
    catalog = _catalog(tmp_path)
    head, *blocks = SCHEDULE.split("  - instance_id")
    backward = head + "".join("  - instance_id" + block for block in reversed(blocks))

    assert backward != SCHEDULE
    assert (
        load_fault_schedule(_write(tmp_path, backward), catalog).digest()
        == load_fault_schedule(_write(tmp_path, SCHEDULE), catalog).digest()
    )


# A sampled schedule.


def test_a_sampled_schedule_is_fixed_by_its_seed(tmp_path):
    first = _sampled(tmp_path, 50, horizon_s=1000 * HOUR)
    second = _sampled(tmp_path, 50, horizon_s=1000 * HOUR)
    other = _sampled(tmp_path, 50, seed=12, horizon_s=1000 * HOUR)

    assert first.faults
    assert first == second
    assert first.digest() != other.digest()


def test_a_sampled_fault_is_an_instance_of_its_class_that_does_not_clear(tmp_path):
    schedule = _sampled(tmp_path, 50, horizon_s=1000 * HOUR)

    assert {fault.source for fault in schedule.faults} == {"stochastic"}
    assert {fault.mode_id for fault in schedule.faults} == {"a_drift", "a_stuck_at"}
    for catalog_id in ("F-DEV-DRIFT", "F-DEV-STUCK"):
        ids = [fault.instance_id for fault in schedule.faults if fault.catalog_id == catalog_id]
        assert ids == [f"{catalog_id}.{serial:04d}" for serial in range(1, len(ids) + 1)]
    for fault in schedule.faults:
        assert fault.clear_s is None
        assert fault.params == ()
        assert fault.channel_id == "value"
        assert 0.0 <= fault.onset_s < 1000 * HOUR


def test_a_sampled_schedule_is_the_artifact_an_explicit_file_is(tmp_path):
    catalog = _catalog(tmp_path)
    schedule = _sampled(tmp_path, 50, horizon_s=1000 * HOUR)

    again = load_fault_schedule(
        _write(tmp_path, schedule.to_json(), "fault_schedule.json"),
        catalog,
        devices=_fleet(50),
    )

    assert again == schedule
    assert again.digest() == schedule.digest()
    for device_id in _fleet(50):
        FaultInjector(catalog.entry("test_type"), "value", schedule.for_device(device_id))


def test_sampling_takes_one_draw_for_each_device_and_hazard_whatever_the_horizon(tmp_path):
    catalog = _catalog(tmp_path)
    after = []
    for horizon_s in (HOUR, 100_000 * HOUR):
        rng = generator_for(FAULT_SCHEDULE_STREAM, base_seed=11)
        materialize_fault_schedule(catalog, _fleet(30), rng, horizon_s=horizon_s)
        after.append(float(rng.random()))
    reference = generator_for(FAULT_SCHEDULE_STREAM, base_seed=11)
    for _ in range(30):
        reference.exponential(1000.0)
        reference.weibull(2.0)

    assert after[0] == after[1] == float(reference.random())


def test_a_longer_horizon_keeps_every_fault_of_a_shorter_one(tmp_path):
    short = _sampled(tmp_path, 200, horizon_s=300 * HOUR)
    long = _sampled(tmp_path, 200, horizon_s=900 * HOUR)

    assert 0 < len(short.faults) < len(long.faults)
    assert long.faults[: len(short.faults)] == short.faults
    assert all(fault.onset_s >= 300 * HOUR for fault in long.faults[len(short.faults) :])


def test_the_hazard_clock_starts_at_the_start_the_caller_gives(tmp_path):
    from_zero = _sampled(tmp_path, 200, horizon_s=500 * HOUR)
    from_ten_days = _sampled(tmp_path, 200, start_s=10 * DAY, horizon_s=10 * DAY + 500 * HOUR)

    assert [fault.instance_id for fault in from_ten_days.faults] == [
        fault.instance_id for fault in from_zero.faults
    ]
    for shifted, plain in zip(from_ten_days.faults, from_zero.faults, strict=True):
        assert shifted.onset_s >= 10 * DAY
        assert shifted.onset_s == pytest.approx(plain.onset_s + 10 * DAY, rel=1e-12)


def test_a_mode_with_no_hazard_is_never_sampled(tmp_path):
    catalog = _catalog(tmp_path, drift_hazard="", stuck_hazard="")
    rng = generator_for(FAULT_SCHEDULE_STREAM, base_seed=11)
    untouched = float(generator_for(FAULT_SCHEDULE_STREAM, base_seed=11).random())

    schedule = materialize_fault_schedule(catalog, _fleet(20), rng, horizon_s=1e12)

    assert schedule == SensorFaultSchedule()
    assert float(rng.random()) == untouched


def test_the_share_of_devices_that_fail_by_the_horizon_is_the_one_each_hazard_states(tmp_path):
    # An exponential hazard with a mean of 1000 hours puts 1 - exp(-1) of the
    # devices past their onset by hour 1000. A Weibull hazard of shape 2 and
    # scale 2000 hours puts 1 - exp(-(1000 / 2000) ** 2) there. The bound is
    # three binomial standard deviations on 4000 devices.
    count = 4000
    schedule = _sampled(tmp_path, count, horizon_s=1000 * HOUR)

    for mode_id, expected in (
        ("a_drift", 1.0 - math.exp(-1.0)),
        ("a_stuck_at", 1.0 - math.exp(-0.25)),
    ):
        share = sum(fault.mode_id == mode_id for fault in schedule.faults) / count
        bound = 3.0 * math.sqrt(expected * (1.0 - expected) / count)
        assert abs(share - expected) < bound, (mode_id, share, expected, bound)


def test_the_mean_onset_of_an_exponential_hazard_is_its_mtbf(tmp_path):
    # With a horizon far past the mean every device has an onset, and the
    # mean of 4000 exponential times is within three standard errors of the
    # 1000 hours the hazard states.
    count = 4000
    schedule = _sampled(tmp_path, count, horizon_s=1e9 * HOUR)
    hours = [fault.onset_s / HOUR for fault in schedule.faults if fault.mode_id == "a_drift"]

    assert len(hours) == count
    assert abs(sum(hours) / count - 1000.0) < 3.0 * 1000.0 / math.sqrt(count)


@pytest.mark.parametrize(
    ("hazard", "said"),
    [
        ("{ kind: lognormal, median_hours: 10 }", "exponential and weibull"),
        ("{ kind: exponential }", "mtbf_hours above zero"),
        ("{ kind: exponential, mtbf_hours: 0 }", "mtbf_hours above zero"),
        ("{ kind: exponential, mtbf_hours: 10, scale_hours: 3 }", "not scale_hours"),
        ("{ kind: weibull, shape: 2.0 }", "scale_hours above zero"),
        ("{ kind: weibull, shape: -1, scale_hours: 5 }", "shape above zero"),
        ("{ kind: weibull, shape: 2.0, scale_hours: .inf }", "finite scale_hours"),
    ],
)
def test_a_hazard_a_schedule_cannot_sample_is_refused(tmp_path, hazard, said):
    catalog = _catalog(tmp_path, drift_hazard=f"\n      hazard: {hazard}", stuck_hazard="")
    rng = generator_for(FAULT_SCHEDULE_STREAM, base_seed=11)

    with pytest.raises(FaultTransformError, match=said):
        materialize_fault_schedule(catalog, {"dev-a": "test_type"}, rng, horizon_s=HOUR)


@pytest.mark.parametrize(
    ("start_s", "horizon_s"), [(0.0, 0.0), (10.0, 5.0), (0.0, math.inf), (math.nan, 5.0)]
)
def test_a_horizon_that_is_not_after_the_start_is_refused(tmp_path, start_s, horizon_s):
    rng = generator_for(FAULT_SCHEDULE_STREAM, base_seed=11)

    with pytest.raises(FaultTransformError, match="a horizon after its start"):
        materialize_fault_schedule(
            _catalog(tmp_path), _fleet(1), rng, start_s=start_s, horizon_s=horizon_s
        )


def test_the_schedule_is_sampled_from_the_one_stream_the_design_names():
    assert FAULT_SCHEDULE_STREAM == "schedule.faults"


# The answer key.


def test_the_ground_truth_of_a_schedule_is_one_record_a_fault_in_its_order(tmp_path):
    catalog = _catalog(tmp_path)
    schedule = load_fault_schedule(_write(tmp_path, SCHEDULE), catalog)

    truth = schedule.ground_truth(catalog)

    assert [record.instance_id for record in truth] == [
        fault.instance_id for fault in schedule.faults
    ]
    # The noise of the channel is 0.5, so an effect is detectable at 1.5. A
    # slope of 0.5 a day gets there in three days, and one of 1.0 a day in a
    # day and a half. A held last value never moves the level.
    assert truth[0] == FaultGroundTruth(
        fault_id="F-DEV-STUCK",
        instance_id="F-DEV-STUCK.0001",
        device_id="dev-b",
        channel_id="value",
        mode_id="a_stuck_at",
        catalog_id="F-DEV-STUCK",
        params=(("mode", "last"),),
        inject_sim_ts=7200.0,
        detectable_from_sim_ts=None,
        clear_sim_ts=10800.0,
        schedule_source="explicit",
    )
    assert truth[1].detectable_from_sim_ts == pytest.approx(DAY + 3 * DAY, rel=1e-12)
    assert truth[1].params == (("drift_rate_per_day", 0.5),)
    assert truth[2].detectable_from_sim_ts == pytest.approx(DAY + 1.5 * DAY, rel=1e-12)
    assert truth[2].params == (("drift_rate_per_day", 1.0), ("sign", -1))
    assert truth[2].clear_sim_ts is None


def test_the_number_of_noise_deviations_moves_the_detectable_instant(tmp_path):
    catalog = _catalog(tmp_path)
    schedule = load_fault_schedule(_write(tmp_path, SCHEDULE), catalog)

    tighter = schedule.ground_truth(catalog, k=1.0)

    assert tighter[1].detectable_from_sim_ts == pytest.approx(DAY + 1 * DAY, rel=1e-12)
    with pytest.raises(FaultTransformError, match="not above 0"):
        schedule.ground_truth(catalog, k=0.0)


def test_a_fault_measured_against_the_level_needs_the_level_of_its_channel(tmp_path):
    catalog = _catalog(tmp_path)
    text = "format: 1\nfaults:\n" + _fault("F-DEV-CALIB.0001", mode_id="a_calibration")
    schedule = load_fault_schedule(_write(tmp_path, text), catalog)

    with pytest.raises(FaultTransformError, match=r"F-DEV-CALIB\.0001.*none was given"):
        schedule.ground_truth(catalog)
    with pytest.raises(FaultTransformError, match="none was given"):
        schedule.ground_truth(catalog, levels={("dev-b", "value"): 100.0})

    # A gain error of 0.02 moves a level of 100 by 2.0, past the 1.5 an
    # effect has to clear, and a level of 20 by 0.4, which is inside it.
    (high,) = schedule.ground_truth(catalog, levels={("dev-a", "value"): 100.0})
    (low,) = schedule.ground_truth(catalog, levels={("dev-a", "value"): 20.0})

    assert high.detectable_from_sim_ts == 86400.0
    assert low.detectable_from_sim_ts is None


def test_a_fault_that_clears_before_it_is_detectable_has_no_detectable_instant(tmp_path):
    catalog = _catalog(tmp_path)
    text = "format: 1\nfaults:\n" + _fault(extra=f"clear_s: {86400 + 2 * 86400}")
    schedule = load_fault_schedule(_write(tmp_path, text), catalog)

    (record,) = schedule.ground_truth(catalog)

    assert record.detectable_from_sim_ts is None
    assert record.clear_sim_ts == 3 * DAY


def test_the_ground_truth_of_a_sampled_schedule_says_it_was_sampled(tmp_path):
    catalog = _catalog(tmp_path)
    schedule = _sampled(tmp_path, 50, horizon_s=1000 * HOUR)

    truth = schedule.ground_truth(catalog)

    assert len(truth) == len(schedule.faults)
    assert {record.schedule_source for record in truth} == {"stochastic"}
    for record in truth:
        if record.mode_id == "a_drift":
            assert record.detectable_from_sim_ts == pytest.approx(
                record.inject_sim_ts + 3 * DAY, rel=1e-12
            )
            assert record.params == (("drift_rate_per_day", 0.5),)
        else:
            assert record.detectable_from_sim_ts is None


def test_a_ground_truth_record_is_written_as_json_with_no_value_left_out(tmp_path):
    catalog = _catalog(tmp_path)
    schedule = load_fault_schedule(_write(tmp_path, SCHEDULE), catalog)

    record = schedule.ground_truth(catalog)[0].as_record()

    assert json.loads(json.dumps(record, allow_nan=False)) == {
        "fault_id": "F-DEV-STUCK",
        "instance_id": "F-DEV-STUCK.0001",
        "device_id": "dev-b",
        "channel_id": "value",
        "mode_id": "a_stuck_at",
        "catalog_id": "F-DEV-STUCK",
        "params": {"mode": "last"},
        "inject_sim_ts": 7200.0,
        "detectable_from_sim_ts": None,
        "clear_sim_ts": 10800.0,
        "schedule_source": "explicit",
    }


def test_the_injected_record_is_the_nine_key_fields_of_the_event_and_no_more(tmp_path):
    catalog = _catalog(tmp_path)
    schedule = load_fault_schedule(_write(tmp_path, SCHEDULE), catalog)
    truth = schedule.ground_truth(catalog)[0]

    record = truth.injected_record()

    # The end of the fault and where the instance came from stay in the
    # answer-key row. 4.6 gives the end to iot.fault.cleared.v1.
    assert list(record) == [
        "fault_id",
        "instance_id",
        "device_id",
        "channel_id",
        "mode_id",
        "catalog_id",
        "params",
        "inject_sim_ts",
        "detectable_from_sim_ts",
    ]
    assert record == {key: truth.as_record()[key] for key in record}
