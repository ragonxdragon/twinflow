"""Sensor faults, scored through the published payloads with the compatibility rule.

`sensor_mode_compatibility` of `twinflow.sensors` says which modes of a
sensor catalog a detector's guess stands for, and the `MttdAccountant` of
`twinflow.fleet` takes the answer. The two packages do not import each
other, so the file that joins them sits at the root.

The day has two probes of the shipped `rtd_pt100` entry. One is held at a
rail, and the other reads high by a fixed offset. The detector is the
plausibility band of `TemperatureSensor`. It sees a reading outside the
band and cannot see why, so it guesses `held_value`, a name of its own that
the test gives the class F-DEV-STUCK.

A third device, an encoder of the shipped entry, has a register that stops.
The check that names it compares the register with the speed channel, and the
fault is scored from the first sample whose count differs from the held one.
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path

import pytest
import yaml

from twinflow.fleet import DetectedFault, FaultMatch, InjectedFault, MttdAccountant
from twinflow.kernel import SimInstant
from twinflow.rng import generator_for
from twinflow.sensors import (
    CatalogDevice,
    CounterRateMeter,
    FaultInjector,
    PlausibilityBand,
    SampleContext,
    SensorCatalog,
    SensorFaultSchedule,
    SparkplugIds,
    TemperatureSensor,
    TemperatureSensorConfig,
    bind_channel,
    drift_stream,
    load_fault_schedule,
    load_sensor_catalog,
    node_mode_compatibility,
    noise_stream,
    register_stalled,
    sensor_mode_compatibility,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
SEED = 11
HOUR = 3600.0
DAY = 24 * HOUR
LEVEL_C = 18.0
GUESS = "held_value"
STUCK = "F-DEV-STUCK"
FLEET = {
    "probe-held": "rtd_pt100",
    "probe-offset": "rtd_pt100",
    "encoder": "rotary_encoder_incremental",
}

SCHEDULE = f"""\
format: 1
faults:
  - instance_id: F-DEV-STUCK.0001
    device_id: probe-held
    type_id: rtd_pt100
    mode_id: held_at_rail
    onset_s: {6 * HOUR}
    clear_s: {12 * HOUR}
    params: {{ stuck_value: 850.0 }}
  - instance_id: F-DEV-CALIB.0001
    device_id: probe-offset
    type_id: rtd_pt100
    mode_id: calibration_loss
    onset_s: {8 * HOUR}
    clear_s: {14 * HOUR}
    params: {{ offset_error: 150.0 }}
"""

STALLED = """\
format: 1
faults:
  - instance_id: F-DEV-STUCK.0002
    device_id: encoder
    type_id: rotary_encoder_incremental
    mode_id: register_stalled
    onset_s: {onset_s}
"""


@pytest.fixture(scope="module")
def catalog() -> SensorCatalog:
    roadmap = yaml.safe_load((REPO_ROOT / "roadmap.yaml").read_text(encoding="utf-8"))
    phases = [phase["id"] for phase in roadmap["phases"]]
    return load_sensor_catalog(REPO_ROOT / "catalog" / "sensors", phases=phases)


def _schedule(catalog: SensorCatalog, path: Path, text: str) -> SensorFaultSchedule:
    path.write_text(text, encoding="utf-8")
    return load_fault_schedule(path, catalog, devices=FLEET)


def _alarms(catalog: SensorCatalog, schedule: SensorFaultSchedule, device: str) -> list[dict]:
    """The first reading of the day outside the band, as a detected-fault payload."""
    entry = catalog.entry("rtd_pt100")
    channel = bind_channel(entry, "temperature")
    samples = channel.series(
        [SampleContext(at_s=hour * HOUR, environment=LEVEL_C) for hour in range(24)],
        generator_for(noise_stream(channel.channel, device), base_seed=SEED),
        generator_for(drift_stream(channel.channel, device), base_seed=SEED),
    )
    sensor = TemperatureSensor(
        config=TemperatureSensorConfig(
            plausibility=PlausibilityBand(low_c=-40.0, high_c=120.0), ewma_alpha=0.3
        )
    )
    injector = FaultInjector(entry, "temperature", list(schedule.for_device(device)))
    for sample in injector.series(samples):
        assert sample.observed_value is not None
        reading = sensor.read(sample.observed_value, now=SimInstant(int(sample.at_s)))
        if not reading.plausible:
            return [
                {
                    "detector_id": "plausibility_band",
                    "device_id": device,
                    "channel_id": "temperature",
                    "mode_id_guess": GUESS,
                    "evidence_window": {"start_sim_ts": sample.at_s, "end_sim_ts": sample.at_s},
                    "detect_sim_ts": sample.at_s,
                    "confidence": None,
                }
            ]
    return []


def _score(
    catalog: SensorCatalog, schedule: SensorFaultSchedule, rule: dict[str, tuple[str, ...]]
) -> tuple[FaultMatch, ...]:
    levels = {(device, "temperature"): LEVEL_C for device in ("probe-held", "probe-offset")}
    injected = [
        InjectedFault.from_record(record.injected_record(), clear_sim_ts=record.clear_sim_ts)
        for record in schedule.ground_truth(catalog, levels=levels)
    ]
    detections = [
        DetectedFault.from_record(record, event_id=f"alarm:{device}")
        for device in ("probe-held", "probe-offset")
        for record in _alarms(catalog, schedule, device)
    ]
    assert len(detections) == 2
    return MttdAccountant(compatible_modes=rule).match(injected, detections)


def test_the_rule_credits_the_class_a_detector_names_and_no_other_class(catalog, tmp_path):
    schedule = _schedule(catalog, tmp_path / "day.yaml", SCHEDULE)

    without = _score(catalog, schedule, {})
    scored = _score(catalog, schedule, sensor_mode_compatibility(catalog, {GUESS: STUCK}))

    assert Counter(o.match_kind for o in without) == {"false_positive": 2, "miss": 2}
    assert Counter(o.match_kind for o in scored) == {
        "true_positive": 1,
        "false_positive": 1,
        "miss": 1,
    }
    (found,) = [o for o in scored if o.match_kind == "true_positive"]
    assert (found.injected_fault_id, found.latency_s) == ("F-DEV-STUCK.0001", 0.0)
    # The offset puts its probe outside the band too. The detector says the
    # value is held, which is wrong, and the rule gives it nothing for that.
    (wrong,) = [o for o in scored if o.match_kind == "false_positive"]
    assert wrong.detected_event_id == "alarm:probe-offset"
    (missed,) = [o for o in scored if o.match_kind == "miss"]
    assert missed.injected_fault_id == "F-DEV-CALIB.0001"


def _encoder_contexts() -> list[SampleContext]:
    """Two days, a sample a minute: idle for the first three hours of each, and then running."""
    return [
        SampleContext(at_s=at_s, state="idle" if at_s % DAY < 3 * HOUR else "running")
        for at_s in (step * 60.0 for step in range(2 * 1440))
    ]


def _stall_alarms(catalog: SensorCatalog, schedule: SensorFaultSchedule) -> list[dict]:
    """The first interval of the run the stalled-register check names."""
    entry = catalog.entry("rotary_encoder_incremental")
    register, speed = entry.channel("pulse_count"), entry.channel("speed")
    pulses = register.baseline.get("running") * 60.0 / speed.baseline.get("running")
    device = CatalogDevice(
        entry,
        SparkplugIds(
            group_id="twinflow:dc-01:conveyance", edge_node_id="line-01", device_id="enc-01"
        ),
        lambda stream: generator_for(stream, base_seed=SEED),
        faults=list(schedule.for_device("encoder")),
    )
    meter = CounterRateMeter(rollover=dict(register.signal_params)["rollover"])
    for context in _encoder_contexts():
        count, turning = device.sample(context)
        assert count.reading is not None and turning.reading is not None
        rate = meter.observe(context.at_s, count.reading["observed_value"])
        if rate is not None and register_stalled(
            rate, turning.reading["observed_value"], counts_per_revolution=pulses
        ):
            return [
                {
                    "detector_id": "register_stalled",
                    "device_id": "encoder",
                    "channel_id": "pulse_count",
                    "mode_id_guess": GUESS,
                    "evidence_window": {
                        "start_sim_ts": context.at_s - rate.interval_s,
                        "end_sim_ts": context.at_s,
                    },
                    "detect_sim_ts": context.at_s,
                    "confidence": None,
                }
            ]
    return []


@pytest.mark.parametrize(
    ("onset_h", "shows_h"),
    [
        # The register stops in the idle hours of the second day, and shows
        # nothing until the shaft turns two hours later.
        (25, 27),
        # It stops while the shaft turns, and shows at once.
        (30, 30),
    ],
)
def test_a_stalled_register_is_scored_from_the_sample_its_count_falls_behind(
    catalog, tmp_path, onset_h, shows_h
):
    text = STALLED.format(onset_s=onset_h * HOUR)
    schedule = _schedule(catalog, tmp_path / "stalled.yaml", text)
    (record,) = schedule.ground_truth(
        catalog, contexts={("encoder", "pulse_count"): _encoder_contexts()}
    )
    injected = InjectedFault.from_record(record.injected_record())
    detections = [
        DetectedFault.from_record(alarm, event_id="alarm:encoder")
        for alarm in _stall_alarms(catalog, schedule)
    ]
    accountant = MttdAccountant(compatible_modes=sensor_mode_compatibility(catalog, {GUESS: STUCK}))

    (outcome,) = accountant.match([injected], detections)
    (summary,) = accountant.summarize([injected], detections)

    assert record.detectable_from_sim_ts == shows_h * HOUR
    assert (outcome.match_kind, outcome.latency_s) == ("true_positive", 0.0)
    assert (summary.n_detected, summary.censored_n, summary.mttd_mean_s) == (1, 0, 0.0)
    assert summary.mttd_from_onset_mean_s == (shows_h - onset_h) * HOUR


def test_the_rules_of_the_sensor_and_the_node_faults_share_no_guess(catalog):
    # One accountant takes both as `{**sensor, **node}` and loses no entry.
    sensor = sensor_mode_compatibility(catalog, {GUESS: STUCK})
    node = node_mode_compatibility()

    assert sensor and node
    assert set(sensor).isdisjoint(node)
