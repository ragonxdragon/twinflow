"""The committed load curves, held to every place that states a figure from them."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from twinflow.loadtest import (
    CRITERIA,
    ScalingReport,
    compare_to_baseline,
    read_baseline,
    read_repeatability,
    scaling_chart,
)
from twinflow.loadtest.chart import THEMES

ROOT = Path(__file__).resolve().parents[1]
CURVES = sorted((ROOT / "benchmarks" / "curves").glob("*.json"))
LATENCY = CRITERIA[0]


def measured(name: str) -> dict[str, object]:
    path = ROOT / "artifacts" / "measured" / f"{name}.json"
    return dict(json.loads(path.read_text(encoding="utf-8")))


def curve_of(hardware: object) -> ScalingReport:
    return ScalingReport.from_json(ROOT / "benchmarks" / "curves" / f"{hardware}.json")


def test_every_baseline_has_its_curve():
    baseline = read_baseline(ROOT / "benchmarks" / "baseline.json")
    assert baseline is not None and CURVES
    assert {entry.hardware_id for entry in baseline.entries} == {path.stem for path in CURVES}


@pytest.mark.parametrize("path", CURVES, ids=lambda path: path.stem)
def test_a_committed_curve_is_measured_and_meets_its_own_baseline(path: Path):
    curve = ScalingReport.from_json(path)
    assert (curve.source, curve.hardware.id) == ("measured", path.stem)

    results = compare_to_baseline(
        curve,
        read_baseline(ROOT / "benchmarks" / "baseline.json"),
        read_repeatability(ROOT / "benchmarks" / "repeatability.json"),
    )
    expected = "report" if curve.knee(LATENCY) is None else "pass"
    assert results[0].status == expected, results[0].detail


def test_the_published_figures_are_the_measured_spread():
    devices, rate = measured("loadtest_knee_devices"), measured("loadtest_knee_rate")
    repeats = read_repeatability(ROOT / "benchmarks" / "repeatability.json")
    assert repeats is not None and devices["hardware"] == rate["hardware"]
    (entry,) = (each for each in repeats.entries if each.hardware_id == devices["hardware"])
    spread = entry.spreads[LATENCY]
    assert devices["value"] == round(spread.device_count_mean)
    assert rate["value"] == round(spread.achieved_eps_mean)


@pytest.mark.parametrize("theme", THEMES)
def test_the_published_chart_is_the_committed_curve(theme):
    chart = (ROOT / "docs" / "assets" / f"scaling-{theme}.svg").read_text(encoding="utf-8")
    assert chart == scaling_chart(
        curve_of(measured("loadtest_knee_devices")["hardware"]), theme=theme
    )


@pytest.mark.parametrize("page", ["README.md", "docs/performance.md"])
def test_a_page_that_states_the_knee_names_the_processor_beside_it(page: str):
    """`VAL-GATE-PERF-001` asks for the hardware in the same sentence."""
    text = (ROOT / page).read_text(encoding="utf-8")
    model = curve_of(measured("loadtest_knee_devices")["hardware"]).hardware.cpu_class
    named = " ".join(model.split()[:3])
    paragraphs = [part for part in text.split("\n\n") if "METRIC:loadtest_knee_devices" in part]
    assert paragraphs
    for paragraph in paragraphs:
        (sentence,) = (each for each in paragraph.split(". ") if "loadtest_knee_devices" in each)
        assert named in sentence


def comparison(name: str) -> ScalingReport:
    return ScalingReport.from_json(ROOT / "benchmarks" / "comparisons" / f"{name}.json")


def test_the_comparisons_in_the_text_are_the_recorded_ones():
    """Three publisher counts on one machine, and one curve of another processor."""
    text = " ".join((ROOT / "docs" / "performance.md").read_text(encoding="utf-8").split())
    curves = [comparison(f"publishers-{count}") for count in (1, 2, 3)]
    assert len({curve.hardware.id for curve in curves}) == 1
    assert "6975P-C" in curves[0].hardware.cpu_class
    one, two, three = (
        f"{next(s.achieved_eps for s in curve.samples if s.device_count == 20_000):,.0f}"
        for curve in curves
    )
    assert f"one publisher process stored {one} messages a second" in text
    assert f"two stored {two}, and three stored {three}" in text

    repeats = read_repeatability(ROOT / "benchmarks" / "repeatability.json")
    assert repeats is not None
    (xeon,) = (each for each in repeats.entries if each.hardware_id == curves[0].hardware.id)
    spread = xeon.spreads[LATENCY]
    assert spread.runs == 10
    assert (
        f"a mean knee of {spread.device_count_mean:,.0f} devices and "
        f"{spread.achieved_eps_mean:,.0f} messages a second"
    ) in text

    (epyc,) = (each for each in repeats.entries if "9v45" in each.hardware_id)
    spread = epyc.spreads[LATENCY]
    assert spread.runs == 10
    assert (
        f"Ten on an EPYC 9V45 have a mean knee of {spread.device_count_mean:,.0f} devices and "
        f"{spread.achieved_eps_mean:,.0f} messages a second"
    ) in text

    other = comparison("epyc-9v74")
    knee = other.knee(LATENCY)
    assert knee is not None and "9V74" in other.hardware.cpu_class
    assert f"an EPYC 9V74 broke at {knee.device_count:,} devices" in text


def test_the_stated_spread_is_the_measured_one():
    text = " ".join((ROOT / "docs" / "performance.md").read_text(encoding="utf-8").split())
    record = measured("loadtest_knee_rate")
    spread = record["spread"]
    assert isinstance(spread, dict)
    assert f"means of {spread['runs']} curves" in text
    assert f"deviation of {spread['achieved_eps_sd']:.0f} messages a second" in text
    assert spread["device_count_sd"] == 0
