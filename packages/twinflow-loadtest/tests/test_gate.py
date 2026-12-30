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
    middle_baseline,
    read_baseline,
    read_repeatability,
    write_benchmarks,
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


def test_the_baseline_is_the_lower_middle_knee_of_the_runs() -> None:
    runs = [curve(knee_at, 500.0) for knee_at in (90, 90, 90, 90, 100, 110, 110, 110, 110, 110)]
    entry = middle_baseline(runs)
    assert entry.knees[LATENCY].device_count == 100
    assert entry.knees[LATENCY] in [run.knee(LATENCY) for run in runs]


def test_new_files_replace_their_own_entry_and_keep_the_others(tmp_path: Path) -> None:
    other = [run.model_copy(update={"topology": "growth"}) for run in REPEATS]
    write_benchmarks(other, tmp_path)
    write_benchmarks(REPEATS, tmp_path)
    write_benchmarks([curve(200, 900.0 + step) for step in range(10)], tmp_path)

    committed, spreads = (
        read_baseline(tmp_path / "baseline.json"),
        read_repeatability(tmp_path / "repeatability.json"),
    )
    assert committed is not None and spreads is not None
    assert [entry.topology for entry in committed.entries] == ["growth", "garage"]
    assert [entry.topology for entry in spreads.entries] == ["growth", "garage"]
    assert committed.entries[1].knees[LATENCY].device_count == 200
    assert {result.status for result in compare_to_baseline(REPEATS[0], committed, spreads)} == {
        "fail"
    }


def test_the_baseline_command_writes_what_the_gate_command_reads(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    paths = []
    for index, run in enumerate(REPEATS):
        paths.append(str(tmp_path / f"run-{index}.json"))
        run.to_json(Path(paths[-1]))
    where = ["--benchmarks", str(tmp_path / "benchmarks")]

    assert main(["baseline", *paths, *where]) == 0
    assert main(["gate", paths[0], *where]) == 0
    assert capsys.readouterr().out.count("PASS") == 2
    assert main(["baseline", *paths[1:], *where]) == 2


def test_a_run_against_no_certificates_ends_with_a_reason(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("twinflow.loadtest.cli.this_machine", lambda prefix: HARDWARE)
    facility = Path(__file__).resolve().parents[3] / "profiles" / "micro_fulfillment.yaml"
    missing = str(tmp_path / "none")
    command = (
        ["run", "--devices", "1,2", "--rate-hz", "1", "--duration-s", "1", "--payload-bytes", "64"]
        + ["--publisher-certs", missing, "--historian-certs", missing]
        + ["--facility", str(facility), "--topology", "t", "--out", str(tmp_path / "out.json")]
    )
    assert main(command) == 2
    assert "ca_certs names" in capsys.readouterr().err
    assert main([*command, "--broker-pid", "0"]) == 2
    assert "0 is not a process id" in capsys.readouterr().err
    assert not (tmp_path / "out.json").exists()
