"""Out-of-order delivery is caught by the reorder rate monitor, and scored.

`twinflow.sensors.ReorderPath` is fault class F-NET-REORDER of
docs/design/variability-and-faults.md C.4, and `twinflow.sensors.ReorderMonitor`
is the two detectors C.4 names for it. This file runs an edge node of
catalog devices through the path for a day, hands the alarms of the monitor
to the accountant of `twinflow.fleet`, and holds the outcome C.6 scores: a
true positive, with a time to detect counted from the first instant the
fault could be seen.

The file sits at the root because the sensors package and the fleet package
do not import each other.

The fault is detectable from the arrival of the first message out of order,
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
    REORDER_FAULT_ID,
    REORDER_MODE_ID,
    CatalogDevice,
    CatalogEdgeNode,
    FaultInstance,
    ReorderAlarm,
    ReorderBasis,
    ReorderMonitor,
    ReorderPath,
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
INSTANCE = "F-NET-REORDER.0001"
ONSET_S = 6 * HOUR
CLEAR_S = 18 * HOUR
#: The share of the last thirty arrivals, five steps of six sensors, at which
#: the monitor alarms. Both numbers are this test's.
WINDOW = 30
ALARM_RATE = 0.1


def _streams(stream: str) -> Any:
    return generator_for(stream, base_seed=SEED)


@pytest.fixture(scope="module")
def catalog() -> SensorCatalog:
    return load_sensor_catalog(REPO_ROOT / "catalog" / "sensors")


def _fault() -> FaultInstance:
    return FaultInstance(
        INSTANCE,
        REORDER_MODE_ID,
        ONSET_S,
        CLEAR_S,
        (("max_displacement", 2), ("reorder_p", 0.4)),
    )


def _day(catalog: SensorCatalog, basis: ReorderBasis, faults: list[FaultInstance]):
    """A day of six vibration sensors through a path: the path and the alarms raised."""
    clock = SimClock(tick_hz=1_000)
    devices = [
        CatalogDevice(
            catalog.entry("vibration_velocity_iso"),
            SparkplugIds(group_id=GROUP, edge_node_id=NODE, device_id=f"m{motor:02d}-vib"),
            _streams,
        )
        for motor in range(1, 7)
    ]
    node = CatalogEdgeNode(GROUP, NODE, devices, clock=clock)
    path = ReorderPath(faults, _streams)
    monitor = ReorderMonitor(basis=basis, window=WINDOW, alarm_rate=ALARM_RATE)
    alarms: list[ReorderAlarm] = []

    def hear(deliveries) -> None:
        for delivery in deliveries:
            seen = monitor.observe(delivery.arrived_s, delivery.message)
            if seen is not None and seen.alarm is not None:
                alarms.append(seen.alarm)

    node.session.connect()
    for birth in node.births():
        hear(path.send(0.0, birth))
    for step in range(97):
        at_s = step * QUARTER
        clock.advance_to(SimInstant(int(at_s * 1_000)))
        taken = node.sample(SampleContext(at_s=at_s, state="running", environment=18.0))
        for message in taken.messages:
            hear(path.send(at_s, message))
        hear(path.flush())
    return path, alarms


def _injected(path: ReorderPath) -> InjectedFault:
    """The fault as scoring reads it, detectable from its first message out of order."""
    (fault,) = path.faults
    return InjectedFault(
        instance_id=fault.instance_id,
        fault_id=REORDER_FAULT_ID,
        device_id=NODE,
        mode_id=fault.mode_id,
        inject_sim_ts=fault.onset_s,
        detectable_from_sim_ts=min(record["arrived_s"] for record in path.ground_truth()),
        clear_sim_ts=fault.clear_s,
    )


def _detections(alarms: list[ReorderAlarm]) -> list[DetectedFault]:
    return [
        DetectedFault(
            event_id=f"reorder-alarm-{index:04d}",
            detector_id=f"reorder_rate_monitor.{alarm.basis}",
            device_id=alarm.edge_node_id,
            mode_id_guess=REORDER_MODE_ID,
            detect_sim_ts=alarm.at_s,
        )
        for index, alarm in enumerate(alarms)
    ]


def test_the_rate_monitor_detects_the_fault_and_never_before_it_could(catalog):
    path, alarms = _day(catalog, ReorderBasis.SEQ, [_fault()])
    injected = _injected(path)
    # Leakage is fatal: an alarm before the first message out of order raises.
    accountant = MttdAccountant(config=MttdConfig(grace_s=5 * QUARTER, leakage_is_fatal=True))

    outcomes = accountant.match([injected], _detections(alarms))
    (summary,) = accountant.summarize([injected], _detections(alarms))

    assert ONSET_S <= injected.detectable_from_sim_ts < ONSET_S + QUARTER
    # The share dips below the limit once while the fault acts and comes back,
    # so the monitor alarms twice. The accountant gives a fault one alarm and
    # scores the second a false positive, though it falls inside the fault.
    assert [alarm.at_s for alarm in alarms] == [6.5 * HOUR, 14 * HOUR]
    assert [outcome.match_kind for outcome in outcomes] == ["true_positive", "false_positive"]
    assert summary.fault_class == "F-NET-REORDER"
    assert (summary.n_injected, summary.n_detected, summary.censored_n) == (1, 1, 0)
    assert summary.detection_rate == 1.0
    # Three of thirty arrivals take the share to the limit. The first late
    # message arrives in the step the fault starts in, and the third arrives
    # two steps later.
    assert summary.mttd_mean_s == 2 * QUARTER


def test_every_alarm_falls_inside_the_fault_or_the_window_that_follows_it(catalog):
    path, alarms = _day(catalog, ReorderBasis.SEQ, [_fault()])

    # The window holds five steps, so the share falls to zero five steps
    # after the fault clears.
    assert alarms
    assert all(ONSET_S <= alarm.at_s < CLEAR_S + 5 * QUARTER for alarm in alarms)
    assert path.reordered == len(path.ground_truth()) > 0


def test_a_clean_day_raises_no_alarm(catalog):
    path, alarms = _day(catalog, ReorderBasis.SEQ, [])

    assert path.reordered == 0
    assert alarms == []
    assert MttdAccountant().match([], _detections(alarms)) == ()


def test_the_timestamp_basis_misses_a_fault_whose_messages_are_late_inside_one_step(catalog):
    path, alarms = _day(catalog, ReorderBasis.SOURCE_TIMESTAMP, [_fault()])
    injected = _injected(path)

    (summary,) = MttdAccountant().summarize([injected], _detections(alarms))

    # Every late message is overtaken by messages of its own instant, which
    # carry its own source timestamp, so this basis has nothing to count.
    assert path.reordered > 0
    assert alarms == []
    assert (summary.n_detected, summary.censored_n, summary.detection_rate) == (0, 1, 0.0)
    assert summary.mttd_mean_s is None
