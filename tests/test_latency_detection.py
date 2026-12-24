"""A slow uplink is caught by the latency monitor, and scored.

`twinflow.sensors.LatencyPath` carries fault class F-NET-LATENCY of
docs/design/variability-and-faults.md C.4, and `twinflow.sensors.LatencyMonitor`
is the two detectors C.4 names for it. This file runs an edge node of
catalog devices through the path for a day, hands the alarms of the monitor
to the accountant of `twinflow.fleet`, and holds the outcome C.6 scores: a
true positive, with a time to detect counted from the first instant the
fault could be seen.

The file sits at the root because the sensors package and the fleet package
do not import each other.

The fault is detectable from the arrival of the first message it acted on,
which the answer key of the path gives. Before that instant the arrivals of
a faulted path and a clean one are the same, so nothing a listener has could
tell them apart.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from twinflow.fleet import DetectedFault, InjectedFault, MttdAccountant, MttdConfig
from twinflow.kernel import SimClock, SimInstant
from twinflow.rng import generator_for
from twinflow.sensors import (
    LATENCY_FAULT_ID,
    LATENCY_MODE_ID,
    CatalogDevice,
    CatalogEdgeNode,
    DeliveredMessage,
    FaultInstance,
    LatencyAlarm,
    LatencyMonitor,
    LatencyPath,
    SampleContext,
    SensorCatalog,
    SparkplugIds,
    load_sensor_catalog,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
HOUR = 3600.0
QUARTER = 900.0
SEED = 11
GROUP = "twinflow:dc-01:conveyance"
NODE = "line-01"
#: 2026-01-01T00:00:00Z.
EPOCH_MS = 1_767_225_600_000
INSTANCE = "F-NET-LATENCY.0001"
ONSET_S = 6 * HOUR
CLEAR_S = 18 * HOUR
#: The objective the monitor holds the last thirty arrivals to, five steps of
#: six sensors: nine in ten within 150 ms. All three numbers are this test's.
WINDOW = 30
QUANTILE = 0.9
LIMIT_S = 0.150


def _streams(stream: str) -> Any:
    return generator_for(stream, base_seed=SEED)


@pytest.fixture(scope="module")
def catalog() -> SensorCatalog:
    return load_sensor_catalog(REPO_ROOT / "catalog" / "sensors")


def _fault() -> FaultInstance:
    return FaultInstance(
        INSTANCE,
        LATENCY_MODE_ID,
        ONSET_S,
        CLEAR_S,
        (("median_multiplier", 4.0), ("sigma_log_delta", 0.3)),
    )


def _day(catalog: SensorCatalog, quantile: float, faults: list[FaultInstance]):
    """A day of six vibration sensors through a path: the path, deliveries and alarms."""
    clock = SimClock(tick_hz=1_000)
    devices = [
        CatalogDevice(
            catalog.entry("vibration_velocity_iso"),
            SparkplugIds(group_id=GROUP, edge_node_id=NODE, device_id=f"m{motor:02d}-vib"),
            _streams,
        )
        for motor in range(1, 7)
    ]
    node = CatalogEdgeNode(GROUP, NODE, devices, clock=clock, epoch_ms=EPOCH_MS)
    path = LatencyPath(NODE, _streams, faults=faults)
    monitor = LatencyMonitor(window=WINDOW, quantile=quantile, limit_s=LIMIT_S, epoch_ms=EPOCH_MS)
    deliveries: list[DeliveredMessage] = []
    alarms: list[LatencyAlarm] = []

    def hear(at_s: float, messages) -> None:
        for message in messages:
            delivery = path.send(at_s, message)
            deliveries.append(delivery)
            seen = monitor.observe(delivery.arrived_s, delivery.message)
            assert seen is not None
            assert seen.latency_s == pytest.approx(delivery.arrived_s - delivery.sent_s)
            if seen.alarm is not None:
                alarms.append(seen.alarm)

    node.session.connect()
    hear(0.0, node.births())
    for step in range(1, 97):
        at_s = step * QUARTER
        clock.advance_to(SimInstant(int(at_s * 1_000)))
        taken = node.sample(SampleContext(at_s=at_s, state="running", environment=18.0))
        hear(at_s, taken.messages)
    return path, deliveries, alarms


def _injected(path: LatencyPath, deliveries: list[DeliveredMessage]) -> InjectedFault:
    """The fault as scoring reads it, detectable from the first message it acted on."""
    (fault,) = path.faults
    (record,) = path.ground_truth()
    acted = set(record["positions"])
    return InjectedFault(
        instance_id=fault.instance_id,
        fault_id=LATENCY_FAULT_ID,
        device_id=NODE,
        mode_id=fault.mode_id,
        inject_sim_ts=fault.onset_s,
        detectable_from_sim_ts=min(
            delivery.arrived_s for delivery in deliveries if delivery.position in acted
        ),
        clear_sim_ts=fault.clear_s,
    )


def _detections(alarms: list[LatencyAlarm]) -> list[DetectedFault]:
    return [
        DetectedFault(
            event_id=f"latency-alarm-{index:04d}",
            detector_id=f"latency_percentile_monitor.p{round(100 * alarm.quantile)}",
            device_id=alarm.edge_node_id,
            mode_id_guess=LATENCY_MODE_ID,
            detect_sim_ts=alarm.at_s,
        )
        for index, alarm in enumerate(alarms)
    ]


def test_the_monitor_detects_the_fault_and_never_before_it_could(catalog):
    path, deliveries, alarms = _day(catalog, QUANTILE, [_fault()])
    injected = _injected(path, deliveries)
    # Leakage is fatal: an alarm before the first slowed message raises.
    accountant = MttdAccountant(config=MttdConfig(grace_s=5 * QUARTER, leakage_is_fatal=True))

    outcomes = accountant.match([injected], _detections(alarms))
    (summary,) = accountant.summarize([injected], _detections(alarms))

    # The first slowed message is sent at the onset and arrives 31 ms on.
    assert round(injected.detectable_from_sim_ts - ONSET_S, 3) == 0.031
    # One alarm, raised and never cleared while the fault acts.
    (alarm,) = alarms
    assert [outcome.match_kind for outcome in outcomes] == ["true_positive"]
    assert summary.fault_class == "F-NET-LATENCY"
    assert (summary.n_injected, summary.n_detected, summary.censored_n) == (1, 1, 0)
    assert summary.detection_rate == 1.0
    # The six messages of the onset step wait on one another, and four of
    # them take longer than the limit. Four of thirty is more than the one
    # in ten the objective allows, so the alarm falls inside the first step.
    assert round(alarm.at_s - ONSET_S, 3) == 0.455
    assert alarm.within == pytest.approx(26 / 30)
    assert summary.mttd_mean_s is not None
    assert round(summary.mttd_mean_s, 3) == 0.423


def test_the_one_alarm_falls_in_the_step_the_fault_starts_in(catalog):
    path, _, alarms = _day(catalog, QUANTILE, [_fault()])

    (alarm,) = alarms
    (record,) = path.ground_truth()
    assert ONSET_S <= alarm.at_s < ONSET_S + QUARTER
    assert path.inflated == len(record["positions"]) == 288


def test_a_clean_day_raises_no_alarm(catalog):
    path, _, alarms = _day(catalog, QUANTILE, [])

    assert path.inflated == 0
    assert alarms == []
    assert MttdAccountant().match([], _detections(alarms)) == ()


def test_a_monitor_of_the_median_at_the_same_limit_sees_the_fault_seven_steps_late(catalog):
    path, deliveries, alarms = _day(catalog, 0.5, [_fault()])
    injected = _injected(path, deliveries)

    outcomes = MttdAccountant().match([injected], _detections(alarms))
    (summary,) = MttdAccountant().summarize([injected], _detections(alarms))

    # Half a window has to be over the limit before the median is. That
    # first happens seven steps into the fault, and the median dips back
    # under the limit four times after, so the monitor alarms five times.
    assert [round(alarm.at_s - ONSET_S, 3) for alarm in alarms][:1] == [6_300.197]
    assert len(alarms) == 5
    assert [outcome.match_kind for outcome in outcomes].count("true_positive") == 1
    assert [outcome.match_kind for outcome in outcomes].count("false_positive") == 4
    assert summary.n_detected == 1
    assert summary.mttd_mean_s is not None
    assert round(summary.mttd_mean_s, 3) == 6_300.165
    assert _day(catalog, 0.5, [])[2] == []
