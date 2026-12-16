"""The run `just dashboard` serves is the run `just demo` asserts on."""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest

DEMO_DIRECTORY = Path(__file__).resolve().parents[1] / "scripts" / "demo"


@pytest.fixture
def demo_modules(monkeypatch: pytest.MonkeyPatch):
    """Both scripts, importable the way running either one makes them."""
    monkeypatch.syspath_prepend(str(DEMO_DIRECTORY))
    yield (
        importlib.import_module("serve_dashboard"),
        importlib.import_module("ten_minute_demo"),
    )
    for name in ("serve_dashboard", "ten_minute_demo"):
        sys.modules.pop(name, None)


def test_the_served_run_hashes_to_the_run_the_scripted_demo_records(demo_modules):
    """The README shows this page and prints that demo. Two different runs
    behind them would make the log hash on the page evidence of nothing."""
    serve_dashboard, ten_minute_demo = demo_modules

    served = serve_dashboard.record()
    stage = ten_minute_demo.Stage()
    for beat in serve_dashboard.RECORDING_BEATS:
        beat(stage)

    assert served.historian is not None and stage.historian is not None
    assert served.historian.hash() == stage.historian.hash()


def test_the_recording_beats_are_the_demo_beats_up_to_storage(demo_modules):
    serve_dashboard, ten_minute_demo = demo_modules
    performed = [beat.perform for beat in ten_minute_demo.BEATS]

    assert (
        list(serve_dashboard.RECORDING_BEATS) == performed[: len(serve_dashboard.RECORDING_BEATS)]
    )


def test_the_offered_speeds_are_ones_the_dashboard_accepts(demo_modules):
    serve_dashboard, _ = demo_modules

    assert serve_dashboard.DEFAULT_SPEED in serve_dashboard.SPEED_PRESETS
    assert list(serve_dashboard.SPEED_PRESETS) == sorted(serve_dashboard.SPEED_PRESETS)
