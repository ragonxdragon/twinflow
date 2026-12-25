"""A day of a fleet whose node faults come from one schedule file.

docs/design/variability-and-faults.md C.2 has a labeled scenario list its
faults in a file, so its labels do not move. This file writes such a
schedule for two edge nodes: a slow uplink and a clock step on one, a link
that flaps on the other. It builds the path, the clock, and the connection
of each node from `SensorFaultSchedule.for_node`, runs the day, and reads
the arrivals with the monitors of the three fault classes.

Two things are held. The run from the file is the run from the same
instances written in code, message for message. And each monitor reports
the fault the file lists for its part of the node, with the one signature
two of them share: a slow uplink moves the timestamp-delta chart of a node
whose clock is right.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from twinflow.kernel import SimClock, SimInstant
from twinflow.rng import generator_for
from twinflow.sensors import (
    CLOCK_STEP_MODE_ID,
    CLOCKDRIFT_FAULT_ID,
    CRASHLOOP_FAULT_ID,
    DROP_FAULT_ID,
    LATENCY_FAULT_ID,
    LATENCY_MODE_ID,
    LINK_FLAP_MODE_ID,
    DeliveredMessage,
    DeviceClock,
    DevicePlacement,
    DroppingEdgeNode,
    LatencyCounts,
    LatencyMonitor,
    LatencyPath,
    SampleContext,
    ScheduledNodeFault,
    SensorCatalog,
    SensorFaultSchedule,
    TimestampDeltaCounts,
    TimestampDeltaMonitor,
    TimestampOrderMonitor,
    catalog_fleet,
    clock_trajectory,
    down_windows,
    fault_stream,
    label_leaks,
    load_fault_schedule,
    load_sensor_catalog,
    provision_skew_ppm,
    read_fault_ground_truth,
    schedule_labels,
    scheduled_fleet,
    write_fault_run_files,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
HOUR = 3600.0
QUARTER = 900.0
DAY = 24 * HOUR
SEED = 11
GROUP = "twinflow:dc-01:conveyance"
NODES = ("line-01", "line-02")
#: 2026-01-01T00:00:00Z.
EPOCH_MS = 1_767_225_600_000

SCHEDULE = """\
format: 1
faults: []
node_faults:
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
    onset_s: 57600
    clear_s: 64800
    params: { mean_up_s: 1800, mean_down_s: 600 }
"""

#: The same three instances, written in code.
IN_CODE = SensorFaultSchedule(
    node_faults=(
        ScheduledNodeFault(
            "F-NET-LATENCY.0001",
            "line-01",
            LATENCY_MODE_ID,
            LATENCY_FAULT_ID,
            6 * HOUR,
            9 * HOUR,
            (("median_multiplier", 4.0), ("sigma_log_delta", 0.3)),
        ),
        ScheduledNodeFault(
            "F-DEV-CLOCKDRIFT.0001",
            "line-01",
            CLOCK_STEP_MODE_ID,
            CLOCKDRIFT_FAULT_ID,
            12 * HOUR,
            13 * HOUR,
            (("jump_s", 45),),
        ),
        ScheduledNodeFault(
            "F-DEV-DROP.0001",
            "line-02",
            LINK_FLAP_MODE_ID,
            DROP_FAULT_ID,
            16 * HOUR,
            18 * HOUR,
            (("mean_down_s", 600), ("mean_up_s", 1800)),
        ),
    )
)

#: Six vibration sensors below each node.
PLACEMENTS = tuple(
    DevicePlacement(f"m{motor:02d}-vib", "vibration_velocity_iso", NODES[(motor - 1) // 6])
    for motor in range(1, 13)
)

#: The limits tests/test_clock_detection.py fits on a clean day of this node.
DELTA_LIMITS_S = (-0.0775, 0.0931)


def _streams(stream: str) -> Any:
    return generator_for(stream, base_seed=SEED)


@pytest.fixture(scope="module")
def catalog() -> SensorCatalog:
    return load_sensor_catalog(REPO_ROOT / "catalog" / "sensors")


@pytest.fixture(scope="module")
def from_file(catalog, tmp_path_factory) -> SensorFaultSchedule:
    path = tmp_path_factory.mktemp("schedule") / "two_nodes.yaml"
    path.write_text(SCHEDULE, encoding="utf-8")
    return load_fault_schedule(path, catalog, edge_nodes=NODES)


def _day(
    catalog: SensorCatalog, schedule: SensorFaultSchedule
) -> dict[str, tuple[DeliveredMessage, ...]]:
    """The day as a listener hears it: the deliveries of each node, in order of arrival.

    Six vibration sensors sit below each node. Both nodes read one run
    clock, each through a clock of its own.
    """
    run = SimClock(tick_hz=1_000)
    clocks = {
        edge_node_id: DeviceClock(
            run,
            clock_trajectory(
                until_s=DAY,
                skew_ppm=provision_skew_ppm(_streams, edge_node_id),
                resync_interval_s=HOUR,
                faults=schedule.for_node(edge_node_id, CLOCKDRIFT_FAULT_ID),
            ),
        )
        for edge_node_id in NODES
    }
    nodes = catalog_fleet(
        catalog, GROUP, PLACEMENTS, _streams, clock=clocks, epoch_ms=EPOCH_MS, schedule=schedule
    )
    drivers: dict[str, DroppingEdgeNode] = {}
    paths: dict[str, LatencyPath] = {}
    heard: dict[str, list[DeliveredMessage]] = {}
    for node in nodes:
        edge_node_id = node.ids.edge_node_id
        windows = [
            window
            for fault_id in (DROP_FAULT_ID, CRASHLOOP_FAULT_ID)
            for fault in schedule.for_node(edge_node_id, fault_id)
            for window in down_windows(fault, _streams, until_s=DAY)
        ]
        drivers[edge_node_id] = DroppingEdgeNode(node, windows)
        paths[edge_node_id] = LatencyPath(
            edge_node_id, _streams, faults=schedule.for_node(edge_node_id, LATENCY_FAULT_ID)
        )
        heard[edge_node_id] = []

    def carry(edge_node_id: str, at_s: float, messages, stream: str | None = None) -> None:
        heard[edge_node_id].extend(
            paths[edge_node_id].send(at_s, message, stream=stream) for message in messages
        )

    def advance(at_s: float) -> None:
        instant = SimInstant(int(at_s * 1_000))
        if instant > run.now():
            run.advance_to(instant)

    for edge_node_id in NODES:
        carry(edge_node_id, 0.0, drivers[edge_node_id].start())
    for step in range(1, 97):
        at_s = step * QUARTER
        while True:
            due = sorted(
                (change_s, edge_node_id)
                for edge_node_id in NODES
                if (change_s := drivers[edge_node_id].next_change_s) is not None
                and change_s <= at_s
            )
            if not due:
                break
            change_s, edge_node_id = due[0]
            advance(change_s)
            change = drivers[edge_node_id].change()
            # A will and a rebirth are messages the fault causes, and take
            # their latency from its stream. A message the node did not
            # send has its draw taken from the stream of the path.
            fault_id = change.instance_id.split(".")[0]
            carry(
                edge_node_id,
                change_s,
                change.messages,
                fault_stream(fault_id, change.instance_id, "latency"),
            )
        advance(at_s)
        for edge_node_id in NODES:
            taken = drivers[edge_node_id].sample(
                SampleContext(at_s=at_s, state="running", environment=18.0)
            )
            paths[edge_node_id].skip(taken.unsent)
            carry(edge_node_id, at_s, taken.messages)
    return {
        edge_node_id: tuple(sorted(deliveries, key=lambda delivery: delivery.arrived_s))
        for edge_node_id, deliveries in heard.items()
    }


@pytest.fixture(scope="module")
def day(catalog, from_file) -> dict[str, tuple[DeliveredMessage, ...]]:
    return _day(catalog, from_file)


@pytest.fixture(scope="module")
def clean_day(catalog) -> dict[str, tuple[DeliveredMessage, ...]]:
    return _day(catalog, SensorFaultSchedule())


def _watch(deliveries: tuple[DeliveredMessage, ...], edge_node_id: str):
    """The three monitors of a listener over the deliveries of one node."""
    latency = LatencyMonitor(window=30, quantile=0.9, limit_s=0.150, epoch_ms=EPOCH_MS)
    chart = TimestampDeltaMonitor(
        lower_s=DELTA_LIMITS_S[0], upper_s=DELTA_LIMITS_S[1], epoch_ms=EPOCH_MS
    )
    order = TimestampOrderMonitor()
    slow: list[float] = []
    off: list[tuple[float, float]] = []
    back: list[float] = []
    for delivery in deliveries:
        timed = latency.observe(delivery.arrived_s, delivery.message)
        if timed is not None and timed.alarm is not None:
            slow.append(round(timed.alarm.at_s, 3))
        charted = chart.observe(delivery.arrived_s, delivery.message)
        if charted is not None and charted.alarm is not None:
            off.append((round(charted.alarm.at_s, 3), round(charted.alarm.delta_s, 4)))
        ordered = order.observe(delivery.arrived_s, delivery.message)
        if ordered is not None:
            back.append(round(ordered.at_s, 3))
    return (
        latency.counts(GROUP, edge_node_id),
        chart.counts(GROUP, edge_node_id),
        slow,
        off,
        back,
    )


def test_the_schedule_of_the_file_is_the_schedule_written_in_code(from_file):
    assert from_file == IN_CODE
    assert from_file.digest() == IN_CODE.digest()


def test_a_run_from_the_file_is_the_run_from_the_instances_in_code(catalog, day):
    in_code = _day(catalog, IN_CODE)

    assert day == in_code
    assert {edge_node_id: len(deliveries) for edge_node_id, deliveries in day.items()} == {
        "line-01": 583,
        "line-02": 585,
    }


def test_each_monitor_of_the_first_node_reports_the_fault_listed_for_its_part(day, clean_day):
    slow_counts, off_counts, slow, off, back = _watch(day["line-01"], "line-01")
    clean_slow_counts, clean_off_counts, clean_slow, clean_off, _ = _watch(
        clean_day["line-01"], "line-01"
    )

    # The latency monitor alarms once, at the first message of the slow
    # uplink, and not on the clean day.
    assert (clean_slow_counts, clean_slow) == (LatencyCounts(583, 0, 0, False), [])
    assert (slow_counts, slow) == (LatencyCounts(583, 22, 1, False), [21600.455])
    # The limits of the chart were fitted on this clean day at three
    # standard deviations, and its slowest step is 3 ms outside them.
    assert (clean_off_counts, clean_off) == (
        TimestampDeltaCounts(583, 6, 1, False),
        [(58500.113, 0.0964)],
    )
    # The clock step is one alarm, at the message of its onset.
    assert (43200.017, -44.9827) in off
    assert back == []
    assert off_counts == TimestampDeltaCounts(583, 68, 10, False)


def test_a_slow_uplink_moves_the_timestamp_delta_chart_of_a_node_whose_clock_is_right(day):
    _, _, _, off, _ = _watch(day["line-01"], "line-01")

    # The delta of an arrival is the latency of the path less the offset of
    # the clock, so the chart cannot tell a slow uplink from a clock that
    # loses time. No clock fault acts from hour 6 to hour 9.
    during = [(at_s, delta_s) for at_s, delta_s in off if 6 * HOUR <= at_s < 9 * HOUR]
    assert during == [
        (21600.455, 0.4545),
        (22500.255, 0.2379),
        (23400.206, 0.1719),
        (24300.95, 0.8991),
        (26100.158, 0.1408),
        (27000.292, 0.2575),
        (30600.161, 0.1274),
        (31500.222, 0.1711),
    ]
    assert all(delta_s > DELTA_LIMITS_S[1] for _, delta_s in during)
    assert len(off) == len(during) + 2


def test_the_listener_of_the_second_node_hears_the_link_the_file_flaps(from_file, day, clean_day):
    (flap,) = from_file.for_node("line-02", DROP_FAULT_ID)
    (window,) = down_windows(flap, _streams, until_s=DAY)

    def kinds(deliveries: tuple[DeliveredMessage, ...]) -> dict[str, int]:
        names = [delivery.message.message_type.name for delivery in deliveries]
        return {name: names.count(name) for name in sorted(set(names))}

    assert (window.down_s, round(window.up_s, 3)) == (57600.0, 58405.053)
    assert kinds(clean_day["line-02"]) == {"DBIRTH": 6, "DDATA": 576, "NBIRTH": 1}
    # The will at the loss, a second set of births at the return, and the
    # six readings of the one step that fell inside the window not sent.
    assert kinds(day["line-02"]) == {"DBIRTH": 12, "DDATA": 570, "NBIRTH": 2, "NDEATH": 1}
    changes = [
        (round(delivery.sent_s, 3), delivery.message.message_type.name)
        for delivery in day["line-02"]
        if 57600.0 <= delivery.sent_s < 58500.0
    ]
    assert changes == [(57600.0, "NDEATH"), (58405.053, "NBIRTH"), *[(58405.053, "DBIRTH")] * 6]
    # The will is not judged by either monitor. The will and the births
    # take their latency from the stream of the fault, and a reading the
    # node did not send takes its draw all the same. Every other message of
    # the day arrives when it does on the clean day, and the alarms of the
    # two days are the same.
    slow_counts, off_counts, slow, off, _ = _watch(day["line-02"], "line-02")
    clean_slow_counts, clean_off_counts, clean_slow, clean_off, _ = _watch(
        clean_day["line-02"], "line-02"
    )
    assert (slow, off) == (clean_slow, clean_off)
    assert (slow_counts, slow) == (LatencyCounts(584, 5, 1, False), [64800.155])
    assert (off_counts, off) == (
        TimestampDeltaCounts(584, 15, 3, False),
        [(47700.093, 0.097), (54900.105, 0.1086), (64800.155, 0.1545)],
    )
    unsent = {(delivery.sent_s, delivery.message.topic) for delivery in clean_day["line-02"]} - {
        (delivery.sent_s, delivery.message.topic) for delivery in day["line-02"]
    }
    assert {sent_s for sent_s, _ in unsent} == {58500.0 - QUARTER}
    arrivals = {
        (delivery.sent_s, delivery.message.topic): delivery.arrived_s
        for delivery in clean_day["line-02"]
    }
    assert all(
        arrivals[(delivery.sent_s, delivery.message.topic)] == delivery.arrived_s
        for delivery in day["line-02"]
        if delivery.message.message_type.name == "DDATA"
    )


def test_limits_fitted_on_one_node_do_not_hold_a_clean_day_of_the_next(clean_day):
    slow_counts, off_counts, slow, off, back = _watch(clean_day["line-02"], "line-02")

    # No fault acts on this day. The limits of the chart and the objective
    # of the latency monitor are the ones the first node's tests use, and
    # the clock and the uplink of the second node are its own: its clock
    # loses 4.919 parts per million, where the first gains 18.864.
    assert round(provision_skew_ppm(_streams, "line-02"), 3) == -4.919
    assert (off_counts, off) == (
        TimestampDeltaCounts(583, 15, 3, False),
        [(47700.093, 0.097), (54900.105, 0.1086), (64800.155, 0.1545)],
    )
    # The second message of one step takes 154.5 ms and holds back the four
    # behind it, and the five together take the last thirty arrivals past
    # nine in ten within 150 ms.
    assert (slow_counts, slow) == (LatencyCounts(583, 5, 1, False), [64800.155])
    assert back == []


def _shown(
    schedule: SensorFaultSchedule,
    day: dict[str, tuple[DeliveredMessage, ...]],
    clean_day: dict[str, tuple[DeliveredMessage, ...]],
) -> dict[str, float | None]:
    """The first instant the day shows each fault of the file at.

    The slow uplink shows at the arrival of the first message that took
    another time than on the clean day, the clock step at the arrival of
    the first message stamped differently, and the link at its first loss.
    """

    def by_send(deliveries: tuple[DeliveredMessage, ...]) -> list[DeliveredMessage]:
        return sorted(deliveries, key=lambda delivery: delivery.position)

    pairs = list(zip(by_send(day["line-01"]), by_send(clean_day["line-01"]), strict=True))
    slow = min(
        mine.arrived_s
        for mine, theirs in pairs
        if mine.arrived_s - mine.sent_s != theirs.arrived_s - theirs.sent_s
    )
    stepped = min(
        mine.arrived_s
        for mine, theirs in pairs
        if mine.message.payload.timestamp != theirs.message.payload.timestamp
    )
    (flap,) = schedule.for_node("line-02", DROP_FAULT_ID)
    lost = down_windows(flap, _streams, until_s=DAY)[0].down_s
    return {
        "F-NET-LATENCY.0001": slow,
        "F-DEV-CLOCKDRIFT.0001": stepped,
        "F-DEV-DROP.0001": lost,
    }


def test_the_run_directory_holds_the_schedule_and_the_key_of_its_three_faults(
    catalog, from_file, day, clean_day, tmp_path
):
    shown = _shown(from_file, day, clean_day)

    files = write_fault_run_files(tmp_path, from_file, catalog, node_detectable_from=shown)
    records = read_fault_ground_truth(tmp_path)

    assert files.faults == 3
    assert files.schedule_sha256 == IN_CODE.digest()
    assert [
        (
            record["instance_id"],
            record["device_id"],
            record["inject_sim_ts"],
            round(record["detectable_from_sim_ts"], 3),
            record["clear_sim_ts"],
        )
        for record in records
    ] == [
        ("F-NET-LATENCY.0001", "line-01", 21600.0, 21600.031, 32400.0),
        ("F-DEV-CLOCKDRIFT.0001", "line-01", 43200.0, 43200.017, 46800.0),
        ("F-DEV-DROP.0001", "line-02", 57600.0, 57600.0, 64800.0),
    ]
    assert records[0] == {
        "fault_id": "F-NET-LATENCY",
        "instance_id": "F-NET-LATENCY.0001",
        "device_id": "line-01",
        "channel_id": None,
        "mode_id": "uplink_latency_inflation",
        "catalog_id": "F-NET-LATENCY",
        "params": {"median_multiplier": 4.0, "sigma_log_delta": 0.3},
        "inject_sim_ts": 21600.0,
        "detectable_from_sim_ts": shown["F-NET-LATENCY.0001"],
        "clear_sim_ts": 32400.0,
        "schedule_source": "explicit",
    }
    # The key names every fault a listener of the day could be scored on,
    # and no message of the day carries a label of it.
    labels = schedule_labels(from_file)
    assert len(labels) == 6
    assert not any(
        label_leaks(delivery.message, labels=labels)
        for deliveries in day.values()
        for delivery in deliveries
    )


def test_a_fleet_built_in_one_call_hears_the_day_the_parts_wired_by_hand_hear(
    catalog, from_file, day, clean_day
):
    run = SimClock(tick_hz=1_000)
    fleet = scheduled_fleet(
        catalog,
        GROUP,
        PLACEMENTS,
        _streams,
        clock=run,
        schedule=from_file,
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

    for edge_node_id in NODES:
        assert [
            (carried.position, carried.sent_s, carried.arrived_s, carried.message)
            for carried in heard
            if carried.message.topic.split("/")[3] == edge_node_id
        ] == [
            (delivery.position, delivery.sent_s, delivery.arrived_s, delivery.message)
            for delivery in day[edge_node_id]
        ]
    # The instants `_shown` reads off a second, clean day are the ones the
    # fleet keeps as it runs the first.
    assert fleet.detectable_from() == _shown(from_file, day, clean_day)
