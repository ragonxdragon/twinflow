"""A clock that is off is caught by the timestamp-delta chart, and scored.

`twinflow.sensors.clock_trajectory` carries fault class F-DEV-CLOCKDRIFT of
docs/design/variability-and-faults.md C.4, and
`twinflow.sensors.TimestampDeltaMonitor` and `TimestampOrderMonitor` are two
of the three detectors C.4 names for it. This file runs an edge node of
catalog devices for two days on a clock with the skew its seed draws and a
resync every hour. The first day sets the limits of the chart, through the
individuals chart of `twinflow.lss`. A fault acts on the second day, and
the alarms go to the accountant of `twinflow.fleet`.

The file sits at the root because the sensors package imports neither the
LSS package nor the fleet package.

A fault is detectable from the arrival of the first message it stamped
differently from a clean run of the same seed. Before that instant the
arrivals of the two runs are the same, so nothing a listener has could tell
them apart.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from twinflow.fleet import DetectedFault, InjectedFault, MttdAccountant, MttdConfig
from twinflow.kernel import SimClock, SimInstant
from twinflow.lss import ChartSpec, ControlChart
from twinflow.rng import generator_for
from twinflow.sensors import (
    CLOCK_DRIFT_MODE_ID,
    CLOCK_STEP_MODE_ID,
    CLOCKDRIFT_FAULT_ID,
    SNTP_UNREACHABLE_MODE_ID,
    CatalogDevice,
    CatalogEdgeNode,
    ClockTrajectory,
    DeliveredMessage,
    DeviceClock,
    FaultInstance,
    LatencyCounts,
    LatencyMonitor,
    LatencyPath,
    SampleContext,
    SensorCatalog,
    SparkplugIds,
    TimestampDeltaAlarm,
    TimestampDeltaCounts,
    TimestampDeltaMonitor,
    TimestampOrderAlarm,
    TimestampOrderMonitor,
    clock_trajectory,
    load_sensor_catalog,
    provision_skew_ppm,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
HOUR = 3600.0
QUARTER = 900.0
DAY = 24 * HOUR
SEED = 11
GROUP = "twinflow:dc-01:conveyance"
NODE = "line-01"
#: 2026-01-01T00:00:00Z.
EPOCH_MS = 1_767_225_600_000
INSTANCE = "F-DEV-CLOCKDRIFT.0001"
#: Hour 6 to hour 18 of the second day.
ONSET_S = DAY + 6 * HOUR
CLEAR_S = DAY + 18 * HOUR
#: How often the node sets its clock. The design gives no period, and this
#: one is this test's.
RESYNC_S = HOUR


def _streams(stream: str) -> Any:
    return generator_for(stream, base_seed=SEED)


@pytest.fixture(scope="module")
def catalog() -> SensorCatalog:
    return load_sensor_catalog(REPO_ROOT / "catalog" / "sensors")


def _drift(skew_ppm: float, **more: float) -> FaultInstance:
    params = (("skew_ppm", skew_ppm), *more.items())
    return FaultInstance(INSTANCE, CLOCK_DRIFT_MODE_ID, ONSET_S, CLEAR_S, params)


def _step(jump_s: float) -> FaultInstance:
    return FaultInstance(INSTANCE, CLOCK_STEP_MODE_ID, ONSET_S, CLEAR_S, (("jump_s", jump_s),))


def _no_time_server(clear_s: float = CLEAR_S, **more: float) -> FaultInstance:
    return FaultInstance(INSTANCE, SNTP_UNREACHABLE_MODE_ID, ONSET_S, clear_s, tuple(more.items()))


@dataclass(frozen=True)
class Run:
    """Two days of six vibration sensors below one node, as a listener hears them."""

    trajectory: ClockTrajectory
    deliveries: tuple[DeliveredMessage, ...]

    def deltas(self, *, first_day: bool) -> list[float]:
        """The timestamp delta of each arrival of one of the two days, in order of arrival."""
        return [
            delivery.arrived_s - (delivery.message.payload.timestamp - EPOCH_MS) / 1_000
            for delivery in self.deliveries
            if (delivery.arrived_s < DAY) == first_day
        ]


def _run(catalog: SensorCatalog, faults: list[FaultInstance]) -> Run:
    clock = SimClock(tick_hz=1_000)
    trajectory = clock_trajectory(
        until_s=2 * DAY,
        skew_ppm=provision_skew_ppm(_streams, NODE),
        resync_interval_s=RESYNC_S,
        faults=faults,
    )
    devices = [
        CatalogDevice(
            catalog.entry("vibration_velocity_iso"),
            SparkplugIds(group_id=GROUP, edge_node_id=NODE, device_id=f"m{motor:02d}-vib"),
            _streams,
        )
        for motor in range(1, 7)
    ]
    node = CatalogEdgeNode(
        GROUP, NODE, devices, clock=DeviceClock(clock, trajectory), epoch_ms=EPOCH_MS
    )
    path = LatencyPath(NODE, _streams)
    deliveries: list[DeliveredMessage] = []

    node.session.connect()
    deliveries.extend(path.send(0.0, birth) for birth in node.births())
    for step in range(1, 2 * 96 + 1):
        at_s = step * QUARTER
        clock.advance_to(SimInstant(int(at_s * 1_000)))
        taken = node.sample(SampleContext(at_s=at_s, state="running", environment=18.0))
        deliveries.extend(path.send(at_s, message) for message in taken.messages)
    return Run(trajectory, tuple(sorted(deliveries, key=lambda delivery: delivery.arrived_s)))


@pytest.fixture(scope="module")
def clean(catalog) -> Run:
    return _run(catalog, [])


def _limits(clean: Run, sigma_method: str) -> tuple[float, float]:
    """The limits an individuals chart sets from the deltas of the first day."""
    chart = ControlChart(
        ChartSpec(
            chart_type="i_mr",
            data_type="continuous",
            rule_sets=("nelson",),
            params={"sigma_method": sigma_method},
        )
    )
    fit = chart.fit(clean.deltas(first_day=True))
    return fit.lcl[0], fit.ucl[0]


@dataclass(frozen=True)
class Watch:
    counts: TimestampDeltaCounts
    alarms: tuple[TimestampDeltaAlarm, ...]
    order_alarms: tuple[TimestampOrderAlarm, ...]


def _watch(run: Run, limits: tuple[float, float]) -> Watch:
    """Both monitors over the arrivals of the second day."""
    chart = TimestampDeltaMonitor(lower_s=limits[0], upper_s=limits[1], epoch_ms=EPOCH_MS)
    order = TimestampOrderMonitor()
    alarms: list[TimestampDeltaAlarm] = []
    order_alarms: list[TimestampOrderAlarm] = []
    for delivery in run.deliveries:
        if delivery.arrived_s < DAY:
            continue
        seen = chart.observe(delivery.arrived_s, delivery.message)
        assert seen is not None
        if seen.alarm is not None:
            alarms.append(seen.alarm)
        back = order.observe(delivery.arrived_s, delivery.message)
        if back is not None:
            order_alarms.append(back)
    return Watch(chart.counts(GROUP, NODE), tuple(alarms), tuple(order_alarms))


def _injected(fault: FaultInstance, clean: Run, faulted: Run) -> InjectedFault:
    """The fault as scoring reads it, detectable from the first message it stamped."""
    by_send = sorted(clean.deliveries, key=lambda delivery: delivery.position)
    stamped = [
        mine.arrived_s
        for mine, theirs in zip(
            sorted(faulted.deliveries, key=lambda delivery: delivery.position),
            by_send,
            strict=True,
        )
        if mine.message.payload.timestamp != theirs.message.payload.timestamp
    ]
    return InjectedFault(
        instance_id=fault.instance_id,
        fault_id=CLOCKDRIFT_FAULT_ID,
        device_id=NODE,
        mode_id=fault.mode_id,
        inject_sim_ts=fault.onset_s,
        detectable_from_sim_ts=min(stamped),
        clear_sim_ts=fault.clear_s,
    )


def _detections(alarms: tuple[TimestampDeltaAlarm, ...]) -> list[DetectedFault]:
    return [
        DetectedFault(
            event_id=f"timestamp-delta-alarm-{index:04d}",
            detector_id="timestamp_delta_chart",
            device_id=alarm.edge_node_id,
            mode_id_guess=CLOCK_DRIFT_MODE_ID,
            detect_sim_ts=alarm.at_s,
        )
        for index, alarm in enumerate(alarms)
    ]


def _score(fault: FaultInstance, clean: Run, faulted: Run, watch: Watch):
    injected = _injected(fault, clean, faulted)
    # Leakage is fatal: an alarm before the first message the fault stamped
    # raises. The chart reads an offset and cannot tell a skew from a step
    # or from a resync that was not taken, so its one guess stands for each
    # of the three modes.
    accountant = MttdAccountant(
        config=MttdConfig(grace_s=QUARTER, leakage_is_fatal=True),
        compatible_modes={CLOCK_DRIFT_MODE_ID: [CLOCK_STEP_MODE_ID, SNTP_UNREACHABLE_MODE_ID]},
    )
    outcomes = accountant.match([injected], _detections(watch.alarms))
    (summary,) = accountant.summarize([injected], _detections(watch.alarms))
    return injected, [outcome.match_kind for outcome in outcomes], summary


def test_limits_from_the_moving_range_are_too_tight_for_a_clean_clock(clean):
    lower_s, upper_s = _limits(clean, "mr_d2")

    watch = _watch(clean, (lower_s, upper_s))

    # The six messages of a step carry one timestamp, so most moving ranges
    # are the gap between two latencies. The offset of a healthy clock goes
    # from zero to 68 ms and back each hour, which those ranges do not see.
    assert (round(lower_s, 4), round(upper_s, 4)) == (-0.0202, 0.0358)
    # A third of the arrivals of a clean day fall outside limits set this way.
    assert watch.counts == TimestampDeltaCounts(582, 198, 53, False)


def test_limits_from_the_spread_of_a_clean_day_hold_the_next_clean_day(clean):
    lower_s, upper_s = _limits(clean, "sample_sd")

    watch = _watch(clean, (lower_s, upper_s))

    assert (round(lower_s, 4), round(upper_s, 4)) == (-0.0775, 0.0931)
    # The clock of this node gains 18.864 ppm, which is 68 ms between resyncs.
    assert round(provision_skew_ppm(_streams, NODE), 3) == 18.864
    assert round(clean.trajectory.steps[0].step_s, 4) == -0.0679
    first, second = clean.deltas(first_day=True), clean.deltas(first_day=False)
    assert (len(first), round(min(first), 4), round(max(first), 4)) == (577, -0.0476, 0.0964)
    assert (len(second), round(min(second), 4), round(max(second), 4)) == (582, -0.0478, 0.0795)
    assert watch.counts == TimestampDeltaCounts(582, 0, 0, False)
    assert watch.order_alarms == ()


@pytest.fixture(scope="module")
def limits(clean) -> tuple[float, float]:
    return _limits(clean, "sample_sd")


def test_the_chart_detects_a_skew_of_200_ppm_at_the_first_message_it_stamps(catalog, clean, limits):
    fault = _drift(200.0)
    faulted = _run(catalog, [fault])
    watch = _watch(faulted, limits)

    injected, kinds, summary = _score(fault, clean, faulted, watch)

    # The message of the onset is stamped as a clean one is: the resync on
    # the hour has just set the clock. The next step is the first to differ.
    assert round(injected.detectable_from_sim_ts - ONSET_S, 3) == 900.028
    # A quarter of an hour at 200 ppm is 180 ms, and the chart alarms on it.
    first = watch.alarms[0]
    assert round(first.at_s - ONSET_S, 3) == 900.028
    assert round(first.delta_s, 4) == -0.1515
    assert summary.fault_class == CLOCKDRIFT_FAULT_ID
    assert (summary.n_injected, summary.n_detected, summary.censored_n) == (1, 1, 0)
    assert summary.mttd_mean_s == 0.0
    # Each resync brings the delta back inside the limits and the next
    # quarter takes it out again, so the chart alarms once an hour for twelve
    # hours. The accountant gives a fault one alarm and scores the rest as
    # false positives, though each falls while the fault acts.
    assert [round(alarm.at_s - first.at_s) for alarm in watch.alarms] == [
        hour * 3600 for hour in range(12)
    ]
    assert (kinds.count("true_positive"), kinds.count("false_positive")) == (1, 11)
    assert watch.counts == TimestampDeltaCounts(582, 216, 12, False)
    assert watch.order_alarms == ()


def test_a_clock_that_loses_time_leaves_the_upper_limit(catalog, clean, limits):
    fault = _drift(-200.0)
    faulted = _run(catalog, [fault])
    watch = _watch(faulted, limits)

    _, kinds, summary = _score(fault, clean, faulted, watch)

    assert round(watch.alarms[0].delta_s, 4) == 0.2085
    assert watch.alarms[0].delta_s > limits[1]
    assert summary.mttd_mean_s == 0.0
    assert (kinds.count("true_positive"), kinds.count("false_positive")) == (1, 11)


def test_a_skew_of_60_ppm_takes_one_more_step_to_show(catalog, clean, limits):
    fault = _drift(60.0)
    faulted = _run(catalog, [fault])
    watch = _watch(faulted, limits)

    injected, kinds, summary = _score(fault, clean, faulted, watch)

    # A quarter of an hour at 60 ppm is 54 ms, which is inside the limits.
    # Half an hour is 108 ms, which is not.
    assert round(injected.detectable_from_sim_ts - ONSET_S, 3) == 900.028
    assert round(watch.alarms[0].at_s - ONSET_S, 3) == 1800.006
    assert summary.mttd_mean_s is not None
    assert round(summary.mttd_mean_s, 3) == 899.978
    assert (kinds.count("true_positive"), kinds.count("false_positive")) == (1, 17)
    assert watch.counts == TimestampDeltaCounts(582, 114, 18, False)


def test_the_chart_alarms_long_before_the_offset_reaches_the_tolerance(catalog, clean, limits):
    fault = _drift(5000.0, resync_interval_s=2 * HOUR, auth_tolerance_s=30.0)
    faulted = _run(catalog, [fault])
    watch = _watch(faulted, limits)

    injected, kinds, summary = _score(fault, clean, faulted, watch)
    (crossing,) = faulted.trajectory.crossings

    # The instance resyncs on its own period from its onset, so the resync a
    # clean node takes at that instant is not taken, and the message of the
    # onset keeps the 68 ms a clean one loses.
    assert round(injected.detectable_from_sim_ts - ONSET_S, 3) == 0.015
    assert round(watch.alarms[0].at_s - ONSET_S, 3) == 900.028
    assert summary.mttd_mean_s is not None
    assert round(summary.mttd_mean_s, 3) == 900.013
    # The answer key of the fault: 30 s of offset, 5,986 s after the onset.
    assert crossing.crossed_s is not None
    assert round(crossing.crossed_s - ONSET_S, 2) == 5986.42
    assert round(crossing.crossed_s - watch.alarms[0].at_s, 2) == 5086.39
    assert (kinds.count("true_positive"), kinds.count("false_positive")) == (1, 5)
    assert watch.counts == TimestampDeltaCounts(582, 252, 6, False)


def test_a_node_with_no_time_server_is_caught_half_an_hour_after_the_resync_it_missed(
    catalog, clean, limits
):
    fault = _no_time_server(auth_tolerance_s=0.5)
    faulted = _run(catalog, [fault])
    watch = _watch(faulted, limits)

    injected, kinds, summary = _score(fault, clean, faulted, watch)
    (crossing,) = faulted.trajectory.crossings

    # A clean node resyncs at the instant of the onset and this one does
    # not, so the message of the onset keeps the 68 ms a clean one loses.
    assert round(injected.detectable_from_sim_ts - ONSET_S, 3) == 0.015
    # The clock runs on at the 18.864 ppm of the device. An hour and a half
    # after its last resync it is 102 ms ahead, which is past the limit.
    first = watch.alarms[0]
    assert round(first.at_s - ONSET_S, 3) == 1800.006
    assert round(first.delta_s, 4) == -0.096
    assert round(faulted.trajectory.offset_s(ONSET_S + 1800.0), 4) == 0.1019
    assert summary.mttd_mean_s is not None
    assert round(summary.mttd_mean_s, 3) == 1799.99
    # Two more alarms follow in the half hour after the first, while the
    # offset is near the limit and one long latency brings a delta back
    # inside. After that the chart stays in alarm until the node resyncs.
    assert [round(alarm.at_s - ONSET_S, 3) for alarm in watch.alarms] == [
        1800.006,
        2700.011,
        3600.03,
    ]
    assert (kinds.count("true_positive"), kinds.count("false_positive")) == (1, 2)
    assert watch.counts == TimestampDeltaCounts(582, 271, 3, False)
    assert watch.order_alarms == ()
    # Thirteen hours with no resync leave the clock 883 ms ahead, and the
    # resync at the clear takes all of it out.
    (resync,) = [made for made in faulted.trajectory.steps if made.at_s == CLEAR_S]
    assert round(resync.step_s, 4) == -0.8828
    # The answer key of the fault: half a second of offset, 22,905 s after
    # the onset, which is 21,105 s after the first alarm.
    assert crossing.crossed_s is not None
    assert round(crossing.crossed_s - ONSET_S, 2) == 22905.14
    assert round(crossing.crossed_s - first.at_s, 2) == 21105.14


def test_one_missed_resync_is_enough_for_the_chart(catalog, clean, limits):
    fault = _no_time_server(ONSET_S + HOUR)
    faulted = _run(catalog, [fault])
    watch = _watch(faulted, limits)

    _, kinds, summary = _score(fault, clean, faulted, watch)

    # The node misses the resync of the onset and takes the next one, an
    # hour on, with 136 ms to take out.
    (resync,) = [made for made in faulted.trajectory.steps if made.at_s == ONSET_S + HOUR]
    assert round(resync.step_s, 4) == -0.1358
    assert [round(alarm.at_s - ONSET_S, 3) for alarm in watch.alarms] == [1800.006, 2700.011]
    assert summary.mttd_mean_s is not None
    assert round(summary.mttd_mean_s, 3) == 1799.99
    assert (kinds.count("true_positive"), kinds.count("false_positive")) == (1, 1)
    assert watch.counts == TimestampDeltaCounts(582, 7, 2, False)


@pytest.mark.parametrize(("jump_s", "delta_s"), [(45.0, -44.9845), (-45.0, 45.0155)])
def test_a_step_of_the_clock_is_caught_at_the_message_of_its_onset(
    catalog, clean, limits, jump_s, delta_s
):
    fault = _step(jump_s)
    faulted = _run(catalog, [fault])
    watch = _watch(faulted, limits)

    injected, kinds, summary = _score(fault, clean, faulted, watch)

    (alarm,) = watch.alarms
    assert round(alarm.at_s - ONSET_S, 3) == 0.015
    assert round(alarm.delta_s, 4) == delta_s
    assert injected.detectable_from_sim_ts == alarm.at_s
    assert kinds == ["true_positive"]
    assert summary.mttd_mean_s == 0.0
    # The resync an hour on takes the jump out: four steps of six messages.
    assert watch.counts == TimestampDeltaCounts(582, 24, 1, False)
    # A step of 45 s is less than the quarter of an hour between two
    # messages, so no timestamp goes back.
    assert watch.order_alarms == ()


def test_a_step_back_of_more_than_the_time_between_two_messages_breaks_the_order(
    catalog, clean, limits
):
    fault = _step(-1800.0)
    faulted = _run(catalog, [fault])
    watch = _watch(faulted, limits)

    _, kinds, _ = _score(fault, clean, faulted, watch)

    (back,) = watch.order_alarms
    assert round(back.at_s - ONSET_S, 3) == 0.015
    # Half an hour back from a message stamped a quarter of an hour before,
    # by a clock that was 51 ms ahead when it stamped it.
    assert back.back_s == 900.051
    assert kinds == ["true_positive"]
    assert round(watch.alarms[0].delta_s, 4) == 1800.0155


@pytest.mark.parametrize(
    ("fault", "false_positives"),
    [(_step(45.0), 1), (_no_time_server(ONSET_S + HOUR), 2)],
    ids=["clock_step", "sntp_unreachable"],
)
def test_the_chart_does_not_say_which_mode_it_caught(
    catalog, clean, limits, fault, false_positives
):
    faulted = _run(catalog, [fault])
    watch = _watch(faulted, limits)
    injected = _injected(fault, clean, faulted)

    # With no word that a drift guess may stand for another mode, the
    # accountant scores each alarm a false positive and the fault a miss.
    strict = MttdAccountant(config=MttdConfig(grace_s=QUARTER, leakage_is_fatal=True))
    kinds = [outcome.match_kind for outcome in strict.match([injected], _detections(watch.alarms))]

    assert sorted(kinds) == [*["false_positive"] * false_positives, "miss"]


def _latency_alarms(run: Run) -> tuple[LatencyCounts, list[float]]:
    """The latency monitor of tests/test_latency_detection.py over both days of a run."""
    monitor = LatencyMonitor(window=30, quantile=0.9, limit_s=0.150, epoch_ms=EPOCH_MS)
    alarms = []
    for delivery in run.deliveries:
        seen = monitor.observe(delivery.arrived_s, delivery.message)
        assert seen is not None
        if seen.alarm is not None:
            alarms.append(round(seen.alarm.at_s - ONSET_S, 3))
    return monitor.counts(GROUP, NODE), alarms


def test_a_clock_that_loses_time_reads_as_a_slow_uplink_to_the_latency_monitor(catalog, clean):
    slow = _run(catalog, [_drift(-200.0)])
    fast = _run(catalog, [_drift(200.0)])

    # No latency fault acts in any of the three runs. The latency monitor
    # takes the source clock to be right, so a clock behind sim time adds
    # its offset to every latency, and a clock ahead takes it away.
    assert _latency_alarms(clean) == (LatencyCounts(1159, 0, 0, False), [])
    assert _latency_alarms(slow) == (LatencyCounts(1159, 216, 1, False), [900.028])
    assert _latency_alarms(fast) == (LatencyCounts(1159, 0, 0, False), [])


def test_with_repeats_marked_the_hourly_alarms_of_a_drift_are_repeats(catalog, clean, limits):
    fault = _drift(200.0)
    faulted = _run(catalog, [fault])
    watch = _watch(faulted, limits)
    injected = _injected(fault, clean, faulted)
    accountant = MttdAccountant(
        config=MttdConfig(grace_s=QUARTER, leakage_is_fatal=True, repeat_is_false_positive=False),
        compatible_modes={CLOCK_DRIFT_MODE_ID: [CLOCK_STEP_MODE_ID, SNTP_UNREACHABLE_MODE_ID]},
    )

    outcomes = accountant.match([injected], _detections(watch.alarms))

    kinds = [outcome.match_kind for outcome in outcomes]
    assert (kinds.count("true_positive"), kinds.count("repeat")) == (1, 11)
    assert kinds.count("false_positive") == 0
    # Each repeat names the drift and falls a whole hour after the first.
    repeats = [outcome for outcome in outcomes if outcome.match_kind == "repeat"]
    assert {outcome.injected_fault_id for outcome in repeats} == {fault.instance_id}
    assert [round(outcome.latency_s or 0.0) for outcome in repeats] == [
        hour * 3600 for hour in range(1, 12)
    ]
