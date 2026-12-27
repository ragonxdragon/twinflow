"""Thirty days with no fault: how often each node monitor raises a false alarm.

`docs/design/variability-and-faults.md` C.7 names `SCN-CLEAN`, 30 sim days
with no fault, to measure the false alarm rate of every detector, and C.6
holds that rate against the in-control run length of the chart. This file
runs the part of the scenario the node monitors of `twinflow.sensors` read:
two edge nodes of six vibration sensors, sampled each quarter hour.

The limits of the timestamp-delta chart are fitted on a day before the 30,
so no monitor is judged on the day its limits come from. Every alarm is
false, since the schedule is empty.

The chart does not have the run length of a chart in control. Gate
VAL-GATE-ARL-001 holds the individuals chart of `twinflow.lss` to 370.4
samples on independent normal draws, so the limits are not what is off. A
delta is a latency with a long right tail less the offset of a clock that
climbs and resyncs, and that is not such a draw.
"""

from __future__ import annotations

import dataclasses
import statistics
from collections import Counter
from pathlib import Path

import pytest
from scipy.stats import binomtest

from twinflow.fleet import DetectedFault, MttdAccountant, MttdConfig
from twinflow.kernel import SimClock, SimInstant
from twinflow.lss import ChartSpec, ControlChart
from twinflow.rng import generator_for
from twinflow.sensors import (
    NODE_FAULT_MODES,
    CarriedMessage,
    DevicePlacement,
    ListenerLimits,
    NodeListener,
    SampleContext,
    SensorFaultSchedule,
    load_sensor_catalog,
    scheduled_fleet,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
HOUR = 3600.0
QUARTER = 900.0
DAY = 24 * HOUR
STEPS_A_DAY = 96
#: The scenario, after one day the limits are fitted on.
DAYS = 30
SEED = 11
GROUP = "twinflow:dc-01:conveyance"
NODES = ("line-01", "line-02")
EPOCH_MS = 1_767_225_600_000
PLACEMENTS = tuple(
    DevicePlacement(f"m{motor:02d}-vib", "vibration_velocity_iso", NODES[(motor - 1) // 6])
    for motor in range(1, 13)
)
#: One more than the messages a node sends in a step.
DELTA_WINDOW = 7
#: The latency windows compared. At nine arrivals in ten within the limit, 30
#: lets three be late and 60 lets six, which is one whole step of a node.
LATENCY_WINDOW = 30
STEP_LATENCY_WINDOW = 60
#: The share of a normal process outside three-sigma limits (B.13 ref 2).
PUBLISHED_SHARE = 0.0027


@pytest.fixture(scope="module")
def heard() -> list[CarriedMessage]:
    """The arrivals of the fitting day and the 30 days after it, in order of arrival."""
    run = SimClock(tick_hz=1_000)
    fleet = scheduled_fleet(
        load_sensor_catalog(REPO_ROOT / "catalog" / "sensors"),
        GROUP,
        PLACEMENTS,
        lambda stream: generator_for(stream, base_seed=SEED),
        clock=run,
        schedule=SensorFaultSchedule(),
        until_s=(DAYS + 1) * DAY,
        resync_interval_s=HOUR,
        epoch_ms=EPOCH_MS,
    )
    arrivals = list(fleet.start())
    for step in range(1, (DAYS + 1) * STEPS_A_DAY + 1):
        at_s = step * QUARTER
        run.advance_to(SimInstant(int(at_s * 1_000)))
        for taken in fleet.sample(SampleContext(at_s=at_s, state="running", environment=18.0)):
            arrivals.extend(taken.carried)
        arrivals.extend(fleet.flush())
    return sorted(arrivals, key=lambda carried: carried.arrived_s)


@pytest.fixture(scope="module")
def limits(heard) -> dict[str, ListenerLimits]:
    fitted = {}
    for edge_node_id in NODES:
        deltas = [
            carried.arrived_s - (carried.message.payload.timestamp - EPOCH_MS) / 1_000
            for carried in heard
            if carried.arrived_s < DAY and carried.message.topic.split("/")[3] == edge_node_id
        ]
        chart = ControlChart(
            ChartSpec(
                chart_type="i_mr",
                data_type="continuous",
                rule_sets=("nelson",),
                params={"sigma_method": "sample_sd"},
            )
        )
        fit = chart.fit(deltas)
        fitted[edge_node_id] = ListenerLimits(
            reorder_window=30,
            reorder_rate=0.1,
            latency_window=LATENCY_WINDOW,
            latency_quantile=0.9,
            latency_limit_s=0.150,
            delta_lower_s=fit.lcl[0],
            delta_upper_s=fit.ucl[0],
            gap_limit_s=1.5 * QUARTER,
            births_limit=2,
        )
    return fitted


def _listen(
    heard: list[CarriedMessage],
    limits: dict[str, ListenerLimits],
    delta_window: int,
    latency_window: int = LATENCY_WINDOW,
) -> NodeListener:
    """A listener that has heard the 30 days, and looked for a silent node at each step."""
    listener = NodeListener(
        {
            edge_node_id: dataclasses.replace(
                one, delta_window=delta_window, latency_window=latency_window
            )
            for edge_node_id, one in limits.items()
        },
        epoch_ms=EPOCH_MS,
    )
    events: list[tuple[float, int, CarriedMessage | None]] = [
        (carried.arrived_s, 0, carried) for carried in heard if carried.arrived_s >= DAY
    ]
    events.extend((DAY + step * QUARTER, 1, None) for step in range(1, DAYS * STEPS_A_DAY + 1))
    for at_s, _, carried in sorted(events, key=lambda event: event[:2]):
        if carried is None:
            listener.check(at_s)
        else:
            listener.observe(at_s, carried.message)
    return listener


def _rates(listener: NodeListener) -> tuple[dict[str, int], float | None]:
    """The false alarms of each detector, and the rate of all of them per 1,000 hours."""
    detections = [
        DetectedFault(
            event_id=f"alarm-{one.sequence:04d}",
            detector_id=one.detector_id,
            device_id=one.edge_node_id,
            mode_id_guess=one.mode_id_guess,
            detect_sim_ts=one.at_s,
        )
        for one in listener.detections
    ]
    report = MttdAccountant(config=MttdConfig(grace_s=QUARTER)).score(
        [],
        detections,
        operating_hours=dict.fromkeys(NODES, DAYS * 24.0),
        guess_classes={mode.mode_id: mode.fault_id for mode in NODE_FAULT_MODES},
    )
    assert report.overall.false_positives == len(detections)
    counts = Counter(one.detector_id for one in detections)
    return dict(sorted(counts.items())), report.overall.false_alarms_per_1000_h


def test_the_false_alarms_of_thirty_clean_days_with_and_without_the_chart_window(heard, limits):
    counts, rate = _rates(_listen(heard, limits, 1))
    windowed_counts, windowed_rate = _rates(_listen(heard, limits, DELTA_WINDOW))

    assert counts == {"latency_percentile_monitor.p90": 10, "timestamp_delta_chart": 100}
    assert windowed_counts == {"latency_percentile_monitor.p90": 10}
    # Two nodes for 30 days are 1,440 operating hours.
    assert rate == pytest.approx(76.4, abs=0.05)
    assert windowed_rate == pytest.approx(6.9, abs=0.05)


def test_each_latency_alarm_of_the_clean_days_is_one_step_held_behind_a_slow_message(heard, limits):
    listener = _listen(heard, limits, DELTA_WINDOW)

    late = []
    for one in listener.detections:
        step = one.at_s // QUARTER
        late.append(
            sum(
                carried.arrived_s - (carried.message.payload.timestamp - EPOCH_MS) / 1_000 > 0.150
                for carried in heard
                if carried.message.topic.split("/")[3] == one.edge_node_id
                and carried.arrived_s // QUARTER == step
            )
        )

    # Three late arrivals are the most a window of 30 lets by.
    assert late == [6, 6, 4, 5, 6, 6, 4, 6, 4, 6]


def test_a_latency_window_that_lets_a_step_be_late_leaves_no_alarm_in_thirty_clean_days(
    heard, limits
):
    listener = _listen(heard, limits, DELTA_WINDOW, STEP_LATENCY_WINDOW)

    assert listener.detections == ()
    # The windows are the ones the limits size for a node of six sensors.
    for one in limits.values():
        sized = one.for_step(6)
        assert (sized.delta_window, sized.latency_window) == (DELTA_WINDOW, STEP_LATENCY_WINDOW)


def test_the_chart_of_single_deltas_does_not_have_the_run_length_of_a_normal_process(heard, limits):
    listener = _listen(heard, limits, 1)
    counted = [listener.monitors(node).delta.counts(GROUP, node) for node in NODES]
    samples = sum(one.arrivals for one in counted)
    outside = sum(one.outside for one in counted)
    share = binomtest(round(samples * PUBLISHED_SHARE), samples).proportion_ci(
        confidence_level=0.95, method="exact"
    )
    interval = (round(1 / share.high, 1), round(1 / share.low, 1))

    # One in 91 is outside, where a normal process has one in 370.4.
    assert (samples, outside) == (34_572, 380)
    assert round(samples / outside, 1) == 91.0
    assert interval == (303.5, 460.5)
    assert samples / outside < interval[0]


def test_the_right_tail_of_the_deltas_is_what_the_limits_miss(heard):
    """Limits from the 30 days themselves do no better, so one fitting day is not the cause."""
    above = below = 0
    for edge_node_id in NODES:
        deltas = [
            carried.arrived_s - (carried.message.payload.timestamp - EPOCH_MS) / 1_000
            for carried in heard
            if carried.arrived_s >= DAY and carried.message.topic.split("/")[3] == edge_node_id
        ]
        center, spread = statistics.fmean(deltas), statistics.stdev(deltas)
        above += sum(delta > center + 3 * spread for delta in deltas)
        below += sum(delta < center - 3 * spread for delta in deltas)

    assert (above, below) == (385, 0)


def test_the_chart_over_a_window_leaves_no_point_outside_in_thirty_clean_days(heard, limits):
    listener = _listen(heard, limits, DELTA_WINDOW)

    assert [listener.monitors(node).delta.counts(GROUP, node).outside for node in NODES] == [0, 0]
