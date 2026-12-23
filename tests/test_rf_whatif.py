"""The antenna what-ifs, from the agent's tool down to the RF model and the test.

Scenario S-IOT-06 of docs/design/iot-fleet.md: a portal that misses about four
percent of reads, and the changes the design names for it, each priced on the
same seed with common random numbers. `scripts/demo/rf_whatif.py` holds the
dock and the runner, and these tests hold both to what the scenario asserts.

The parts of the scenario no producer reports yet, the downstream throughput
from the twin and the hardware cost, are asserted as named absent.
"""

from __future__ import annotations

import importlib
import re
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from twinflow.agent import (
    DESIGNED_TOOLS,
    RUN_RF_WHATIF,
    AgentContext,
    AnswerPipeline,
    AutonomyTier,
    RunContext,
    TimeWindow,
    ToolError,
    build_default_registry,
)
from twinflow.sensors import Orientation, whatif_reaim_antenna

DEMO_DIRECTORY = Path(__file__).resolve().parents[1] / "scripts" / "demo"
RESULT_ID = re.compile(r"\[(r\d{4}-[0-9a-f]{12})\]")


@pytest.fixture(scope="module")
def demo():
    sys.path.insert(0, str(DEMO_DIRECTORY))
    try:
        yield importlib.import_module("rf_whatif")
    finally:
        sys.path.remove(str(DEMO_DIRECTORY))
        sys.modules.pop("rf_whatif", None)


@pytest.fixture(scope="module")
def results(demo):
    return dict(demo.candidates())


def test_the_dock_misses_about_four_percent_of_reads(demo):
    read_rate = demo.dock_three().baseline(demo.PORTAL).read_rate
    assert 0.95 <= read_rate <= 0.97


def test_each_candidate_returns_its_deltas_and_a_verdict(demo, results):
    assert list(results) == [label for label, _ in demo.CANDIDATES]
    for label, result in results.items():
        assert result.read_rate.delta > 0, label
        assert result.read_rate.delta == result.read_rate.after - result.read_rate.before
        assert result.cross_read_rate.delta >= 0, label
        assert result.compliant, label
        assert result.test is not None, label
        assert result.test.paired, label
        assert result.not_reported == ("downstream_throughput", "hardware_cost")


def test_only_the_slower_conveyor_gives_up_speed(results):
    costs = {label: result.throughput_cost.delta for label, result in results.items()}
    slowed = costs.pop("slow the conveyor")
    assert slowed == Decimal("0.5")
    assert set(costs.values()) == {Decimal(0)}


def test_the_winning_candidate_has_an_interval_that_excludes_zero(results):
    winner = max(results.values(), key=lambda result: result.read_rate.delta)
    assert winner.test is not None and winner.test.decision == "reject"
    interval = winner.test.estimate_ci
    assert interval is not None and interval.lower > 0


def test_the_levels_are_the_rf_model_s_own(demo, results):
    """The tool and the runner compute nothing: each level is the model's."""
    runner = demo.dock_three()
    whatif = whatif_reaim_antenna(
        runner.problem(demo.PORTAL, demo.ANTENNA), Orientation(azimuth_deg=0.0)
    )
    held = results["re-aim the antenna"]
    assert held.read_rate.before == Decimal(repr(whatif.before.read_rate))
    assert held.read_rate.after == Decimal(repr(whatif.after.read_rate))
    assert held.cross_read_rate.after == Decimal(repr(whatif.after.cross_read_rate))


def test_the_same_seed_gives_the_same_ranking_and_the_same_verdicts(demo, results):
    again = dict(demo.candidates())
    assert again == results
    order = sorted(results, key=lambda label: -results[label].read_rate.delta)
    assert order == sorted(again, key=lambda label: -again[label].read_rate.delta)


def test_another_seed_draws_other_samples_and_leaves_the_levels(demo, results):
    registry = demo.registry_for(demo.dock_three())
    settings = dict(demo.CANDIDATES)["re-aim the antenna"]
    call = registry.bind(
        RUN_RF_WHATIF, {"portal_id": demo.PORTAL, **settings, **demo.SAMPLE, "seed": 1}
    )
    other = registry.invoke(call, tier=AutonomyTier.L1).value
    held = results["re-aim the antenna"]
    assert other.read_rate == held.read_rate
    assert other.test is not None and held.test is not None
    assert other.test.statistic != held.test.statistic


def test_a_change_that_moves_nothing_says_no_test_ran(demo):
    registry = demo.registry_for(demo.dock_three())
    same = {"change": "set_power", "antenna_id": demo.ANTENNA, "tx_power_dbm": 24}
    result = demo.ask(registry, same)
    assert result.read_rate.delta == 0
    assert result.test is None
    assert result.test_note is not None and "no variance to test" in result.test_note


def test_a_power_over_the_ceiling_is_reported_and_not_cut(demo):
    registry = demo.registry_for(demo.dock_three())
    hot = demo.ask(
        registry, {"change": "set_power", "antenna_id": demo.ANTENNA, "tx_power_dbm": 33}
    )
    assert not hot.compliant


@pytest.mark.parametrize(
    ("settings", "message"),
    [
        (
            {"portal_id": "dock9-portal-a", "change": "set_conveyor_speed", "speed_mps": 1},
            "no portal 'dock9-portal-a'",
        ),
        (
            {"change": "set_power", "antenna_id": "no-such-antenna", "tx_power_dbm": 27},
            "no antenna 'no-such-antenna'",
        ),
        (
            {
                "change": "add_antenna",
                "antenna_id": "dock3-portal-a-a1",
                "x_m": 0,
                "y_m": 0,
                "z_m": 2,
                "azimuth_deg": 0,
                "elevation_deg": 0,
                "tx_power_dbm": 24,
            },
            "already has an antenna",
        ),
    ],
)
def test_a_change_the_scene_cannot_hold_is_a_tool_error(demo, settings, message):
    registry = demo.registry_for(demo.dock_three())
    call = registry.bind(RUN_RF_WHATIF, {"portal_id": demo.PORTAL, **demo.SAMPLE, **settings})
    with pytest.raises(ToolError, match=message):
        registry.invoke(call, tier=AutonomyTier.L1)


# --------------------------------------------------------------------------
# through the answer pipeline
# --------------------------------------------------------------------------


class Scripted:
    """A structured-output adapter that answers from a script, one entry a call."""

    def __init__(self, script: list[Any]) -> None:
        self.script = list(script)
        self.prompts: list[str] = []

    def structured(self, model, emit, *, max_retries=2):  # noqa: ANN001, ANN201
        feedback = None
        for attempt in range(max_retries + 1):
            prompt = emit(feedback)
            self.prompts.append(prompt)
            entry = self.script.pop(0)
            try:
                return model.model_validate(entry(prompt) if callable(entry) else entry)
            except ValidationError as error:
                if attempt == max_retries:
                    raise
                feedback = f"rejected: {error.error_count()} errors"
        raise AssertionError("unreachable")


QUESTION = "What would the read rate of dock 3 be if its antenna pointed straight at the pallet?"


def test_the_agent_answers_an_antenna_question_from_the_tool_result(demo):
    registry = demo.registry_for(demo.dock_three())
    step = {
        "tool": RUN_RF_WHATIF,
        "args": {
            "portal_id": demo.PORTAL,
            "change": "reaim_antenna",
            "antenna_id": demo.ANTENNA,
            "azimuth_deg": 0,
            **demo.SAMPLE,
        },
    }

    def draft(prompt: str) -> dict[str, Any]:
        return {
            "answerable": True,
            "facts": [],
            "text": "Aimed straight at the pallet, the portal would read 100.0% of passes, "
            "up from 96.3%.",
            "cited_result_ids": RESULT_ID.findall(prompt),
        }

    adapter = Scripted(
        [
            {"asks_for": "a read rate after a change", "route": "rf_what_if"},
            {"steps": [step]},
            draft,
        ]
    )
    window = TimeWindow(start_sim_ticks=0, end_sim_ticks=28_800_000_000)
    ask = AnswerPipeline(
        registry=registry,
        adapter=adapter,
        context=AgentContext.load(),
        run=RunContext(
            window=window,
            tick_hz=1_000_000,
            facts=(f"Portal {demo.PORTAL} has one antenna, {demo.ANTENNA}.",),
        ),
    )
    answer = ask(QUESTION)

    assert answer.status == "answered", answer.abstain_detail
    assert answer.notes == ("route: rf_what_if",)
    assert [call.tool for call in answer.tool_calls] == [RUN_RF_WHATIF]
    assert answer.grounding is not None and answer.grounding.status == "pass"
    choose, plan_prompt, compose = adapter.prompts
    assert "- rf_what_if: The effect of a change to an RFID portal" in choose
    assert "run_rf_whatif (L1, callable)" in plan_prompt
    assert f"Portal {demo.PORTAL} has one antenna" in plan_prompt
    assert "`read_rate` holds the read rate before the change" in compose


def test_a_registry_without_the_runner_names_what_the_tool_needs(demo):
    bare = build_default_registry(metrics_path=demo.METRICS_PATH)
    adapter = Scripted([{"steps": [], "unavailable_tools": [RUN_RF_WHATIF]}])
    answer = AnswerPipeline(registry=bare, adapter=adapter)(QUESTION)

    assert answer.status == "abstained"
    assert f"- {RUN_RF_WHATIF}: needs {DESIGNED_TOOLS[RUN_RF_WHATIF]}" in adapter.prompts[0]
    assert any(RUN_RF_WHATIF in needed for needed in answer.data_needed)
