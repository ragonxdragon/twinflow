"""Each fault the temperature entry declares is caught by a detector in this repository.

`catalog/sensors/industrial_equipment.yaml` gives `rtd_pt100` three failure
modes, and each carries a `detection_signature` that says how it is seen.
This file holds the three signatures. A device is sampled from the shipped
entry, a fault instance is applied by `twinflow.sensors.FaultInjector`, and
the reported readings go to the detector the signature names:

- a reading held at a rail, to `twinflow.sensors.TemperatureSensor`,
- an excess drift, to an individuals chart of `twinflow.lss`,
- a calibration loss, to the linearity study of `twinflow.lss`.

The file sits at the root because the sensors package and the LSS package do
not import each other. The last drift test adds the fleet package: it hands
the chart's alarms to the accountant that scores time to detect. The last
two tests read a fault schedule against the shipped catalog.

Every comparison is paired. The faulted readings and the healthy ones come
from the same samples, since a fault transform takes no draw from the
channel's streams (rule R6 of docs/design/variability-and-faults.md), so
what differs between the two arms is the fault and nothing else.
"""

from __future__ import annotations

import statistics
from pathlib import Path

import pytest
import yaml

from twinflow.config import ConfigError
from twinflow.fleet import (
    DetectedFault,
    InjectedFault,
    LeakageError,
    MttdAccountant,
    MttdConfig,
)
from twinflow.kernel import SimInstant
from twinflow.lss import ChartSpec, ControlChart, linearity_study
from twinflow.rng import generator_for
from twinflow.sensors import (
    FAULT_SCHEDULE_STREAM,
    FAULT_TRANSFORMS,
    CatalogEntry,
    ChannelSample,
    FaultInjector,
    FaultInstance,
    PlausibilityBand,
    SampleContext,
    TemperatureSensor,
    TemperatureSensorConfig,
    bind_channel,
    drift_stream,
    load_fault_schedule,
    load_sensor_catalog,
    materialize_fault_schedule,
    noise_stream,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
SEED = 20260101
HOUR = 3600.0
DEVICES = [f"conv-{index:02d}-motor" for index in range(20)]

#: A failure mode whose kind is here changes the twin and not the reading,
#: so the model of the device applies it and no transform does.
PHYSICAL_LAYER_KINDS = {"power_law_ramp": "twinflow.sensors.BearingFault"}


@pytest.fixture(scope="module")
def catalog():
    roadmap = yaml.safe_load((REPO_ROOT / "roadmap.yaml").read_text(encoding="utf-8"))
    phases = [phase["id"] for phase in roadmap["phases"]]
    return load_sensor_catalog(REPO_ROOT / "catalog" / "sensors", phases=phases)


@pytest.fixture(scope="module")
def rtd(catalog) -> CatalogEntry:
    return catalog.entry("rtd_pt100")


def _samples(rtd: CatalogEntry, device: str, environments: list[float]) -> list[ChannelSample]:
    """Hourly samples of one device, one per environment value."""
    channel = bind_channel(rtd, "temperature")
    interval = float(channel.channel.publish_policy.get("interval_s"))
    assert interval == HOUR
    return list(
        channel.series(
            [
                SampleContext(at_s=index * interval, environment=environment)
                for index, environment in enumerate(environments)
            ],
            generator_for(noise_stream(channel.channel, device), base_seed=SEED),
            generator_for(drift_stream(channel.channel, device), base_seed=SEED),
        )
    )


def _reported(rtd: CatalogEntry, samples: list[ChannelSample], *faults: FaultInstance):
    observed = FaultInjector(rtd, "temperature", list(faults)).series(samples)
    return [sample.observed_value for sample in observed]


def test_every_shipped_failure_mode_has_a_transform_or_a_model_that_applies_it(catalog):
    kinds = {mode.kind for entry in catalog.entries for mode in entry.failure_modes}

    unresolved = kinds - set(FAULT_TRANSFORMS.kinds()) - set(PHYSICAL_LAYER_KINDS)

    assert unresolved == set()
    assert {"calibration", "drift", "stuck_at"} <= kinds


def test_the_modes_of_the_temperature_entry_put_the_held_value_last(rtd):
    # The chain runs in declaration order, so the held value is what is
    # reported when a drift is active as well.
    assert [mode.mode_id for mode in rtd.failure_modes] == [
        "calibration_loss",
        "excess_drift",
        "held_at_rail",
    ]


def test_a_reading_held_at_a_rail_is_refused_and_never_reaches_the_derived_value(rtd):
    samples = _samples(rtd, DEVICES[0], [18.0] * 240)
    onset, clear = 120 * HOUR, 144 * HOUR
    fault = FaultInstance(
        "F-DEV-STUCK.0001", "held_at_rail", onset, clear_s=clear, params=(("stuck_value", 850.0),)
    )
    config = TemperatureSensorConfig(
        plausibility=PlausibilityBand(low_c=-40.0, high_c=120.0), ewma_alpha=0.3
    )

    faulted = TemperatureSensor(config=config)
    readings = [
        faulted.read(value, now=SimInstant(int(sample.at_s)))
        for sample, value in zip(samples, _reported(rtd, samples, fault), strict=True)
    ]
    # A second sensor is never shown the hours of the fault.
    spared = TemperatureSensor(config=config)
    for sample in samples:
        if not fault.active(sample.at_s):
            spared.read(sample.clean_value, now=SimInstant(int(sample.at_s)))

    refused = [index for index, reading in enumerate(readings) if not reading.plausible]
    assert refused == list(range(120, 144))
    assert {readings[index].raw_c for index in refused} == {850.0}
    assert all(readings[index].derived_c is None for index in refused)
    assert faulted.ewma_c == spared.ewma_c


def test_an_excess_drift_runs_above_the_center_line_and_then_stays_beyond_the_limit(rtd):
    # Ten days fit the chart, and a drift of 0.5 C a day starts at the end of
    # them. Over 20 devices: a run of nine readings above the center line
    # begins within 36 hours of the onset, and in the last five of the ten
    # days that follow every reading is beyond the upper limit.
    #
    # The healthy arm signals too. Limits frozen on ten days are crossed by
    # chance and by the drift the entry declares for a healthy probe, so a
    # single point beyond a limit does not tell the two arms apart. What
    # does is where the readings stay.
    baseline, days_after, rate = 240, 10, 0.5
    onset = baseline * HOUR
    chart = ControlChart(
        ChartSpec(chart_type="i_mr", data_type="continuous", rule_sets=("nelson",))
    )
    healthy_devices_with_a_point_beyond = 0
    healthy_share_beyond_at_the_end = []
    for device in DEVICES:
        samples = _samples(rtd, device, [18.0] * (baseline + days_after * 24))
        healthy = [sample.clean_value for sample in samples]
        fault = FaultInstance(
            "F-DEV-DRIFT.0001", "excess_drift", onset, params=(("drift_rate_per_day", rate),)
        )
        faulted = _reported(rtd, samples, fault)
        fit = chart.fit(healthy[:baseline])
        upper = fit.ucl[0]

        assert faulted[:baseline] == healthy[:baseline]
        runs = [
            violation.evidence_window.start_index
            for violation in chart.evaluate(faulted, fit)
            if violation.rule_id == "nelson.2"
            and violation.direction == "above"
            and violation.evidence_window.start_index >= baseline
        ]
        assert runs and runs[0] - baseline <= 36, device
        assert all(value > upper for value in faulted[-120:]), device

        healthy_devices_with_a_point_beyond += any(
            violation.rule_id == "nelson.1" and violation.evidence_window.end_index >= baseline
            for violation in chart.evaluate(healthy, fit)
        )
        healthy_share_beyond_at_the_end.append(sum(value > upper for value in healthy[-120:]) / 120)

    # Measured on this seed: 13 of the 20 healthy devices put a point beyond
    # a limit in the ten days, and none has more than 3 of its last 120
    # readings above the upper limit.
    assert healthy_devices_with_a_point_beyond == 13
    assert max(healthy_share_beyond_at_the_end) == 3 / 120


def test_the_fleet_accountant_scores_a_detection_of_a_drift_before_it_clears_the_noise(rtd):
    # Open question 9.22 of docs/design/iot-fleet.md, on a second fault. The
    # instant a drift of 0.5 C a day is detectable is the one at which the
    # slope alone has climbed three noise deviations: 3 * 0.35 / 0.5 days,
    # which is 50.4 hours after the onset. A chart rule does not wait for
    # that. On 20 devices the run of nine above the center line is complete
    # a median 25 hours after the onset, and the first point above the upper
    # limit comes at a median 29 hours.
    #
    # `MttdAccountant` reads a detection before the detectable instant as
    # leakage. At its default it raises, and with leakage recorded it counts
    # the run rule as having detected none of the 20 faults. The detectors
    # read the reported readings and nothing else.
    baseline, days_after = 240, 10
    chart = ControlChart(
        ChartSpec(chart_type="i_mr", data_type="continuous", rule_sets=("nelson",))
    )
    injected = []
    alarms: dict[str, list[DetectedFault]] = {"nelson.1": [], "nelson.2": []}
    hours_from_onset: dict[str, list[int]] = {"nelson.1": [], "nelson.2": []}
    for index, device in enumerate(DEVICES):
        samples = _samples(rtd, device, [18.0] * (baseline + days_after * 24))
        fault = FaultInstance(
            f"F-DEV-DRIFT.{index:04d}",
            "excess_drift",
            baseline * HOUR,
            params=(("drift_rate_per_day", 0.5),),
        )
        injector = FaultInjector(rtd, "temperature", [fault])
        detectable = injector.detectable_from(fault.instance_id)
        assert detectable is not None
        assert detectable == pytest.approx(fault.onset_s + 50.4 * HOUR, rel=1e-12)
        injected.append(
            InjectedFault(
                instance_id=fault.instance_id,
                fault_id="F-DEV-DRIFT",
                device_id=device,
                mode_id=fault.mode_id,
                inject_sim_ts=fault.onset_s,
                detectable_from_sim_ts=detectable,
            )
        )
        faulted = [
            sample.observed_value
            for sample in injector.series(samples)
            if sample.observed_value is not None
        ]
        assert len(faulted) == len(samples)
        fit = chart.fit([sample.clean_value for sample in samples[:baseline]])
        above = [
            violation
            for violation in chart.evaluate(faulted, fit)
            if violation.direction == "above" and violation.evidence_window.start_index >= baseline
        ]
        first = {
            # A point beyond the limit is known at that point, and a run of
            # nine at its ninth point.
            "nelson.1": min(v.evidence_window.end_index for v in above if v.rule_id == "nelson.1"),
            "nelson.2": min(v.evidence_window.start_index for v in above if v.rule_id == "nelson.2")
            + 8,
        }
        for rule, at_index in first.items():
            hours_from_onset[rule].append(at_index - baseline)
            alarms[rule].append(
                DetectedFault(
                    event_id=f"{rule}:{device}",
                    detector_id=f"spc.imr.{rule}",
                    device_id=device,
                    mode_id_guess=fault.mode_id,
                    detect_sim_ts=at_index * HOUR,
                )
            )

    assert statistics.median(hours_from_onset["nelson.2"]) == 25
    assert statistics.median(hours_from_onset["nelson.1"]) == 29
    assert max(hours_from_onset["nelson.2"]) == 40

    with pytest.raises(LeakageError):
        MttdAccountant().match(injected, alarms["nelson.2"])

    recording = MttdAccountant(
        config=MttdConfig(leakage_is_fatal=False, match_window_s=days_after * 86400.0)
    )

    def outcomes(rule: str) -> dict[str, int]:
        kinds = [match.match_kind for match in recording.match(injected, alarms[rule])]
        return {kind: kinds.count(kind) for kind in sorted(set(kinds))}

    assert outcomes("nelson.2") == {"leakage": 20, "miss": 20}
    assert outcomes("nelson.1") == {"leakage": 19, "miss": 19, "true_positive": 1}
    (run_rule,) = recording.summarize(injected, alarms["nelson.2"])
    assert (run_rule.n_injected, run_rule.n_detected, run_rule.detection_rate) == (20, 0, 0.0)


def test_a_calibration_loss_is_the_slope_of_a_linearity_study(rtd):
    # Five reference temperatures, twelve hourly readings of each. With a
    # gain error of 2% the slope of bias against reference is the gain
    # error, within three standard errors, and it is significant. With no
    # fault the same readings give a slope within three standard errors of 0.
    references = [0.0, 25.0, 50.0, 75.0, 100.0]
    environments = [reference for reference in references for _ in range(12)]
    samples = _samples(rtd, DEVICES[0], environments)
    fault = FaultInstance(
        "F-DEV-CALIB.0001", "calibration_loss", 0.0, params=(("gain_error", 0.02),)
    )

    def study(*faults: FaultInstance):
        reported = _reported(rtd, samples, *faults)
        return linearity_study(
            [
                (
                    reference,
                    [
                        value
                        for value, environment in zip(reported, environments, strict=True)
                        if environment == reference
                    ],
                )
                for reference in references
            ]
        )

    healthy, faulted = study(), study(fault)

    assert faulted.significant
    assert faulted.slope == pytest.approx(0.02, abs=3 * faulted.slope_se)
    assert abs(healthy.slope) < 3 * healthy.slope_se
    assert faulted.slope_se < 0.002


def test_a_schedule_file_puts_the_fault_a_hand_built_instance_does_on_a_shipped_device(
    catalog, rtd, tmp_path
):
    # The file names the shipped type and one of its modes. The instances
    # it gives the injector report what the instance built by hand reports.
    baseline = 240
    path = tmp_path / "drift.yaml"
    path.write_text(
        "format: 1\nfaults:\n"
        + "".join(
            f"  - instance_id: F-DEV-DRIFT.{index + 1:04d}\n"
            f"    device_id: {device}\n"
            "    type_id: rtd_pt100\n"
            "    mode_id: excess_drift\n"
            f"    onset_s: {baseline * HOUR}\n"
            "    params: { drift_rate_per_day: 0.5 }\n"
            for index, device in enumerate(DEVICES)
        ),
        encoding="utf-8",
    )
    fleet = dict.fromkeys(DEVICES, "rtd_pt100")

    schedule = load_fault_schedule(path, catalog, devices=fleet, baseline_until_s=baseline * HOUR)

    assert [fault.device_id for fault in schedule.faults] == DEVICES
    assert {fault.channel_id for fault in schedule.faults} == {"temperature"}
    for index, device in enumerate(DEVICES[:3]):
        samples = _samples(rtd, device, [18.0] * (baseline + 48))
        by_hand = FaultInstance(
            f"F-DEV-DRIFT.{index + 1:04d}",
            "excess_drift",
            baseline * HOUR,
            params=(("drift_rate_per_day", 0.5),),
        )
        assert schedule.for_device(device) == (by_hand,)
        assert _reported(rtd, samples, *schedule.for_device(device)) == _reported(
            rtd, samples, by_hand
        )

    # The answer key of the schedule is what the fleet accountant scores
    # against, with the detectable instant the drift test computes by hand.
    truth = schedule.ground_truth(catalog)
    assert [record.device_id for record in truth] == DEVICES
    for record in truth:
        assert record.detectable_from_sim_ts is not None
        injected = InjectedFault(
            instance_id=record.instance_id,
            fault_id=record.fault_id,
            device_id=record.device_id,
            mode_id=record.mode_id,
            inject_sim_ts=record.inject_sim_ts,
            detectable_from_sim_ts=record.detectable_from_sim_ts,
            clear_sim_ts=record.clear_sim_ts,
        )
        assert injected.fault_id == "F-DEV-DRIFT"
        assert injected.detectable_from_sim_ts == pytest.approx((baseline + 50.4) * HOUR, rel=1e-12)

    # An hour earlier the onset is inside the window the chart is fitted on.
    with pytest.raises(ConfigError, match="TF-C526"):
        load_fault_schedule(path, catalog, devices=fleet, baseline_until_s=(baseline + 1) * HOUR)


def test_no_shipped_failure_mode_declares_a_hazard_so_no_fault_is_sampled(catalog):
    # A hazard is a failure rate, and no source for one is in the tree. The
    # shipped catalog samples an empty schedule and takes no draw.
    declared = [
        (entry.type_id, mode.mode_id)
        for entry in catalog.entries
        for mode in entry.failure_modes
        if mode.hazard is not None
    ]
    fleet = {f"device-{index:02d}": entry.type_id for index, entry in enumerate(catalog.entries)}
    rng = generator_for(FAULT_SCHEDULE_STREAM, base_seed=SEED)
    untouched = float(generator_for(FAULT_SCHEDULE_STREAM, base_seed=SEED).random())

    schedule = materialize_fault_schedule(catalog, fleet, rng, horizon_s=365 * 24 * HOUR)

    assert declared == []
    assert schedule.faults == ()
    assert float(rng.random()) == untouched
