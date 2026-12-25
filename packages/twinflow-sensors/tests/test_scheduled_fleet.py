"""A fleet built from a schedule in one call, and the instant a run shows each node fault at.

`scheduled_fleet` builds the clock, the connection driver, and the two paths
of every edge node from the node faults of a schedule. This file runs a day
of two small nodes with a fault on every part of the first, and holds three
things: the parts are the ones the schedule lists, the instant the fleet
gives for each fault is the one the answer key of its part gives, and a
fault the run never shows has none.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from twinflow.kernel import SimClock, SimInstant
from twinflow.rng import generator_for
from twinflow.sensors import (
    CLOCK_DRIFT_MODE_ID,
    CLOCK_STEP_MODE_ID,
    CLOCKDRIFT_FAULT_ID,
    CRASHLOOP_FAULT_ID,
    DROP_FAULT_ID,
    LATENCY_FAULT_ID,
    LATENCY_MODE_ID,
    LINK_FLAP_MODE_ID,
    REORDER_FAULT_ID,
    REORDER_MODE_ID,
    WATCHDOG_RESET_MODE_ID,
    CarriedMessage,
    CatalogDeviceError,
    ConnectionFaultError,
    DevicePlacement,
    Disposition,
    ResetReason,
    SampleContext,
    ScheduledFleet,
    ScheduledFleetError,
    ScheduledNodeFault,
    SensorCatalog,
    SensorFaultSchedule,
    label_leaks,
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
#: 2026-01-01T00:00:00Z.
EPOCH_MS = 1_767_225_600_000
#: Three vibration sensors below each of two nodes.
PLACEMENTS = tuple(
    DevicePlacement(f"m{motor:02d}-vib", "vibration_velocity_iso", f"line-0{1 + (motor - 1) // 3}")
    for motor in range(1, 7)
)
#: The skew each clock is given, so a fault can be written against it.
SKEWS = {"line-01": 20.0, "line-02": -5.0}


def _streams(stream: str) -> Any:
    return generator_for(stream, base_seed=SEED)


def _fault(
    instance_id: str,
    edge_node_id: str,
    mode_id: str,
    onset_s: float,
    clear_s: float | None,
    **params: Any,
) -> ScheduledNodeFault:
    return ScheduledNodeFault(
        instance_id,
        edge_node_id,
        mode_id,
        instance_id.split(".")[0],
        onset_s,
        clear_s,
        tuple(sorted(params.items())),
    )


REORDER = _fault(
    "F-NET-REORDER.0001",
    "line-01",
    REORDER_MODE_ID,
    2 * HOUR,
    4 * HOUR,
    reorder_p=0.4,
    max_displacement=2,
)
SLOW = _fault(
    "F-NET-LATENCY.0001",
    "line-01",
    LATENCY_MODE_ID,
    6 * HOUR,
    8 * HOUR,
    median_multiplier=4.0,
    sigma_log_delta=0.3,
)
CRASHES = _fault(
    "F-DEV-CRASHLOOP.0001",
    "line-01",
    WATCHDOG_RESET_MODE_ID,
    10 * HOUR,
    12 * HOUR,
    crash_period_s=1200,
    boot_time_s=45,
    jitter_s=10,
)
FAST = _fault(
    "F-DEV-CLOCKDRIFT.0001", "line-01", CLOCK_DRIFT_MODE_ID, 14 * HOUR, 16 * HOUR, skew_ppm=400
)
FLAP = _fault(
    "F-DEV-DROP.0001",
    "line-02",
    LINK_FLAP_MODE_ID,
    10 * HOUR,
    12 * HOUR,
    mean_up_s=1800,
    mean_down_s=600,
)
#: A clock fault whose skew is the skew the clock has anyway.
SAME_SKEW = _fault(
    "F-DEV-CLOCKDRIFT.0002",
    "line-02",
    CLOCK_DRIFT_MODE_ID,
    14 * HOUR,
    16 * HOUR,
    skew_ppm=SKEWS["line-02"],
)
#: A reorder fault that is over before the node next sends.
NO_SEND = _fault(
    "F-NET-REORDER.0002",
    "line-02",
    REORDER_MODE_ID,
    100.0,
    200.0,
    reorder_p=1.0,
    max_displacement=1,
)
EVERY_PART = SensorFaultSchedule(
    node_faults=(REORDER, SLOW, CRASHES, FAST, FLAP, SAME_SKEW, NO_SEND)
)


@pytest.fixture(scope="module")
def catalog() -> SensorCatalog:
    return load_sensor_catalog(REPO_ROOT / "catalog" / "sensors")


def _fleet(catalog: SensorCatalog, schedule: SensorFaultSchedule, run: SimClock, **given: Any):
    given.setdefault("skew_ppm", SKEWS)
    given.setdefault("resync_interval_s", HOUR)
    return scheduled_fleet(
        catalog,
        GROUP,
        PLACEMENTS,
        _streams,
        clock=run,
        schedule=schedule,
        until_s=DAY,
        epoch_ms=EPOCH_MS,
        **given,
    )


def _advance(run: SimClock, at_s: float) -> None:
    instant = SimInstant(int(at_s * 1_000))
    if instant > run.now():
        run.advance_to(instant)


def _day(
    catalog: SensorCatalog,
    schedule: SensorFaultSchedule,
    *,
    until_step: int = 96,
    flush_each_step: bool = True,
    **given: Any,
) -> tuple[ScheduledFleet, list[CarriedMessage]]:
    """A day of the fleet, a sample each quarter hour, and what a listener has of it."""
    run = SimClock(tick_hz=1_000)
    fleet = _fleet(catalog, schedule, run, **given)
    heard = list(fleet.start())
    for step in range(1, until_step + 1):
        at_s = step * QUARTER
        while (change_s := fleet.next_change_s) is not None and change_s <= at_s:
            _advance(run, change_s)
            heard.extend(fleet.change())
        _advance(run, at_s)
        for taken in fleet.sample(SampleContext(at_s=at_s, state="running", environment=18.0)):
            heard.extend(taken.carried)
        if flush_each_step:
            heard.extend(fleet.flush())
    return fleet, heard


@pytest.fixture(scope="module")
def every_part(catalog) -> tuple[ScheduledFleet, list[CarriedMessage]]:
    return _day(catalog, EVERY_PART)


def _of(heard: list[CarriedMessage], edge_node_id: str) -> list[CarriedMessage]:
    return [carried for carried in heard if carried.message.topic.split("/")[3] == edge_node_id]


def test_each_part_of_a_node_holds_the_faults_the_schedule_lists_for_it(every_part):
    fleet, _ = every_part
    first, second = fleet.nodes

    assert [node.edge_node_id for node in fleet.nodes] == ["line-01", "line-02"]
    assert first.reorder.faults == EVERY_PART.for_node("line-01", REORDER_FAULT_ID)
    assert first.latency.faults == EVERY_PART.for_node("line-01", LATENCY_FAULT_ID)
    assert {window.instance_id for window in first.driver.windows} == {CRASHES.instance_id}
    assert {window.instance_id for window in second.driver.windows} == {FLAP.instance_id}
    assert second.latency.faults == ()
    # The clock of a node is the skew it was given, hourly resyncs, and its
    # clock faults: the first runs 400 parts per million fast from hour 14.
    assert first.clock.trajectory.offset_s(14 * HOUR + QUARTER) == pytest.approx(400e-6 * QUARTER)
    assert first.clock.trajectory.offset_s(13 * HOUR + QUARTER) == pytest.approx(20e-6 * QUARTER)
    assert second.clock.trajectory.offset_s(13 * HOUR + QUARTER) == pytest.approx(-5e-6 * QUARTER)


def test_the_fleet_gives_the_instant_the_run_shows_each_fault_at(every_part):
    fleet, _ = every_part

    shown = fleet.detectable_from()

    assert list(shown) == [
        fault.instance_id for fault in EVERY_PART.node_faults if fault.edge_node_id == "line-01"
    ] + [fault.instance_id for fault in EVERY_PART.node_faults if fault.edge_node_id == "line-02"]
    assert {
        instance_id: None if at_s is None else round(at_s, 3) for instance_id, at_s in shown.items()
    } == {
        "F-NET-REORDER.0001": 7200.018,
        "F-NET-LATENCY.0001": 21600.028,
        "F-DEV-CRASHLOOP.0001": 36005.321,
        "F-DEV-CLOCKDRIFT.0001": 51300.005,
        "F-DEV-DROP.0001": 36000.0,
        "F-DEV-CLOCKDRIFT.0002": None,
        "F-NET-REORDER.0002": None,
    }
    assert fleet.node("line-01").detectable_from() == {
        instance_id: at_s
        for instance_id, at_s in shown.items()
        if instance_id
        in {REORDER.instance_id, SLOW.instance_id, CRASHES.instance_id, FAST.instance_id}
    }


def test_the_instant_of_a_path_fault_is_the_arrival_its_answer_key_points_at(every_part):
    fleet, heard = every_part
    node = fleet.node("line-01")
    mine = _of(heard, "line-01")
    shown = fleet.detectable_from()

    # The key of the reorder path names a message by its place in the send
    # order, and that message reaches the listener past the latency path.
    out_of_order = node.reorder.ground_truth()
    first_late = min(
        carried.arrived_s
        for carried in mine
        if carried.position in {record["position"] for record in out_of_order}
    )
    assert shown[REORDER.instance_id] == first_late
    assert [carried.position for carried in mine if carried.late] == [
        record["position"] for record in out_of_order
    ]
    assert {carried.held_by for carried in mine if carried.late} == {REORDER.instance_id}
    assert 2 * HOUR < first_late < 2 * HOUR + 1.0

    # The key of the latency path names a message by the place it arrived in.
    (slowed,) = node.latency.ground_truth()
    acted = set(slowed["positions"])
    assert shown[SLOW.instance_id] == min(
        carried.arrived_s for carried in mine if carried.arrival in acted
    )
    assert {carried.arrival for carried in mine if carried.slowed_by is not None} == acted
    assert node.latency.inflated == len(acted) == 24


def test_the_instant_of_a_connection_fault_is_its_first_loss(every_part):
    fleet, heard = every_part
    shown = fleet.detectable_from()

    (crashes,) = fleet.node("line-01").driver.ground_truth()
    (flap,) = fleet.node("line-02").driver.ground_truth()

    assert len(crashes["windows"]) == 6
    assert shown[CRASHES.instance_id] == crashes["windows"][0][0]
    assert shown[FLAP.instance_id] == flap["windows"][0][0] == 10 * HOUR
    # The will reaches the listener a latency after the loss, and the
    # instant of the fault is the loss.
    will = next(
        carried
        for carried in _of(heard, "line-02")
        if carried.message.message_type.name == "NDEATH"
    )
    assert will.sent_s == 10 * HOUR < will.arrived_s


def test_the_instant_of_a_clock_fault_is_the_first_stamp_the_fault_moved(catalog, every_part):
    fleet, heard = every_part
    without = SensorFaultSchedule(
        node_faults=tuple(fault for fault in EVERY_PART.node_faults if fault is not FAST)
    )
    _, heard_without = _day(catalog, without)

    pairs = list(zip(_of(heard, "line-01"), _of(heard_without, "line-01"), strict=True))
    moved = [
        mine.arrived_s
        for mine, theirs in pairs
        if mine.message.payload.timestamp != theirs.message.payload.timestamp
    ]

    # The clock is right at the onset, where the two runs stamp alike, and
    # 360 ms fast at the next sample.
    assert fleet.detectable_from()[FAST.instance_id] == min(moved)
    assert round(min(moved) - FAST.onset_s, 3) == 900.005
    assert all(mine.arrived_s == theirs.arrived_s for mine, theirs in pairs)


def test_a_fault_the_run_never_shows_has_no_instant(catalog, every_part):
    fleet, heard = every_part
    shown = fleet.detectable_from()

    # A clock told to run at the skew it has stamps as it would anyway, and
    # a reorder window no message is sent in holds none.
    assert shown[SAME_SKEW.instance_id] is None
    assert shown[NO_SEND.instance_id] is None
    assert fleet.node("line-02").reorder.reordered == 0
    without = SensorFaultSchedule(
        node_faults=tuple(
            fault for fault in EVERY_PART.node_faults if fault not in (SAME_SKEW, NO_SEND)
        )
    )
    _, heard_without = _day(catalog, without)
    assert [(carried.arrived_s, carried.message) for carried in heard] == [
        (carried.arrived_s, carried.message) for carried in heard_without
    ]


def test_a_fault_has_no_instant_before_the_run_reaches_it(catalog):
    # Nine and a half hours in: the first two faults have shown, and the
    # connections are lost at hour ten.
    fleet, _ = _day(catalog, EVERY_PART, until_step=38)

    shown = fleet.detectable_from()

    assert [instance_id for instance_id, at_s in shown.items() if at_s is not None] == [
        REORDER.instance_id,
        SLOW.instance_id,
    ]
    assert fleet.next_change_s == 10 * HOUR


def test_the_key_of_the_run_is_written_from_the_instants_of_the_fleet(
    catalog, every_part, tmp_path
):
    fleet, heard = every_part

    files = write_fault_run_files(
        tmp_path, EVERY_PART, catalog, node_detectable_from=fleet.detectable_from()
    )
    records = read_fault_ground_truth(tmp_path)

    assert files.faults == 7
    assert {
        record["instance_id"]: record["detectable_from_sim_ts"] for record in records
    } == fleet.detectable_from()
    assert [record["instance_id"] for record in records][:2] == [
        NO_SEND.instance_id,
        REORDER.instance_id,
    ]
    labels = schedule_labels(EVERY_PART)
    assert not any(label_leaks(carried.message, labels=labels) for carried in heard)


def test_a_clean_schedule_is_a_fleet_with_no_fault_and_nothing_to_show(catalog, every_part):
    fleet, heard = _day(catalog, SensorFaultSchedule())

    assert fleet.detectable_from() == {}
    assert fleet.next_change_s is None
    # A birth of each node and of each device, and 96 samples of six devices.
    assert len(heard) == 2 + 6 + 96 * 6
    assert [carried.position for carried in _of(heard, "line-01")] == list(range(292))
    assert all(
        carried.held_by is None and carried.slowed_by is None and not carried.late
        for carried in heard
    )
    assert len(every_part[1]) == 616


def test_the_same_seed_gives_the_same_day(catalog, every_part):
    fleet, heard = _day(catalog, EVERY_PART)

    assert heard == every_part[1]
    assert fleet.detectable_from() == every_part[0].detectable_from()


def test_a_message_the_reorder_path_holds_arrives_at_the_flush(catalog):
    only = SensorFaultSchedule(node_faults=(REORDER,))

    flushed, heard_flushed = _day(catalog, only)
    kept, heard_kept = _day(catalog, only, flush_each_step=False)

    def held(heard: list[CarriedMessage]) -> list[tuple[int, int, float, bool]]:
        return [
            (
                carried.position,
                carried.arrival,
                round(carried.arrived_s - carried.sent_s, 3),
                carried.late,
            )
            for carried in _of(heard, "line-01")
            if carried.held_by is not None
        ]

    # The path holds six messages in the two hours. The second is the last
    # message of its step. Flushed at the end of the step it arrives in
    # its place, 11 ms after it was sent.
    assert held(heard_flushed) == [
        (25, 27, 0.018, True),
        (33, 33, 0.011, False),
        (37, 39, 0.014, True),
        (40, 42, 0.053, True),
        (46, 46, 0.021, False),
        (47, 48, 0.021, True),
    ]
    # Not flushed, it waits a quarter hour for the sends of the next step
    # and arrives behind the first of them.
    assert held(heard_kept)[1] == (33, 34, 900.023, True)
    assert [one for index, one in enumerate(held(heard_kept)) if index != 1] == [
        one for index, one in enumerate(held(heard_flushed)) if index != 1
    ]
    assert (flushed.node("line-01").reorder.reordered, kept.node("line-01").reorder.reordered) == (
        4,
        5,
    )
    assert len(heard_kept) == len(heard_flushed) == 584
    assert kept.flush(DAY) == ()
    # The first message out of order is the same one on both days.
    assert kept.detectable_from() == flushed.detectable_from()


def test_the_will_of_a_loss_is_not_read_for_a_clock_fault(catalog):
    # The clock steps at the instant the link is lost, so the first message
    # after the onset is the will, which the session stamped at its connect.
    step = _fault(
        "F-DEV-CLOCKDRIFT.0003", "line-02", CLOCK_STEP_MODE_ID, 10 * HOUR, None, jump_s=30
    )
    both = SensorFaultSchedule(node_faults=(FLAP, step))
    flap_only = SensorFaultSchedule(node_faults=(FLAP,))

    fleet, heard = _day(catalog, both)
    _, heard_without = _day(catalog, flap_only)

    mine, theirs = _of(heard, "line-02"), _of(heard_without, "line-02")
    will = next(carried for carried in mine if carried.message.message_type.name == "NDEATH")
    assert will.message == theirs[mine.index(will)].message
    rebirth = mine[mine.index(will) + 1]
    assert rebirth.message.message_type.name == "NBIRTH"
    assert fleet.detectable_from()[step.instance_id] == rebirth.arrived_s > will.arrived_s
    assert (
        rebirth.message.payload.timestamp - theirs[mine.index(rebirth)].message.payload.timestamp
        == 30_000
    )


def test_two_nodes_that_change_at_one_instant_change_in_order_of_their_ids(catalog):
    twin = _fault(
        "F-DEV-DROP.0002",
        "line-01",
        LINK_FLAP_MODE_ID,
        10 * HOUR,
        12 * HOUR,
        mean_up_s=1800,
        mean_down_s=600,
    )
    run = SimClock(tick_hz=1_000)
    fleet = _fleet(catalog, SensorFaultSchedule(node_faults=(FLAP, twin)), run)
    fleet.start()

    assert fleet.next_change_s == 10 * HOUR
    _advance(run, 10 * HOUR)
    first = fleet.change()
    assert fleet.next_change_s == 10 * HOUR
    second = fleet.change()

    assert [carried.message.topic.split("/")[3] for carried in (*first, *second)] == [
        "line-01",
        "line-02",
    ]
    assert fleet.detectable_from() == {twin.instance_id: 10 * HOUR, FLAP.instance_id: 10 * HOUR}
    # Both nodes are down. A sample of the fleet takes the samples of each
    # device and sends none, and each latency path takes the draws of the
    # three messages its node did not send.
    _advance(run, 10 * HOUR + 60.0)
    steps = fleet.sample(SampleContext(at_s=10 * HOUR + 60.0, state="running", environment=18.0))
    assert [
        (
            taken.edge_node_id,
            taken.up,
            [outcome.disposition for _, outcome in taken.outcomes],
            taken.carried,
        )
        for taken in steps
    ] == [
        ("line-01", False, [Disposition.UNSENT] * 3, ()),
        ("line-02", False, [Disposition.UNSENT] * 3, ()),
    ]
    assert [node.latency.skipped for node in fleet.nodes] == [3, 3]


def test_a_context_for_each_device_samples_the_devices_it_names(catalog):
    run = SimClock(tick_hz=1_000)
    fleet = _fleet(catalog, SensorFaultSchedule(), run)
    fleet.start()
    _advance(run, QUARTER)
    ctx = SampleContext(at_s=QUARTER, state="running", environment=18.0)

    first, second = fleet.sample({"m01-vib": ctx, "m05-vib": ctx})

    assert [carried.message.topic.split("/")[-1] for carried in first.carried] == ["m01-vib"]
    assert [carried.message.topic.split("/")[-1] for carried in second.carried] == ["m05-vib"]
    assert [device_id for device_id, _ in first.outcomes] == ["m01-vib"]
    assert first.up and second.up
    with pytest.raises(ScheduledFleetError, match="m09-vib, which no edge node of the fleet holds"):
        fleet.sample({"m01-vib": ctx, "m09-vib": ctx})


def test_the_skew_of_a_clock_is_given_or_drawn(catalog):
    run = SimClock(tick_hz=1_000)
    clean = SensorFaultSchedule()

    drawn = _fleet(catalog, clean, run, skew_ppm=None)
    one = _fleet(catalog, clean, run, skew_ppm=0.0)
    each = _fleet(catalog, clean, run, skew_ppm=SKEWS, resync_interval_s=None)

    assert [
        round(node.clock.trajectory.offset_s(QUARTER) / QUARTER * 1e6, 3) for node in drawn.nodes
    ] == [
        round(provision_skew_ppm(_streams, "line-01"), 3),
        round(provision_skew_ppm(_streams, "line-02"), 3),
    ]
    assert [node.clock.trajectory.offset_s(DAY) for node in one.nodes] == [0.0, 0.0]
    # A fleet that never sets its clocks: a day at 20 parts per million.
    assert each.node("line-01").clock.trajectory.offset_s(DAY) == pytest.approx(20e-6 * DAY)


def test_what_the_builder_refuses(catalog):
    run = SimClock(tick_hz=1_000)
    clean = SensorFaultSchedule()

    with pytest.raises(ScheduledFleetError, match="leaves out edge node 'line-02'"):
        _fleet(catalog, clean, run, skew_ppm={"line-01": 20.0})
    with pytest.raises(ScheduledFleetError, match="line-09, which no placement of the fleet is on"):
        _fleet(catalog, clean, run, skew_ppm={**SKEWS, "line-09": 1.0})
    elsewhere = _fault(
        "F-NET-LATENCY.0009",
        "line-09",
        LATENCY_MODE_ID,
        HOUR,
        None,
        median_multiplier=2.0,
        sigma_log_delta=0.0,
    )
    with pytest.raises(CatalogDeviceError, match="which no placement of the fleet is on"):
        _fleet(catalog, SensorFaultSchedule(node_faults=(elsewhere,)), run)
    fleet = _fleet(catalog, clean, run)
    with pytest.raises(ScheduledFleetError, match="holds no edge node 'line-09'; it holds line-01"):
        fleet.node("line-09")
    with pytest.raises(ScheduledFleetError, match="no connection of the fleet changes again"):
        fleet.change()
    with pytest.raises(ConnectionFaultError, match="has not started"):
        fleet.sample(SampleContext(at_s=QUARTER, state="running", environment=18.0))
    with pytest.raises(ScheduledFleetError, match="two nodes of the fleet are named 'line-01'"):
        ScheduledFleet([fleet.nodes[0], fleet.nodes[0]])


def test_the_fault_classes_of_the_schedule_are_the_five_the_parts_carry():
    assert {fault.catalog_id for fault in EVERY_PART.node_faults} == {
        REORDER_FAULT_ID,
        LATENCY_FAULT_ID,
        DROP_FAULT_ID,
        CRASHLOOP_FAULT_ID,
        CLOCKDRIFT_FAULT_ID,
    }


def test_a_node_of_the_fleet_boots_at_the_instant_it_starts(catalog):
    run = SimClock(tick_hz=1_000)
    fleet = _fleet(catalog, SensorFaultSchedule(), run)
    _advance(run, 60.0)

    fleet.start(60.0)

    assert [
        (
            node.edge_node_id,
            [
                (boot.at_s, boot.reset_reason, boot.boot_count, boot.uptime_before_reset_s)
                for boot in node.driver.boots
            ],
        )
        for node in fleet.nodes
    ] == [
        ("line-01", [(60.0, ResetReason.POWERON, 1, None)]),
        ("line-02", [(60.0, ResetReason.POWERON, 1, None)]),
    ]


def test_a_node_of_the_fleet_keeps_a_boot_for_each_crash_of_its_day(every_part):
    fleet, _ = every_part

    boots = {node.edge_node_id: node.driver.boots for node in fleet.nodes}

    # Six crashes on line-01, 1,200 s apart, and a link that flaps on
    # line-02, which is no boot.
    assert {
        node: [(boot.boot_count, boot.reset_reason.value, round(boot.at_s, 3)) for boot in records]
        for node, records in boots.items()
    } == {
        "line-01": [
            (1, "poweron", 0.0),
            (2, "task_wdt", 36050.321),
            (3, "task_wdt", 37252.291),
            (4, "task_wdt", 38445.668),
            (5, "task_wdt", 39651.238),
            (6, "task_wdt", 40848.947),
            (7, "task_wdt", 42048.284),
        ],
        "line-02": [(1, "poweron", 0.0)],
    }
    # Crashes 1,200 s apart are never five inside 600 s.
    assert {node: records[-1].crash_loop_count for node, records in boots.items()} == {
        "line-01": 0,
        "line-02": 0,
    }
