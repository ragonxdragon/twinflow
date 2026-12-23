"""The agent answers questions about a recorded run, and the harness scores it.

No model runs here. `ScriptedModel` fills the structured-output seam the way
the Ollama and hosted adapters do: it is handed each prompt and answers from a
script keyed by the model it is asked for (the plan, a repaired step, the
draft, and the answer form). The script plans a tool call from the question's
words and writes the draft from the values the compose prompt lists, so every
number it states came from a tool result over the real run, and the checks
below compare those numbers with the twin's truth.

Nothing here states or writes an accuracy figure. The metrics computed at the
end are asserted to be measured (a numerator and a denominator), never to have
any particular value.
"""

from __future__ import annotations

import json
import re
import sys
import types
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from twinflow.agent import (
    AgentContext,
    Listing,
    OllamaStructuredOutput,
    WhatIfRequest,
    run_whatif,
)
from twinflow.evals import EvalQuestion, Outcome, Suite, compute_metrics, run_cases, score_case
from twinflow.evals.agent_answerer import (
    ASKS_FOR_NAMES,
    ASKS_FOR_NUMBER,
    ASKS_FOR_RANKING,
    AgentAnswerer,
    answer_form_model,
    answer_form_prompt,
    ask_recorded_run,
    cited_numerals,
    factory,
    listing_read_model,
    may_name_nothing,
    question_read_prompt,
    to_eval_answer,
)
from twinflow.evals.cli import main
from twinflow.evals.recorded import RecordedRun, RunFindings, TwinWhatIf
from twinflow.lss import CycleTimeStandard, cycle_time_findings

RESULT = re.compile(r"^\[(r\d{4}-[0-9a-f]{12})\] (\w+)$", re.MULTILINE)
VALUE = re.compile(r"^  (\S+) = (\S+)", re.MULTILINE)
CITED = re.compile(r"Numerals cited in the answer: '([^']+)'")
TICKS_PER_HOUR = 3_600_000_000
SHIFT = {"start_sim_ticks": 0, "end_sim_ticks": 8 * TICKS_PER_HOUR}
PUTAWAY = [{"dimension": "station", "op": "eq", "value": "putaway-01"}]


def plan_for(question: str) -> dict[str, Any]:
    """A plan a capable planner would emit, chosen by the question's words."""
    if "between hour 9 and hour 10" in question:
        window = {"start_sim_ticks": 9 * TICKS_PER_HOUR, "end_sim_ticks": 10 * TICKS_PER_HOUR}
        step = {"metric": "twin.throughput.units_put_away", "time_window": window}
    elif "How many units were put away" in question:
        step = {"metric": "twin.throughput.units_put_away", "time_window": SHIFT}
    elif "throughput of the line" in question:
        step = {"metric": "twin.throughput.units_per_hour", "time_window": SHIFT}
    elif "utilization of station" in question:
        # No station filter: the source refuses, and the repair below adds it.
        step = {"metric": "twin.station.utilization", "time_window": SHIFT}
    elif "findings" in question:
        return {"steps": [{"tool": "get_findings", "args": {"window": SHIFT, "limit": 500}}]}
    else:
        return {"steps": [], "data_needed": ["a tool this script does not plan"]}
    return {"steps": [{"tool": "query_metric", "args": step}]}


def repair_for(prompt: str) -> dict[str, Any]:
    if "is per station" in prompt:
        args = {"metric": "twin.station.utilization", "time_window": SHIFT, "filters": PUTAWAY}
        return {"step": {"tool": "query_metric", "args": args}}
    # Nothing a repair can do about a window past the run: ask again unchanged.
    window = {"start_sim_ticks": 9 * TICKS_PER_HOUR, "end_sim_ticks": 10 * TICKS_PER_HOUR}
    args = {"metric": "twin.throughput.units_put_away", "time_window": window}
    return {"step": {"tool": "query_metric", "args": args}}


def draft_for(prompt: str) -> dict[str, Any]:
    """Quote the first result's headline value, as listed in the compose prompt."""
    found = RESULT.search(prompt)
    assert found is not None
    rid, tool = found.groups()
    values = dict(VALUE.findall(prompt[prompt.index(rid) :]))
    key = "total_matching" if tool == "get_findings" else "value"
    return {
        "answerable": True,
        "facts": [f"{key} = {values[key]}"],
        "text": f"The run's tools report {values[key]} for this.",
        "cited_result_ids": [rid],
    }


def form_for(prompt: str) -> dict[str, Any]:
    found = CITED.search(prompt)
    assert found is not None
    return {"form": {"kind": "scalar", "number": found.group(1)}}


class ScriptedModel:
    """A structured-output adapter that owns the model call and answers from a script."""

    def __init__(self, script: dict[str, Callable[[str], Any]] | None = None) -> None:
        self.script = {
            "Plan": lambda p: plan_for(p.split("Question: ", 1)[1]),
            "CorrectedStep": repair_for,
            "Draft": draft_for,
            "AnswerForm": form_for,
            "QuestionRead": lambda _: {"asks_for": ASKS_FOR_NUMBER},
            **(script or {}),
        }
        self.calls: list[str] = []

    def structured(self, model, emit, *, max_retries=2):  # noqa: ANN001, ANN201
        feedback = None
        for attempt in range(max_retries + 1):
            prompt = emit(feedback)
            self.calls.append(model.__name__)
            try:
                return model.model_validate(self.script[model.__name__](prompt))
            except ValidationError as error:
                if attempt == max_retries:
                    raise
                feedback = str(error)
        raise AssertionError("unreachable")


@pytest.fixture(scope="module")
def suite(repo_root: Path) -> Suite:
    return Suite.load(repo_root / "configs" / "evals" / "core.cases.json")


@pytest.fixture
def answerer(repo_root: Path, tmp_path: Path) -> AgentAnswerer:
    return AgentAnswerer(
        ScriptedModel(), root=repo_root, model_label="scripted", artifacts_dir=tmp_path
    )


def case(suite: Suite, slug: str, variant: str = "overloaded"):  # noqa: ANN201
    return next(c for c in suite.cases if c.case_id == f"core.{variant}.27010001.{slug}")


def test_a_lookup_and_a_metric_question_get_the_runs_own_numbers(suite, answerer):
    """The number in each answer is the number the twin's truth holds, read
    through `query_metric` off the rebuilt run and grounded against the ledger."""
    for slug in ("units-put-away", "throughput-per-hour"):
        target = case(suite, slug)
        answer = answerer.ask(target.run, target.question)
        assert answer.status == "answered", answer.abstain_detail
        assert answer.grounding is not None and answer.grounding.status == "pass"
        [cited] = [n for n in answer.numbers if n.value is not None]
        assert float(cited.value) == pytest.approx(target.ground_truth.value, rel=1e-9)

        scored = answerer.answer(EvalQuestion.of(target))
        assert scored.kind == "scalar"
        assert scored.value == pytest.approx(target.ground_truth.value, rel=1e-9)
        assert score_case(target, scored).outcome is Outcome.CORRECT
        assert scored.signals.grounding == "pass"
        assert scored.signals.governed_metric is True
        assert (scored.needed_retry, scored.resolved_after_retry) == (False, False)


def test_a_repaired_step_is_reported_as_a_retry_that_resolved(suite, answerer):
    """The utilization plan forgets the station filter, the source refuses, and
    the repair adds it. Answer.retry_resolution() becomes the two retry facts."""
    target = case(suite, "putaway-utilization")
    scored = answerer.answer(EvalQuestion.of(target))
    assert (scored.needed_retry, scored.resolved_after_retry) == (True, True)
    assert scored.signals.repair_retries is not None and scored.signals.repair_retries >= 1
    assert scored.unit == "ratio"
    assert score_case(target, scored).outcome is Outcome.CORRECT


def test_a_window_past_the_shift_abstains_with_the_runs_reason(suite, answerer):
    target = case(suite, "after-shift-window")
    answer = answerer.ask(target.run, target.question)
    assert answer.status == "abstained"
    assert str(answer.abstain_reason) == "tool_failure"
    assert "starts after it and holds no events" in (answer.abstain_detail or "")
    scored = to_eval_answer(answer, None)
    assert scored.kind == "abstain"
    assert score_case(target, scored).outcome is Outcome.ABSTAINED_CORRECTLY


@pytest.mark.parametrize(
    ("slug", "step", "reason"),
    [
        (
            "putaway-oee",
            {"metric": "twin.station.oee", "time_window": SHIFT, "filters": PUTAWAY},
            "does not compute this OEE",
        ),
        (
            "shift-takt",
            {"metric": "twin.flow.takt_seconds", "time_window": SHIFT},
            "does not compute this takt",
        ),
    ],
)
def test_a_figure_the_run_never_computed_abstains_without_a_repair(
    suite, repo_root, tmp_path, slug, step, reason
):
    """No rewritten call returns a figure the run does not hold, so the model
    is not asked for one, and the abstention gives the run's own reason."""
    model = ScriptedModel({"Plan": lambda _: {"steps": [{"tool": "query_metric", "args": step}]}})
    answerer = AgentAnswerer(model, root=repo_root, model_label="scripted", artifacts_dir=tmp_path)
    target = case(suite, slug)
    answer = answerer.ask(target.run, target.question)

    assert answer.status == "abstained" and str(answer.abstain_reason) == "tool_failure"
    assert reason in (answer.abstain_detail or "")
    assert "no rewritten call can answer it" in (answer.abstain_detail or "")
    assert "CorrectedStep" not in model.calls
    [call] = answer.tool_calls
    assert call.retries == 0 and call.needed_retry
    scored = to_eval_answer(answer, None)
    assert (scored.needed_retry, scored.resolved_after_retry) == (True, False)
    assert score_case(target, scored).outcome is Outcome.ABSTAINED_CORRECTLY


def test_a_findings_question_counts_what_the_recorded_run_pipeline_finds(suite, answerer):
    target = case(suite, "units-put-away")
    recorded = RecordedRun.for_ref(answerer._root, target.run)
    standards = {
        s.station_id: CycleTimeStandard(s.service_time.scale_s, float(s.service_time.shape or 0))
        for s in (recorded.line.receiving, recorded.line.putaway)
    }
    expected = cycle_time_findings(
        recorded.run.events, standards, run_id=recorded.run.run_id, tick_hz=recorded.run.tick_hz
    )
    assert expected, "the overloaded run raises findings, so this question has an answer"

    answer = answerer.ask(target.run, "How many findings did control charts raise in this run?")
    assert answer.status == "answered", answer.abstain_detail
    [cited] = [n for n in answer.numbers if n.value is not None]
    assert int(cited.value) == len(expected)
    assert {f.finding_id for f in RunFindings(recorded).findings(None)} == {
        f.finding_id for f in expected
    }


def test_the_answerer_runs_real_cases_through_the_harness_and_its_metrics_are_measured(
    suite, answerer
):
    """grounding_pass_rate and retry_resolution_rate carry denominators, which
    is the property that matters; their values are not asserted."""
    slugs = ("units-put-away", "throughput-per-hour", "putaway-utilization", "after-shift-window")
    cases = [case(suite, slug) for slug in slugs]
    scored = run_cases(cases, answerer)
    from twinflow.accuracy import AbstentionPolicy
    from twinflow.evals.runner import TransportMode, to_record

    records = [
        to_record(s, suite_version="1.0.0", transport_mode=TransportMode.LIVE, run_seed=1)
        for s in scored
    ]
    metrics = compute_metrics(records, AbstentionPolicy.calibrate(records, target=0.98))
    assert metrics["grounding_pass_rate"]["denominator"] == 3
    assert metrics["retry_resolution_rate"]["denominator"] >= 1


def test_just_eval_writes_the_run_the_policy_and_the_records(repo_root, tmp_path, monkeypatch):
    """`twinflow-evals run --answerer MODULE:FACTORY` with the agent answerer
    writes latest.json, the records, and the fitted abstention policy."""
    module = types.ModuleType("scripted_agent_answerer")

    def scripted() -> AgentAnswerer:
        return AgentAnswerer(ScriptedModel(), root=repo_root, artifacts_dir=tmp_path / "art")

    setattr(module, "factory", scripted)  # noqa: B010
    monkeypatch.setitem(sys.modules, "scripted_agent_answerer", module)
    out, records, policy = tmp_path / "latest.json", tmp_path / "r.jsonl", tmp_path / "p.json"
    status = main(
        [
            "--root",
            str(repo_root),
            "run",
            "--answerer",
            "scripted_agent_answerer:factory",
            "--fast",
            "--size",
            "6",
            "--commit",
            "test",
            "--out",
            str(out),
            "--records-out",
            str(records),
            "--policy-out",
            str(policy),
        ]
    )
    assert status == 0
    document = json.loads(out.read_text(encoding="utf-8"))
    assert document["n_cases"] == 6
    assert set(document["metrics"]) >= {"grounding_pass_rate", "retry_resolution_rate"}
    assert len(records.read_text(encoding="utf-8").splitlines()) == 6
    assert json.loads(policy.read_text(encoding="utf-8"))


def test_the_whatif_runner_reproduces_the_eval_truth_in_replication_zero(suite, repo_root):
    """Replication 0 of the baseline is the recorded run and replication 0 of
    the variant is the generator's same-seed rerun, so both arms start from the
    numbers the eval truth holds."""
    target = case(suite, "whatif-putaway-minus-one")
    recorded = RecordedRun.for_ref(repo_root, target.run)
    runner = TwinWhatIf(recorded)
    request = WhatIfRequest.model_validate(
        {
            "config_change": [{"op": "replace", "path": "/layout/stations/1/capacity", "value": 1}],
            "horizon": recorded.run.end_tick,
            "replications": 3,
            "seed": recorded.seed,
        }
    )
    baseline, variant, crn = runner.arms(request, runner.variant_line(request))
    assert baseline[0] == pytest.approx(case(suite, "throughput-per-hour").ground_truth.value)
    assert variant[0] == pytest.approx(target.ground_truth.value)
    assert len(crn) == 2 * 3

    payload = runner.run(request)
    assert payload["seed"] == recorded.seed and payload["replications"] == 3
    [delta] = payload["kpi_deltas"]
    assert delta["metric"] == "twin.throughput.units_per_hour"
    held = all(a == b for a, b in crn.values())
    assert payload["test"]["paired"] is held
    assert float(delta["variant_at_seed"]) == pytest.approx(target.ground_truth.value)
    assert float(delta["baseline_at_seed"]) == pytest.approx(baseline[0])
    assert float(delta["variant_mean"]) == pytest.approx(sum(variant) / 3)
    assert float(delta["baseline_mean"]) == pytest.approx(sum(baseline) / 3)


def test_a_what_if_that_moves_nothing_answers_with_the_unchanged_level(suite, repo_root):
    """A second receiving server changes nothing on the light line. The eval
    asks what the throughput would be, and the answer is the level itself."""
    target = case(suite, "whatif-receiving-plus-one", variant="light")
    recorded = RecordedRun.for_ref(repo_root, target.run)
    request = WhatIfRequest.model_validate(
        {
            "config_change": [{"op": "replace", "path": "/layout/stations/0/capacity", "value": 2}],
            "horizon": recorded.run.end_tick,
            "replications": 3,
            "seed": recorded.seed,
        }
    )

    out = run_whatif(request, runner=TwinWhatIf(recorded))

    delta = next(d for d in out.kpi_deltas if d.status == "measured")
    assert out.test is None and "no variance" in (out.test_note or "")
    assert delta.value == 0 and delta.variant_at_seed is not None
    assert float(delta.variant_at_seed) == pytest.approx(target.ground_truth.value)


def test_a_what_if_whose_test_reports_no_interval_still_reports_its_levels(suite, repo_root):
    """On this run the engine selects a rank test, which reports no interval on
    the estimate. The tool refused the whole what-if for that, and the question
    only asked what the throughput would be."""
    target = next(
        c for c in suite.cases if c.case_id == "core.loaded.27010008.whatif-receiving-plus-one"
    )
    recorded = RecordedRun.for_ref(repo_root, target.run)
    request = WhatIfRequest.model_validate(
        {
            "config_change": [{"op": "replace", "path": "/layout/stations/0/capacity", "value": 2}],
            "horizon": recorded.run.end_tick,
            "replications": 30,
            "seed": recorded.seed,
        }
    )

    out = run_whatif(request, runner=TwinWhatIf(recorded))

    assert out.test is not None and out.test.test == "wilcoxon_signed_rank"
    assert "estimate_ci" in out.test.not_reported and out.test.estimate_ci is None
    delta = next(d for d in out.kpi_deltas if d.status == "measured")
    assert delta.interval is None and delta.variant_at_seed is not None
    assert float(delta.variant_at_seed) == pytest.approx(target.ground_truth.value)


def test_the_composer_reads_each_row_with_its_member_and_its_rank(suite, repo_root, tmp_path):
    """The rows of a sliced metric come highest value first. A small model
    asked to list them in that order listed them backwards, and listed them in
    order once each row said its rank."""
    target = case(suite, "rank-skus")
    sliced = {"metric": "twin.flow.flow_time_seconds", "time_window": SHIFT, "dimensions": ["sku"]}
    composed: list[str] = []

    def draft(prompt: str) -> dict[str, Any]:
        composed.append(prompt)
        found = RESULT.search(prompt)
        assert found is not None
        return {
            "answerable": True,
            "facts": [],
            "text": "sku-a, sku-b, sku-c",
            "cited_result_ids": [found.group(1)],
        }

    model = ScriptedModel(
        {"Plan": lambda _: {"steps": [{"tool": "query_metric", "args": sliced}]}, "Draft": draft}
    )
    asked = AgentAnswerer(model, root=repo_root, model_label="scripted", artifacts_dir=tmp_path)
    asked.ask(target.run, target.question)

    [prompt] = composed
    ranks = re.findall(r"rows\[(\d)\]\.value \((sku-[a-c]), (rank [^)]+)\) = ", prompt)
    assert [(index, rank) for index, _, rank in ranks] == [
        ("0", "rank 1 of 3, highest"),
        ("1", "rank 2 of 3"),
        ("2", "rank 3 of 3, lowest"),
    ]
    assert {member for _, member, _ in ranks} == {"sku-a", "sku-b", "sku-c"}


def test_the_composer_reads_where_a_member_stands_in_the_result_before(suite, repo_root, tmp_path):
    """On an overloaded line the receiving station has the highest utilization
    and the shorter processing time, so its row is the last of the second
    result. A small model asked for the processing time of the busiest station
    read the first row of both results."""
    target = case(suite, "bottleneck-processing-time")
    composed: list[str] = []

    def sliced(metric: str) -> dict[str, Any]:
        args = {"metric": metric, "time_window": SHIFT, "dimensions": ["station"]}
        return {"tool": "query_metric", "args": args}

    def draft(prompt: str) -> dict[str, Any]:
        composed.append(prompt)
        found = RESULT.search(prompt)
        assert found is not None
        return {
            "answerable": True,
            "facts": [],
            "text": "the receiving station",
            "cited_result_ids": [found.group(1)],
        }

    steps = [sliced("twin.station.utilization"), sliced("twin.station.processing_time_seconds")]
    model = ScriptedModel({"Plan": lambda _: {"steps": steps}, "Draft": draft})
    asked = AgentAnswerer(model, root=repo_root, model_label="scripted", artifacts_dir=tmp_path)
    asked.ask(target.run, target.question)

    [prompt] = composed
    first, _second = [rid for rid, _tool in RESULT.findall(prompt)]
    rows = re.findall(r"rows\[(\d)\]\.value \(([a-z0-9-]+), ([^)]+)\) = ", prompt)
    assert rows == [
        ("0", "inbound-line-01", "rank 1 of 2, highest"),
        ("1", "putaway-01", "rank 2 of 2, lowest"),
        ("0", "putaway-01", f"the lowest of [{first}], here rank 1 of 2, highest"),
        ("1", "inbound-line-01", f"the highest of [{first}], here rank 2 of 2, lowest"),
    ]


def test_the_composer_reads_a_rate_as_per_hour(suite, repo_root, tmp_path):
    """The governed unit of a rate is `1/hour`. A small model copied
    `560.0 1/hour` into its answer, and the grounding check refused the `1`."""
    target = case(suite, "throughput-per-hour")
    composed: list[str] = []

    def draft(prompt: str) -> dict[str, Any]:
        composed.append(prompt)
        return draft_for(prompt)

    model = ScriptedModel({"Draft": draft})
    asked = AgentAnswerer(model, root=repo_root, model_label="scripted", artifacts_dir=tmp_path)
    answer = asked.ask(target.run, target.question)

    [prompt] = composed
    values = prompt[prompt.index("Values:") : prompt.index("Result:")]
    assert re.search(r"^  value = [0-9.]+ per hour$", values, re.MULTILINE)
    assert "1/hour" not in values
    assert answer.status == "answered"


def test_the_form_offers_the_numerals_a_result_grounds_and_no_echo(suite, answerer):
    """An answer said "at one time was 3". The form offered `one`, an echo of
    the question, beside `3`, let the numeral be null, and the reader wrote
    null three times."""
    target = case(suite, "units-put-away")
    answer = answerer.ask(target.run, target.question)
    [grounded] = answer.numbers
    echo = grounded.model_copy(
        update={"text": "one", "value": 1, "result_ids": (), "allowance": "allow_question_echo"}
    )
    told = answer.model_copy(update={"numbers": (echo, grounded)})

    assert cited_numerals(told) == (grounded.text,)
    assert "'one'" not in answer_form_prompt(told.question, told)
    form = answer_form_model(told)
    assert form.model_validate({"form": {"kind": "scalar", "number": grounded.text}})
    for unreadable in (
        {"form": {"kind": "scalar", "number": None}},
        {"form": {"kind": "scalar"}},
        {"form": {"kind": "scalar", "number": "one"}},
        {"form": {"kind": "ranking", "items": []}},
    ):
        with pytest.raises(ValidationError):
            form.model_validate(unreadable)

    no_numeral = answer_form_model(
        answer.model_copy(update={"numbers": (echo,), "text": "sku-a moved the most."})
    )
    assert no_numeral.model_validate({"form": {"kind": "set", "items": ["sku-a"]}})
    with pytest.raises(ValidationError):
        no_numeral.model_validate({"form": {"kind": "scalar", "number": "one"}})


def test_an_answer_that_states_a_figure_is_not_read_as_an_empty_set(suite, answerer):
    """A reader offered the empty set called a processing time of 67.8 seconds
    no names at all, and a right answer scored as a wrong set. The empty set is
    offered only for an answer that cites no figure, or cites a zero."""
    target = case(suite, "units-put-away")
    answer = answerer.ask(target.run, target.question)
    [grounded] = answer.numbers
    empty = {"form": {"kind": "set", "items": []}}

    assert not may_name_nothing(answer)
    with pytest.raises(ValidationError):
        answer_form_model(answer).model_validate(empty)
    assert "there are none" not in answer_form_prompt(answer.question, answer)

    zero = grounded.model_copy(update={"text": "0", "value": "0"})
    for nothing in (
        answer.model_copy(update={"numbers": (zero,)}),
        answer.model_copy(update={"numbers": ()}),
    ):
        assert may_name_nothing(nothing)
        assert answer_form_model(nothing).model_validate(empty)
        assert "there are none" in answer_form_prompt(nothing.question, nothing)


def test_a_count_echoed_from_the_question_is_not_read_as_an_empty_set(suite, answerer):
    """A run held no open pallet, and the agent wrote that 45 pallets were
    open, with the 45 echoed from the arrival rate in the question. A reader
    offered the empty set scored that answer as right. A bare count above zero
    rules the empty set out, and a numeral with a unit does not."""
    target = case(suite, "units-put-away")
    answer = answerer.ask(target.run, target.question)
    [grounded] = answer.numbers
    echoed = {"result_ids": (), "allowance": "allow_question_echo", "unit": None}
    rate = grounded.model_copy(update={"text": "45", "value": "45", **echoed})
    hours = grounded.model_copy(update={"text": "8 hours", "value": "8", **echoed, "unit": "h"})
    empty = {"form": {"kind": "set", "items": []}}

    wrong = answer.model_copy(
        update={"text": "45 pallets were created but not yet put away.", "numbers": (rate,)}
    )
    assert not may_name_nothing(wrong)
    with pytest.raises(ValidationError):
        answer_form_model(wrong, asked=ASKS_FOR_NAMES).model_validate(empty)
    assert "there are none" not in answer_form_prompt(wrong.question, wrong, asked=ASKS_FOR_NAMES)

    right = answer.model_copy(
        update={"text": "No pallet was open at the end of the 8 hours.", "numbers": (hours,)}
    )
    assert may_name_nothing(right)
    assert answer_form_model(right, asked=ASKS_FOR_NAMES).model_validate(empty)


def test_the_form_prompt_never_ends_on_a_word_a_reader_copies_as_a_name(suite, answerer):
    """A prompt that closed with "and add none" was answered with the item
    "none", and an answer that said no pallet was open could not be read."""
    target = case(suite, "units-put-away")
    answer = answerer.ask(target.run, target.question).model_copy(update={"numbers": ()})
    prompt = answer_form_prompt(answer.question, answer, asked=ASKS_FOR_NAMES)
    assert prompt.endswith("and write no other item.")
    with pytest.raises(ValidationError, match="items is an empty list"):
        answer_form_model(answer, asked=ASKS_FOR_NAMES).model_validate(
            {"form": {"kind": "set", "items": ["none"]}}
        )


def test_a_count_beside_the_names_a_question_asks_for_is_not_the_answer(suite, repo_root, tmp_path):
    """An answer named the one open pallet and said there was 1. A reader shown
    that text called the answer a number. What a question asks for is in the
    question, so one call reads the question alone, and a question for names
    is offered no scalar form."""
    target = case(suite, "units-put-away")
    read: list[str] = []
    forms: list[str] = []

    def asks(prompt: str) -> dict[str, Any]:
        read.append(prompt)
        return {"asks_for": ASKS_FOR_NAMES}

    def form(prompt: str) -> dict[str, Any]:
        forms.append(prompt)
        return {"form": {"kind": "set", "items": ["plt-0359"]}}

    model = ScriptedModel({"QuestionRead": asks, "AnswerForm": form})
    names = AgentAnswerer(model, root=repo_root, model_label="scripted", artifacts_dir=tmp_path)
    counted = names.ask(target.run, target.question)
    # The reader is the subject here, so the id is written onto an answer the
    # pipeline already checked. No result of this question holds a pallet id.
    answer = counted.model_copy(update={"text": f"{counted.text} It is plt-0359."})
    [grounded] = answer.numbers
    scalar = {"form": {"kind": "scalar", "number": grounded.text}}

    scored = to_eval_answer(answer, names._form(answer))

    assert (scored.kind, scored.items) == ("set", ("plt-0359",))
    assert read == [question_read_prompt(answer.question)]
    assert answer.question in read[0] and str(answer.text) not in read[0]
    assert "a count it states is not the answer" in forms[0] and "kind scalar" not in forms[0]
    with pytest.raises(ValidationError):
        answer_form_model(answer, asked=ASKS_FOR_NAMES).model_validate(scalar)
    assert answer_form_model(answer).model_validate(scalar)
    assert "kind scalar" in answer_form_prompt(answer.question, answer)


def test_a_question_decides_whether_its_answer_is_a_ranking_a_set_or_a_number(suite, answerer):
    """A reader shown a correct ranking of eight hours called it a set, and a
    set of nothing. The question says which it asks for, so the form offers
    that kind alone and the reader only copies the answer out."""
    target = case(suite, "units-put-away")
    answer = answerer.ask(target.run, target.question)
    [grounded] = answer.numbers
    ranked = answer.model_copy(update={"numbers": (), "text": "hour-2, hour-1, hour-3"})
    hours = ["hour-2", "hour-1", "hour-3"]

    ranking = answer_form_model(ranked, asked=ASKS_FOR_RANKING)
    read = ranking.model_validate({"form": {"kind": "ranking", "items": hours}})
    scored = to_eval_answer(ranked, getattr(read, "form", None))
    assert (scored.kind, scored.items) == ("ranking", tuple(hours))
    for refused in (
        {"form": {"kind": "set", "items": hours}},
        {"form": {"kind": "set", "items": []}},
        {"form": {"kind": "ranking", "items": []}},
    ):
        with pytest.raises(ValidationError):
            ranking.model_validate(refused)
    prompt = answer_form_prompt(ranked.question, ranked, asked=ASKS_FOR_RANKING)
    assert "so the answer is a ranking" in prompt
    assert "kind set" not in prompt and "there are none" not in prompt

    names = answer_form_model(ranked, asked=ASKS_FOR_NAMES)
    assert names.model_validate({"form": {"kind": "set", "items": hours}})
    assert names.model_validate({"form": {"kind": "set", "items": []}})
    with pytest.raises(ValidationError):
        names.model_validate({"form": {"kind": "ranking", "items": hours}})

    number = answer_form_model(answer, asked=ASKS_FOR_NUMBER)
    assert number.model_validate({"form": {"kind": "scalar", "number": grounded.text}})
    with pytest.raises(ValidationError):
        number.model_validate({"form": {"kind": "set", "items": []}})
    prompt = answer_form_prompt(answer.question, answer, asked=ASKS_FOR_NUMBER)
    assert "kind scalar" in prompt and "kind ranking" not in prompt

    assert f"asks_for {ASKS_FOR_RANKING}" in question_read_prompt(answer.question)


def test_a_name_the_answer_does_not_write_is_not_read_off_it(suite, repo_root, tmp_path):
    """An answer said six pallets were listed below and wrote no id. The
    reader filled the list with six ids of its own, and the case scored as a
    wrong set. A name the answer does not write is refused, and an answer
    that cannot be read into a form reports as unreadable."""
    target = case(suite, "units-put-away")
    invented = [f"27010008-00{n}" for n in range(1, 7)]
    forms: list[str] = []

    def form(prompt: str) -> dict[str, Any]:
        forms.append(prompt)
        return {"form": {"kind": "set", "items": invented}}

    model = ScriptedModel(
        {"QuestionRead": lambda _: {"asks_for": ASKS_FOR_NAMES}, "AnswerForm": form}
    )
    names = AgentAnswerer(model, root=repo_root, model_label="scripted", artifacts_dir=tmp_path)
    answer = names.ask(target.run, target.question)

    scored = to_eval_answer(answer, names._form(answer))

    assert scored.kind == "abstain" and str(scored.abstain_reason).startswith("unreadable")
    assert len(forms) == 3
    assert "the answer does not write '27010008-001'" in forms[1]
    written = answer.model_copy(update={"text": "The open pallets are plt-0001 and plt-0002."})
    held = answer_form_model(written, asked=ASKS_FOR_NAMES)
    assert held.model_validate({"form": {"kind": "set", "items": ["plt-0002", "plt-0001"]}})
    with pytest.raises(ValidationError):
        held.model_validate({"form": {"kind": "set", "items": ["plt-0001", "plt-0003"]}})


def test_a_question_read_that_fails_leaves_both_forms_open(suite, repo_root, tmp_path):
    target = case(suite, "units-put-away")
    model = ScriptedModel({"QuestionRead": lambda _: {"asks_for": "both"}})
    asked = AgentAnswerer(model, root=repo_root, model_label="scripted", artifacts_dir=tmp_path)
    answer = asked.ask(target.run, target.question)
    model.calls.clear()

    scored = to_eval_answer(answer, asked._form(answer))

    assert scored.kind == "scalar"
    assert set(model.calls[:-1]) == {"QuestionRead"} and model.calls[-1] == "AnswerForm"


def test_a_question_for_names_is_read_off_the_listing_the_answer_carries(
    suite, repo_root, tmp_path
):
    """An answer that carries 112 ids states their count, and a reader shown
    that text called it a number. A reader asked to copy the ids out would meet
    the composer's output limit a second time. So one call reads the question
    alone, and the set scored is the list the tool returned."""
    target = case(suite, "units-put-away")
    asked: list[str] = []

    def reads(asks_for: str) -> AgentAnswerer:
        def read(prompt: str) -> dict[str, Any]:
            asked.append(prompt)
            name = re.search(r"^  (r\d{4}-[0-9a-f]{12}\.unit_ids): 112 items", prompt, re.MULTILINE)
            assert name is not None
            return {"asks_for": asks_for, "listing": name.group(1)}

        model = ScriptedModel({"ListingRead": read})
        return AgentAnswerer(model, root=repo_root, model_label="scripted", artifacts_dir=tmp_path)

    names = reads(ASKS_FOR_NAMES)
    answer = names.ask(target.run, target.question)
    rid = answer.result_ids[0]
    members = tuple(f"plt-{n:04d}" for n in range(1, 113))
    listing = Listing(name=f"{rid}.unit_ids", result_id=rid, path="unit_ids", items=members)
    carrying = answer.model_copy(update={"listings": (listing,)})

    scored = to_eval_answer(carrying, names._form(carrying))
    assert (scored.kind, scored.items) == ("set", members)
    assert f"Question: {carrying.question}" in asked[0]
    assert "first plt-0001, last plt-0112" in asked[0]
    assert "plt-0050" not in asked[0] and str(carrying.text) not in asked[0]
    with pytest.raises(ValidationError):
        listing_read_model(carrying).model_validate(
            {"asks_for": ASKS_FOR_NAMES, "listing": "r0001-000000000000.unit_ids"}
        )

    count = to_eval_answer(carrying, reads(ASKS_FOR_NUMBER)._form(carrying))
    assert count.kind == "scalar"

    plain = ScriptedModel()
    AgentAnswerer(plain, root=repo_root, model_label="scripted", artifacts_dir=tmp_path)._form(
        answer
    )
    assert plain.calls == ["QuestionRead", "AnswerForm"]


def test_the_whatif_runner_refuses_a_patch_that_changes_nothing_or_the_clock(repo_root):
    from twinflow.agent import ToolError

    recorded = RecordedRun.record(repo_root, variant="light", seed=27010001)
    runner = TwinWhatIf(recorded)

    def request(*ops: dict[str, Any]) -> WhatIfRequest:
        return WhatIfRequest.model_validate(
            {"config_change": list(ops), "horizon": 3_600_000_000, "replications": 2, "seed": 1}
        )

    with pytest.raises(ToolError, match="changes nothing"):
        runner.variant_line(request({"op": "replace", "path": "/facility/name", "value": "x"}))
    with pytest.raises(ToolError, match="run block"):
        runner.variant_line(request({"op": "replace", "path": "/run/tick_hz", "value": 1000}))
    with pytest.raises(ToolError, match="at least 1"):
        runner.variant_line(
            request({"op": "replace", "path": "/layout/stations/1/capacity", "value": 0})
        )
    with pytest.raises(ToolError, match="no member"):
        runner.variant_line(request({"op": "replace", "path": "/layout/nope", "value": 0}))


def test_ask_prints_the_answer_and_exits_by_its_status(repo_root, tmp_path):
    status, text = ask_recorded_run(
        repo_root,
        variant="overloaded",
        seed=27010001,
        question="What was the throughput of the line, in units put away per hour?",
        artifacts_dir=tmp_path,
        adapter=ScriptedModel(),
    )
    assert status == 0
    assert json.loads(text)["status"] == "answered"
    status, text = ask_recorded_run(
        repo_root,
        variant="overloaded",
        seed=27010001,
        question="How many units were put away between hour 9 and hour 10?",
        artifacts_dir=tmp_path,
        adapter=ScriptedModel(),
    )
    assert status == 5
    assert json.loads(text)["abstain_reason"] == "tool_failure"


def test_the_factory_reads_its_model_from_the_environment(repo_root):
    built = factory({"TWINFLOW_EVAL_ROOT": str(repo_root), "TWINFLOW_EVAL_MODEL_NAME": "qwen2.5"})
    assert built._label == "local:qwen2.5"
    assert factory({"TWINFLOW_EVAL_ROOT": str(repo_root)})._label == "local:llama3.1"
    with pytest.raises(ValueError, match="local or hosted"):
        factory({"TWINFLOW_EVAL_MODEL": "remote"})


def test_the_factory_reads_the_local_model_timeout_from_the_environment(repo_root):
    root = str(repo_root)
    default = factory({"TWINFLOW_EVAL_ROOT": root})._adapter
    assert isinstance(default, OllamaStructuredOutput)
    assert default._timeout_s == 600.0
    slow = factory({"TWINFLOW_EVAL_ROOT": root, "TWINFLOW_OLLAMA_TIMEOUT_S": "1800"})._adapter
    assert isinstance(slow, OllamaStructuredOutput)
    assert slow._timeout_s == 1800.0
    for bad in ("soon", "0", "-5"):
        with pytest.raises(ValueError, match="TWINFLOW_OLLAMA_TIMEOUT_S"):
            factory({"TWINFLOW_EVAL_ROOT": root, "TWINFLOW_OLLAMA_TIMEOUT_S": bad})


def test_no_route_example_is_an_eval_question(suite):
    """A route's example is shown to the router. One taken from the suite would
    put a graded question, with its route, in the prompt that sorts it."""
    asked = {" ".join(case.question.lower().split()) for case in suite.cases}
    for route in AgentContext.load().routes:
        assert route.example is not None
        assert " ".join(route.example.lower().split()) not in asked, route.id
