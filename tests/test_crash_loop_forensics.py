"""The boots of a node in a crash loop reach the fleet, and its rule is scored.

`twinflow.sensors` has an edge node report a boot record each time it comes
back from a crash, with the counts docs/design/iot-fleet.md 4.3 lists.
`twinflow.fleet` projects `iot.device.boot.v1` into its registry and holds
the crash loop rule of 5.9 in `CrashLoopDetector`. This file runs a day of
two edge nodes, each in a crash loop, hands the boot records to the fleet
as boot events, and scores two detectors against the answer key of the
run: the rule of 5.9 on the boots, and two detectors
docs/design/variability-and-faults.md C.4 names for the class, the
births-per-hour chart on the arrivals and the uptime monitor on the boots.

The file sits at the root because the sensors package and the fleet
package do not import each other.

The two loops differ in their period, a parameter C.4 gives the class and
sets no value for. One crashes every 100 s. The other crashes every 600 s,
the period of the crash loop in the tests of the sensors package. The rule
of 5.9 asks for five fault boots inside 600 s, so it finds the first and
can not find the second. The births chart and the uptime monitor find both.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from twinflow.fleet import (
    CRASH_LOOP_MODE_ID,
    CrashLoopDetector,
    CrashLoopSignal,
    DetectedFault,
    DeviceBooted,
    DeviceRegistry,
    DeviceSpec,
    InjectedFault,
    MttdAccountant,
    MttdConfig,
)
from twinflow.kernel import SimClock, SimInstant
from twinflow.rng import generator_for
from twinflow.sensors import (
    WATCHDOG_RESET_MODE_ID,
    BirthRateMonitor,
    BootRecord,
    CarriedMessage,
    DevicePlacement,
    ResetReason,
    SampleContext,
    ScheduledFleet,
    SensorCatalog,
    SensorFaultSchedule,
    UptimeMonitor,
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
NODES = ("line-01", "line-02")
FAST, SLOW = "F-DEV-CRASHLOOP.0001", "F-DEV-CRASHLOOP.0002"
#: 2026-01-01T00:00:00Z.
EPOCH_MS = 1_767_225_600_000
#: Three vibration sensors below each node.
PLACEMENTS = tuple(
    DevicePlacement(f"m{motor:02d}-vib", "vibration_velocity_iso", NODES[(motor - 1) // 3])
    for motor in range(1, 7)
)
#: The births chart alarms on more than two births in an hour, as the
#: detection test of the class sets it.
BIRTHS_LIMIT = 2
#: The uptime monitor alarms on a reset less than an hour after a boot. C.4
#: gives the monitor no limit, and a clean node of this day never resets.
UPTIME_LIMIT_S = HOUR

SCHEDULE = """\
format: 1
faults: []
node_faults:
  - instance_id: F-DEV-CRASHLOOP.0001
    edge_node_id: line-01
    mode_id: watchdog_reset
    onset_s: 21600
    clear_s: 25200
    params: { crash_period_s: 100, boot_time_s: 20, jitter_s: 10 }
  - instance_id: F-DEV-CRASHLOOP.0002
    edge_node_id: line-02
    mode_id: watchdog_reset
    onset_s: 43200
    clear_s: 64800
    params: { crash_period_s: 600, boot_time_s: 45, jitter_s: 30 }
"""


def _streams(stream: str) -> Any:
    return generator_for(stream, base_seed=SEED)


@pytest.fixture(scope="module")
def catalog() -> SensorCatalog:
    return load_sensor_catalog(REPO_ROOT / "catalog" / "sensors")


@pytest.fixture(scope="module")
def schedule(catalog, tmp_path_factory) -> SensorFaultSchedule:
    path = tmp_path_factory.mktemp("schedule") / "crash_loops.yaml"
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


def _boots(fleet: ScheduledFleet) -> dict[str, tuple[BootRecord, ...]]:
    return {node.edge_node_id: node.driver.boots for node in fleet.nodes}


def _events(fleet: ScheduledFleet) -> list[DeviceBooted]:
    """The boot records of the day as the boot events the fleet reads, in order.

    A node of this package has no firmware and no OTA slot, and the event
    of the fleet needs all three, so the test gives one of each.
    """
    events = []
    for boots in _boots(fleet).values():
        for boot in boots:
            record = boot.record()
            events.append(
                DeviceBooted(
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
            )
    return sorted(events, key=lambda event: event.order)


def _signals(fleet: ScheduledFleet) -> list[CrashLoopSignal]:
    detector = CrashLoopDetector()
    raised = [detector.observe(event) for event in _events(fleet)]
    return [signal for signal in raised if signal is not None]


def _injected(run_dir: Path) -> list[InjectedFault]:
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
    # The rule of 5.9 raises the mode `crash_loop`, which stands for the
    # crash loop modes of 5.12. The day runs one of them.
    return MttdAccountant(
        config=MttdConfig(grace_s=QUARTER, leakage_is_fatal=True),
        compatible_modes={CRASH_LOOP_MODE_ID: [WATCHDOG_RESET_MODE_ID]},
    )


@pytest.fixture(scope="module")
def run_dir(catalog, schedule, day, tmp_path_factory) -> Path:
    fleet, _ = day
    path = tmp_path_factory.mktemp("run")
    write_fault_run_files(path, schedule, catalog, node_detectable_from=fleet.detectable_from())
    return path


def test_each_node_boots_once_at_the_start_and_once_after_each_crash(day):
    fleet, _ = day
    boots = _boots(fleet)

    assert {node: len(records) for node, records in boots.items()} == {"line-01": 37, "line-02": 37}
    for records in boots.values():
        assert records[0].reset_reason is ResetReason.POWERON
        assert {record.reset_reason for record in records[1:]} == {ResetReason.TASK_WDT}
        assert [record.boot_count for record in records] == list(range(1, 38))
    # The fast loop is a crash loop by the count of the node itself, from
    # its sixth boot. The slow one never is.
    assert [boots[node][-1].crash_loop_count for node in NODES] == [1, 0]
    first = next(record for record in boots["line-01"] if record.crash_loop_count == 1)
    assert (first.boot_count, round(first.at_s, 3)) == (6, 22023.947)


def test_the_registry_of_the_fleet_holds_the_counts_the_nodes_report(day):
    fleet, _ = day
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
    events = _events(fleet)

    registry.replay(events)

    assert len(events) == 74
    assert {
        record.device_id: (record.boot_count, record.crash_loop_count, record.brownout_count)
        for record in registry.records()
    } == {"line-01": (37, 1, 0), "line-02": (37, 0, 0)}
    last = {node: boots[-1].at_s for node, boots in _boots(fleet).items()}
    assert {record.device_id: record.last_seen for record in registry.records()} == last


def test_the_rule_raises_the_fast_loop_at_its_fifth_crash_and_never_the_slow_one(day):
    fleet, _ = day

    (signal,) = _signals(fleet)

    assert (signal.device_id, signal.mode_id, signal.severity_floor) == ("line-01", "crash_loop", 8)
    assert (signal.boots, signal.boot_count) == (5, 6)
    assert (round(signal.since_sim_ts, 3), round(signal.detect_sim_ts, 3)) == (
        21625.321,
        22023.947,
    )
    # The fleet raises its signal at the boot the node counts its loop at.
    boots = _boots(fleet)["line-01"]
    assert boots[signal.boot_count - 1].crash_loop_count == 1
    assert boots[signal.boot_count - 2].crash_loop_count == 0


def test_scored_from_the_answer_key_the_rule_misses_a_loop_the_two_monitors_find(day, run_dir):
    fleet, heard = day
    injected = _injected(run_dir)
    by_rule = [
        DetectedFault(
            event_id=f"crash_loop_rule-{index:04d}",
            detector_id="crash_loop_rule",
            device_id=signal.device_id,
            mode_id_guess=signal.mode_id,
            detect_sim_ts=signal.detect_sim_ts,
        )
        for index, signal in enumerate(_signals(fleet))
    ]
    chart = BirthRateMonitor(limit=BIRTHS_LIMIT)
    in_order = sorted(heard, key=lambda carried: carried.arrived_s)
    seen = [chart.observe(carried.arrived_s, carried.message) for carried in in_order]
    alarms = [found.alarm for found in seen if found is not None and found.alarm is not None]
    by_chart = [
        DetectedFault(
            event_id=f"births_per_hour_chart-{index:04d}",
            detector_id="births_per_hour_chart",
            device_id=alarm.edge_node_id,
            mode_id_guess=WATCHDOG_RESET_MODE_ID,
            detect_sim_ts=alarm.at_s,
        )
        for index, alarm in enumerate(alarms)
    ]
    uptimes = UptimeMonitor(limit_s=UPTIME_LIMIT_S)
    short = [
        raised
        for boots in _boots(fleet).values()
        for boot in boots
        if (raised := uptimes.observe(boot).alarm) is not None
    ]
    by_uptime = [
        DetectedFault(
            event_id=f"uptime_monitor-{index:04d}",
            detector_id="uptime_monitor",
            device_id=alarm.device_id,
            mode_id_guess=WATCHDOG_RESET_MODE_ID,
            detect_sim_ts=alarm.at_s,
        )
        for index, alarm in enumerate(short)
    ]

    scored = {}
    for name, detections in (("rule", by_rule), ("chart", by_chart), ("uptime", by_uptime)):
        accountant = _accountant()
        outcomes = accountant.match(injected, detections)
        (summary,) = accountant.summarize(injected, detections)
        scored[name] = (
            summary.n_injected,
            summary.n_detected,
            summary.censored_n,
            sorted(
                (
                    outcome.injected_fault_id,
                    outcome.match_kind,
                    None if outcome.latency_s is None else round(outcome.latency_s, 3),
                )
                for outcome in outcomes
            ),
        )

    # Each fault shows at its first crash, which is where its time to
    # detect is counted from.
    assert [(fault.instance_id, round(fault.detectable_from_sim_ts, 3)) for fault in injected] == [
        (FAST, 21605.321),
        (SLOW, 43214.227),
    ]
    # Injected, detected, never detected, and the outcome of each fault.
    assert scored["rule"] == (
        2,
        1,
        1,
        [(FAST, "true_positive", 418.626), (SLOW, "miss", None)],
    )
    assert scored["chart"] == (
        2,
        2,
        0,
        [(FAST, "true_positive", 215.374), (SLOW, "true_positive", 1233.635)],
    )
    assert scored["uptime"] == (
        2,
        2,
        0,
        [(FAST, "true_positive", 121.97), (SLOW, "true_positive", 637.818)],
    )
    # The monitor alarms at the third boot of each node, its second after a
    # crash, on the first uptime the loop cut short.
    assert [(alarm.device_id, alarm.boot_count, round(alarm.uptime_s, 3)) for alarm in short] == [
        ("line-01", 3, 81.97),
        ("line-02", 3, 547.818),
    ]
    # No detector raises an alarm that no fault answers.
    assert [len(detections) for detections in (by_rule, by_chart, by_uptime)] == [1, 2, 2]
