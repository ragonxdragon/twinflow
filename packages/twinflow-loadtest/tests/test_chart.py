"""The chart: every sample is drawn where its value is, and the text says what was measured."""

from __future__ import annotations

import xml.etree.ElementTree as ElementTree
from pathlib import Path

import pytest

from twinflow.loadtest import ScalingReport, scaling_chart
from twinflow.loadtest.chart import THEMES, Theme
from twinflow.loadtest.cli import main

from .test_report import report, sample, slow

SVG = "{http://www.w3.org/2000/svg}"
CURVE = report(
    sample(1000, offered_eps=1000.0, achieved_eps=1000.0),
    sample(2000, offered_eps=2000.0, achieved_eps=2000.0),
    slow(4000, 2000.0, offered_eps=4000.0, achieved_eps=2500.0),
)


def words(svg: str) -> list[str]:
    return [node.text or "" for node in ElementTree.fromstring(svg).iter(f"{SVG}text")]


@pytest.mark.parametrize("theme", THEMES)
def test_the_chart_is_well_formed_and_the_same_every_time(theme: Theme) -> None:
    svg = scaling_chart(CURVE, theme=theme)
    root = ElementTree.fromstring(svg)
    assert svg == scaling_chart(CURVE, theme=theme)
    assert len(list(root.iter(f"{SVG}circle"))) == 3 * len(CURVE.samples)
    assert root.get("aria-label") == "The knee is at 4,000 devices"


def test_a_point_sits_at_its_share_of_the_axis() -> None:
    """The rate axis runs from 0 to 4,000 over the panel, and so does the device axis."""
    stored = list(ElementTree.fromstring(scaling_chart(CURVE)).iter(f"{SVG}circle"))[:3]
    left, right, top, bottom = 72.0, 640.0, 92.0, 272.0
    for circle, (count, rate) in zip(
        stored, [(1000, 1000), (2000, 2000), (4000, 2500)], strict=True
    ):
        assert float(circle.get("cx", "")) == pytest.approx(left + (right - left) * count / 4000)
        assert float(circle.get("cy", "")) == pytest.approx(
            bottom - (bottom - top) * rate / 4000, abs=0.06
        )


def test_the_text_names_the_machine_and_whether_it_was_measured() -> None:
    said = " ".join(words(scaling_chart(CURVE)))
    assert CURVE.source in said
    assert CURVE.hardware.cpu_class in said
    assert CURVE.topology in said


def test_a_curve_with_no_knee_says_how_far_it_went() -> None:
    whole: ScalingReport = report(CURVE.samples[0], CURVE.samples[1])
    assert "No knee up to 2,000 devices" in words(scaling_chart(whole))


def test_a_name_with_markup_in_it_stays_text() -> None:
    hardware = CURVE.hardware.model_copy(update={"cpu_class": "<A & B>"})
    said = words(scaling_chart(CURVE.model_copy(update={"hardware": hardware})))
    assert any("<A & B>" in each for each in said)


def test_the_plot_command_writes_both_themes(tmp_path: Path) -> None:
    CURVE.to_json(tmp_path / "run.json")
    assert main(["plot", str(tmp_path / "run.json"), "--out", str(tmp_path / "scaling")]) == 0
    for theme in THEMES:
        written = (tmp_path / f"scaling-{theme}.svg").read_text(encoding="utf-8")
        assert written == scaling_chart(CURVE, theme=theme)
