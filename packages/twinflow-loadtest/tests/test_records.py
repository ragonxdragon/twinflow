"""The published records of a curve, against curves built by hand.

`tests/test_loadtest_record_schemas.py` holds the same records to their schemas.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from twinflow.loadtest import (
    CRITERIA,
    Baseline,
    BaselineEntry,
    LoadTestError,
    ScalingReport,
    sample_records,
    summary_records,
)
from twinflow.loadtest.cli import main
from twinflow.loadtest.records import SAMPLE_FILE, SUMMARY_FILE

from .test_report import HARDWARE, report, sample, slow

DIGEST = "sha256:" + "ab" * 32
IMAGE = f"eclipse-mosquitto:2.0.22@{DIGEST}"


def curve(achieved: float = 760.0) -> ScalingReport:
    """Slow at 40 devices, and behind the offered rate at 80."""
    made = report(sample(10), slow(40, 2000.0), slow(80, 5000.0, achieved_eps=achieved - 1))
    return made.model_copy(update={"manifest": {"broker": IMAGE, "rate_hz": "10"}})


def baseline(of: ScalingReport) -> Baseline:
    knees = {name: knee for name in CRITERIA if (knee := of.knee(name)) is not None}
    return Baseline(
        entries=(
            BaselineEntry(hardware_id=HARDWARE.id, topology="garage", manifest={}, knees=knees),
        )
    )


def test_a_sample_record_is_the_sample_with_what_it_ran_on() -> None:
    made = curve()
    records = sample_records(made, run_id="run-1")
    assert [record["device_count"] for record in records] == [10, 40, 80]
    for record, source in zip(records, made.samples, strict=True):
        assert (record["run_id"], record["topology"]) == ("run-1", "garage")
        assert record["hardware_profile"] == HARDWARE.model_dump(mode="json")
        assert record["broker"] == IMAGE
        assert record["container_digests"] == {"broker": DIGEST}
        assert {name: record[name] for name in type(source).model_fields} == source.model_dump()


def test_a_curve_that_names_no_broker_says_so() -> None:
    (record,) = sample_records(report(sample(1)), run_id="run-1")
    assert (record["broker"], record["container_digests"]) == (None, {})


def test_a_zero_of_format_1_is_a_figure_nobody_measured() -> None:
    """Format 2 has None for that, so its zero was measured and stays."""
    new = report(sample(1), sample(2, ingest_queue_depth_max=7))
    old = new.model_copy(update={"format": 1})
    for made, expected in ((new, [(0, 0), (7, 0)]), (old, [(None, None), (7, None)])):
        records = sample_records(made, run_id="run-1")
        found = [(each["ingest_queue_depth_max"], each["buffer_bytes_max"]) for each in records]
        assert found == expected


def test_a_summary_has_a_knee_for_each_criterion_and_its_fall_from_the_baseline() -> None:
    before, after = curve(achieved=701.0), curve(achieved=631.0)
    latency, tracking = summary_records(
        after, run_id="run-1", samples_ref="s.jsonl", baseline=baseline(before), baseline_ref="b"
    )
    assert latency["knee"] == {
        "criterion": CRITERIA[0],
        "device_count": 40,
        "achieved_eps": 400.0,
        "binding_resource": None,
    }
    assert (latency["regression_pct"], latency["baseline_ref"]) == (0.0, "b")
    # 700 messages a second became 630.
    assert tracking["regression_pct"] == pytest.approx(10.0)
    better = summary_records(
        before, run_id="run-1", samples_ref="s", baseline=baseline(after), baseline_ref="b"
    )[1]["regression_pct"]
    assert better == pytest.approx(-100.0 / 9.0)


def test_a_missing_knee_or_baseline_is_null_and_never_zero() -> None:
    flat = report(sample(1), sample(2))
    for record, criterion in zip(
        summary_records(
            flat, run_id="r", samples_ref="s", baseline=baseline(curve()), baseline_ref="b"
        ),
        CRITERIA,
        strict=True,
    ):
        assert record["knee"] == {
            "criterion": criterion,
            "device_count": None,
            "achieved_eps": None,
            "binding_resource": None,
        }
        assert (record["baseline_ref"], record["regression_pct"]) == ("b", None)

    elsewhere = curve().model_copy(update={"topology": "two-hosts"})
    for base in (None, baseline(elsewhere)):
        for record in summary_records(
            elsewhere, run_id="r", samples_ref="s", baseline=base, baseline_ref="b"
        ):
            assert (record["baseline_ref"], record["regression_pct"]) == (None, None)


def test_a_record_with_nothing_to_stand_on_is_refused() -> None:
    simulated = curve().model_copy(update={"source": "simulated"})
    with pytest.raises(LoadTestError, match="simulated"):
        sample_records(simulated, run_id="r")
    with pytest.raises(LoadTestError, match="simulated"):
        summary_records(simulated, run_id="r", samples_ref="s")
    with pytest.raises(LoadTestError, match="run id"):
        sample_records(curve(), run_id="")
    with pytest.raises(LoadTestError, match="samples"):
        summary_records(curve(), run_id="r", samples_ref="")
    with pytest.raises(LoadTestError, match="baseline"):
        summary_records(curve(), run_id="r", samples_ref="s", baseline=baseline(curve()))


def test_the_command_writes_both_files(tmp_path: Path) -> None:
    curve().to_json(tmp_path / "curve.json")
    benchmarks, out = tmp_path / "benchmarks", tmp_path / "records"
    benchmarks.mkdir()
    (benchmarks / "baseline.json").write_text(baseline(curve()).model_dump_json(), encoding="utf-8")
    command = ["records", str(tmp_path / "curve.json"), "--out", str(out)]
    where = ["--benchmarks", str(benchmarks)]

    assert main([*command, *where, "--run-id", ""]) == 2
    assert not out.exists()
    assert main([*command, *where, "--run-id", "run-1"]) == 0

    samples, summaries = (
        [json.loads(line) for line in (out / name).read_text(encoding="utf-8").splitlines()]
        for name in (SAMPLE_FILE, SUMMARY_FILE)
    )
    assert samples == list(sample_records(curve(), run_id="run-1"))
    assert [each["knee"]["criterion"] for each in summaries] == list(CRITERIA)
    assert [each["regression_pct"] for each in summaries] == [0.0, 0.0]
    for each in summaries:
        assert (out / each["samples_ref"]).is_file()
        assert each["baseline_ref"] == (benchmarks / "baseline.json").as_posix()
