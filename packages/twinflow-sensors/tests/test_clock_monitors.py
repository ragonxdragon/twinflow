"""The two monitors that tell a clock that is off from the arrivals.

docs/design/variability-and-faults.md C.4 names a timestamp-delta control
chart and the monotone-clock invariant on ingest order among the detectors
of fault class F-DEV-CLOCKDRIFT. `TimestampDeltaMonitor` and
`TimestampOrderMonitor` are those two. This file holds each on messages
written by hand, and then on a day of an edge node whose messages a reorder
fault carries from one step to the next. `tests/test_clock_detection.py`,
at the root of the repository, sets the limits of the chart from a clean
day and scores the alarms.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any, cast

import pytest

from twinflow.kernel import SimClock, SimInstant
from twinflow.rng import generator_for
from twinflow.sensors import (
    REORDER_MODE_ID,
    CatalogDevice,
    CatalogEdgeNode,
    ClockFaultError,
    DeliveredMessage,
    FaultInstance,
    Message,
    MessageType,
    Payload,
    ReorderPath,
    SampleContext,
    SparkplugIds,
    TimestampDeltaAlarm,
    TimestampDeltaCounts,
    TimestampDeltaMonitor,
    TimestampDeltaObservation,
    TimestampOrderAlarm,
    TimestampOrderCounts,
    TimestampOrderMonitor,
    load_sensor_catalog,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
FAULT_DESIGN = REPO_ROOT / "docs" / "design" / "variability-and-faults.md"
SHIPPED = REPO_ROOT / "catalog" / "sensors"
HOUR = 3600.0
QUARTER = 900.0
SEED = 11
GROUP = "twinflow:dc-01:conveyance"
NODE = "line-01"
#: 2026-01-01T00:00:00Z.
EPOCH_MS = 1_767_225_600_000


def msg(stamped_s: float, kind: MessageType = MessageType.DDATA, node: str = NODE) -> Message:
    """A message its edge node stamped `stamped_s` seconds after sim time zero."""
    of_device = kind in (MessageType.DBIRTH, MessageType.DDATA, MessageType.DDEATH)
    topic = f"spBv1.0/{GROUP}/{kind}/{node}" + ("/m01-vib" if of_device else "")
    return Message(topic, kind, Payload(EPOCH_MS + round(stamped_s * 1_000), (), 0), 0, False)


STATE = Message("spBv1.0/STATE/scada-01", MessageType.STATE, Payload(0, ()), 1, True)
SHORT = Message("spBv1.0/DDATA", MessageType.DDATA, Payload(EPOCH_MS, ()), 0, False)


def chart(lower_s: float = -0.5, upper_s: float = 0.5) -> TimestampDeltaMonitor:
    return TimestampDeltaMonitor(lower_s=lower_s, upper_s=upper_s, epoch_ms=EPOCH_MS)


def test_the_two_monitors_are_detectors_the_fault_table_names():
    (row,) = [
        line
        for line in FAULT_DESIGN.read_text(encoding="utf-8").splitlines()
        if line.startswith("| F-DEV-CLOCKDRIFT ")
    ]
    cells = [cell.strip() for cell in row.strip().strip("|").split("|")]

    assert cells[6] == (
        "timestamp-delta control chart, auth-failure rate chart, "
        "monotone-clock invariant on ingest order"
    )


# The timestamp-delta chart.


def test_the_delta_of_an_arrival_is_its_instant_less_its_source_timestamp():
    deltas = chart()

    seen = deltas.observe(100.25, msg(100.0))

    assert seen == TimestampDeltaObservation(
        arrival=0,
        at_s=100.25,
        group_id=GROUP,
        edge_node_id=NODE,
        delta_s=0.25,
        charted_s=0.25,
        alarm=None,
    )
    assert (deltas.lower_s, deltas.upper_s) == (-0.5, 0.5)


def test_a_timestamp_after_the_arrival_gives_a_delta_below_zero():
    seen = chart().observe(100.0, msg(100.25))

    assert seen is not None
    assert seen.delta_s == -0.25
    assert seen.alarm is None


def test_a_delta_at_a_limit_is_inside_it():
    deltas = chart()

    assert cast(Any, deltas.observe(100.5, msg(100.0))).alarm is None
    assert cast(Any, deltas.observe(200.0, msg(200.5))).alarm is None
    assert deltas.counts(GROUP, NODE) == TimestampDeltaCounts(2, 0, 0, False)


def test_a_clock_that_runs_fast_leaves_the_lower_limit():
    deltas = chart()

    seen = deltas.observe(900.0, msg(902.0))

    assert seen is not None
    assert seen.alarm == TimestampDeltaAlarm(
        at_s=900.0,
        group_id=GROUP,
        edge_node_id=NODE,
        delta_s=-2.0,
        lower_s=-0.5,
        upper_s=0.5,
        # One delta is enough, so the alarm rests on that arrival alone.
        since_s=900.0,
    )
    assert deltas.counts(GROUP, NODE) == TimestampDeltaCounts(1, 1, 1, True)


def test_a_clock_that_runs_slow_leaves_the_upper_limit():
    seen = chart().observe(900.0, msg(898.0))

    assert seen is not None and seen.alarm is not None
    assert seen.alarm.delta_s == 2.0


def test_one_alarm_is_raised_until_a_delta_is_back_inside_the_limits():
    deltas = chart()
    # A clock two seconds fast for three arrivals, in step for one, then fast again.
    stamps = [
        (900.0, 902.0),
        (1800.0, 1802.0),
        (2700.0, 2702.0),
        (3600.0, 3600.0),
        (4500.0, 4502.0),
    ]

    alarms = [cast(Any, deltas.observe(at_s, msg(stamped_s))).alarm for at_s, stamped_s in stamps]

    assert [alarm is not None for alarm in alarms] == [True, False, False, False, True]
    assert deltas.counts(GROUP, NODE) == TimestampDeltaCounts(5, 4, 2, True)


def test_an_excursion_that_changes_side_is_still_one_alarm():
    deltas = chart()

    first = cast(Any, deltas.observe(900.0, msg(902.0))).alarm
    second = cast(Any, deltas.observe(1800.0, msg(1798.0))).alarm

    assert first is not None
    assert second is None
    assert deltas.counts(GROUP, NODE) == TimestampDeltaCounts(2, 2, 1, True)


# The chart over a window of arrivals.


def windowed(window: int, arrivals: list[tuple[float, float]]) -> tuple[Any, list[Any]]:
    """A chart of that window, and what it made of each arrival and its delta."""
    deltas = TimestampDeltaMonitor(lower_s=-0.5, upper_s=0.5, epoch_ms=EPOCH_MS, window=window)
    return deltas, [
        cast(Any, deltas.observe(at_s, msg(at_s - delta_s))) for at_s, delta_s in arrivals
    ]


def test_a_window_of_three_plots_the_smallest_of_the_last_three_deltas():
    deltas, seen = windowed(3, [(10.0, 0.25), (20.0, 0.125), (30.0, 0.5), (40.0, 0.375)])

    assert deltas.window == 3
    assert [one.delta_s for one in seen] == [0.25, 0.125, 0.5, 0.375]
    assert [one.charted_s for one in seen] == [0.25, 0.125, 0.125, 0.125]


def test_slow_messages_short_of_a_window_raise_nothing():
    late = [(10.0, 0.0), (20.0, 2.0), (30.0, 2.0), (40.0, 0.0), (50.0, 2.0)]

    assert [one.alarm is not None for one in windowed(1, late)[1]] == [
        False,
        True,
        False,
        False,
        True,
    ]
    assert not [one for one in windowed(3, late)[1] if one.alarm is not None]


def test_a_slow_clock_is_found_when_the_window_is_full_of_its_messages():
    _, seen = windowed(3, [(10.0, 0.0), (20.0, 2.0), (30.0, 3.0), (40.0, 4.0), (50.0, 4.0)])

    (alarm,) = [one.alarm for one in seen if one.alarm is not None]
    assert (alarm.at_s, alarm.delta_s, alarm.since_s) == (40.0, 2.0, 20.0)


def test_a_fast_clock_is_found_at_its_first_message_whatever_the_window():
    _, seen = windowed(3, [(10.0, 0.0), (20.0, -2.0), (30.0, -2.0)])

    (alarm,) = [one.alarm for one in seen if one.alarm is not None]
    assert (alarm.at_s, alarm.delta_s, alarm.since_s) == (20.0, -2.0, 20.0)


def test_one_late_message_does_not_end_the_alarm_of_a_fast_clock():
    fast = [(10.0, -2.0), (20.0, 0.0), (30.0, -2.0)]

    assert windowed(1, fast)[0].counts(GROUP, NODE).alarms == 2
    assert windowed(3, fast)[0].counts(GROUP, NODE) == TimestampDeltaCounts(3, 3, 1, True)


def test_a_window_that_is_not_full_is_held_to_the_lower_limit_alone():
    assert not [one for one in windowed(3, [(10.0, 2.0), (20.0, 2.0)])[1] if one.alarm]
    assert [one.alarm is not None for one in windowed(3, [(10.0, -2.0)])[1]] == [True]


@pytest.mark.parametrize("window", [0, -1, 2.0, True, "3"])
def test_a_chart_window_that_is_not_a_count_is_refused(window):
    with pytest.raises(ClockFaultError, match="a window of 1 arrival or more"):
        TimestampDeltaMonitor(lower_s=-0.5, upper_s=0.5, window=cast(Any, window))


def test_each_edge_node_has_its_own_chart():
    deltas = chart()

    fast = cast(Any, deltas.observe(900.0, msg(902.0, node="line-02"))).alarm
    true = cast(Any, deltas.observe(900.0, msg(900.0))).alarm

    assert fast.edge_node_id == "line-02"
    assert true is None
    assert deltas.counts(GROUP, "line-02") == TimestampDeltaCounts(1, 1, 1, True)
    assert deltas.counts(GROUP, NODE) == TimestampDeltaCounts(1, 0, 0, False)
    assert deltas.counts(GROUP, "line-09") == TimestampDeltaCounts(0, 0, 0, False)


def test_births_are_charted_and_a_death_a_state_and_a_command_are_not():
    deltas = chart()

    assert deltas.observe(0.0, msg(0.0, MessageType.NBIRTH)) is not None
    assert deltas.observe(0.0, msg(0.0, MessageType.DBIRTH)) is not None
    # The will carries the timestamp of the CONNECT it was registered at.
    assert deltas.observe(5000.0, msg(0.0, MessageType.NDEATH)) is None
    assert deltas.observe(5000.0, STATE) is None
    assert deltas.observe(5000.0, msg(0.0, MessageType.NCMD)) is None
    assert deltas.observe(5000.0, msg(0.0, MessageType.DCMD)) is None
    assert deltas.counts(GROUP, NODE) == TimestampDeltaCounts(2, 0, 0, False)


@pytest.mark.parametrize(
    ("lower_s", "upper_s", "match"),
    [
        (0.5, 0.5, "lower limit below its upper one"),
        (0.5, -0.5, "lower limit below its upper one"),
        (math.nan, 0.5, "finite lower limit"),
        (-0.5, math.inf, "finite upper limit"),
        (True, 2.0, "finite lower limit"),
        (-0.5, "1", "finite upper limit"),
    ],
)
def test_a_chart_has_two_finite_limits_in_order(lower_s, upper_s, match):
    with pytest.raises(ClockFaultError, match=match):
        TimestampDeltaMonitor(lower_s=cast(Any, lower_s), upper_s=cast(Any, upper_s))


@pytest.mark.parametrize("epoch_ms", [1.5, True, "0"])
def test_an_epoch_is_a_whole_number_of_milliseconds(epoch_ms):
    with pytest.raises(ClockFaultError, match="whole number of milliseconds"):
        TimestampDeltaMonitor(lower_s=-0.5, upper_s=0.5, epoch_ms=cast(Any, epoch_ms))


@pytest.mark.parametrize("monitor", [chart, TimestampOrderMonitor])
def test_a_monitor_takes_its_arrivals_in_time_order(monitor):
    watching = monitor()
    watching.observe(100.0, msg(100.0))

    with pytest.raises(ClockFaultError, match="arrivals in time order"):
        watching.observe(99.0, msg(99.0))
    with pytest.raises(ClockFaultError, match="finite instant"):
        watching.observe(math.nan, msg(100.0))
    with pytest.raises(ClockFaultError, match="is not the topic of a DDATA"):
        watching.observe(100.0, SHORT)


# The order monitor.


def test_timestamps_that_go_forward_raise_no_alarm():
    order = TimestampOrderMonitor()

    alarms = [order.observe(at_s, msg(at_s)) for at_s in (0.0, 900.0, 1800.0)]

    assert alarms == [None, None, None]
    assert order.counts(GROUP, NODE) == TimestampOrderCounts(3, 0)


def test_two_messages_with_one_timestamp_raise_no_alarm():
    order = TimestampOrderMonitor()

    assert order.observe(900.0, msg(900.0)) is None
    assert order.observe(900.01, msg(900.0)) is None


def test_a_message_stamped_before_the_one_ahead_of_it_raises_an_alarm():
    order = TimestampOrderMonitor()
    order.observe(900.0, msg(900.0))

    alarm = order.observe(1800.0, msg(300.0))

    assert alarm == TimestampOrderAlarm(
        at_s=1800.0,
        group_id=GROUP,
        edge_node_id=NODE,
        timestamp_ms=EPOCH_MS + 300_000,
        previous_ms=EPOCH_MS + 900_000,
        since_s=900.0,
    )
    assert alarm is not None and alarm.back_s == 600.0
    assert order.counts(GROUP, NODE) == TimestampOrderCounts(2, 1)


def test_a_clock_stepped_back_raises_one_alarm_and_then_runs_forward_again():
    order = TimestampOrderMonitor()
    # The clock is stepped back 1,800 s between the second message and the third.
    stamps = [(900.0, 900.0), (1800.0, 1800.0), (2700.0, 900.0), (3600.0, 1800.0), (4500.0, 2700.0)]

    alarms = [order.observe(at_s, msg(stamped_s)) for at_s, stamped_s in stamps]

    assert [alarm is not None for alarm in alarms] == [False, False, True, False, False]
    assert cast(Any, alarms[2]).back_s == 900.0


def test_each_message_that_goes_back_is_held_against_the_one_ahead_of_it():
    order = TimestampOrderMonitor()

    alarms = [
        order.observe(float(index), msg(stamped)) for index, stamped in enumerate([30, 20, 10, 15])
    ]

    assert [alarm is not None for alarm in alarms] == [False, True, True, False]
    assert order.counts(GROUP, NODE) == TimestampOrderCounts(4, 2)


def test_each_edge_node_is_held_to_its_own_order():
    order = TimestampOrderMonitor()

    assert order.observe(900.0, msg(900.0)) is None
    # Another node may be stamped earlier than this one.
    assert order.observe(901.0, msg(100.0, node="line-02")) is None
    assert order.observe(902.0, msg(50.0, node="line-02")) is not None
    assert order.counts(GROUP, NODE) == TimestampOrderCounts(1, 0)
    assert order.counts(GROUP, "line-02") == TimestampOrderCounts(2, 1)
    assert order.counts(GROUP, "line-09") == TimestampOrderCounts(0, 0)


def test_a_death_is_neither_judged_nor_what_the_next_message_is_held_against():
    order = TimestampOrderMonitor()
    order.observe(900.0, msg(900.0))

    # The will was stamped at the CONNECT, long before the data ahead of it.
    assert order.observe(1000.0, msg(0.0, MessageType.NDEATH)) is None
    assert order.observe(1000.0, STATE) is None
    assert order.observe(1800.0, msg(1800.0, MessageType.NBIRTH)) is None
    assert order.counts(GROUP, NODE) == TimestampOrderCounts(2, 0)


# A day of an edge node behind a reorder fault.


def _streams(stream: str) -> Any:
    return generator_for(stream, base_seed=SEED)


def _reordered_day(*, flush_each_step: bool) -> TimestampOrderMonitor:
    """Six vibration sensors for a day, their messages reordered from hour 6 to hour 18."""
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
    fault = FaultInstance(
        "F-NET-REORDER.0001",
        REORDER_MODE_ID,
        6 * HOUR,
        18 * HOUR,
        (("max_displacement", 2), ("reorder_p", 0.4)),
    )
    path = ReorderPath([fault], _streams)
    order = TimestampOrderMonitor()

    def onward(released: tuple[DeliveredMessage, ...]) -> None:
        for held in released:
            alarm = order.observe(held.arrived_s, held.message)
            assert alarm is None or alarm.back_s == QUARTER

    node.session.connect()
    for birth in node.births():
        onward(path.send(0.0, birth))
    for step in range(1, 97):
        at_s = step * QUARTER
        clock.advance_to(SimInstant(int(at_s * 1_000)))
        taken = node.sample(SampleContext(at_s=at_s, state="running", environment=18.0))
        for message in taken.messages:
            onward(path.send(at_s, message))
        if flush_each_step:
            onward(path.flush())
    onward(path.flush())
    return order


def test_messages_reordered_inside_one_step_raise_no_order_alarm():
    order = _reordered_day(flush_each_step=True)

    # The messages of a step carry one timestamp, whichever arrives first.
    assert order.counts(GROUP, NODE) == TimestampOrderCounts(583, 0)


def test_a_message_carried_to_the_next_step_raises_an_order_alarm_with_a_true_clock():
    order = _reordered_day(flush_each_step=False)

    # Measured at seed 11: 26 alarms, each a timestamp one step back, on a
    # day whose clock is in step with sim time.
    assert order.counts(GROUP, NODE) == TimestampOrderCounts(583, 26)
