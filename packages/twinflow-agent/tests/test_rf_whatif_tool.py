"""`run_rf_whatif`, held to section 5.24 of docs/design/iot-fleet.md.

The tool reads the RF model and the hypothesis engine through a port, so every
test here drives a fake runner. The claims under test are the tool's own: the
settings a change must carry, the outcome it refuses, and the parts of the
design's result it names as absent.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest
from pydantic import ValidationError

from twinflow.agent import (
    RF_CHANGE_MAY,
    RF_CHANGE_NEEDS,
    RF_WHATIF_PARTS_AWAITED,
    RUN_RF_WHATIF,
    RUN_RF_WHATIF_SPEC,
    AutonomyTier,
    ExecutionTrace,
    RfLevels,
    RfWhatIfOutcome,
    RfWhatIfRequest,
    RfWhatIfResult,
    RfWhatIfRunner,
    SideEffect,
    ToolError,
    build_default_registry,
    run_rf_whatif,
)

METRICS = "profiles/starter_dc.metrics.yaml"
SAMPLE = {"replications": 30, "passes": 200, "seed": 7}
REAIM = {"portal_id": "door-a", "change": "reaim_antenna", "antenna_id": "door-a-a1"}

VERDICT = {
    "test": "paired_t",
    "paired": True,
    "test_choice_reason": "R-PAIRED: every shared stream drew the same count in both arms",
    "statistic": 41.2,
    "p_value": 0.0001,
    "alpha": 0.05,
    "effect_size_name": "cohens_d",
    "effect_size": 7.5,
    "estimate_ci": {"lower": "0.66", "upper": "0.71", "level": "0.95"},
    "not_reported": [],
    "decision": "reject",
    "verdict_sentence": "The read rate differs between the two arms.",
}


def levels(before: str, after: str) -> dict[str, str]:
    return {"before": before, "after": after, "delta": str(Decimal(after) - Decimal(before))}


def outcome(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "read_rate": levels("0.109", "0.797"),
        "cross_read_rate": levels("0.02", "0.05"),
        "throughput_cost": levels("0", "0"),
        "compliant": True,
        "test": VERDICT,
        "test_note": None,
        **SAMPLE,
    }
    payload.update(overrides)
    return payload


class FakeRunner:
    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload = payload
        self.asked: list[RfWhatIfRequest] = []

    def run(self, request: RfWhatIfRequest) -> dict[str, Any]:
        self.asked.append(request)
        return self.payload


def request(**settings: Any) -> RfWhatIfRequest:
    return RfWhatIfRequest.model_validate({**REAIM, "azimuth_deg": 0, **SAMPLE, **settings})


def test_the_result_answers_the_call_and_names_the_parts_nobody_reports():
    runner = FakeRunner(outcome())
    out = run_rf_whatif(request(), runner=runner)

    assert runner.asked == [request()]
    assert (out.portal_id, out.change) == ("door-a", "reaim_antenna")
    assert out.read_rate == RfLevels(
        before=Decimal("0.109"), after=Decimal("0.797"), delta=Decimal("0.688")
    )
    assert out.compliant is True
    assert out.test is not None and out.test.decision == "reject"
    assert out.not_reported == RF_WHATIF_PARTS_AWAITED == ("downstream_throughput", "hardware_cost")
    assert out.unit == "ratio"


def test_a_change_no_sample_showed_carries_a_note_in_place_of_a_verdict():
    note = "every replication read the same share in both arms, so there is no variance to test"
    out = run_rf_whatif(request(), runner=FakeRunner(outcome(test=None, test_note=note)))

    assert out.test is None and out.test_note == note


@pytest.mark.parametrize(
    ("overrides", "asked"),
    [
        ({"seed": 8}, "seed 7 with 30 of 200"),
        ({"replications": 10}, "seed 7 with 30 of 200"),
        ({"passes": 50}, "seed 7 with 30 of 200"),
    ],
)
def test_an_outcome_that_answers_a_different_question_is_refused(overrides, asked):
    with pytest.raises(ToolError, match=asked):
        run_rf_whatif(request(), runner=FakeRunner(outcome(**overrides)))


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"test": None}, "reports its test verdict, or says why no test ran"),
        ({"test_note": "no variance"}, "reports its test verdict, or says why no test ran"),
        ({"read_rate": levels("0.2", "1.2")}, "read_rate is a share between 0 and 1"),
        ({"cross_read_rate": levels("-0.1", "0.1")}, "cross_read_rate is a share"),
        (
            {"read_rate": {"before": "0.1", "after": "0.8", "delta": "0.6"}},
            "the change is after less before",
        ),
    ],
)
def test_an_outcome_that_contradicts_itself_cannot_be_built(overrides, message):
    with pytest.raises(ValidationError, match=message):
        RfWhatIfOutcome.model_validate(outcome(**overrides))


def test_a_faster_conveyor_gives_back_speed_and_the_cost_falls_below_zero():
    held = RfWhatIfOutcome.model_validate(outcome(throughput_cost=levels("0", "-0.25")))
    assert held.throughput_cost.delta == Decimal("-0.25")


def test_a_part_is_named_absent_once():
    with pytest.raises(ValidationError, match="names a part twice"):
        RfWhatIfResult.model_validate(
            {
                **outcome(),
                "portal_id": "door-a",
                "change": "set_power",
                "not_reported": ["hardware_cost", "hardware_cost"],
            }
        )


# ------------------------------------------------------------------- the args


@pytest.mark.parametrize(
    "settings",
    [
        {"change": "reaim_antenna", "antenna_id": "door-a-a1", "azimuth_deg": 0},
        {"change": "reaim_antenna", "antenna_id": "door-a-a1", "elevation_deg": -10},
        {"change": "set_power", "antenna_id": "door-a-a1", "tx_power_dbm": 30},
        {"change": "set_conveyor_speed", "speed_mps": "1.0"},
        {
            "change": "add_antenna",
            "antenna_id": "door-a-a2",
            "x_m": 0,
            "y_m": 0,
            "z_m": "2.2",
            "azimuth_deg": 0,
            "elevation_deg": -10,
            "tx_power_dbm": 30,
        },
    ],
)
def test_each_change_carries_its_own_settings(settings):
    held = RfWhatIfRequest.model_validate({"portal_id": "door-a", **settings, **SAMPLE})
    assert held.change == settings["change"]


@pytest.mark.parametrize(
    ("settings", "message"),
    [
        ({"change": "set_power", "antenna_id": "door-a-a1"}, r"leaves out \['tx_power_dbm'\]"),
        ({"change": "set_power", "tx_power_dbm": 30}, r"leaves out \['antenna_id'\]"),
        ({"change": "reaim_antenna", "antenna_id": "door-a-a1"}, "the call names none"),
        ({"change": "set_conveyor_speed"}, r"leaves out \['speed_mps'\]"),
        (
            {"change": "set_conveyor_speed", "speed_mps": 1, "antenna_id": "door-a-a1"},
            r"carries \['antenna_id'\]",
        ),
        (
            {"change": "set_power", "antenna_id": "a", "tx_power_dbm": 30, "azimuth_deg": 0},
            r"carries \['azimuth_deg'\]",
        ),
        (
            {"change": "add_antenna", "antenna_id": "a", "x_m": 0, "y_m": 0, "z_m": 2},
            r"leaves out \['azimuth_deg', 'elevation_deg', 'tx_power_dbm'\]",
        ),
        ({"change": "set_conveyor_speed", "speed_mps": 0}, "greater than 0"),
        ({"change": "reaim_antenna", "antenna_id": "a", "azimuth_deg": 200}, "less than or equal"),
        ({"change": "move_portal", "speed_mps": 1}, "Input should be"),
    ],
)
def test_the_args_refuse_a_change_that_does_not_carry_its_settings(settings, message):
    with pytest.raises(ValidationError, match=message):
        RfWhatIfRequest.model_validate({"portal_id": "door-a", **settings, **SAMPLE})


@pytest.mark.parametrize(
    "bad",
    [
        {"replications": 1},
        {"replications": 1001},
        {"passes": 0},
        {"seed": -1},
        {"portal_id": ""},
        {"horizon": 10},
    ],
)
def test_the_args_refuse_a_malformed_sample(bad):
    with pytest.raises(ValidationError):
        request(**bad)


def test_every_change_names_what_it_needs_and_what_it_may_carry():
    assert set(RF_CHANGE_NEEDS) == set(RF_CHANGE_MAY)
    assert RF_CHANGE_MAY["reaim_antenna"] == ("azimuth_deg", "elevation_deg")
    for change, needs in RF_CHANGE_NEEDS.items():
        assert not set(needs) & set(RF_CHANGE_MAY[change]), change
        for name in (*needs, *RF_CHANGE_MAY[change]):
            assert name in RfWhatIfRequest.model_fields, name


# --------------------------------------------------------------- the registry


def test_the_tool_is_registered_with_its_runner_and_not_without_it(repo_root):
    runner = FakeRunner(outcome())
    assert isinstance(runner, RfWhatIfRunner)

    bare = build_default_registry(metrics_path=repo_root / METRICS)
    held = build_default_registry(metrics_path=repo_root / METRICS, rf_whatif=runner)

    assert RUN_RF_WHATIF not in bare.names()
    assert held.spec(RUN_RF_WHATIF) is RUN_RF_WHATIF_SPEC
    assert RUN_RF_WHATIF_SPEC.tier is AutonomyTier.L1
    assert RUN_RF_WHATIF_SPEC.side_effects is SideEffect.SIMULATE
    assert RUN_RF_WHATIF_SPEC.sim_budget == "per_whatif"


def test_the_trace_holds_each_level_as_a_ratio(repo_root):
    registry = build_default_registry(
        metrics_path=repo_root / METRICS, rf_whatif=FakeRunner(outcome())
    )
    args = {**REAIM, "azimuth_deg": 0, **SAMPLE}
    trace = ExecutionTrace()
    trace.record_tool(registry.invoke(registry.bind(RUN_RF_WHATIF, args), tier=AutonomyTier.L1))

    numerals = {n.path: n for n in trace.numerals()}
    assert numerals["read_rate.after"].value == Decimal("0.797")
    for measure in ("read_rate", "cross_read_rate", "throughput_cost"):
        for part in ("before", "after", "delta"):
            assert numerals[f"{measure}.{part}"].unit == "ratio", (measure, part)
    assert numerals["replications"].unit is None and numerals["passes"].unit is None
