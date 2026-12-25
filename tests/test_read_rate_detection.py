"""A p-chart per portal on a fleet where the read rate of some portals degrades.

docs/design/variability-and-faults.md C.4 names a p-chart per portal as the
detector of F-DEV-READRATE, and docs/design/iot-fleet.md 3.1 gives the mode
the signature "p-chart on reads per expected pass drops below LCL for one
portal only". `twinflow.sensors.read_rate` holds the fault and
`twinflow.lss` the chart. This file runs six portals for 97 hours, fits a
chart to the first 25 hours of each, and scores what the chart finds on the
other 72 against the answer key.

The file sits at the root because the sensors package and the LSS package
do not import each other.

The portals are the first six `tools/measure_read_rate.py` draws at seed
11, each with the read probability its geometry gives. A chart point is one
hour of 200 passes, one every 18 s, which is the subgroup of that tool. The
cadence is this test's own: nothing in the design sets how often a pallet
passes a portal.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any, cast

import pytest

from twinflow.fleet import (
    DetectedFault,
    InjectedFault,
    LeakageError,
    MttdAccountant,
    MttdConfig,
)
from twinflow.lss import ChartFit, ChartSpec, ControlChart, Violation
from twinflow.rng import generator_for
from twinflow.sensors import (
    DEGRADED_READ_RATE_MODE_ID,
    DegradedPortal,
    FaultInstance,
    ObservedPass,
    draw_passes,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
TOOL = REPO_ROOT / "tools" / "measure_read_rate.py"
SEED = 11
HOUR = 3600.0
#: A chart point is one hour of 200 passes.
SUBGROUP = 200
PASS_EVERY_S = HOUR / SUBGROUP
BASELINE_HOURS = 25
HOURS = 97
STEP, RAMP, SMALL = "F-DEV-READRATE.0001", "F-DEV-READRATE.0002", "F-DEV-READRATE.0003"


def _load() -> Any:
    spec = importlib.util.spec_from_file_location("measure_read_rate", TOOL)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


tool = _load()


def _fault(instance_id: str, onset_h: float, delta_rate: float, ramp_h: float) -> FaultInstance:
    return FaultInstance(
        instance_id,
        DEGRADED_READ_RATE_MODE_ID,
        onset_h * HOUR,
        None,
        (("delta_rate", delta_rate), ("ramp_h", ramp_h)),
    )


#: A step on the portal that reads best, a ramp of a day on one that reads
#: half its passes, and a step too small to put one point under the limit.
FAULTS = {
    "portal-02": _fault(STEP, 40.0, 0.10, 0.0),
    "portal-01": _fault(RAMP, 30.0, 0.20, 24.0),
    "portal-05": _fault(SMALL, 40.0, 0.05, 0.0),
}


def _streams(stream: str) -> Any:
    return generator_for(stream, base_seed=SEED)


Run = dict[str, tuple[DegradedPortal, list[ObservedPass]]]


def _run(faults: dict[str, FaultInstance]) -> Run:
    """The 97 hours of each portal, a pass every 18 s."""
    run = {}
    for portal in tool.build_fleet(seed=SEED, portals=6):
        portal_id = portal.portal_id
        fault = faults.get(portal_id)
        degraded = DegradedPortal(
            portal_id, portal.model(), [] if fault is None else [fault], _streams
        )
        rng = generator_for(f"sensor.rfid_read.{portal_id}.rounds", base_seed=SEED)
        rounds = draw_passes(rng, degraded.model, HOURS * SUBGROUP)
        run[portal_id] = (
            degraded,
            [
                degraded.observe(index * PASS_EVERY_S, int(reads))
                for index, reads in enumerate(rounds)
            ],
        )
    return run


@pytest.fixture(scope="module")
def run() -> Run:
    return _run(FAULTS)


@pytest.fixture(scope="module")
def clean() -> Run:
    return _run({})


def _counts(passes: list[ObservedPass]) -> list[int]:
    """The passes read in each hour."""
    return [
        sum(one.read for one in passes[hour * SUBGROUP : (hour + 1) * SUBGROUP])
        for hour in range(HOURS)
    ]


def _chart(portal_id: str, counts: list[int]) -> tuple[ChartFit, list[Violation]]:
    """A p-chart fitted to the first 25 hours, and what it finds low after them."""
    chart = ControlChart(
        ChartSpec(
            chart_id=f"read-rate-{portal_id}",
            chart_type="p",
            data_type="binary",
            rule_sets=("nelson",),
        )
    )
    fit = chart.fit(counts[:BASELINE_HOURS], sizes=SUBGROUP)
    # A point is plotted when the last pass of its hour is in.
    times = [hour * HOUR + (SUBGROUP - 1) * PASS_EVERY_S for hour in range(HOURS)]
    found = [
        violation
        for violation in chart.evaluate(counts, fit, sizes=SUBGROUP, sim_times=times)
        if violation.direction in ("below", "trend_down")
        and violation.evidence_window.start_index >= BASELINE_HOURS
    ]
    return fit, sorted(found, key=lambda violation: violation.evidence_window.end_index)


def _low(run_: Run, portal_id: str) -> list[tuple[str, int, int]]:
    """The rule and the hours of each low finding of one portal, in the order they end."""
    _, found = _chart(portal_id, _counts(run_[portal_id][1]))
    return [
        (
            violation.rule_id,
            violation.evidence_window.start_index,
            violation.evidence_window.end_index,
        )
        for violation in found
    ]


def _first_by_rule(findings: list[tuple[str, int, int]]) -> dict[str, int]:
    """The hour the first finding of each rule ends at."""
    first: dict[str, int] = {}
    for rule_id, _, end in findings:
        first.setdefault(rule_id, end)
    return first


def _plotted_s(hour: int) -> float:
    """The instant the point of one hour is plotted: its last pass."""
    return hour * HOUR + (SUBGROUP - 1) * PASS_EVERY_S


# The fleet and its charts.


def test_the_portals_are_six_with_the_read_probability_their_geometry_gives(run):
    assert {portal_id: round(portal.clean_rate, 4) for portal_id, (portal, _) in run.items()} == {
        "portal-01": 0.5126,
        "portal-02": 0.9195,
        "portal-03": 0.3832,
        "portal-04": 0.3576,
        "portal-05": 0.5133,
        "portal-06": 0.2541,
    }
    assert {len(passes) for _, passes in run.values()} == {HOURS * SUBGROUP}


def test_a_chart_is_fitted_to_the_first_25_hours_of_each_portal(run):
    fitted = {}
    for portal_id, (_, passes) in run.items():
        fit, _ = _chart(portal_id, _counts(passes))
        fitted[portal_id] = (round(fit.center_line, 4), round(fit.lcl[0], 4))

    # The center line and the lower limit of a point of 200 passes.
    assert fitted == {
        "portal-01": (0.5024, 0.3963),
        "portal-02": (0.917, 0.8585),
        "portal-03": (0.3868, 0.2835),
        "portal-04": (0.3516, 0.2503),
        "portal-05": (0.5218, 0.4158),
        "portal-06": (0.2534, 0.1611),
    }


def test_the_clean_fleet_raises_one_low_finding_in_432_chart_points(clean):
    findings = {portal_id: _low(clean, portal_id) for portal_id in clean}

    assert len(clean) * (HOURS - BASELINE_HOURS) == 432
    # Six points in a row that each fall, on a portal with no fault.
    assert findings == {
        "portal-01": [("nelson.3", 47, 52)],
        "portal-02": [],
        "portal-03": [],
        "portal-04": [],
        "portal-05": [],
        "portal-06": [],
    }


def test_a_fault_changes_no_clean_pass_and_no_portal_but_its_own(run, clean):
    for portal_id, (_, passes) in run.items():
        clean_passes = clean[portal_id][1]
        assert [one.clean_reads for one in passes] == [one.reads for one in clean_passes]
        if portal_id not in FAULTS:
            assert passes == clean_passes


# What the chart finds.


def test_a_step_puts_the_first_hour_after_its_onset_under_the_limit(run):
    portal, passes = run["portal-02"]
    counts = _counts(passes)

    # The limit is 171.7 reads in 200 passes. The four hours before the
    # onset at hour 40 are over it and the hour of the onset is under it.
    assert counts[36:42] == [176, 185, 185, 177, 162, 160]
    assert _low(run, "portal-02")[0] == ("nelson.1", 40, 40)
    assert portal.detectable_from(STEP, subgroup_passes=SUBGROUP) == 40 * HOUR
    # Over the last day 0.8233 of the passes read, against a true rate of 0.8195.
    assert round(sum(counts[-24:]) / (24 * SUBGROUP), 4) == 0.8233
    assert round(passes[-1].true_rate, 4) == 0.8195


def test_a_ramp_is_found_before_the_instant_its_answer_key_calls_it_detectable(run):
    portal, _ = run["portal-01"]
    findings = _low(run, "portal-01")
    shown = cast(float, portal.detectable_from(RAMP, subgroup_passes=SUBGROUP))

    # Two of three points beyond two deviations, and one beyond three, both
    # complete at hour 41. Over that hour the ramp takes from 0.0917 to
    # 0.1 off a rate of 0.5126, and three deviations of a point are 0.106.
    assert findings[:2] == [("nelson.5", 37, 41), ("nelson.1", 41, 41)]
    assert round(portal.fall(41 * HOUR), 4) == 0.0917
    assert round(portal.fall(_plotted_s(41)), 4) == 0.1
    assert round(3 * (portal.clean_rate * (1 - portal.clean_rate) / SUBGROUP) ** 0.5, 4) == 0.106
    # The fall alone reaches three deviations of a point at 153,806 s, which
    # is 2,624 s after the point of hour 41 is plotted.
    assert round(shown, 3) == 153806.004
    assert round(shown - _plotted_s(41), 3) == 2624.004


def test_a_step_under_the_threshold_has_no_detectable_instant_and_the_chart_finds_it(run):
    portal, passes = run["portal-05"]
    counts = _counts(passes)

    # A fall of 0.05 is under three deviations of a point, which are 0.106.
    assert portal.detectable_from(SMALL, subgroup_passes=SUBGROUP) is None
    # One point under the limit at hour 45, the sixth after the onset, then
    # the run rules: two of three beyond two deviations, four of five beyond
    # one, and nine in a row under the center line.
    assert _first_by_rule(_low(run, "portal-05")) == {
        "nelson.1": 45,
        "nelson.5": 47,
        "nelson.6": 55,
        "nelson.2": 57,
    }
    assert round(sum(counts[-24:]) / (24 * SUBGROUP), 4) == 0.4617
    assert round(passes[-1].true_rate, 4) == 0.4633


def test_the_three_portals_with_no_fault_raise_nothing(run):
    assert {portal_id: _low(run, portal_id) for portal_id in run if portal_id not in FAULTS} == {
        "portal-03": [],
        "portal-04": [],
        "portal-06": [],
    }


# Scored from the answer key.


def _alarms(run_: Run) -> list[DetectedFault]:
    """One alarm a portal: its first low finding, at the instant its last point is plotted."""
    alarms = []
    for portal_id in run_:
        findings = _low(run_, portal_id)
        if findings:
            alarms.append(
                DetectedFault(
                    event_id=f"read_rate_p_chart-{portal_id}",
                    detector_id="read_rate_p_chart",
                    device_id=portal_id,
                    mode_id_guess=DEGRADED_READ_RATE_MODE_ID,
                    detect_sim_ts=_plotted_s(findings[0][2]),
                )
            )
    return alarms


def _injected(run_: Run) -> list[InjectedFault]:
    """The faults of the answer key that have a detectable instant."""
    injected = []
    for portal_id, (portal, _) in run_.items():
        for record in portal.ground_truth():
            shown = portal.detectable_from(record["instance_id"], subgroup_passes=SUBGROUP)
            if shown is not None:
                injected.append(
                    InjectedFault(
                        instance_id=record["instance_id"],
                        fault_id=record["fault_id"],
                        device_id=portal_id,
                        mode_id=record["mode_id"],
                        inject_sim_ts=record["onset_s"],
                        detectable_from_sim_ts=shown,
                        clear_sim_ts=record["clear_s"],
                    )
                )
    return injected


def test_the_accountant_counts_the_step_and_calls_the_ramp_leakage_and_the_small_step_false(run):
    injected = _injected(run)
    alarms = _alarms(run)
    accountant = MttdAccountant(config=MttdConfig(leakage_is_fatal=False))

    outcomes = sorted(
        (
            outcome.detected_event_id or "",
            outcome.injected_fault_id or "",
            outcome.match_kind,
            None if outcome.latency_s is None else round(outcome.latency_s, 3),
        )
        for outcome in accountant.match(injected, alarms)
    )

    # The small step is no fault to the accountant: it has no detectable
    # instant, and an injected fault of the fleet package needs one.
    assert [fault.instance_id for fault in injected] == [RAMP, STEP]
    assert [alarm.device_id for alarm in alarms] == ["portal-01", "portal-02", "portal-05"]
    assert outcomes == [
        ("", RAMP, "miss", None),
        ("read_rate_p_chart-portal-01", RAMP, "leakage", -2624.004),
        ("read_rate_p_chart-portal-02", STEP, "true_positive", 3582.0),
        ("read_rate_p_chart-portal-05", "", "false_positive", None),
    ]
    # At its default the accountant refuses the run over the alarm of the ramp.
    with pytest.raises(LeakageError, match="2624"):
        MttdAccountant().match(injected, alarms)
