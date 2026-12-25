"""The duplicate client id rule of the fleet, on the sessions of edge nodes.

docs/design/iot-fleet.md 5.9 has the fleet raise `duplicate_client_id`
when the `bdSeq` of an edge node increments faster than its boot events
arrive, and 3.4 has that detection quarantine the device.
`DuplicateClientDetector` of `twinflow.fleet` holds the rule. This file
feeds it the boots and the births of edge nodes of `twinflow.sensors`:

- a day of three nodes, one in a crash loop, one whose link flaps, and one
  with no fault;
- two sessions that share one edge node id and take the connection from
  each other, which is the fault the rule is for (scenario S-IOT-12 of the
  design, with no broker and no ACL).

The file sits at the root because the sensors package and the fleet
package do not import each other.

A node in a crash loop boots before each session, so the rule leaves it
alone. A node whose link flaps opens a session with no reboot each time
the link returns, as each of two clients on one id does, and the rule as
5.9 words it raises both. The detector's default waits for a `bdSeq` out of
step and raises only the two clients.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

import pytest

from twinflow.fleet import (
    DetectedFault,
    DeviceBooted,
    DeviceRegistry,
    DeviceSpec,
    DeviceStateChanged,
    DuplicateClientDetector,
    DuplicateClientSignal,
    InjectedFault,
    MttdAccountant,
    MttdConfig,
    SessionCounts,
)
from twinflow.kernel import SimClock, SimInstant
from twinflow.rng import generator_for
from twinflow.sensors import (
    BDSEQ_METRIC,
    BootLog,
    BootRecord,
    CarriedMessage,
    DevicePlacement,
    EdgeNodeSession,
    Message,
    MessageType,
    ResetReason,
    SampleContext,
    ScheduledFleet,
    SensorCatalog,
    SensorFaultSchedule,
    load_fault_schedule,
    load_sensor_catalog,
    read_fault_ground_truth,
    scheduled_fleet,
    write_fault_run_files,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
HOUR = 3600.0
QUARTER = 900.0
DAY = 24 * HOUR
SEED = 11
GROUP = "twinflow:dc-01:conveyance"
NODES = ("line-01", "line-02", "line-03")
CRASHES, FLAP = "F-DEV-CRASHLOOP.0001", "F-DEV-DROP.0001"
#: 2026-01-01T00:00:00Z.
EPOCH_MS = 1_767_225_600_000
#: Three vibration sensors below each node.
PLACEMENTS = tuple(
    DevicePlacement(f"m{motor:02d}-vib", "vibration_velocity_iso", NODES[(motor - 1) // 3])
    for motor in range(1, 10)
)

SCHEDULE = """\
format: 1
faults: []
node_faults:
  - instance_id: F-DEV-CRASHLOOP.0001
    edge_node_id: line-01
    mode_id: watchdog_reset
    onset_s: 21600
    clear_s: 28800
    params: { crash_period_s: 600, boot_time_s: 45, jitter_s: 30 }
  - instance_id: F-DEV-DROP.0001
    edge_node_id: line-02
    mode_id: link_flap
    onset_s: 36000
    clear_s: 50400
    params: { mean_up_s: 1800, mean_down_s: 600 }
"""


def _streams(stream: str) -> Any:
    return generator_for(stream, base_seed=SEED)


def _bd_seq(message: Message) -> int:
    (value,) = [metric.value for metric in message.payload.metrics if metric.name == BDSEQ_METRIC]
    return cast(int, value)


@pytest.fixture(scope="module")
def catalog() -> SensorCatalog:
    return load_sensor_catalog(REPO_ROOT / "catalog" / "sensors")


@pytest.fixture(scope="module")
def schedule(catalog, tmp_path_factory) -> SensorFaultSchedule:
    path = tmp_path_factory.mktemp("schedule") / "sessions.yaml"
    path.write_text(SCHEDULE, encoding="utf-8")
    return load_fault_schedule(path, catalog, edge_nodes=NODES)


@pytest.fixture(scope="module")
def day(catalog, schedule) -> tuple[ScheduledFleet, list[CarriedMessage]]:
    """A day of the fleet, a sample each quarter hour, and what a listener hears."""
    run = SimClock(tick_hz=1_000)
    fleet = scheduled_fleet(
        catalog,
        GROUP,
        PLACEMENTS,
        _streams,
        clock=run,
        schedule=schedule,
        until_s=DAY,
        resync_interval_s=HOUR,
        epoch_ms=EPOCH_MS,
    )
    heard = list(fleet.start())
    for step in range(1, 97):
        at_s = step * QUARTER
        while (change_s := fleet.next_change_s) is not None and change_s <= at_s:
            run.advance_to(SimInstant(int(change_s * 1_000)))
            heard.extend(fleet.change())
        run.advance_to(SimInstant(int(at_s * 1_000)))
        for taken in fleet.sample(SampleContext(at_s=at_s, state="running", environment=18.0)):
            heard.extend(taken.carried)
        heard.extend(fleet.flush())
    return fleet, heard


def _booted(boot: BootRecord) -> DeviceBooted:
    """A boot record as the boot event the fleet reads.

    A node of the sensors package has no firmware and no OTA slot, and the
    event needs all three, so the test gives one of each.
    """
    record = boot.record()
    return DeviceBooted(
        sim_ts=boot.at_s,
        producer_id=record["device_id"],
        seq=record["boot_count"],
        device_id=record["device_id"],
        reset_reason=record["reset_reason"],
        boot_count=record["boot_count"],
        crash_loop_count=record["crash_loop_count"],
        brownout_count=record["brownout_count"],
        firmware_version="0.0.0",
        firmware_hash="00" * 32,
        ota_slot="a",
    )


#: One entry of a timeline: the instant, 0 for a boot and 1 for a birth, the
#: edge node, and the boot event or the `bdSeq` of the birth.
Entry = tuple[float, int, str, DeviceBooted | int]


def _timeline(fleet: ScheduledFleet, heard: list[CarriedMessage]) -> list[Entry]:
    """The boots and the NBIRTH arrivals of a day, in time order.

    A boot goes ahead of a birth of the same instant, since 5.9 has a boot
    publish its event before anything else.
    """
    entries: list[Entry] = []
    for node in fleet.nodes:
        entries.extend(
            (boot.at_s, 0, node.edge_node_id, _booted(boot)) for boot in node.driver.boots
        )
    for carried in heard:
        if carried.message.message_type is MessageType.NBIRTH:
            node_id = carried.message.topic.split("/")[3]
            entries.append((carried.arrived_s, 1, node_id, _bd_seq(carried.message)))
    return sorted(entries, key=lambda entry: entry[:3])


def _detect(
    timeline: list[Entry], *, threshold: int = 1, out_of_step: int = 0
) -> tuple[DuplicateClientDetector, list[DuplicateClientSignal]]:
    # An `out_of_step` of 0 is the rule as 5.9 words it, which most tests here
    # measure. The detector's own default is 1.
    detector = DuplicateClientDetector(threshold=threshold, out_of_step=out_of_step)
    signals = []
    for at_s, _, node_id, what in timeline:
        if isinstance(what, DeviceBooted):
            detector.observe_boot(what)
        else:
            raised = detector.observe_birth(at_s, node_id, what)
            if raised is not None:
                signals.append(raised)
    return detector, signals


def _pair(takeovers: int) -> list[Entry]:
    """Two clients on the edge node id `line-09`, each taking the session from the other.

    Each client boots once and opens its first session, the second 5 s
    after the first. From then on a client that lost the session to the
    other opens a new one 30 s later, with no reboot. The two delays are
    choices of this test.
    """
    clock = SimClock(tick_hz=1_000)
    entries: list[Entry] = []
    clients = []
    for index, name in enumerate(("a", "b")):
        at_s = 5.0 * index
        clock.advance_to(SimInstant(int(at_s * 1_000)))
        session = EdgeNodeSession(
            group_id=GROUP, edge_node_id="line-09", clock=clock, epoch_ms=EPOCH_MS
        )
        boot = BootLog("line-09").boot(at_s, ResetReason.POWERON)
        entries.append((at_s, 0, "line-09", _booted(boot)))
        session.connect()
        entries.append((at_s, 1, "line-09", _bd_seq(session.node_birth())))
        clients.append((name, session))
    for takeover in range(takeovers):
        at_s = 5.0 + 30.0 * (takeover + 1)
        clock.advance_to(SimInstant(int(at_s * 1_000)))
        _, session = clients[takeover % 2]
        session.connection_lost()
        session.connect()
        entries.append((at_s, 1, "line-09", _bd_seq(session.node_birth())))
    return entries


def test_a_crash_loop_boots_before_each_session_and_a_flapping_link_does_not(day):
    detector, signals = _detect(_timeline(*day))

    # Twelve crashes on line-01, each a boot and then a birth. Four returns
    # of the link of line-02, each a birth and no boot.
    assert {node: detector.counts(node) for node in NODES} == {
        "line-01": SessionCounts(births=13, boots=13),
        "line-02": SessionCounts(births=5, boots=1, bdseq_without_boot=4, raised=True),
        "line-03": SessionCounts(births=1, boots=1),
    }
    (signal,) = signals
    assert signal.model_copy(update={"detect_sim_ts": 0.0, "since_sim_ts": 0.0}) == (
        DuplicateClientSignal(
            device_id="line-02",
            mode_id="duplicate_client_id",
            detect_sim_ts=0.0,
            since_sim_ts=0.0,
            bdseq_without_boot=1,
            births=2,
            boots=1,
            bd_seq=1,
            bdseq_out_of_step=0,
        )
    )
    # The signal comes with the birth of the first return of the link, 805 s
    # after the link dropped.
    (first, *_) = day[0].node("line-02").driver.windows
    assert (round(first.down_s, 3), round(first.up_s, 3)) == (36000.0, 36805.053)
    assert round(signal.detect_sim_ts, 3) == round(signal.since_sim_ts, 3) == 36805.059


def test_the_signal_of_a_flapping_link_quarantines_a_node_with_one_client(day):
    fleet, heard = day
    _, (signal,) = _detect(_timeline(fleet, heard))
    registry = DeviceRegistry(
        [
            DeviceSpec(
                device_id=node,
                edge_node_id=node,
                type_id="edge_node",
                serial=f"SN-{node}",
                uns_path=f"twinflow/dc-01/conveyance/{node}",
            )
            for node in NODES
        ]
    )
    events: list[Any] = [_booted(boot) for node in fleet.nodes for boot in node.driver.boots]
    before = {record.device_id: record.lifecycle_state for record in registry.records()}
    events.append(
        DeviceStateChanged(
            sim_ts=signal.detect_sim_ts,
            producer_id="fleet-forensics",
            seq=0,
            device_id=signal.device_id,
            from_state=before[signal.device_id],
            to_state="quarantined",
            reason=signal.mode_id,
        )
    )

    registry.replay(sorted(events, key=lambda event: event.order))

    # No node of the day was enrolled, so the two the rule left alone are
    # where they began. The node whose link flapped has one client and is
    # quarantined, a state the registry lets a device leave only by being
    # retired.
    assert before == dict.fromkeys(NODES, "unprovisioned")
    assert {record.device_id: record.lifecycle_state for record in registry.records()} == {
        "line-01": "unprovisioned",
        "line-02": "quarantined",
        "line-03": "unprovisioned",
    }


def test_scored_from_the_answer_key_the_signal_answers_no_fault_of_the_day(
    catalog, schedule, day, tmp_path
):
    fleet, heard = day
    write_fault_run_files(tmp_path, schedule, catalog, node_detectable_from=fleet.detectable_from())
    injected = [
        InjectedFault(
            instance_id=record["instance_id"],
            fault_id=record["fault_id"],
            device_id=record["device_id"],
            mode_id=record["mode_id"],
            inject_sim_ts=record["inject_sim_ts"],
            detectable_from_sim_ts=record["detectable_from_sim_ts"],
            clear_sim_ts=record["clear_sim_ts"],
        )
        for record in read_fault_ground_truth(tmp_path)
    ]
    _, signals = _detect(_timeline(fleet, heard))
    detections = [
        DetectedFault(
            event_id=f"duplicate_client_rule-{index:04d}",
            detector_id="duplicate_client_rule",
            device_id=signal.device_id,
            mode_id_guess=signal.mode_id,
            detect_sim_ts=signal.detect_sim_ts,
        )
        for index, signal in enumerate(signals)
    ]

    outcomes = MttdAccountant(config=MttdConfig(grace_s=QUARTER, leakage_is_fatal=True)).match(
        injected, detections
    )

    # The day holds a crash loop and a link that flaps, and no two clients
    # on one id. The one detection is a false positive.
    assert [
        (outcome.match_kind, outcome.injected_fault_id, outcome.detected_event_id)
        for outcome in outcomes
    ] == [
        ("false_positive", None, "duplicate_client_rule-0000"),
        ("miss", CRASHES, None),
        ("miss", FLAP, None),
    ]


def test_two_clients_on_one_id_raise_the_signal_at_the_first_session_of_the_second():
    timeline = _pair(takeovers=6)

    detector, signals = _detect(timeline)

    # Each client counts its own sessions, so a listener hears each `bdSeq`
    # twice.
    assert [(at_s, what) for at_s, kind, _, what in timeline if kind == 1] == [
        (0.0, 0),
        (5.0, 0),
        (35.0, 1),
        (65.0, 1),
        (95.0, 2),
        (125.0, 2),
        (155.0, 3),
        (185.0, 3),
    ]
    # Both clients report their first boot, and the second report looks like
    # the first delivered again. The second client's first birth has no
    # boot the detector counted.
    assert signals == [
        DuplicateClientSignal(
            device_id="line-09",
            mode_id="duplicate_client_id",
            detect_sim_ts=5.0,
            since_sim_ts=5.0,
            bdseq_without_boot=1,
            births=2,
            boots=1,
            bd_seq=0,
            bdseq_out_of_step=1,
        )
    ]
    assert detector.counts("line-09") == SessionCounts(
        births=8, boots=1, bdseq_without_boot=7, bdseq_out_of_step=4, raised=True
    )


def test_a_threshold_counts_sessions_and_does_not_tell_the_two_cases_apart(day):
    raised = {}
    for threshold in (1, 2, 3, 4, 5):
        _, flapping = _detect(_timeline(*day), threshold=threshold)
        _, pair = _detect(_pair(takeovers=6), threshold=threshold)
        raised[threshold] = (
            [(signal.device_id, round(signal.detect_sim_ts, 3)) for signal in flapping],
            [(signal.device_id, signal.detect_sim_ts) for signal in pair],
        )

    # A threshold of N raises each at its Nth session with no boot. The link
    # of the day returns four times, so five is the first threshold it
    # stays under, and a link that returns once more would not.
    assert raised == {
        1: ([("line-02", 36805.059)], [("line-09", 5.0)]),
        2: ([("line-02", 44860.838)], [("line-09", 35.0)]),
        3: ([("line-02", 46969.435)], [("line-09", 65.0)]),
        4: ([("line-02", 50400.006)], [("line-09", 95.0)]),
        5: ([], [("line-09", 125.0)]),
    }


def test_the_bdseq_of_one_client_stays_in_step_and_that_of_two_does_not(day):
    on_day, (flapping,) = _detect(_timeline(*day))
    on_pair, (pair,) = _detect(_pair(takeovers=6))

    # The rule raises both. The count it does not read differs: a node with
    # one client, in a crash loop or on a link that flaps, takes the next
    # `bdSeq` at each session.
    assert {node: on_day.counts(node).bdseq_out_of_step for node in NODES} == dict.fromkeys(
        NODES, 0
    )
    assert on_pair.counts("line-09").bdseq_out_of_step == 4
    assert (flapping.bdseq_out_of_step, pair.bdseq_out_of_step) == (0, 1)


def test_a_detector_that_waits_for_a_birth_out_of_step_leaves_the_link_and_raises_the_pair(day):
    on_day, flapping = _detect(_timeline(*day), out_of_step=1)
    _, pair = _detect(_pair(takeovers=6), out_of_step=1)
    _, plain = _detect(_pair(takeovers=6))

    assert DuplicateClientDetector().out_of_step == 1
    # The link of the day returns four times and each session takes the
    # next `bdSeq`, so no node of the day is raised and none is quarantined.
    assert flapping == []
    assert on_day.counts("line-02") == SessionCounts(births=5, boots=1, bdseq_without_boot=4)
    # The second client opens with the `bdSeq` the first opened with, so the
    # pair is raised at the birth the rule raises it at with no wait.
    assert pair == plain
    assert [(one.detect_sim_ts, one.bd_seq) for one in pair] == [(5.0, 0)]


def test_two_clients_are_out_of_step_at_every_second_birth():
    raised = {}
    for out_of_step in (1, 2, 3, 4, 5):
        _, pair = _detect(_pair(takeovers=6), out_of_step=out_of_step)
        raised[out_of_step] = [
            (one.detect_sim_ts, one.bdseq_without_boot, one.bd_seq) for one in pair
        ]

    # A client that returns takes its own next `bdSeq`. For the first
    # client that is the one after the birth before, and for the second it
    # is that birth's own, so a wait for N such births ends at a session of
    # the second client, 60 s later for each one more.
    assert raised == {
        1: [(5.0, 1, 0)],
        2: [(65.0, 3, 1)],
        3: [(125.0, 5, 2)],
        4: [(185.0, 7, 3)],
        5: [],
    }
