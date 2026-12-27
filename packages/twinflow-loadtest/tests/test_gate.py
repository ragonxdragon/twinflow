"""A4-GATE-01: a knee against a committed one, inside a band that was measured."""

from __future__ import annotations

from pathlib import Path

import pytest

from twinflow.loadtest import (
    CRITERIA,
    Baseline,
    BaselineEntry,
    LoadTestError,
    Repeatability,
    ScalingReport,
    compare_to_baseline,
    measure_spread,
)
from twinflow.loadtest.cli import main

from .test_report import HARDWARE, report, sample, slow

LATENCY, TRACKING = CRITERIA


def curve(knee_at: int, achieved: float) -> ScalingReport:
    """A curve whose two knees are both at `knee_at`."""
    return report(
        sample(1), slow(knee_at, 2000.0, offered_eps=2.0 * achieved, achieved_eps=achieved)
    )


def baseline(of: ScalingReport) -> Baseline:
    knees = {name: knee for name in CRITERIA if (knee := of.knee(name)) is not None}
    entry = BaselineEntry(hardware_id=HARDWARE.id, topology="garage", manifest={}, knees=knees)
    return Baseline(entries=(entry,))


#: Ten runs whose device count and rate each have a standard deviation of one unit.
UNIT = 0.9**0.5
REPEATS = [curve(100, 500.0 + sign * UNIT) for sign in (1, -1) * 5]


def band() -> Repeatability:
    spread = measure_spread(REPEATS)
    unit = spread.spreads[LATENCY].model_copy(update={"device_count_sd": 1.0})
    return Repeatability(
        entries=(spread.model_copy(update={"spreads": {LATENCY: unit, TRACKING: unit}}),)
    )


def test_the_spread_is_the_sample_standard_deviation() -> None:
    spread = measure_spread(REPEATS).spreads[LATENCY]
    assert (spread.runs, spread.device_count_mean, spread.device_count_sd) == (10, 100.0, 0.0)
    assert spread.achieved_eps_mean == pytest.approx(500.0)
    assert spread.achieved_eps_sd == pytest.approx(1.0)


@pytest.mark.parametrize(
    ("knee_at", "achieved", "status"),
    [
        (102, 500.0, "pass"),
        (98, 502.0, "pass"),
        (103, 500.0, "pass"),
        (104, 500.0, "fail"),
        (96, 500.0, "fail"),
        (100, 504.0, "fail"),
        (100, 496.0, "fail"),
    ],
)
def test_two_deviations_pass_and_four_fail_either_way(
    knee_at: int, achieved: float, status: str
) -> None:
    results = compare_to_baseline(curve(knee_at, achieved), baseline(curve(100, 500.0)), band())
    assert [result.status for result in results] == [status, status]


def test_with_no_band_or_no_baseline_the_gate_reports() -> None:
    far = curve(10, 50.0)
    for committed, spread in (
        (baseline(curve(100, 500.0)), None),
        (None, band()),
        (None, None),
        (baseline(curve(100, 500.0)), Repeatability(entries=())),
    ):
        assert {result.status for result in compare_to_baseline(far, committed, spread)} == {
            "report"
        }


def test_another_machine_or_topology_has_no_baseline_here() -> None:
    other = curve(10, 50.0).model_copy(update={"topology": "growth"})
    results = compare_to_baseline(other, baseline(curve(100, 500.0)), band())
    assert {result.status for result in results} == {"report"}


def test_a_knee_that_is_gone_fails() -> None:
    results = compare_to_baseline(report(sample(1)), baseline(curve(100, 500.0)), band())
    assert {result.status for result in results} == {"fail"}
    assert "no knee" in results[0].detail


def test_a_simulated_curve_is_refused() -> None:
    simulated = curve(100, 500.0).model_copy(update={"source": "simulated"})
    with pytest.raises(LoadTestError, match="no evidence"):
        compare_to_baseline(simulated, None, None)
    with pytest.raises(LoadTestError, match="simulated"):
        measure_spread([*REPEATS[:9], simulated])


def test_a_band_needs_ten_runs_of_one_system() -> None:
    with pytest.raises(LoadTestError, match="9 runs"):
        measure_spread(REPEATS[:9])
    other = REPEATS[0].model_copy(update={"manifest": {"broker": "sha256:other"}})
    with pytest.raises(LoadTestError, match="differ"):
        measure_spread([*REPEATS[:9], other])


def test_a_criterion_some_run_never_broke_has_no_spread() -> None:
    runs = [*REPEATS[:9], report(sample(1), slow(100, 2000.0))]
    assert set(measure_spread(runs).spreads) == {LATENCY}


def test_the_command_line_reads_reports_and_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "report.json"
    curve(100, 500.0).to_json(path)
    gate = ["gate", str(path), "--benchmarks", str(tmp_path)]
    assert main(["knee", str(path)]) == 0
    assert "at 100 devices" in capsys.readouterr().out
    assert main(gate) == 0
    assert capsys.readouterr().out.startswith("REPORT")

    (tmp_path / "baseline.json").write_text(baseline(curve(100, 500.0)).model_dump_json())
    (tmp_path / "repeatability.json").write_text(band().model_dump_json())
    assert main(gate) == 0
    assert capsys.readouterr().out.startswith("PASS")
    curve(50, 500.0).to_json(path)
    assert main(gate) == 1
    assert "moved down from 100 to 50" in capsys.readouterr().out

    path.write_text("{}")
    assert main(gate) == 2
    assert main(["knee", str(tmp_path / "absent.json")]) == 2
