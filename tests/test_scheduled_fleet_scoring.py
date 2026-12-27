"""A day with a fault of every node class, scored from the answer key the run wrote.

`twinflow.sensors.scheduled_fleet` builds a fleet from a fault schedule and
keeps the instant the run shows each node fault at. This file runs one day
of two edge nodes from a schedule file that lists one fault of each of the
five node classes, writes the run directory, and reads the answer key back
as the `InjectedFault` records `twinflow.fleet` scores against. A
`NodeListener` hears the arrivals with the six monitors of the classes, and
the record of each detection is scored with one `MttdAccountant`.

The limits of the timestamp-delta chart are fitted with a `twinflow.lss`
control chart on a clean day of each node. The three packages meet here
because they do not import each other.

Two things are held. Each fault is detected by the monitor of its class,
and never before the instant the fleet gives. And scored together the day
is not clean: a slow uplink moves the timestamp-delta chart of a node whose
clock is right, the accountant gives a fault one alarm and scores the
repeats as false positives, and the alarms a clean day raises are raised on
this day too, at the same instants.
"""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import cast

import pytest

from twinflow.fleet import DetectedFault, InjectedFault, MttdAccountant, MttdConfig
from twinflow.kernel import SimClock, SimInstant
from twinflow.lss import ChartSpec, ControlChart
from twinflow.rng import generator_for
from twinflow.sensors import (
    CLOCK_DRIFT_MODE_ID,
    CLOCK_STEP_MODE_ID,
    NODE_FAULT_MODES,
    SNTP_UNREACHABLE_MODE_ID,
    CarriedMessage,
    DevicePlacement,
    LatencyMonitor,
    ListenerLimits,
    NodeListener,
    SampleContext,
    ScheduledFleet,
    SensorCatalog,
    SensorFaultSchedule,
    label_leaks,
    load_fault_schedule,
    load_sensor_catalog,
    read_fault_ground_truth,
    schedule_labels,
    scheduled_fleet,
    write_fault_run_files,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
HOUR = 3600.0
QUARTER = 900.0
DAY = 24 * HOUR
SEED = 11
GROUP = "twinflow:dc-01:conveyance"
NODES = ("line-01", "line-02")
#: 2026-01-01T00:00:00Z.
EPOCH_MS = 1_767_225_600_000
#: Six vibration sensors below each node.
PLACEMENTS = tuple(
    DevicePlacement(f"m{motor:02d}-vib", "vibration_velocity_iso", NODES[(motor - 1) // 6])
    for motor in range(1, 13)
)
#: The settings of the detection test of each class.
WINDOW = 30
REORDER_RATE = 0.1
LATENCY_QUANTILE = 0.9
LATENCY_LIMIT_S = 0.150
GAP_LIMIT_S = 1.5 * QUARTER
BIRTHS_LIMIT = 2

SCHEDULE = """\
format: 1
faults: []
node_faults:
  - instance_id: F-NET-REORDER.0001
    edge_node_id: line-01
    mode_id: out_of_order_delivery
    onset_s: 7200
    clear_s: 18000
    params: { reorder_p: 0.4, max_displacement: 2 }
  - instance_id: F-NET-LATENCY.0001
    edge_node_id: line-01
    mode_id: uplink_latency_inflation
    onset_s: 21600
    clear_s: 32400
    params: { median_multiplier: 4.0, sigma_log_delta: 0.3 }
  - instance_id: F-DEV-CLOCKDRIFT.0001
    edge_node_id: line-01
    mode_id: clock_step
    onset_s: 43200
    clear_s: 46800
    params: { jump_s: 45 }
  - instance_id: F-DEV-DROP.0001
    edge_node_id: line-02
    mode_id: link_flap
    onset_s: 21600
    clear_s: 43200
    params: { mean_up_s: 3600, mean_down_s: 1800 }
  - instance_id: F-DEV-CRASHLOOP.0001
    edge_node_id: line-02
    mode_id: watchdog_reset
    onset_s: 57600
    clear_s: 64800
    params: { crash_period_s: 600, boot_time_s: 45, jitter_s: 30 }
"""


#: The chart window that keeps one blocked step of a node from an alarm: one
#: more than the six messages a node sends in a step.
DELTA_WINDOW = 7


@pytest.fixture(scope="module")
def catalog() -> SensorCatalog:
    return load_sensor_catalog(REPO_ROOT / "catalog" / "sensors")


@pytest.fixture(scope="module")
def schedule(catalog, tmp_path_factory) -> SensorFaultSchedule:
    path = tmp_path_factory.mktemp("schedule") / "every_node_class.yaml"
    path.write_text(SCHEDULE, encoding="utf-8")
    return load_fault_schedule(path, catalog, edge_nodes=NODES)


def _day(
    catalog: SensorCatalog, schedule: SensorFaultSchedule, seed: int = SEED
) -> tuple[ScheduledFleet, list[CarriedMessage]]:
    """A day of the fleet, a sample each quarter hour, and its arrivals in order of arrival.

    A message the reorder path holds is released at the end of its step.
    """
    run = SimClock(tick_hz=1_000)
    fleet = scheduled_fleet(
        catalog,
        GROUP,
        PLACEMENTS,
        lambda stream: generator_for(stream, base_seed=seed),
        clock=run,
        schedule=schedule,
        until_s=DAY,
        resync_interval_s=HOUR,
        epoch_ms=EPOCH_MS,
    )

    def advance(at_s: float) -> None:
        instant = SimInstant(int(at_s * 1_000))
        if instant > run.now():
            run.advance_to(instant)

    heard = list(fleet.start())
    for step in range(1, 97):
        at_s = step * QUARTER
        while (change_s := fleet.next_change_s) is not None and change_s <= at_s:
            advance(change_s)
            heard.extend(fleet.change())
        advance(at_s)
        for taken in fleet.sample(SampleContext(at_s=at_s, state="running", environment=18.0)):
            heard.extend(taken.carried)
        heard.extend(fleet.flush())
    return fleet, sorted(heard, key=lambda carried: carried.arrived_s)


@pytest.fixture(scope="module")
def clean_day(catalog) -> list[CarriedMessage]:
    _, heard = _day(catalog, SensorFaultSchedule())
    return heard


@pytest.fixture(scope="module")
def day(catalog, schedule) -> tuple[ScheduledFleet, list[CarriedMessage]]:
    return _day(catalog, schedule)


def _node_of(carried: CarriedMessage) -> str:
    return carried.message.topic.split("/")[3]


@pytest.fixture(scope="module")
def limits(clean_day) -> dict[str, tuple[float, float]]:
    return _fitted(clean_day)


def _fitted(clean_day: list[CarriedMessage]) -> dict[str, tuple[float, float]]:
    """The limits an individuals chart sets from the deltas of a clean day of each node."""
    fitted = {}
    for edge_node_id in NODES:
        deltas = [
            carried.arrived_s - (carried.message.payload.timestamp - EPOCH_MS) / 1_000
            for carried in clean_day
            if _node_of(carried) == edge_node_id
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
        fitted[edge_node_id] = (fit.lcl[0], fit.ucl[0])
    return fitted


def _listener(limits: dict[str, tuple[float, float]], delta_window: int = 1) -> NodeListener:
    """The six monitors of each node, with the chart limits fitted for that node."""
    return NodeListener(
        {
            edge_node_id: ListenerLimits(
                reorder_window=WINDOW,
                reorder_rate=REORDER_RATE,
                latency_window=WINDOW,
                latency_quantile=LATENCY_QUANTILE,
                latency_limit_s=LATENCY_LIMIT_S,
                delta_lower_s=lower_s,
                delta_upper_s=upper_s,
                gap_limit_s=GAP_LIMIT_S,
                births_limit=BIRTHS_LIMIT,
                delta_window=delta_window,
            )
            for edge_node_id, (lower_s, upper_s) in limits.items()
        },
        epoch_ms=EPOCH_MS,
    )


def _hear(
    heard: list[CarriedMessage], limits: dict[str, tuple[float, float]], delta_window: int = 1
) -> NodeListener:
    """A listener that has heard the arrivals of a day, in order of time.

    It hears each arrival as it comes and looks for a silent node once a
    quarter hour.
    """
    listener = _listener(limits, delta_window)
    events: list[tuple[float, int, CarriedMessage | None]] = [
        (carried.arrived_s, 0, carried) for carried in heard
    ]
    events.extend((step * QUARTER, 1, None) for step in range(1, 97))
    for at_s, _, carried in sorted(events, key=lambda event: event[:2]):
        if carried is None:
            listener.check(at_s)
        else:
            listener.observe(at_s, carried.message)
    return listener


def _listen(
    heard: list[CarriedMessage], limits: dict[str, tuple[float, float]], delta_window: int = 1
) -> list[DetectedFault]:
    """The detections of a day as scoring reads them, from the record of each."""
    found = []
    for detection in _hear(heard, limits, delta_window).detections:
        record = detection.record()
        found.append(
            DetectedFault(
                event_id=f"{record['detector_id']}-{detection.sequence:04d}",
                detector_id=record["detector_id"],
                device_id=record["device_id"],
                mode_id_guess=record["mode_id_guess"],
                detect_sim_ts=record["detect_sim_ts"],
            )
        )
    return found


def _injected(run_dir: Path) -> list[InjectedFault]:
    """The faults of a run directory as scoring reads them."""
    return [
        InjectedFault(
            instance_id=record["instance_id"],
            fault_id=record["fault_id"],
            device_id=record["device_id"],
            mode_id=record["mode_id"],
            inject_sim_ts=record["inject_sim_ts"],
            detectable_from_sim_ts=record["detectable_from_sim_ts"],
            clear_sim_ts=record["clear_sim_ts"],
        )
        for record in read_fault_ground_truth(run_dir)
    ]


def _accountant() -> MttdAccountant:
    # Leakage is fatal: an alarm inside the window of a fault and before the
    # instant the fleet gives for it raises. The chart reads an offset, so
    # its one guess stands for each clock mode.
    return MttdAccountant(
        config=MttdConfig(grace_s=QUARTER, leakage_is_fatal=True),
        compatible_modes={CLOCK_DRIFT_MODE_ID: [CLOCK_STEP_MODE_ID, SNTP_UNREACHABLE_MODE_ID]},
    )


@pytest.fixture(scope="module")
def run_dir(catalog, schedule, day, tmp_path_factory) -> Path:
    fleet, _ = day
    path = tmp_path_factory.mktemp("run")
    write_fault_run_files(path, schedule, catalog, node_detectable_from=fleet.detectable_from())
    return path


def _counts(detections: list[DetectedFault]) -> dict[tuple[str, str], int]:
    return dict(sorted(Counter((one.detector_id, one.device_id) for one in detections).items()))


def test_the_answer_key_of_the_run_holds_the_instant_the_fleet_kept_for_each_fault(day, run_dir):
    fleet, heard = day

    injected = _injected(run_dir)

    assert len(heard) == 1242
    assert [
        (one.instance_id, one.device_id, one.inject_sim_ts, round(one.detectable_from_sim_ts, 3))
        for one in injected
    ] == [
        ("F-NET-REORDER.0001", "line-01", 7200.0, 7200.016),
        ("F-DEV-DROP.0001", "line-02", 21600.0, 21600.0),
        ("F-NET-LATENCY.0001", "line-01", 21600.0, 21600.031),
        ("F-DEV-CLOCKDRIFT.0001", "line-01", 43200.0, 43200.017),
        ("F-DEV-CRASHLOOP.0001", "line-02", 57600.0, 57615.963),
    ]
    assert {
        one.instance_id: one.detectable_from_sim_ts for one in injected
    } == fleet.detectable_from()


def test_each_fault_is_detected_by_the_monitor_of_its_class_and_never_before_it_shows(
    day, limits, run_dir
):
    _, heard = day
    injected = _injected(run_dir)
    detections = _listen(heard, limits)
    by_event = {one.event_id: one for one in detections}

    # A match before the instant the fleet gives raises here.
    outcomes = _accountant().match(injected, detections)

    found = {
        outcome.injected_fault_id: (
            by_event[outcome.detected_event_id].detector_id,
            round(outcome.latency_s, 3),
        )
        for outcome in outcomes
        if outcome.match_kind == "true_positive"
        and outcome.detected_event_id is not None
        and outcome.latency_s is not None
    }
    assert found == {
        # Two steps of held messages take the share out of order past one in ten.
        "F-NET-REORDER.0001": ("reorder_rate_monitor.seq", 1800.01),
        # The first slowed step takes the last thirty arrivals past the objective.
        "F-NET-LATENCY.0001": ("latency_percentile_monitor.p90", 0.423),
        # The check of the step after the loss finds a silence of two steps.
        "F-DEV-DROP.0001": ("message_gap_monitor", 900.0),
        # The first message stamped 45 s on is outside the limits of the chart.
        "F-DEV-CLOCKDRIFT.0001": ("timestamp_delta_chart", 0.0),
        # The third boot inside an hour.
        "F-DEV-CRASHLOOP.0001": ("births_per_hour_chart", 1231.072),
    }
    assert [outcome.match_kind for outcome in outcomes].count("miss") == 0


def test_every_class_of_the_day_is_detected_once(day, limits, run_dir):
    _, heard = day
    injected = _injected(run_dir)

    summaries = _accountant().summarize(injected, _listen(heard, limits))

    assert [
        (one.fault_class, one.n_injected, one.n_detected, one.censored_n) for one in summaries
    ] == [
        ("F-DEV-CLOCKDRIFT", 1, 1, 0),
        ("F-DEV-CRASHLOOP", 1, 1, 0),
        ("F-DEV-DROP", 1, 1, 0),
        ("F-NET-LATENCY", 1, 1, 0),
        ("F-NET-REORDER", 1, 1, 0),
    ]


def test_scored_together_thirteen_of_the_eighteen_alarms_are_false_positives(
    day, clean_day, limits, run_dir
):
    fleet, heard = day
    injected = _injected(run_dir)
    detections = _listen(heard, limits)

    outcomes = _accountant().match(injected, detections)

    assert _counts(detections) == {
        ("births_per_hour_chart", "line-02"): 1,
        ("latency_percentile_monitor.p90", "line-01"): 1,
        ("latency_percentile_monitor.p90", "line-02"): 1,
        ("message_gap_monitor", "line-02"): 2,
        ("reorder_rate_monitor.seq", "line-01"): 1,
        ("timestamp_delta_chart", "line-01"): 10,
        ("timestamp_delta_chart", "line-02"): 2,
    }
    kinds = [outcome.match_kind for outcome in outcomes]
    assert (kinds.count("true_positive"), kinds.count("false_positive")) == (5, 13)
    unmatched = {
        outcome.detected_event_id for outcome in outcomes if outcome.match_kind == "false_positive"
    }
    false = [
        (one.detector_id, one.device_id, round(one.detect_sim_ts, 3))
        for one in detections
        if one.event_id in unmatched
    ]
    # Eight are the chart of the first node while its uplink is slow and
    # its clock is right. A delta is the latency of the path less the
    # offset of the clock, and the chart reads the one as the other.
    slow = [at_s for name, node, at_s in false if 6 * HOUR <= at_s < 9 * HOUR and node == "line-01"]
    assert slow == [
        21600.455,
        22500.255,
        23400.206,
        24300.95,
        26100.158,
        27000.292,
        30600.161,
        31500.222,
    ]
    assert all(name == "timestamp_delta_chart" for name, node, at_s in false if at_s in slow)
    # One is the second window of the flapping link. The accountant gives a
    # fault one alarm, and the alarm of the first window took it.
    windows = fleet.node("line-02").driver.ground_truth()[1]["windows"]
    assert [round(down_s, 1) for down_s, _ in windows] == [21600.0, 38178.7]
    assert ("message_gap_monitor", "line-02", 39600.0) in false
    assert windows[1][0] < 39600.0 < windows[1][1]
    # Four are the four alarms of the clean day, at the instants it raises
    # them. No fault of the day moves the draw of a message it does not act
    # on, so a message no fault acted on arrives when it does on the clean
    # day.
    rest = [
        one
        for one in false
        if one[2] not in slow and one != ("message_gap_monitor", "line-02", 39600.0)
    ]
    assert rest == [
        (one.detector_id, one.device_id, round(one.detect_sim_ts, 3))
        for one in _listen(clean_day, limits)
    ]
    assert len(rest) == 4
    assert not [one for one in detections if one.detector_id == "timestamp_order_invariant"]


def test_a_clean_day_raises_four_alarms_under_limits_fitted_on_it(clean_day, limits):
    detections = _listen(clean_day, limits)

    # The limits of each chart are three standard deviations of the deltas
    # of this day, and three arrivals of 1,166 are outside them.
    assert {
        edge_node_id: (round(lower_s, 4), round(upper_s, 4))
        for edge_node_id, (lower_s, upper_s) in limits.items()
    } == {"line-01": (-0.0796, 0.0939), "line-02": (-0.0276, 0.1017)}
    assert len(clean_day) == 1166
    assert [
        (one.detector_id, one.device_id, round(one.detect_sim_ts, 3)) for one in detections
    ] == [
        ("timestamp_delta_chart", "line-02", 54900.105),
        ("timestamp_delta_chart", "line-01", 58500.113),
        ("timestamp_delta_chart", "line-02", 64800.155),
        ("latency_percentile_monitor.p90", "line-02", 64800.155),
    ]
    outcomes = _accountant().match([], detections)
    assert [outcome.match_kind for outcome in outcomes] == ["false_positive"] * 4


def test_the_evidence_of_an_alarm_is_the_stretch_its_monitor_judged(day, limits, run_dir):
    fleet, heard = day
    listener = _hear(heard, limits)
    outcomes = _accountant().match(_injected(run_dir), _listen(heard, limits))
    matched = {
        outcome.injected_fault_id: listener.detections[
            int(str(outcome.detected_event_id).rsplit("-", 1)[1])
        ]
        for outcome in outcomes
        if outcome.match_kind == "true_positive"
    }

    evidence = {
        instance_id: (round(found.since_s, 3), round(found.at_s, 3))
        for instance_id, found in matched.items()
    }
    assert evidence == {
        "F-NET-REORDER.0001": (4500.023, 9000.026),
        "F-NET-LATENCY.0001": (17100.029, 21600.455),
        "F-DEV-DROP.0001": (20700.025, 22500.0),
        "F-DEV-CLOCKDRIFT.0001": (43200.017, 43200.017),
        "F-DEV-CRASHLOOP.0001": (57660.974, 58847.035),
    }
    # A window of 30 arrivals is five steps of six sensors, so the two
    # window monitors rest on 4,500 s of arrivals, and that stretch starts
    # before the fault shows. The gap alarm rests on the silence, from the
    # last message before the loss. The chart judges one point, and the
    # births chart counts from the first birth after the first crash.
    shown = fleet.detectable_from()
    assert {
        instance_id: found.since_s < cast(float, shown[instance_id])
        for instance_id, found in matched.items()
    } == {
        "F-NET-REORDER.0001": True,
        "F-NET-LATENCY.0001": True,
        "F-DEV-DROP.0001": True,
        "F-DEV-CLOCKDRIFT.0001": False,
        "F-DEV-CRASHLOOP.0001": False,
    }


def test_no_detection_record_of_the_day_holds_the_answer_key(day, limits, schedule):
    _, heard = day
    labels = schedule_labels(schedule)

    records = [found.record() for found in _hear(heard, limits).detections]

    assert len(records) == 18
    assert len(labels) == 10
    assert all(label_leaks(record, labels=labels) == () for record in records)
    assert json.loads(json.dumps(records)) == records
    # The record names the edge node as its device and no channel, as the
    # answer-key record of a node fault does.
    assert {record["device_id"] for record in records} == set(NODES)
    assert {record["channel_id"] for record in records} == {None}


def test_with_repeats_marked_the_false_positives_left_are_alarms_on_no_fault(day, limits, run_dir):
    _, heard = day
    injected = _injected(run_dir)
    detections = _listen(heard, limits)
    config = MttdConfig(grace_s=QUARTER, leakage_is_fatal=True, repeat_is_false_positive=False)
    accountant = MttdAccountant(
        config=config,
        compatible_modes={CLOCK_DRIFT_MODE_ID: [CLOCK_STEP_MODE_ID, SNTP_UNREACHABLE_MODE_ID]},
    )

    outcomes = accountant.match(injected, detections)

    kinds = [outcome.match_kind for outcome in outcomes]
    by_event = {one.event_id: one for one in detections}
    repeats = sorted(
        (
            by_event[outcome.detected_event_id or ""].detector_id,
            by_event[outcome.detected_event_id or ""].device_id,
            outcome.injected_fault_id,
            round(by_event[outcome.detected_event_id or ""].detect_sim_ts, 3),
        )
        for outcome in outcomes
        if outcome.match_kind == "repeat"
    )
    # One of the thirteen is a second alarm on a fault that is found: the
    # second window of the flapping link. The twelve that are left fit no
    # fault of the day: eight read a slow uplink as a clock that is off, and
    # four are the alarms of the clean day.
    assert repeats == [("message_gap_monitor", "line-02", "F-DEV-DROP.0001", 39600.0)]
    assert (kinds.count("true_positive"), kinds.count("false_positive")) == (5, 12)


def test_the_day_scored_for_precision_recall_and_false_alarms(day, clean_day, limits, run_dir):
    _, heard = day
    operating_hours = dict.fromkeys(NODES, DAY / HOUR)
    classes = {mode.mode_id: mode.fault_id for mode in NODE_FAULT_MODES}

    def score(injected, detections):
        return _accountant().score(
            injected, detections, operating_hours=operating_hours, guess_classes=classes
        )

    report = score(_injected(run_dir), _listen(heard, limits))
    clean = score([], _listen(clean_day, limits))

    def row(one):
        return (one.n_faults, one.true_positives, one.false_positives, one.false_negatives)

    # Every fault is found, and 13 of the 18 alarms are false. The chart of
    # the node clocks raises eleven of the thirteen.
    overall = report.overall
    assert (report.operating_hours, report.excluded) == (48.0, ())
    assert (row(overall), overall.leakage) == ((5, 5, 13, 0), 0)
    assert (overall.precision, overall.recall) == (5 / 18, 1.0)
    assert overall.f1 == pytest.approx(10 / 23)
    assert overall.false_alarms_per_1000_h == pytest.approx(270.8, abs=0.05)
    assert {str(one.fault_class): row(one) for one in report.by_class} == {
        "F-DEV-CLOCKDRIFT": (1, 1, 11, 0),
        "F-DEV-CRASHLOOP": (1, 1, 0, 0),
        "F-DEV-DROP": (1, 1, 1, 0),
        "F-NET-LATENCY": (1, 1, 1, 0),
        "F-NET-REORDER": (1, 1, 0, 0),
    }
    # The clean day has no fault to find, so it has a rate and no recall.
    assert (clean.overall.recall, clean.overall.false_positives) == (None, 4)
    assert clean.overall.false_alarms_per_1000_h == pytest.approx(83.3, abs=0.05)
    assert {str(one.fault_class): one.false_positives for one in clean.by_class} == {
        "F-DEV-CLOCKDRIFT": 3,
        "F-NET-LATENCY": 1,
    }


# The chart over a window of seven arrivals, one more than a step of a node.


def _chart_alarms(
    heard: list[CarriedMessage], limits: dict[str, tuple[float, float]], delta_window: int
) -> list[tuple[str, float]]:
    return [
        (one.device_id, round(one.detect_sim_ts, 3))
        for one in _listen(heard, limits, delta_window)
        if one.detector_id == "timestamp_delta_chart"
    ]


def test_a_window_longer_than_a_step_takes_the_false_alarms_from_thirteen_to_three(
    day, clean_day, limits, run_dir
):
    _, heard = day
    operating_hours = dict.fromkeys(NODES, DAY / HOUR)
    classes = {mode.mode_id: mode.fault_id for mode in NODE_FAULT_MODES}

    def score(injected, detections):
        return _accountant().score(
            injected, detections, operating_hours=operating_hours, guess_classes=classes
        )

    report = score(_injected(run_dir), _listen(heard, limits, DELTA_WINDOW))
    clean = score([], _listen(clean_day, limits, DELTA_WINDOW))

    overall = report.overall
    assert (overall.true_positives, overall.false_positives, overall.false_negatives) == (5, 3, 0)
    assert overall.precision == 5 / 8
    assert overall.f1 == pytest.approx(10 / 13)
    assert overall.false_alarms_per_1000_h == pytest.approx(62.5)
    # The clock step is found at the same message, and one alarm of the
    # chart is false. The other two are of other detectors.
    assert _chart_alarms(heard, limits, DELTA_WINDOW)[-1] == ("line-01", 43200.017)
    assert {str(one.fault_class): one.false_positives for one in report.by_class} == {
        "F-DEV-CLOCKDRIFT": 1,
        "F-DEV-CRASHLOOP": 0,
        "F-DEV-DROP": 1,
        "F-NET-LATENCY": 1,
        "F-NET-REORDER": 0,
    }
    assert (clean.overall.false_positives, clean.overall.precision) == (1, 0.0)
    assert _chart_alarms(clean_day, limits, DELTA_WINDOW) == []


def test_the_windows_sized_for_a_step_leave_two_false_alarms_and_find_every_fault(
    day, clean_day, limits, run_dir
):
    _, heard = day
    base = _listener(limits)
    sized = {node: base.limits(node).for_step(6) for node in NODES}
    injected = _injected(run_dir)

    def listen(arrivals):
        listener = NodeListener(sized, epoch_ms=EPOCH_MS)
        for carried in arrivals:
            listener.check(carried.arrived_s)
            listener.observe(carried.arrived_s, carried.message)
        return [
            DetectedFault(
                event_id=f"alarm-{one.sequence:04d}",
                detector_id=one.detector_id,
                device_id=one.edge_node_id,
                mode_id_guess=one.mode_id_guess,
                detect_sim_ts=one.at_s,
            )
            for one in listener.detections
        ]

    kinds = Counter(one.match_kind for one in _accountant().match(injected, listen(heard)))

    assert kinds == {"true_positive": 5, "false_positive": 2}
    assert listen(clean_day) == []


def test_over_ten_seeds_the_window_leaves_a_quarter_of_the_chart_alarms(catalog, schedule):
    counts = {1: [0, 0], DELTA_WINDOW: [0, 0]}
    found = {1: 0, DELTA_WINDOW: 0}
    for seed in range(SEED, SEED + 10):
        _, clean = _day(catalog, SensorFaultSchedule(), seed)
        _, faulted = _day(catalog, schedule, seed)
        fitted = _fitted(clean)
        for window, (on_faults, on_clean) in counts.items():
            alarms = _chart_alarms(faulted, fitted, window)
            counts[window] = [
                on_faults + len(alarms),
                on_clean + len(_chart_alarms(clean, fitted, window)),
            ]
            # An alarm at the message of the clock step, before the next step.
            found[window] += any(
                node == "line-01" and 43200 <= at_s < 43200 + QUARTER for node, at_s in alarms
            )

    assert counts == {1: [122, 48], DELTA_WINDOW: [31, 0]}
    assert found == {1: 9, DELTA_WINDOW: 10}


@pytest.mark.parametrize(
    ("jump_s", "one_arrival", "windowed"), [(45, 43200, 43200), (-45, 43200, 44100)]
)
def test_the_window_finds_a_fast_clock_as_soon_and_a_slow_one_a_step_later(
    catalog, limits, tmp_path, jump_s, one_arrival, windowed
):
    path = tmp_path / "clock_step.yaml"
    path.write_text(
        "format: 1\nfaults: []\nnode_faults:\n"
        "  - instance_id: F-DEV-CLOCKDRIFT.0001\n"
        "    edge_node_id: line-01\n    mode_id: clock_step\n"
        "    onset_s: 43200\n    clear_s: 46800\n"
        f"    params: {{ jump_s: {jump_s} }}\n",
        encoding="utf-8",
    )
    _, heard = _day(catalog, load_fault_schedule(path, catalog, edge_nodes=NODES))

    first = {
        window: next(
            int(at_s)
            for node, at_s in _chart_alarms(heard, limits, window)
            if node == "line-01" and at_s >= 43200
        )
        for window in (1, DELTA_WINDOW)
    }

    assert first == {1: one_arrival, DELTA_WINDOW: windowed}


# The latency window that lets one whole step of a node be late.


@pytest.mark.parametrize(
    ("median_multiplier", "sigma_log_delta", "found", "mean_s"),
    [
        (4.0, 0.3, {30: 10, 60: 10}, {30: 720, 60: 1890}),
        (2.0, 0.0, {30: 4, 60: 2}, {30: 11250, 60: 17100}),
    ],
)
def test_a_longer_latency_window_finds_a_slow_uplink_later_and_a_mild_one_less_often(
    catalog, tmp_path, median_multiplier, sigma_log_delta, found, mean_s
):
    """Ten seeds of one node whose uplink is slow from hour 12 to hour 18."""
    path = tmp_path / "slow_uplink.yaml"
    path.write_text(
        "format: 1\nfaults: []\nnode_faults:\n"
        "  - instance_id: F-NET-LATENCY.0001\n"
        "    edge_node_id: line-01\n    mode_id: uplink_latency_inflation\n"
        "    onset_s: 43200\n    clear_s: 64800\n"
        f"    params: {{ median_multiplier: {median_multiplier}, "
        f"sigma_log_delta: {sigma_log_delta} }}\n",
        encoding="utf-8",
    )
    slow = load_fault_schedule(path, catalog, edge_nodes=NODES)
    waits: dict[int, list[float]] = {30: [], 60: []}
    for seed in range(SEED, SEED + 10):
        _, heard = _day(catalog, slow, seed)
        for window, times in waits.items():
            monitor = LatencyMonitor(
                window=window, quantile=LATENCY_QUANTILE, limit_s=LATENCY_LIMIT_S, epoch_ms=EPOCH_MS
            )
            alarms = [
                seen.at_s
                for carried in heard
                if (seen := monitor.observe(carried.arrived_s, carried.message)) is not None
                and seen.alarm is not None
                and seen.edge_node_id == "line-01"
                and 43200 <= seen.at_s < 64800 + QUARTER
            ]
            times.extend(at_s - 43200 for at_s in alarms[:1])

    assert {window: len(times) for window, times in waits.items()} == found
    for window, times in waits.items():
        assert sum(times) / len(times) == pytest.approx(mean_s[window], abs=1.0)
