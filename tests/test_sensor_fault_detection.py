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
not import each other.

Every comparison is paired. The faulted readings and the healthy ones come
from the same samples, since a fault transform takes no draw from the
channel's streams (rule R6 of docs/design/variability-and-faults.md), so
what differs between the two arms is the fault and nothing else.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from twinflow.kernel import SimInstant
from twinflow.lss import ChartSpec, ControlChart, linearity_study
from twinflow.rng import generator_for
from twinflow.sensors import (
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
    load_sensor_catalog,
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
