"""A reorder path and a latency path in a row, with the monitor of each on the far side.

`ReorderPath` changes the order of the messages of an edge node and
`LatencyPath` changes when each arrives. The two chain with no code between
them: a delivery of the first is sent through the second at the instant the
first released it. This file runs a day of an edge node of catalog devices
through both, with a fault on either, on both, and on neither, and holds
what a `ReorderMonitor` and a `LatencyMonitor` make of the arrivals.

A message the reorder path holds is late by the hold, and a listener reads
that as latency. The last tests hold how much.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from twinflow.kernel import SimClock, SimInstant
from twinflow.rng import generator_for
from twinflow.sensors import (
    LATENCY_MODE_ID,
    REORDER_MODE_ID,
    CatalogDevice,
    CatalogEdgeNode,
    DeliveredMessage,
    FaultInstance,
    LatencyAlarm,
    LatencyMonitor,
    LatencyPath,
    ReorderAlarm,
    ReorderBasis,
    ReorderMonitor,
    ReorderPath,
    SampleContext,
    SparkplugIds,
    label_leaks,
    load_sensor_catalog,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
SHIPPED = REPO_ROOT / "catalog" / "sensors"
HOUR = 3600.0
QUARTER = 900.0
SEED = 11
GROUP = "twinflow:dc-01:conveyance"
NODE = "line-01"
#: 2026-01-01T00:00:00Z.
EPOCH_MS = 1_767_225_600_000
#: The windows and limits of tests/test_reorder_detection.py and
#: tests/test_latency_detection.py.
WINDOW = 30
REORDER_RATE = 0.1
LATENCY_QUANTILE = 0.9
LATENCY_LIMIT_S = 0.150


def _streams(stream: str) -> Any:
    return generator_for(stream, base_seed=SEED)


def reorder_fault() -> FaultInstance:
    return FaultInstance(
        "F-NET-REORDER.0001",
        REORDER_MODE_ID,
        6 * HOUR,
        18 * HOUR,
        (("max_displacement", 2), ("reorder_p", 0.4)),
    )


def latency_fault() -> FaultInstance:
    return FaultInstance(
        "F-NET-LATENCY.0001",
        LATENCY_MODE_ID,
        6 * HOUR,
        18 * HOUR,
        (("median_multiplier", 4.0), ("sigma_log_delta", 0.3)),
    )


class Day:
    """A day of six vibration sensors below one node, through both paths in a row."""

    def __init__(
        self,
        reorder: list[FaultInstance],
        latency: list[FaultInstance],
        *,
        flush_each_step: bool = True,
    ) -> None:
        catalog = load_sensor_catalog(SHIPPED)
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
        self.first = ReorderPath(reorder, _streams)
        self.second = LatencyPath(NODE, _streams, faults=latency)
        self.order = ReorderMonitor(basis=ReorderBasis.SEQ, window=WINDOW, alarm_rate=REORDER_RATE)
        self.lateness = LatencyMonitor(
            window=WINDOW, quantile=LATENCY_QUANTILE, limit_s=LATENCY_LIMIT_S, epoch_ms=EPOCH_MS
        )
        self.reorder_alarms: list[ReorderAlarm] = []
        self.latency_alarms: list[LatencyAlarm] = []
        #: Each message as the first path released it and as the second delivered it.
        self.arrivals: list[tuple[DeliveredMessage, DeliveredMessage]] = []

        node.session.connect()
        for birth in node.births():
            self._onward(self.first.send(0.0, birth))
        for step in range(1, 97):
            at_s = step * QUARTER
            clock.advance_to(SimInstant(int(at_s * 1_000)))
            taken = node.sample(SampleContext(at_s=at_s, state="running", environment=18.0))
            for message in taken.messages:
                self._onward(self.first.send(at_s, message))
            if flush_each_step:
                self._onward(self.first.flush())
        self._onward(self.first.flush())

    def _onward(self, released: tuple[DeliveredMessage, ...]) -> None:
        for held in released:
            arrived = self.second.send(held.arrived_s, held.message)
            self.arrivals.append((held, arrived))
            ordered = self.order.observe(arrived.arrived_s, arrived.message)
            if ordered is not None and ordered.alarm is not None:
                self.reorder_alarms.append(ordered.alarm)
            late = self.lateness.observe(arrived.arrived_s, arrived.message)
            if late is not None and late.alarm is not None:
                self.latency_alarms.append(late.alarm)

    def reorder_steps(self) -> list[float]:
        """The step each reorder alarm fell in, seconds."""
        return [alarm.at_s // QUARTER * QUARTER for alarm in self.reorder_alarms]

    def latency_instants(self) -> list[float]:
        return [round(alarm.at_s, 3) for alarm in self.latency_alarms]


@pytest.fixture(scope="module")
def clean() -> Day:
    return Day([], [])


@pytest.fixture(scope="module")
def both() -> Day:
    return Day([reorder_fault()], [latency_fault()])


def test_a_clean_day_through_both_paths_raises_no_alarm(clean):
    assert (clean.first.reordered, clean.second.inflated) == (0, 0)
    assert (clean.reorder_alarms, clean.latency_alarms) == ([], [])
    assert len(clean.arrivals) == 583
    assert clean.lateness.counts(GROUP, NODE).over_limit == 0


def test_the_second_path_delivers_the_messages_in_the_order_the_first_released_them(both):
    released = [held.message for held, _ in both.arrivals]
    delivered = [arrived.message for _, arrived in both.arrivals]

    assert delivered == released
    assert all(
        later.arrived_s >= earlier.arrived_s
        for (_, earlier), (_, later) in zip(both.arrivals, both.arrivals[1:], strict=False)
    )
    assert all(arrived.sent_s == held.arrived_s for held, arrived in both.arrivals)


def test_each_fault_alone_is_seen_by_its_own_monitor_and_not_by_the_other():
    reordered = Day([reorder_fault()], [])
    slowed = Day([], [latency_fault()])

    assert (reordered.first.reordered, reordered.second.inflated) == (63, 0)
    assert reordered.reorder_steps() == [6.5 * HOUR, 14 * HOUR]
    assert reordered.latency_alarms == []
    assert (slowed.first.reordered, slowed.second.inflated) == (0, 288)
    assert slowed.reorder_alarms == []
    assert slowed.latency_instants() == [21_600.455]


def test_both_faults_at_once_are_each_seen_as_they_are_alone(both):
    reordered = Day([reorder_fault()], [])
    slowed = Day([], [latency_fault()])

    # The same messages are out of order, and the reorder alarms fall in the
    # same two steps: latency moves an arrival and not its place.
    assert (both.first.reordered, both.second.inflated) == (63, 288)
    assert both.first.ground_truth() == reordered.first.ground_truth()
    assert both.order.counts(GROUP, NODE) == reordered.order.counts(GROUP, NODE)
    assert both.reorder_steps() == reordered.reorder_steps()
    # The latency path draws once a send, in the order of the sends, and the
    # messages of one step carry one timestamp. So the latencies of a step
    # are the same set whichever message takes which, and the alarm is the
    # same one.
    assert both.latency_instants() == slowed.latency_instants() == [21_600.455]
    assert both.lateness.counts(GROUP, NODE) == slowed.lateness.counts(GROUP, NODE)
    assert both.lateness.counts(GROUP, NODE).over_limit == 155


def test_the_answer_key_of_each_path_stays_its_own(both):
    (reordering,) = {record["instance_id"] for record in both.first.ground_truth()}
    (slowing,) = both.second.ground_truth()

    assert reordering == "F-NET-REORDER.0001"
    assert slowing["instance_id"] == "F-NET-LATENCY.0001"
    assert len(slowing["positions"]) == 288
    assert all(label_leaks(arrived.message) == () for _, arrived in both.arrivals)


def test_the_same_seed_gives_the_same_day(both):
    again = Day([reorder_fault()], [latency_fault()])

    assert again.arrivals == both.arrivals
    assert again.latency_alarms == both.latency_alarms
    assert again.reorder_alarms == both.reorder_alarms


# A held message is late by the hold.


def test_a_message_held_inside_its_step_is_no_later_to_a_listener():
    reordered = Day([reorder_fault()], [])

    # Flushed at the end of its step, a held message is released at the
    # instant it was sent, so its latency is the latency of the second path.
    assert all(held.arrived_s == held.sent_s for held, _ in reordered.arrivals)
    assert reordered.lateness.counts(GROUP, NODE).over_limit == 0


def test_a_message_carried_to_the_next_step_reads_as_latency():
    carried = Day([reorder_fault()], [], flush_each_step=False)

    late = [held for held, _ in carried.arrivals if held.arrived_s > held.sent_s]
    # A message still held when its step ends waits a quarter of an hour for
    # the next send. The latency monitor counts each as over its limit and
    # alarms seven times on a day with no latency fault.
    assert carried.first.reordered == 87
    assert len(late) == 33
    assert {held.arrived_s - held.sent_s for held in late} == {QUARTER}
    assert carried.lateness.counts(GROUP, NODE).over_limit == 33
    assert len(carried.latency_alarms) == 7
    assert carried.second.inflated == 0
    assert all(6 * HOUR <= alarm.at_s < 18 * HOUR + QUARTER for alarm in carried.latency_alarms)
