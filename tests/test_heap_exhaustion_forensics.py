"""The heap figure of a node in a panic loop reaches the fleet, and its rule is scored.

`twinflow.sensors` has an edge node in a `panic_loop` or a `heap_leak` report
the reason `panic` and a `free_heap_min_bytes` at each boot.
`twinflow.fleet` holds the heap exhaustion rule of docs/design/iot-fleet.md
5.9 in `HeapExhaustionDetector`. This file runs a day of three edge nodes,
one in a heap leak, one in a panic loop whose heap stays where it was, and
one in a watchdog loop, hands the boot records to the fleet as boot events,
and scores the crash loop rule and the heap rule against the answer key.

The file sits at the root because the sensors package and the fleet
package do not import each other.

5.9 says the low-water mark "trends down" and names no test. The detector
runs a Mann-Kendall test over the last ten panic boots, again at every
boot. The second half of this file counts what that costs: how many of 200
panic loops with a flat heap raise the signal, and how many of 200 leaks.
It counts the same for a detector that waits for the test to find the fall
at several boots in a row, which is the `confirm` of the detector.

The heap figures are parameters of this repository and not of the design:
a first figure of 40,000 bytes, a uniform scatter of 2,000 bytes either
side, and a fall of 400 bytes a crash for the leak.
"""

from __future__ import annotations

import statistics
from pathlib import Path
from typing import Any, cast

import pytest

from twinflow.fleet import (
    CRASH_LOOP_MODE_ID,
    HEAP_EXHAUSTION_MODE_ID,
    CrashLoopDetector,
    CrashLoopSignal,
    DetectedFault,
    DeviceBooted,
    HeapExhaustionDetector,
    HeapExhaustionSignal,
    InjectedFault,
    MttdAccountant,
    MttdConfig,
)
from twinflow.kernel import SimClock, SimInstant
from twinflow.rng import generator_for
from twinflow.sensors import (
    HEAP_LEAK_MODE_ID,
    PANIC_LOOP_MODE_ID,
    WATCHDOG_RESET_MODE_ID,
    BootLog,
    BootRecord,
    DevicePlacement,
    FaultInstance,
    ResetReason,
    SampleContext,
    ScheduledFleet,
    SensorCatalog,
    SensorFaultSchedule,
    down_windows,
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
LEAK, FLAT, WATCHDOG = (
    "F-DEV-CRASHLOOP.0001",
    "F-DEV-CRASHLOOP.0002",
    "F-DEV-CRASHLOOP.0003",
)
#: 2026-01-01T00:00:00Z.
EPOCH_MS = 1_767_225_600_000
#: Two vibration sensors below each node.
PLACEMENTS = tuple(
    DevicePlacement(f"m{motor:02d}-vib", "vibration_velocity_iso", NODES[(motor - 1) // 2])
    for motor in range(1, 7)
)
CRASH = {"crash_period_s": 100.0, "boot_time_s": 20.0, "jitter_s": 10.0}
HEAP = {"free_heap_min_bytes": 40_000, "heap_jitter_bytes": 2_000}
DROP_BYTES = 400

SCHEDULE = """\
format: 1
faults: []
node_faults:
  - instance_id: F-DEV-CRASHLOOP.0001
    edge_node_id: line-01
    mode_id: heap_leak
    onset_s: 21600
    clear_s: 25200
    params:
      crash_period_s: 100
      boot_time_s: 20
      jitter_s: 10
      free_heap_min_bytes: 40000
      heap_drop_bytes: 400
      heap_jitter_bytes: 2000
  - instance_id: F-DEV-CRASHLOOP.0002
    edge_node_id: line-02
    mode_id: panic_loop
    onset_s: 43200
    clear_s: 46800
    params:
      crash_period_s: 100
      boot_time_s: 20
      jitter_s: 10
      free_heap_min_bytes: 40000
      heap_jitter_bytes: 2000
  - instance_id: F-DEV-CRASHLOOP.0003
    edge_node_id: line-03
    mode_id: watchdog_reset
    onset_s: 64800
    clear_s: 68400
    params: { crash_period_s: 100, boot_time_s: 20, jitter_s: 10 }
"""


def _streams(stream: str) -> Any:
    return generator_for(stream, base_seed=SEED)


@pytest.fixture(scope="module")
def catalog() -> SensorCatalog:
    return load_sensor_catalog(REPO_ROOT / "catalog" / "sensors")


@pytest.fixture(scope="module")
def schedule(catalog, tmp_path_factory) -> SensorFaultSchedule:
    path = tmp_path_factory.mktemp("schedule") / "panic_loops.yaml"
    path.write_text(SCHEDULE, encoding="utf-8")
    return load_fault_schedule(path, catalog, edge_nodes=NODES)


def _day(catalog: SensorCatalog, schedule: SensorFaultSchedule) -> ScheduledFleet:
    """A day of the fleet, a sample each quarter hour."""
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
    fleet.start()
    for step in range(1, 97):
        at_s = step * QUARTER
        while (change_s := fleet.next_change_s) is not None and change_s <= at_s:
            run.advance_to(SimInstant(int(change_s * 1_000)))
            fleet.change()
        run.advance_to(SimInstant(int(at_s * 1_000)))
        fleet.sample(SampleContext(at_s=at_s, state="running", environment=18.0))
        fleet.flush()
    return fleet


@pytest.fixture(scope="module")
def day(catalog, schedule) -> ScheduledFleet:
    return _day(catalog, schedule)


def _boots(fleet: ScheduledFleet) -> dict[str, tuple[BootRecord, ...]]:
    return {node.edge_node_id: node.driver.boots for node in fleet.nodes}


def _event(boot: BootRecord) -> DeviceBooted:
    """One boot record as the boot event the fleet reads.

    A node of the sensors package has no firmware and no OTA slot, and the
    event of the fleet needs all three, so the test gives one of each.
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
        uptime_before_reset_s=record["uptime_before_reset_s"],
        free_heap_min_bytes=record["free_heap_min_bytes"],
    )


def _events(fleet: ScheduledFleet) -> list[DeviceBooted]:
    events = [_event(boot) for boots in _boots(fleet).values() for boot in boots]
    return sorted(events, key=lambda event: event.order)


def _crash_loops(fleet: ScheduledFleet) -> list[CrashLoopSignal]:
    detector = CrashLoopDetector()
    raised = [detector.observe(event) for event in _events(fleet)]
    return [signal for signal in raised if signal is not None]


def _heap_signals(fleet: ScheduledFleet) -> list[HeapExhaustionSignal]:
    detector = HeapExhaustionDetector()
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


@pytest.fixture(scope="module")
def run_dir(catalog, schedule, day, tmp_path_factory) -> Path:
    path = tmp_path_factory.mktemp("run")
    write_fault_run_files(path, schedule, catalog, node_detectable_from=day.detectable_from())
    return path


def _scored(
    injected: list[InjectedFault],
    detections: list[DetectedFault],
    compatible_modes: dict[str, list[str]],
) -> list[tuple[str | None, str, float | None]]:
    accountant = MttdAccountant(
        config=MttdConfig(grace_s=QUARTER, leakage_is_fatal=True),
        compatible_modes=compatible_modes,
    )
    return sorted(
        (
            (
                outcome.injected_fault_id,
                outcome.match_kind,
                None if outcome.latency_s is None else round(outcome.latency_s, 3),
            )
            for outcome in accountant.match(injected, detections)
        ),
        key=lambda scored: (scored[0] or "", scored[1]),
    )


# The day of three loops.


def test_the_two_panic_modes_report_panic_and_a_heap_figure_and_the_watchdog_loop_none(day):
    boots = _boots(day)

    assert {node: len(records) for node, records in boots.items()} == dict.fromkeys(NODES, 37)
    reasons = {node: {record.reset_reason for record in boots[node][1:]} for node in NODES}
    assert reasons == {
        "line-01": {ResetReason.PANIC},
        "line-02": {ResetReason.PANIC},
        "line-03": {ResetReason.TASK_WDT},
    }
    assert all(records[0].free_heap_min_bytes is None for records in boots.values())
    assert {record.free_heap_min_bytes for record in boots["line-03"]} == {None}
    leak = [cast(int, record.free_heap_min_bytes) for record in boots["line-01"][1:]]
    flat = [cast(int, record.free_heap_min_bytes) for record in boots["line-02"][1:]]
    assert leak[:6] == [39_784, 40_483, 37_470, 39_546, 40_030, 37_071]
    assert flat[:6] == [40_350, 38_969, 41_035, 40_508, 40_492, 39_651]
    # The leak ends the hour 13,231 bytes under its first figure, and the
    # flat heap stays inside its scatter.
    assert (leak[-1], min(flat), max(flat)) == (26_553, 38_061, 41_911)


def test_a_boot_event_carries_the_uptime_and_the_heap_figure_of_its_record(day):
    boots = _boots(day)
    events = _events(day)

    assert len(events) == 111
    by_key = {(event.device_id, event.boot_count): event for event in events}
    for node, records in boots.items():
        for record in records:
            event = by_key[(node, record.boot_count)]
            assert event.free_heap_min_bytes == record.free_heap_min_bytes
            assert event.uptime_before_reset_s == record.uptime_before_reset_s


def test_the_crash_loop_rule_raises_the_three_loops_and_gives_them_one_mode(day):
    signals = _crash_loops(day)

    # Each at the sixth boot of its node, the fifth after a crash. The rule
    # reads the reason of a boot and not its heap, so a leak, a code defect,
    # and a watchdog loop are one mode to it.
    assert [(signal.device_id, signal.mode_id, signal.boot_count) for signal in signals] == [
        ("line-01", "crash_loop", 6),
        ("line-02", "crash_loop", 6),
        ("line-03", "crash_loop", 6),
    ]


def test_the_heap_rule_raises_the_leak_twice_and_neither_loop_whose_heap_does_not_fall(day):
    signals = _heap_signals(day)

    assert [
        (signal.device_id, signal.mode_id, signal.boots, signal.first_bytes, signal.last_bytes)
        for signal in signals
    ] == [
        ("line-01", "heap_leak", 10, 39_546, 33_721),
        ("line-01", "heap_leak", 10, 33_757, 31_430),
    ]
    assert [(round(signal.detect_sim_ts, 3), round(signal.p_value, 4)) for signal in signals] == [
        (22829.514, 0.0286),
        (24025.836, 0.0466),
    ]
    # The first is the fourteenth boot of the node and the second its
    # twenty-sixth: between them a boot found the last ten marks did not
    # fall, which arms the rule again.
    counts = {record.at_s: record.boot_count for record in _boots(day)["line-01"]}
    assert [counts[signal.detect_sim_ts] for signal in signals] == [14, 26]


def test_scored_from_the_answer_key_the_heap_rule_names_the_leak_after_the_crash_loop_rule(
    day, run_dir
):
    """The crash loop rule is scored on the three loops, and the heap rule on the leak."""
    injected = _injected(run_dir)
    by_loop = [
        DetectedFault(
            event_id=f"crash_loop_rule-{index:04d}",
            detector_id="crash_loop_rule",
            device_id=signal.device_id,
            mode_id_guess=signal.mode_id,
            detect_sim_ts=signal.detect_sim_ts,
        )
        for index, signal in enumerate(_crash_loops(day))
    ]
    by_heap = [
        DetectedFault(
            event_id=f"heap_exhaustion_rule-{index:04d}",
            detector_id="heap_exhaustion_rule",
            device_id=signal.device_id,
            mode_id_guess=signal.mode_id,
            detect_sim_ts=signal.detect_sim_ts,
        )
        for index, signal in enumerate(_heap_signals(day))
    ]

    # The mode `crash_loop` stands for the crash loop modes of 5.12, and
    # three of the four are built.
    loops = _scored(
        injected,
        by_loop,
        {CRASH_LOOP_MODE_ID: [HEAP_LEAK_MODE_ID, PANIC_LOOP_MODE_ID, WATCHDOG_RESET_MODE_ID]},
    )
    # The heap rule is for the leak alone. A signal on another node would
    # be scored as a false positive.
    leaks = [fault for fault in injected if fault.mode_id == HEAP_LEAK_MODE_ID]
    heaps = _scored(leaks, by_heap, {HEAP_EXHAUSTION_MODE_ID: [HEAP_LEAK_MODE_ID]})

    # Each fault shows at its first crash, which is where its time to
    # detect is counted from.
    assert [
        (fault.instance_id, fault.mode_id, round(fault.detectable_from_sim_ts, 3))
        for fault in injected
    ] == [
        (LEAK, "heap_leak", 21605.321),
        (FLAT, "panic_loop", 43204.742),
        (WATCHDOG, "watchdog_reset", 64807.656),
    ]
    assert loops == [
        (LEAK, "true_positive", 418.626),
        (FLAT, "true_positive", 422.934),
        (WATCHDOG, "true_positive", 415.857),
    ]
    # The leak is named 805.567 s after the loop is raised. The accountant
    # gives a fault one detection, so the second signal of the leak is a
    # false positive.
    assert heaps == [(None, "false_positive", None), (LEAK, "true_positive", 1224.193)]
    named, raised = _heap_signals(day)[0], _crash_loops(day)[0]
    assert (named.device_id, raised.device_id) == ("line-01", "line-01")
    assert round(named.detect_sim_ts - raised.detect_sim_ts, 3) == 805.567
    assert {detection.device_id for detection in by_heap} == {"line-01"}


# What the test at every boot costs.


def _loop(mode_id: str, number: int, **params: float) -> list[DeviceBooted]:
    """The boot events of one hour of a panic loop, a fault instance of its own."""
    given = {**CRASH, **HEAP, **params}
    fault = FaultInstance(
        f"F-DEV-CRASHLOOP.{number:04d}", mode_id, HOUR, 2 * HOUR, tuple(sorted(given.items()))
    )
    log = BootLog("line-01")
    log.boot(0.0, ResetReason.POWERON)
    return [
        _event(
            log.boot(
                window.up_s,
                ResetReason.PANIC,
                reset_at_s=window.down_s,
                free_heap_min_bytes=window.free_heap_min_bytes,
            )
        )
        for window in down_windows(fault, _streams, until_s=DAY)
    ]


def _sweep(
    mode_id: str, *, alpha: float = 0.05, window: int = 10, confirm: int = 1, **params: float
):
    """Of 200 loops: how many raise the signal, how many signals, and the first boot of each."""
    first: list[int] = []
    signals = 0
    for number in range(1, 201):
        detector = HeapExhaustionDetector(window=window, alpha=alpha, confirm=confirm)
        raised = [
            index
            for index, event in enumerate(_loop(mode_id, number, **params), start=1)
            if detector.observe(event) is not None
        ]
        signals += len(raised)
        first.extend(raised[:1])
    return len(first), signals, first


def test_a_flat_heap_raises_the_signal_in_81_loops_of_200_at_the_default_level():
    assert len(_loop(PANIC_LOOP_MODE_ID, 1)) == 36

    loops, signals, first = _sweep(PANIC_LOOP_MODE_ID)

    # A code defect, by 5.9, and the rule calls it a leak: the test is run
    # at 34 of the 36 boots of a loop, each with a chance of its own.
    assert (loops, signals) == (81, 99)
    assert (min(first), statistics.median(first), max(first)) == (5, 20, 36)


def test_a_stricter_level_or_a_longer_window_raises_fewer_flat_loops_and_not_none():
    found = {
        name: (loops, statistics.median(first))
        for name, (loops, _, first) in {
            "a level of 0.01": _sweep(PANIC_LOOP_MODE_ID, alpha=0.01),
            "a window of 20": _sweep(PANIC_LOOP_MODE_ID, window=20),
            "a window of 36": _sweep(PANIC_LOOP_MODE_ID, window=36),
        }.items()
    }

    # The loops of 200 that raise the signal, and the median boot of the first.
    assert found == {
        "a level of 0.01": (22, 25.5),
        "a window of 20": (45, 19),
        "a window of 36": (31, 10),
    }


def _confirmed(drop_bytes: int | None = None, **given: int) -> tuple[int, int, float]:
    """Loops of 200 raised, their signals, and the median boot of the first."""
    if drop_bytes is None:
        loops, signals, first = _sweep(PANIC_LOOP_MODE_ID, **given)
    else:
        loops, signals, first = _sweep(HEAP_LEAK_MODE_ID, heap_drop_bytes=drop_bytes, **given)
    return loops, signals, statistics.median(first)


def test_a_fall_confirmed_at_three_boots_in_a_row_raises_15_flat_loops_and_loses_slow_leaks():
    assert _confirmed(confirm=3) == (15, 15, 24)

    # The leak of 400 bytes a crash is still raised in every loop, three
    # boots later at the median, and the 200 leaks still raise 449 signals.
    assert _confirmed(400, confirm=3) == (200, 449, 12)
    # A window of ten boots does not hold a slower fall for three boots in
    # a row: 197 of these are raised with no wait.
    assert _confirmed(200, confirm=3) == (151, 198, 18)


def test_with_a_window_of_twenty_boots_the_wait_keeps_every_leak_and_raises_each_once():
    found = {
        (confirm, drop_bytes): _confirmed(drop_bytes, window=20, confirm=confirm)
        for confirm in (3, 5)
        for drop_bytes in (200, 400)
    }

    assert _confirmed(window=20, confirm=3) == (12, 12, 21.5)
    assert found[3, 200] == (200, 239, 16)
    assert found[3, 400] == (200, 200, 12)
    # A wait of five boots finds every leak, at a median boot five later
    # than the 13 and the 9 of the rule with no wait.
    assert found[5, 200] == (200, 215, 18)
    assert found[5, 400] == (200, 200, 14)
    # No flat loop of the 200 is raised, which a level or a window alone
    # does not reach.
    loops, signals, first = _sweep(PANIC_LOOP_MODE_ID, window=20, confirm=5)
    assert (loops, signals, first) == (0, 0, [])


def test_a_wait_of_five_boots_still_misses_the_slowest_leak_in_60_loops_of_200():
    loops, signals, first = _sweep(HEAP_LEAK_MODE_ID, heap_drop_bytes=100, window=20, confirm=5)

    assert (loops, signals, min(first), statistics.median(first)) == (140, 156, 11, 24)


def test_a_leak_a_fifth_of_the_scatter_a_crash_is_raised_in_every_loop_by_its_eighteenth_boot():
    loops, signals, first = _sweep(HEAP_LEAK_MODE_ID, heap_drop_bytes=DROP_BYTES)

    assert (loops, min(first), statistics.median(first), max(first)) == (200, 5, 9, 18)
    # A window of ten boots does not hold the fall at every boot, so one
    # leak raises its signal more than three times.
    assert signals == 667


@pytest.mark.parametrize(
    ("drop_bytes", "found", "median_boot"),
    [(100, 164, 17), (200, 197, 13), (800, 200, 7), (2_000, 200, 5)],
)
def test_a_slower_leak_is_found_later_and_a_slow_enough_one_not_always(
    drop_bytes, found, median_boot
):
    loops, _, first = _sweep(HEAP_LEAK_MODE_ID, heap_drop_bytes=drop_bytes)

    assert (loops, statistics.median(first)) == (found, median_boot)
