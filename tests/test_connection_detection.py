"""A lost connection and a crash loop are caught from the arrivals, and scored.

`twinflow.sensors.down_windows` gives an edge node the down windows of fault
classes F-DEV-DROP and F-DEV-CRASHLOOP of docs/design/variability-and-faults.md
C.4. `twinflow.sensors.MessageGapMonitor` and `twinflow.sensors.BirthRateMonitor`
are one detector C.4 names for each. This file runs an edge node of catalog
devices through the windows for a day, hands the alarms to the accountant of
`twinflow.fleet`, and holds the outcome C.6 scores.

The file sits at the root because the sensors package and the fleet package
do not import each other.

Either fault is detectable from the first instant its node loses the
connection, which the answer key of the driver gives. Before that instant
the arrivals of a faulted node and a clean one are the same.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from twinflow.fleet import DetectedFault, InjectedFault, MttdAccountant, MttdConfig
from twinflow.kernel import SimClock, SimInstant
from twinflow.rng import generator_for
from twinflow.sensors import (
    LINK_FLAP_MODE_ID,
    WATCHDOG_RESET_MODE_ID,
    BirthRateAlarm,
    BirthRateMonitor,
    CatalogDevice,
    CatalogEdgeNode,
    DroppingEdgeNode,
    FaultInstance,
    Message,
    MessageGapAlarm,
    MessageGapMonitor,
    SampleContext,
    SensorCatalog,
    SparkplugIds,
    down_windows,
    load_sensor_catalog,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
HOUR = 3600.0
QUARTER = 900.0
SEED = 11
GROUP = "twinflow:dc-01:conveyance"
NODE = "line-01"
#: 2026-01-01T00:00:00Z.
EPOCH_MS = 1_767_225_600_000
#: A node of this fleet publishes each quarter of an hour, and the gap
#: monitor alarms on a silence of more than one and a half of those. The
#: births chart alarms on more than two births in an hour. Both limits are
#: this test's.
GAP_LIMIT_S = 1.5 * QUARTER
BIRTHS_LIMIT = 2


def _streams(stream: str) -> Any:
    return generator_for(stream, base_seed=SEED)


@pytest.fixture(scope="module")
def catalog() -> SensorCatalog:
    return load_sensor_catalog(REPO_ROOT / "catalog" / "sensors")


def _flap() -> FaultInstance:
    return FaultInstance(
        "F-DEV-DROP.0001",
        LINK_FLAP_MODE_ID,
        6 * HOUR,
        18 * HOUR,
        (("mean_down_s", 1_800.0), ("mean_up_s", 3_600.0)),
    )


def _loop() -> FaultInstance:
    return FaultInstance(
        "F-DEV-CRASHLOOP.0001",
        WATCHDOG_RESET_MODE_ID,
        6 * HOUR,
        12 * HOUR,
        (("boot_time_s", 45.0), ("crash_period_s", 600.0), ("jitter_s", 30.0)),
    )


def _day(catalog: SensorCatalog, faults: list[FaultInstance]):
    """A day of six vibration sensors below one node: the driver and the alarms of each monitor.

    The gap monitor is checked once a step, after the samples of the step.
    """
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
    windows = [
        window for fault in faults for window in down_windows(fault, _streams, until_s=24 * HOUR)
    ]
    driver = DroppingEdgeNode(node, windows)
    gaps = MessageGapMonitor(limit_s=GAP_LIMIT_S)
    births = BirthRateMonitor(limit=BIRTHS_LIMIT)
    gap_alarms: list[MessageGapAlarm] = []
    birth_alarms: list[BirthRateAlarm] = []

    def hear(at_s: float, messages: tuple[Message, ...]) -> None:
        for message in messages:
            silent = gaps.observe(at_s, message)
            if silent is not None:
                gap_alarms.append(silent)
            born = births.observe(at_s, message)
            if born is not None and born.alarm is not None:
                birth_alarms.append(born.alarm)

    hear(0.0, driver.start())
    for step in range(1, 97):
        at_s = step * QUARTER
        while driver.next_change_s is not None and driver.next_change_s <= at_s:
            change_s = driver.next_change_s
            clock.advance_to(SimInstant(int(change_s * 1_000)))
            hear(change_s, driver.change().messages)
        clock.advance_to(SimInstant(int(at_s * 1_000)))
        taken = driver.sample(SampleContext(at_s=at_s, state="running", environment=18.0))
        if taken is not None:
            hear(at_s, taken.messages)
        gap_alarms.extend(gaps.check(at_s))
    return driver, gap_alarms, birth_alarms


def _injected(driver: DroppingEdgeNode, fault: FaultInstance) -> InjectedFault:
    """The fault as scoring reads it, detectable from its first lost connection."""
    (record,) = driver.ground_truth()
    assert fault.clear_s is not None
    return InjectedFault(
        instance_id=fault.instance_id,
        fault_id=record["fault_id"],
        device_id=NODE,
        mode_id=fault.mode_id,
        inject_sim_ts=fault.onset_s,
        detectable_from_sim_ts=record["windows"][0][0],
        clear_sim_ts=fault.clear_s,
    )


def _detections(
    alarms: list[MessageGapAlarm] | list[BirthRateAlarm], detector_id: str, mode_id: str
) -> list[DetectedFault]:
    return [
        DetectedFault(
            event_id=f"{detector_id}-{index:04d}",
            detector_id=detector_id,
            device_id=alarm.edge_node_id,
            mode_id_guess=mode_id,
            detect_sim_ts=alarm.at_s,
        )
        for index, alarm in enumerate(alarms)
    ]


def test_the_gap_monitor_detects_a_flapping_link_one_step_after_it_first_drops(catalog):
    driver, gap_alarms, _ = _day(catalog, [_flap()])
    injected = _injected(driver, _flap())
    detections = _detections(gap_alarms, "message_gap_monitor", LINK_FLAP_MODE_ID)
    # Leakage is fatal: an alarm before the first lost connection raises.
    accountant = MttdAccountant(config=MttdConfig(grace_s=2 * QUARTER, leakage_is_fatal=True))

    outcomes = accountant.match([injected], detections)
    (summary,) = accountant.summarize([injected], detections)

    # The link drops at the onset, on a step. The check of that step finds a
    # silence of one step, and the check of the next finds two.
    assert injected.detectable_from_sim_ts == 6 * HOUR
    assert summary.fault_class == "F-DEV-DROP"
    assert (summary.n_injected, summary.n_detected, summary.censored_n) == (1, 1, 0)
    assert summary.mttd_mean_s == QUARTER
    # Five of the six windows are long enough to show. The third lasts 239 s
    # and falls between two steps. The accountant gives a fault one alarm and
    # scores the four that follow as false positives, though each falls
    # inside a window of the fault.
    assert len(driver.windows) == 6
    assert round(driver.windows[2].up_s - driver.windows[2].down_s) == 239
    assert [round(alarm.at_s, 1) for alarm in gap_alarms] == [
        22_500.0,
        39_600.0,
        53_006.2,
        56_700.0,
        59_400.0,
    ]
    assert [outcome.match_kind for outcome in outcomes] == ["true_positive"] + [
        "false_positive"
    ] * 4


def test_every_gap_alarm_falls_in_a_window_or_at_the_birth_that_ends_one(catalog):
    driver, gap_alarms, _ = _day(catalog, [_flap()])

    ends = {window.up_s for window in driver.windows}
    for alarm in gap_alarms:
        inside = any(window.down_s <= alarm.at_s < window.up_s for window in driver.windows)
        assert inside or alarm.at_s in ends
    # The fourth window opens and closes between two checks, so its alarm
    # comes with the birth that ends it.
    assert gap_alarms[2].at_s == driver.windows[3].up_s
    assert round(gap_alarms[2].silent_s, 1) == 1_706.2


def test_the_births_chart_detects_a_crash_loop_at_its_third_boot(catalog):
    driver, _, birth_alarms = _day(catalog, [_loop()])
    injected = _injected(driver, _loop())
    detections = _detections(birth_alarms, "births_per_hour_chart", WATCHDOG_RESET_MODE_ID)
    accountant = MttdAccountant(config=MttdConfig(grace_s=HOUR, leakage_is_fatal=True))

    outcomes = accountant.match([injected], detections)
    (summary,) = accountant.summarize([injected], detections)

    # The first crash is 16 s after the onset, and the third boot ends 1,247 s
    # after it. The chart stays over its limit while the loop runs, so the
    # one alarm is the only one.
    assert len(driver.windows) == 36
    assert round(injected.detectable_from_sim_ts - 6 * HOUR, 1) == 16.0
    (alarm,) = birth_alarms
    assert (round(alarm.at_s - 6 * HOUR, 1), alarm.births) == (1_247.0, 3)
    assert [outcome.match_kind for outcome in outcomes] == ["true_positive"]
    assert summary.fault_class == "F-DEV-CRASHLOOP"
    assert (summary.n_injected, summary.n_detected, summary.censored_n) == (1, 1, 0)
    assert summary.mttd_mean_s is not None
    assert round(summary.mttd_mean_s, 1) == 1_231.0


def test_each_monitor_misses_the_fault_of_the_other(catalog):
    flapping, _, births_of_flap = _day(catalog, [_flap()])
    looping, gaps_of_loop, _ = _day(catalog, [_loop()])

    # A boot of 45 s is no silence to a monitor with a limit of 1,350 s.
    assert gaps_of_loop == []
    # The link comes back six times in twelve hours, never three times in one.
    assert births_of_flap == []
    assert (flapping.connects, looping.connects) == (7, 37)

    missed_loop = MttdAccountant().summarize([_injected(looping, _loop())], [])
    missed_flap = MttdAccountant().summarize([_injected(flapping, _flap())], [])
    assert [(one.n_detected, one.censored_n) for one in (*missed_loop, *missed_flap)] == [
        (0, 1),
        (0, 1),
    ]


def test_a_clean_day_raises_no_alarm_from_either_monitor(catalog):
    driver, gap_alarms, birth_alarms = _day(catalog, [])

    assert (driver.connects, driver.losses) == (1, 0)
    assert gap_alarms == []
    assert birth_alarms == []
