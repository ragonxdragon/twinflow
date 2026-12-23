"""Gate VAL-GATE-CONFTUT-001: docs/CONFIGURING.md, run rather than read.

The gate is falsified by "a tutorial step whose output does not load, a demo
that fails against the configuration the tutorial produced, or a demo run over
the 600-second budget". The page is walked here from its own text, so each
half has a test that goes red when the page and the software part ways, and
each refusal of the walker is fired on a page built to trip it, which is what
doctrine D-12 asks of a check.

The walk in the unit tier runs every command of the page in this process. The
slow test runs them the way a reader does, through `uv run` in a shell, and is
the one `just configuring` times.

The last section holds the doctor to the demo. The doctor lives below the twin
and cannot ask it what it runs, so it reasons from one fact held as data: a
template is a file the twin runs. These tests are where that fact is checked.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from twinflow.config import (
    DECLARED_IN,
    DEFAULT_TEMPLATE,
    SCHEMA_GAPS,
    doctor,
    init_facility,
    load_facility,
    template_path,
)
from twinflow.config.__main__ import main as config_main

REPO_ROOT = Path(__file__).resolve().parents[1]
DEMO_DIRECTORY = REPO_ROOT / "scripts" / "demo"


def _load(name: str) -> ModuleType:
    """Load a demo script the way tests/test_demo.py loads the demo."""
    spec = importlib.util.spec_from_file_location(name, DEMO_DIRECTORY / f"{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


tutorial = _load("configuring_tutorial")
demo = _load("ten_minute_demo")

PAGE = tutorial.TUTORIAL.read_text(encoding="utf-8")
STEPS = tutorial.read_tutorial(PAGE)

READER_PREFIX = ("uv", "run", "python")


def in_this_process(argv: tuple[str, ...]) -> tuple[int, str]:
    """Run one command of the page without a shell, for the unit tier.

    The page's commands are `uv run python` over two entry points, and each is
    called here with the arguments the page gives it. Anything else on the page
    fails the walk, so a third kind of command cannot pass unrun.
    """
    assert argv[:3] == READER_PREFIX, f"the page runs {argv[0]!r}, which this test cannot"
    rest = argv[3:]
    if rest[:2] == ("-m", "twinflow.config"):
        entry, arguments = config_main, rest[2:]
    elif rest[0] == tutorial.DEMO_SCRIPT:
        entry, arguments = demo.main, rest[1:]
    else:
        raise AssertionError(f"the page runs {rest[0]!r}, which this test cannot")
    printed = io.StringIO()
    with contextlib.redirect_stdout(printed), contextlib.redirect_stderr(printed):
        try:
            code = entry(list(arguments))
        except SystemExit as stopped:
            code = int(stopped.code or 0)
    return code, printed.getvalue()


# ---------------------------------------------------------- the page, walked


def test_the_page_is_read_as_commands_outputs_and_edits():
    commands = [step for step in STEPS if isinstance(step, tutorial.Command)]
    edits = [step for step in STEPS if isinstance(step, tutorial.Edit)]
    assert [" ".join(step.argv[3:6]) for step in commands] == [
        "-m twinflow.config facility",
        "-m twinflow.config facility",
        "-m twinflow.config validate",
        "-m twinflow.config facility",
        f"{tutorial.DEMO_SCRIPT} --profile facility.yaml",
    ]
    assert all(step.expects for step in commands), "a command with no printed output is untested"
    assert len(edits) == 7


def test_the_walk_produces_a_file_that_loads_and_a_demo_that_is_green(tmp_path):
    """The gate's first two clauses, over the page as it is written."""
    seconds = tutorial.run_once(tmp_path, STEPS, execute=in_this_process)
    assert seconds["demo"] > 0

    produced = tmp_path / tutorial.FILE_NAME
    document, diagnostics = load_facility(produced, strict=True)
    assert diagnostics == []
    assert document["facility"]["name"] == "Northside receiving dock"
    assert document["run"]["horizon_seconds"] == 36000
    assert [station["capacity"] for station in document["layout"]["stations"]] == [2, 3]
    assert [flow["arrival_rate_per_hour"] for flow in document["flows"]] == [7.5, 7.5]


def test_the_worked_example_leaves_nothing_at_the_templates_value(tmp_path):
    """The table names every value the doctor asks for, and no fewer."""
    tutorial.run_once(tmp_path, STEPS, execute=in_this_process)
    assert doctor(tmp_path / tutorial.FILE_NAME).findings == ()


def test_the_walk_leaves_no_file_in_the_repository(tmp_path):
    tutorial.run_once(tmp_path, STEPS, execute=in_this_process)
    assert not (REPO_ROOT / tutorial.FILE_NAME).exists()


@pytest.mark.slow
def test_the_page_clears_its_budget_run_the_way_a_reader_runs_it():
    """The gate itself: every command through `uv run` in a shell, and timed."""
    assert tutorial.main([]) == 0


# ---------------------------------------------- the walker, made to refuse


def _page(
    *, printed: str = "wrote facility.yaml", template: str = "1", demo_line: bool = True
) -> str:
    last = "uv run python scripts/demo/ten_minute_demo.py --profile facility.yaml"
    return "\n".join(
        [
            "```sh",
            "uv run python -m twinflow.config facility init --out facility.yaml",
            "```",
            "```text",
            printed,
            "```",
            "| Key | Template value | Worked example | How |",
            "| --- | --- | --- | --- |",
            f"| `layout.stations[inbound-line-01].capacity` | `{template}` | `2` | count |",
            "",
            "```sh",
            last if demo_line else "uv run python -m twinflow.config validate facility.yaml",
            "```",
        ]
    )


def test_a_small_page_that_agrees_with_the_software_passes(tmp_path):
    """The control for the three refusals below: the same page, unbroken."""
    tutorial.run_once(tmp_path, tutorial.read_tutorial(_page()), execute=in_this_process)


def test_a_page_that_prints_what_the_command_does_not_print_is_refused(tmp_path):
    steps = tutorial.read_tutorial(_page(printed="wrote facility.yaml from the mega template"))
    with pytest.raises(tutorial.TutorialFailed, match="the page prints"):
        tutorial.run_once(tmp_path, steps, execute=in_this_process)


def test_a_table_that_misstates_the_template_is_refused(tmp_path):
    steps = tutorial.read_tutorial(_page(template="4"))
    with pytest.raises(tutorial.TutorialFailed, match="the fresh file holds '1'"):
        tutorial.run_once(tmp_path, steps, execute=in_this_process)


def test_a_page_that_never_runs_the_demo_on_its_file_is_refused(tmp_path):
    steps = tutorial.read_tutorial(_page(demo_line=False))
    with pytest.raises(tutorial.TutorialFailed, match="never runs"):
        tutorial.run_once(tmp_path, steps, execute=in_this_process)


def test_a_command_that_exits_non_zero_stops_the_walk(tmp_path):
    (tmp_path / tutorial.FILE_NAME).write_text("already here\n", encoding="utf-8")
    with pytest.raises(tutorial.TutorialFailed, match="exited 2"):
        tutorial.run_once(tmp_path, tutorial.read_tutorial(_page()), execute=in_this_process)


def test_an_edit_that_breaks_the_file_fails_the_walk_at_the_demo(tmp_path):
    """A step whose output does not load: the worked example sets a capacity of zero."""
    page = _page().replace("| `2` |", "| `0` |")
    with pytest.raises(tutorial.TutorialFailed, match="TF-C301"):
        tutorial.run_once(tmp_path, tutorial.read_tutorial(page), execute=in_this_process)


def test_an_edit_to_a_key_the_file_lacks_is_refused(tmp_path):
    page = _page().replace("inbound-line-01", "dock-09")
    with pytest.raises(tutorial.TutorialFailed, match="has no key"):
        tutorial.run_once(tmp_path, tutorial.read_tutorial(page), execute=in_this_process)


def test_the_budget_is_the_demos_six_hundred_seconds():
    assert tutorial.BUDGET_S == demo.BUDGET_SECONDS == 600.0


def test_one_run_over_the_budget_fails_the_set():
    assert tutorial.verdict([4.0, 5.0])[0]
    assert not tutorial.verdict([4.0, 601.0])[0]


def test_one_run_reports_no_deviation_rather_than_zero():
    assert "not measured" in tutorial.verdict([4.0])[1]


# ------------------------------------------------ the doctor, held to the demo


def _facility(tmp_path: Path, *pairs: tuple[str, str]) -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    target = init_facility(tmp_path / "facility.yaml")
    text = target.read_text(encoding="utf-8")
    for old, new in pairs:
        assert text.count(old) == 1, f"{old!r} occurs {text.count(old)} times"
        text = text.replace(old, new)
    target.write_text(text, encoding="utf-8", newline="\n")
    return target


def _tape(report: Any) -> list[tuple[str, object]]:
    beats = {beat.ordinal: beat for beat in report.beats}
    return [(item.what, item.value) for item in beats[3].observations]


def test_the_default_template_is_the_profile_the_demo_runs():
    assert template_path(DEFAULT_TEMPLATE) == demo.PROFILE
    document, _ = load_facility(template_path(DEFAULT_TEMPLATE))
    stations = [station["id"] for station in document["layout"]["stations"]]
    assert tuple(stations) == demo.MODELED_STATIONS


def test_every_gap_names_a_constant_the_demo_declares():
    """The doctor says a run takes these from the demo script. So they are there."""
    assert Path(str(demo.__file__)) == REPO_ROOT / DECLARED_IN
    for gap in SCHEMA_GAPS:
        for name in gap.declared_as:
            assert hasattr(demo, name), f"{DECLARED_IN} declares no {name}"


def test_what_the_doctor_calls_no_model_runs_green_and_changes_nothing(tmp_path):
    """TF-C412 says a run leaves the station out. So the tape is the tape without it."""
    plain = demo.measure(profile=_facility(tmp_path / "a"))
    extended = _facility(
        tmp_path / "b",
        (
            "      capacity: 2\n\nflows",
            "      capacity: 2\n    - id: pick-01\n      type: picking\n      zone: storage\n"
            "      capacity: 4\n\nflows",
        ),
        (
            "    station_id: putaway-01\n    arrival_rate_per_hour: 6\n",
            "    station_id: putaway-01\n    arrival_rate_per_hour: 6\n"
            "  - id: pick-orders\n    station_id: pick-01\n    arrival_rate_per_hour: 40\n",
        ),
    )
    report = doctor(extended)
    assert len(report.no_model) == 2
    assert report.off_template == ()
    assert _tape(demo.measure(profile=extended)) == _tape(plain)


@pytest.mark.parametrize(
    "pairs,refusal",
    [
        (
            (
                ("    - id: putaway-01\n", "    - id: reserve-01\n"),
                ("    station_id: putaway-01\n", "    station_id: reserve-01\n"),
            ),
            "the two stations the walking skeleton models",
        ),
        (
            (
                (
                    "    station_id: putaway-01\n    arrival_rate_per_hour: 6\n",
                    "    station_id: putaway-01\n    arrival_rate_per_hour: 6\n"
                    "  - id: returns\n    station_id: inbound-line-01\n"
                    "    arrival_rate_per_hour: 2\n",
                ),
            ),
            "one flow into inbound-line-01",
        ),
    ],
    ids=["a template station renamed", "a second flow into receiving"],
)
def test_what_the_doctor_calls_off_template_is_refused_by_the_demo(tmp_path, pairs, refusal):
    """TF-C411 says a run would refuse the file. So it does, at beat 1, by name."""
    target = _facility(tmp_path, *pairs)
    assert doctor(target).off_template
    with pytest.raises(demo.DemoFailure, match=f"beat 1 .*expected {refusal}"):
        demo.measure(profile=target)


def test_an_inbound_flow_with_no_arrivals_is_refused_by_name(tmp_path):
    target = _facility(
        tmp_path,
        (
            "    station_id: inbound-line-01\n    arrival_rate_per_hour: 6\n",
            "    station_id: inbound-line-01\n    arrival_rate_per_hour: 0\n",
        ),
    )
    with pytest.raises(
        demo.DemoFailure, match="an arrival rate above zero on flow inbound-receipts"
    ):
        demo.measure(profile=target)


def test_a_measured_rate_that_does_not_divide_the_hour_is_spaced_at_its_own_interval():
    """7.5 an hour is one pallet every 480 seconds, not the 514 of 7 an hour."""
    arrivals = demo.arrival_trace(rate_per_hour=7.5, horizon_seconds=36000, tick_hz=1_000_000)
    assert len(arrivals) == 75
    assert arrivals[1].release_tick - arrivals[0].release_tick == 480 * 1_000_000


def test_the_shipped_rate_is_spaced_as_it_was_before_rates_could_be_fractional():
    arrivals = demo.arrival_trace(rate_per_hour=6, horizon_seconds=28800, tick_hz=1_000_000)
    assert len(arrivals) == 48
    assert [item.release_tick for item in arrivals[:3]] == [0, 600_000_000, 1_200_000_000]


def test_a_profile_that_is_not_there_is_named_and_not_traced(tmp_path, capsys):
    assert demo.main(["--profile", str(tmp_path / "nowhere.yaml")]) == 1
    assert "no facility file at" in capsys.readouterr().err


def test_a_file_outside_the_repository_is_named_in_the_snapshot_by_file_name(tmp_path):
    """The directory is a fact about the machine, and the hashed core holds none."""
    assert demo.profile_label(tmp_path / "facility.yaml") == "facility.yaml"
    assert demo.profile_label(demo.PROFILE) == "profiles/micro_fulfillment.yaml"
