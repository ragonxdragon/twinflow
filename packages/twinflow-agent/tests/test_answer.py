"""The answer pipeline, end to end, against a scripted model.

No model runs here. `ScriptedAdapter` fills the structured-output seam the way
the Ollama and hosted adapters do (it owns the model call, so the pipeline's
callback hands it the prompt) and answers from a script. Every claim under test
is the pipeline's own: what it plans over, how it executes and repairs, what it
refuses to ship, and what the Answer records about each.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from decimal import Decimal
from typing import Any

import pytest
from pydantic import BaseModel, ConfigDict, ValidationError

import twinflow.agent.__main__ as main_module
from twinflow.agent import (
    QUERY_METRIC_SPEC,
    AbstainReason,
    Answer,
    AnswerPipeline,
    AnswerSignals,
    AutonomyTier,
    ConservativeAbstention,
    CostClass,
    PriceBook,
    QuestionAnswerer,
    RunContext,
    SideEffect,
    SingleSample,
    TimeWindow,
    TokenUsage,
    ToolRegistry,
    ToolSpec,
    UsageRelay,
    build_default_registry,
    hosted_schema,
    plan_model,
)
from twinflow.agent.__main__ import (
    EXIT_ABSTAINED,
    EXIT_INVALID,
    EXIT_MODEL_UNAVAILABLE,
    EXIT_REFUSED,
    build_adapter,
    build_parser,
    run,
)
from twinflow.agent.local_model import OllamaUnavailable

METRICS = "profiles/starter_dc.metrics.yaml"
WINDOW = {"start_sim_ticks": 0, "end_sim_ticks": 3_600_000_000}
QUESTION = "How many findings of HIGH severity or above did the run raise?"
RESULT_ID = re.compile(r"\[(r\d{4}-[0-9a-f]{12})\]")
SEVERITY = {"LOW": (1, "square"), "HIGH": (3, "triangle"), "CRITICAL": (4, "octagon")}

Script = list[object | Callable[[str], object]]


def finding(finding_id: str, level: str, detected: float) -> dict[str, Any]:
    """One finding/v1 record, as `twinflow.lss.Finding.model_dump` spells it."""
    ordinal, shape = SEVERITY[level]
    return {
        "schema_version": "1.0.0",
        "finding_id": finding_id,
        "run_id": "run-0",
        "producer_id": "lss.spc",
        "kind": "SPC_RULE_VIOLATION",
        "subject": {"type": "metric", "value": "twin.flow.cycle_time_seconds"},
        "detected_sim_time": detected,
        "evidence_window": {
            "start_index": 0,
            "end_index": 7,
            "start_sim_time": None,
            "end_sim_time": detected,
            "n_points": 8,
            "query_result_id": None,
        },
        "severity": {"level": level, "ordinal": ordinal, "shape": shape, "label": level.title()},
        "evidence": {"kind": "spc_violation", "rule_id": "we.1"},
        "suggested_next_tool": [],
        "state": "NEW",
    }


RECORDS = [
    finding("000000000000000a", "LOW", 5.0),
    finding("000000000000000b", "CRITICAL", 50.0),
    finding("000000000000000c", "HIGH", 20.0),
    finding("000000000000000d", "HIGH", 30.0),
]


class FakeFindings:
    def findings(self, window: TimeWindow | None) -> list[dict[str, Any]]:
        return list(RECORDS)


class ScriptedAdapter:
    """A structured-output adapter that answers from a script.

    Each entry is the emission for one model attempt, or a function of the
    prompt that returns it. Validation and retry follow the shipped adapters:
    a failed validation retries with feedback until `max_retries` is spent.
    """

    def __init__(self, script: Script, *, on_usage: UsageRelay | None = None) -> None:
        self.script = list(script)
        self.prompts: list[str] = []
        self.on_usage = on_usage

    def structured(self, model, emit, *, max_retries=2):  # noqa: ANN001, ANN201
        feedback = None
        for attempt in range(max_retries + 1):
            prompt = emit(feedback)
            assert isinstance(prompt, str)
            self.prompts.append(prompt)
            entry = self.script.pop(0)
            emission = entry(prompt) if callable(entry) else entry
            if self.on_usage is not None:
                self.on_usage("claude-sonnet-5-5", TokenUsage(input_tokens=1000, output_tokens=100))
            try:
                return model.model_validate(emission)
            except ValidationError as error:
                if attempt == max_retries:
                    raise
                feedback = f"rejected: {error.error_count()} errors"
        raise AssertionError("unreachable")


def plan(*steps: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return {"steps": list(steps), **extra}


def findings_step(**args: Any) -> dict[str, Any]:
    return {"tool": "get_findings", "args": {"window": WINDOW, **args}}


def draft(text: str, *, cite: bool = True) -> Callable[[str], dict[str, Any]]:
    """A draft that cites every result id the compose prompt listed."""

    def emit(prompt: str) -> dict[str, Any]:
        ids = RESULT_ID.findall(prompt) if cite else []
        return {"answerable": True, "text": text, "cited_result_ids": ids}

    return emit


@pytest.fixture
def registry(repo_root):
    return build_default_registry(metrics_path=repo_root / METRICS, findings=FakeFindings())


@pytest.fixture
def bare_registry(repo_root):
    return build_default_registry(metrics_path=repo_root / METRICS)


def pipeline(registry: ToolRegistry, script: Script, **kwargs: Any) -> AnswerPipeline:
    return AnswerPipeline(registry=registry, adapter=ScriptedAdapter(script), **kwargs)


ANSWER = "The run raised 3 findings at HIGH severity or above."


# --------------------------------------------------------------------------
# The answered path
# --------------------------------------------------------------------------


def test_a_grounded_answer_ships_with_every_number_tied_to_a_trace_step(registry):
    answer = pipeline(registry, [plan(findings_step(severity_min="HIGH")), draft(ANSWER)])(QUESTION)

    assert answer.status == "answered"
    assert answer.text == ANSWER
    assert answer.abstain_reason is None
    [call] = answer.tool_calls
    assert call.tool == "get_findings"
    assert call.verification == "verified"
    assert call.result_id is not None
    [number] = answer.numbers
    assert number.text == "3"
    assert call.result_id in number.result_ids
    successful = {e["result_id"] for e in answer.trace if e["ok"]}
    assert set(answer.result_ids) <= successful
    assert answer.grounding is not None and answer.grounding.status == "pass"
    assert answer.verification is not None and answer.verification.passed
    assert answer.repair.plan_retries == answer.repair.draft_retries == 0
    assert answer.confidence.samples == 1


def test_the_pipeline_is_a_question_answerer(registry):
    assert isinstance(pipeline(registry, []), QuestionAnswerer)


def test_the_same_question_and_script_produce_the_same_answer_bytes(registry):
    def once() -> str:
        script: Script = [plan(findings_step(severity_min="HIGH")), draft(ANSWER)]
        return pipeline(registry, script)(QUESTION).model_dump_json()

    assert once() == once()


def test_the_plan_prompt_offers_registered_tools_and_names_the_missing_ones(bare_registry):
    adapter = ScriptedAdapter([plan()])
    AnswerPipeline(registry=bare_registry, adapter=adapter)(QUESTION)
    prompt = adapter.prompts[0]
    assert "query_metric (L1, callable)" in prompt
    assert "get_findings: needs a FindingsSource" in prompt


def test_the_cost_meter_prices_every_model_call_the_question_paid_for(registry, repo_root):
    relay = UsageRelay()
    adapter = ScriptedAdapter(
        [plan(findings_step(severity_min="HIGH")), draft(ANSWER)], on_usage=relay
    )
    book = PriceBook.load(repo_root / "configs/model_prices.yaml")
    answer = AnswerPipeline(registry=registry, adapter=adapter, price_book=book, usage=relay)(
        QUESTION
    )
    assert answer.cost is not None
    assert answer.cost.model_calls == answer.cost.metered_model_calls == 2
    assert answer.cost.tool_calls == 1
    assert answer.cost.input_tokens == 2000
    assert Decimal(answer.cost.usd_modeled) > 0


# --------------------------------------------------------------------------
# Abstention
# --------------------------------------------------------------------------


def test_a_number_the_ledger_does_not_hold_abstains_on_grounding(registry):
    answer = pipeline(
        registry,
        [plan(findings_step(severity_min="HIGH")), draft("The run raised 11 such findings.")],
    )(QUESTION)

    assert answer.abstain_reason is AbstainReason.GROUNDING_FAILED
    assert answer.text is None
    assert answer.grounding is not None
    assert answer.grounding.unmatched == ("11",)
    assert "'11'" in (answer.abstain_detail or "")


def test_a_citation_of_nothing_abstains_on_verification(registry):
    def bogus(prompt: str) -> dict[str, Any]:
        return {"answerable": True, "text": ANSWER, "cited_result_ids": ["r0009-000000000000"]}

    answer = pipeline(registry, [plan(findings_step(severity_min="HIGH")), bogus])(QUESTION)

    assert answer.abstain_reason is AbstainReason.VERIFICATION_FAILED
    assert answer.verification is not None and not answer.verification.passed
    assert "r0009-000000000000" in answer.verification.problems[0]
    assert answer.text is None


def test_a_plan_with_no_step_abstains_with_what_would_be_needed(registry):
    answer = pipeline(registry, [plan(data_needed=["dock door telemetry"])])(QUESTION)
    assert answer.abstain_reason is AbstainReason.NO_TOOL_RESULT
    assert answer.data_needed == ("dock door telemetry",)


def test_a_question_needing_an_unregistered_tool_names_its_missing_producer(bare_registry):
    answer = pipeline(bare_registry, [plan(unavailable_tools=["get_findings"])])(QUESTION)
    assert answer.abstain_reason is AbstainReason.TOOL_UNAVAILABLE
    assert answer.data_needed == ("get_findings: a FindingsSource over the LSS findings stream",)


def test_an_unregistered_tool_cannot_be_planned_as_a_step(bare_registry):
    script: Script = [plan(findings_step())] * 3
    answer = pipeline(bare_registry, script)(QUESTION)
    assert answer.abstain_reason is AbstainReason.PLAN_REJECTED
    assert answer.repair.plan_retries == 2
    assert answer.tool_calls == ()


def test_a_declared_absence_is_not_answered_as_a_value(bare_registry):
    step = {
        "tool": "query_metric",
        "args": {"metric": "twin.throughput.units_per_hour", "time_window": WINDOW},
    }
    answer = pipeline(bare_registry, [plan(step)])("What was throughput in the first hour?")
    assert answer.abstain_reason is AbstainReason.AWAITING_SUBSYSTEM
    assert answer.data_needed == ("query_metric: requirement E26",)


def test_the_composer_may_say_the_results_do_not_answer(registry):
    declined = {"answerable": False, "text": "", "data_needed": ["operator rosters"]}
    answer = pipeline(registry, [plan(findings_step()), declined])(QUESTION)
    assert answer.abstain_reason is AbstainReason.INSUFFICIENT_DATA
    assert answer.data_needed == ("operator rosters",)


# --------------------------------------------------------------------------
# Repair
# --------------------------------------------------------------------------


def test_a_malformed_plan_is_repaired_and_the_retry_is_counted(registry):
    malformed = {"steps": [{"tool": "get_findings", "args": {"window": WINDOW, "limit": 0}}]}
    answer = pipeline(
        registry, [malformed, plan(findings_step(severity_min="HIGH")), draft(ANSWER)]
    )(QUESTION)
    assert answer.status == "answered"
    assert answer.repair.plan_retries == 1
    assert answer.confidence.repair_retries == 1


def test_a_failing_call_is_repaired_by_the_model_and_resolves(registry):
    bad = {"tool": "explain_finding", "args": {"finding_id": "00000000000000ff"}}
    good = {"tool": "explain_finding", "args": {"finding_id": "000000000000000c"}}
    adapter = ScriptedAdapter(
        [
            plan(bad),
            {"step": good},
            draft("Finding 000000000000000c fired rule we.1 over 8 points."),
        ]
    )
    answer = AnswerPipeline(registry=registry, adapter=adapter)(QUESTION)

    assert answer.status == "answered", answer.abstain_detail
    [call] = answer.tool_calls
    assert call.verification == "resolved_after_retry"
    assert call.retries == 1
    assert [a.failure for a in call.attempts] == ["SqlError", None]
    assert answer.repair.steps_needing_retry == answer.repair.steps_resolved_after_retry == 1
    assert answer.retry_resolution().rate == 1
    repair_prompt = adapter.prompts[1]
    assert "SqlError" in repair_prompt and "00000000000000ff" in repair_prompt
    failed = [e for e in answer.trace if not e["ok"]]
    assert len(failed) == 1 and failed[0]["name"] == "explain_finding"


def test_a_call_that_stays_broken_abstains_naming_the_tool(registry):
    bad = {"tool": "explain_finding", "args": {"finding_id": "00000000000000ff"}}
    answer = pipeline(registry, [plan(bad), {"step": bad}, {"step": bad}])(QUESTION)
    assert answer.abstain_reason is AbstainReason.TOOL_FAILURE
    assert "explain_finding" in (answer.abstain_detail or "")
    assert answer.repair.steps_needing_retry == 1
    assert answer.repair.steps_resolved_after_retry == 0
    assert answer.retry_resolution().rate == 0


# --------------------------------------------------------------------------
# The tier
# --------------------------------------------------------------------------


class ChangeArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    decision_id: str
    alternative_id: str


class ChangeResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    applied: bool
    result_ids: tuple[str, ...] = ()


APPLY_SPEC = ToolSpec(
    name="apply_change",
    args_model=ChangeArgs,
    result_model=ChangeResult,
    tier=AutonomyTier.L3,
    side_effects=SideEffect.WRITE_CONFIG,
    cost_class=CostClass.CHEAP,
    deadline_sim_s=30,
    description="Apply an accepted alternative.",
    since_version="0.1.0",
)


@pytest.fixture
def write_registry(bare_registry):
    applied: list[ChangeArgs] = []
    bare_registry.register(APPLY_SPEC, lambda args: applied.append(args) or {"applied": True})
    bare_registry.applied = applied
    return bare_registry


def test_a_call_above_the_held_tier_is_refused_and_never_runs(write_registry):
    step = {"tool": "apply_change", "args": {"decision_id": "d-1", "alternative_id": "a-2"}}
    answer = pipeline(
        write_registry, [plan(step), {"step": step}, {"step": step}], tier=AutonomyTier.L1
    )("Apply alternative a-2.")

    assert answer.abstain_reason is AbstainReason.TIER_REFUSED
    assert write_registry.applied == []
    [call] = answer.tool_calls
    assert {a.failure for a in call.attempts} == {"PermissionDenied"}
    assert all(not e["ok"] for e in answer.trace)


def test_the_same_call_runs_at_the_tier_it_needs(write_registry):
    step = {"tool": "apply_change", "args": {"decision_id": "d-1", "alternative_id": "a-2"}}
    script: Script = [plan(step), draft("Alternative a-2 is applied.")]
    answer = pipeline(write_registry, script, tier=AutonomyTier.L3)("Apply alternative a-2.")
    assert answer.status == "answered", answer.abstain_detail
    assert len(write_registry.applied) == 1


# --------------------------------------------------------------------------
# The schemas and the seams
# --------------------------------------------------------------------------


def test_the_plan_schema_is_the_registry_schema_and_the_hosted_subset_accepts_it(registry):
    model = plan_model(registry)
    schema = model.model_json_schema()
    text = str(schema)
    for name in registry.names():
        assert f"'const': '{name}'" in text
    assert hosted_schema(model)["additionalProperties"] is False


def test_the_unavailable_tools_field_lists_only_the_unregistered_designed_tools(bare_registry):
    field = plan_model(bare_registry).model_fields["unavailable_tools"]
    assert "query_metric" not in str(field.annotation)
    assert "get_findings" in str(field.annotation)


def test_conservative_abstention_ships_only_when_every_signal_passed():
    rule = ConservativeAbstention()

    def signals(**overrides: Any) -> AnswerSignals:
        base: dict[str, Any] = {
            "samples": 1,
            "agreeing_samples": 1,
            "tool_results": 1,
            "repair_retries": 0,
            "verification_passed": True,
            "grounding_passed": True,
        }
        return AnswerSignals(**{**base, **overrides})

    assert rule.decide(signals()) is None
    assert rule.decide(signals(tool_results=0)) is AbstainReason.NO_TOOL_RESULT
    assert rule.decide(signals(verification_passed=False)) is AbstainReason.VERIFICATION_FAILED
    assert rule.decide(signals(grounding_passed=None)) is AbstainReason.GROUNDING_FAILED


def test_single_sample_draws_one_and_refuses_a_vote_it_cannot_hold():
    policy = SingleSample()
    assert policy.samples == 1
    with pytest.raises(ValueError, match="draws one sample"):
        policy.select([])


def test_an_answer_cannot_be_both_answered_and_abstained(registry):
    answer = pipeline(registry, [plan()])(QUESTION)
    body = answer.model_dump()
    body["text"] = "anything"
    with pytest.raises(ValidationError, match="no text"):
        Answer.model_validate(body)


def test_an_unreachable_model_is_raised_rather_than_abstained(registry):
    class Down:
        def structured(self, model, emit, *, max_retries=2):  # noqa: ANN001, ANN201
            raise OllamaUnavailable("connection refused")

    with pytest.raises(OllamaUnavailable):
        AnswerPipeline(registry=registry, adapter=Down())(QUESTION)


def test_a_repair_the_model_cannot_validate_is_a_recorded_failed_attempt(registry):
    bad = {"tool": "explain_finding", "args": {"finding_id": "00000000000000ff"}}
    junk = {"step": {"tool": "explain_finding", "args": {}}}
    answer = pipeline(registry, [plan(bad), *[junk] * 6])(QUESTION)
    assert answer.abstain_reason is AbstainReason.TOOL_FAILURE
    [call] = answer.tool_calls
    assert [a.failure for a in call.attempts] == ["SqlError", "SchemaViolation", "SchemaViolation"]
    assert answer.repair.plan_retries == 4


def test_the_repair_schema_is_expressible_to_the_hosted_path(registry):
    corrected = pipeline(registry, [])._step
    assert hosted_schema(corrected)["required"] == ["step"]


# --------------------------------------------------------------------------
# python -m twinflow.agent ask
# --------------------------------------------------------------------------


def test_ask_prints_an_answer_as_json_and_exits_zero(registry):
    adapter = ScriptedAdapter([plan(findings_step(severity_min="HIGH")), draft(ANSWER)])
    status, text = run(["ask", QUESTION], registry, adapter=adapter)
    body = json.loads(text)
    assert status == 0
    assert body["status"] == "answered"
    assert body["text"] == ANSWER
    assert body["model"] == "injected"
    assert body["cost"]["price_book_version"]
    assert Answer.model_validate(body).numbers[0].text == "3"


def test_ask_prints_an_abstention_as_json_and_exits_abstained(bare_registry):
    adapter = ScriptedAdapter([plan(unavailable_tools=["get_findings"])])
    status, text = run(["ask", QUESTION], bare_registry, adapter=adapter)
    assert status == EXIT_ABSTAINED
    body = json.loads(text)
    assert body["abstain_reason"] == "tool_unavailable"
    assert body["text"] is None


def test_ask_holds_the_tier_it_is_given(write_registry):
    step = {"tool": "apply_change", "args": {"decision_id": "d-1", "alternative_id": "a-2"}}
    adapter = ScriptedAdapter([plan(step), {"step": step}, {"step": step}])
    status, text = run(["ask", "Apply a-2.", "--tier", "L1"], write_registry, adapter=adapter)
    assert status == EXIT_ABSTAINED
    assert json.loads(text)["abstain_reason"] == "tier_refused"


def test_ask_reports_an_unreachable_model_on_its_own_exit_status(registry):
    class Down:
        def structured(self, model, emit, *, max_retries=2):  # noqa: ANN001, ANN201
            raise OllamaUnavailable("connection refused")

    status, text = run(["ask", QUESTION], registry, adapter=Down())
    assert status == EXIT_MODEL_UNAVAILABLE
    assert "OllamaUnavailable" in text


def test_ask_builds_the_local_adapter_by_default_and_the_hosted_one_on_request():
    relay = UsageRelay()
    local, local_label = build_adapter(build_parser().parse_args(["ask", "q"]), relay)
    hosted, hosted_label = build_adapter(
        build_parser().parse_args(["ask", "q", "--model", "hosted"]), relay
    )
    assert local_label == "local:llama3.1"
    assert hosted_label == "hosted:claude-sonnet-5-5"
    assert type(local).__name__ == "OllamaStructuredOutput"
    assert type(hosted).__name__ == "AnthropicStructuredOutput"


def test_ask_exit_statuses_are_distinct_and_abstentions_go_to_stdout():
    statuses = {0, EXIT_INVALID, EXIT_REFUSED, EXIT_MODEL_UNAVAILABLE, EXIT_ABSTAINED}
    assert len(statuses) == 5
    assert {0, EXIT_ABSTAINED} == main_module._STDOUT_STATUSES


# --------------------------------------------------------------------------
# What the planner is told about the run
# --------------------------------------------------------------------------

RUN = RunContext(
    window=TimeWindow(start_sim_ticks=0, end_sim_ticks=28_800_000_000),
    tick_hz=1_000_000,
    finding_kinds=("SPC_RULE_VIOLATION",),
    subsystems=("lss",),
)


def test_the_plan_prompt_states_the_run_the_question_is_about(registry):
    """A model that is not told the window guesses one, and a guessed window
    returns an empty page that reads as a clean run."""
    adapter = ScriptedAdapter([plan(findings_step()), draft("The run raised 4 findings.")])
    AnswerPipeline(registry=registry, adapter=adapter, run=RUN)(QUESTION)

    prompt = adapter.prompts[0]
    assert "start_sim_ticks 0 to end_sim_ticks 28800000000" in prompt
    assert "1000000 ticks per second" in prompt
    assert "SPC_RULE_VIOLATION" in prompt
    assert "lss" in prompt


def test_a_repair_prompt_states_the_run_too(registry):
    missing = {"tool": "explain_finding", "args": {"finding_id": "f" * 16}}
    adapter = ScriptedAdapter(
        [plan(missing), {"step": findings_step()}, draft("The run raised 4 findings.")]
    )
    answer = AnswerPipeline(registry=registry, adapter=adapter, run=RUN)(QUESTION)

    assert answer.status == "answered"
    assert "end_sim_ticks 28800000000" in adapter.prompts[1]


def test_without_a_run_the_prompt_claims_nothing_about_one(registry):
    adapter = ScriptedAdapter([plan(findings_step()), draft("The run raised 4 findings.")])
    AnswerPipeline(registry=registry, adapter=adapter)(QUESTION)

    assert "ticks per second" not in adapter.prompts[0]


def test_a_plan_has_to_state_its_steps(registry):
    """An optional `steps` let a constrained decoder skip the plan and go
    straight to what is missing, so a small model declined every question."""
    model = plan_model(registry)

    assert "steps" in model.model_json_schema()["required"]
    with pytest.raises(ValidationError):
        model.model_validate({"data_needed": ["anything"]})


def test_a_plan_can_only_name_a_metric_the_registry_declares(registry):
    """With the name a free string, a small model wrote invented ids until its
    token limit. Constrained decoding can only emit what the schema lists."""
    model = plan_model(registry)

    def steps(metric: str) -> dict[str, Any]:
        return {
            "steps": [{"tool": "query_metric", "args": {"metric": metric, "time_window": WINDOW}}]
        }

    assert model.model_validate(steps("twin.throughput.units_per_hour"))
    with pytest.raises(ValidationError):
        model.model_validate(steps("twin.throughput.units_per_hour_at_the_second_portal"))


def test_a_registry_with_no_declared_metrics_leaves_the_name_open():
    registry = ToolRegistry()
    registry.register(QUERY_METRIC_SPEC, lambda args: None)
    step = {"tool": "query_metric", "args": {"metric": "a.b.c", "time_window": WINDOW}}
    assert plan_model(registry).model_validate({"steps": [step]})


def test_the_planner_is_told_what_a_finding_does_not_say(registry):
    """A small model read the station with the most findings as the bottleneck,
    and grounding let it through because the count was real."""
    adapter = ScriptedAdapter([plan(findings_step()), draft("The run raised 4 findings.")])
    AnswerPipeline(registry=registry, adapter=adapter)(QUESTION)
    assert "It does not say what limits throughput." in adapter.prompts[0]


def test_the_composer_is_told_what_a_case_is(registry):
    """The result lists `case_ids` and the question says pallets. A small model
    declined the question with the ids in front of it."""
    adapter = ScriptedAdapter([plan(findings_step()), draft("The run raised 4 findings.")])
    run_facts = RUN.model_copy(update={"case_noun": "pallet"})
    AnswerPipeline(registry=registry, adapter=adapter, run=run_facts)(QUESTION)
    assert "Each case id in a result names one pallet." in adapter.prompts[-1]


def test_a_read_planned_twice_runs_once(registry):
    other = findings_step(severity_min="HIGH")
    steps = plan(findings_step(), findings_step(), other, findings_step())
    answer = pipeline(registry, [steps, draft("The run raised 4 findings.")])(QUESTION)
    assert len(answer.tool_calls) == 2


def test_a_step_with_a_side_effect_is_never_dropped_as_a_repeat(write_registry):
    step = {"tool": "apply_change", "args": {"decision_id": "d-1", "alternative_id": "a-2"}}
    script: Script = [plan(step, step), draft("Alternative a-2 is applied.")]
    pipeline(write_registry, script, tier=AutonomyTier.L3)("Apply alternative a-2.")
    assert len(write_registry.applied) == 2
