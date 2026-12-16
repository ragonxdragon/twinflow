"""The runner, the transports, the record, and the metrics computed from it.

Every answer here comes from `OracleForTests` in conftest.py, which reads the
truth. The figures these tests compute describe that test double and nothing
else; they are assertions about arithmetic, not measurements of an answerer.
"""

from __future__ import annotations

import json
from collections import Counter

import jsonschema
import pytest
import yaml

from twinflow.accuracy import AbstentionPolicy, ConfidenceSignals
from twinflow.evals import (
    Answerer,
    CaseClass,
    Cassette,
    CassetteAnswerer,
    CassetteMiss,
    EvalAnswer,
    EvalQuestion,
    RecordingAnswerer,
    StructuredOutputAnswerer,
    TransportMode,
    compute_metrics,
    fast_subset,
    prompt_for,
    run_cases,
    to_record,
)


def _records(scored, mode=TransportMode.LIVE):
    return [to_record(s, suite_version="1.0.0", transport_mode=mode, run_seed=7) for s in scored]


# ------------------------------------------------------------- the subset


def test_the_fast_subset_is_stratified_across_every_class_with_cases(committed_suite):
    subset = fast_subset(committed_suite.cases, 40, seed=20260101)
    assert len(subset) == 40
    per_class = Counter(c.case_class for c in subset)
    present = {c.case_class for c in committed_suite.cases}
    assert set(per_class) == present
    assert CaseClass.CAUSAL not in per_class
    assert max(per_class.values()) - min(per_class.values()) <= 1


def test_the_fast_subset_is_fixed_by_its_seed(committed_suite):
    first = fast_subset(committed_suite.cases, 40, seed=1)
    assert fast_subset(committed_suite.cases, 40, seed=1) == first
    assert fast_subset(committed_suite.cases, 40, seed=2) != first


def test_a_subset_larger_than_the_suite_is_the_suite(small_suite):
    assert len(fast_subset(small_suite.cases, 10_000, seed=1)) == len(small_suite.cases)


# ------------------------------------------------------------- transports


def test_the_oracle_satisfies_the_answerer_protocol(small_suite, oracle):
    assert isinstance(oracle(small_suite.cases), Answerer)


def test_a_recorded_cassette_replays_the_same_scores(small_suite, tmp_path, oracle):
    cassette = Cassette(
        recorded_on="2026-12-16", model_id="oracle-for-tests", suite_version="1.0.0"
    )
    live = run_cases(small_suite.cases, RecordingAnswerer(oracle(small_suite.cases), cassette))
    path = tmp_path / "cassette.jsonl"
    path.write_text(cassette.dumps(), encoding="utf-8")
    replayed = run_cases(small_suite.cases, CassetteAnswerer(Cassette.load(path)))
    assert [s.score for s in live] == [s.score for s in replayed]


def test_a_replay_miss_raises_rather_than_abstaining(small_suite):
    empty = Cassette(recorded_on="2026-12-16", model_id=None, suite_version="1.0.0")
    with pytest.raises(CassetteMiss):
        run_cases(small_suite.cases[:1], CassetteAnswerer(empty))


def test_a_reworded_question_misses_the_cassette(small_suite, oracle):
    cassette = Cassette(recorded_on="2026-12-16", model_id=None, suite_version="1.0.0")
    case = small_suite.cases[0]
    RecordingAnswerer(oracle(small_suite.cases), cassette).answer(EvalQuestion.of(case))
    reworded = EvalQuestion.of(case).model_copy(update={"question": case.question + " Exactly."})
    with pytest.raises(CassetteMiss):
        CassetteAnswerer(cassette).answer(reworded)


class _ScriptedSeam:
    """Stands in for the agent's structured-output seam: the first emission
    fails validation, the second passes, which is the repair path."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.prompts: list[str] = []

    def structured(self, model, emit, *, max_retries):
        feedback = None
        for _ in range(max_retries + 1):
            self.prompts.append(emit(feedback))
            try:
                return model.model_validate(self.replies.pop(0))
            except ValueError as error:
                feedback = str(error)
        raise AssertionError("exhausted")


def test_the_structured_output_adapter_reports_its_repair_retries(small_suite):
    seam = _ScriptedSeam([{"kind": "scalar"}, {"kind": "scalar", "value": 3.0, "unit": "s"}])
    answerer = StructuredOutputAnswerer(seam, model_id="scripted")
    reply = answerer.answer(EvalQuestion.of(small_suite.cases[0]))
    assert reply.signals.repair_retries == 1
    assert reply.model_id == "scripted"
    assert reply.needed_retry is None, "a validation repair is not the E26c verification loop"
    assert "did not validate" in seam.prompts[1]


def test_the_prompt_never_carries_the_truth(small_suite):
    for case in small_suite.cases:
        prompt = prompt_for(EvalQuestion.of(case), None)
        assert case.provenance not in prompt
        assert "ground_truth" not in EvalQuestion.of(case).model_dump()


# ---------------------------------------------------------------- records


def test_every_record_validates_against_the_published_schema(small_suite, repo_root, oracle):
    schema = json.loads(
        (repo_root / "schemas" / "agent" / "eval_result" / "v1.json").read_text(encoding="utf-8")
    )
    jsonschema.validators.validator_for(schema).check_schema(schema)
    wrong = frozenset(c.case_id for c in small_suite.cases[::5])
    scored = run_cases(small_suite.cases, oracle(small_suite.cases, wrong=wrong))
    for record in _records(scored):
        jsonschema.validate(record, schema)


def test_the_registry_declares_the_record_subject(repo_root):
    registry = yaml.safe_load((repo_root / "schemas" / "registry.yaml").read_text(encoding="utf-8"))
    entry = registry["subjects"]["agent/eval_result"]
    assert entry["owner"] == "twinflow-evals"
    assert entry["versions"][0]["file"] == "agent/eval_result/v1.json"


def test_a_record_with_an_unknown_field_is_refused(small_suite, repo_root, oracle):
    schema = json.loads(
        (repo_root / "schemas" / "agent" / "eval_result" / "v1.json").read_text(encoding="utf-8")
    )
    scored = run_cases(small_suite.cases[:1], oracle(small_suite.cases))
    record = _records(scored)[0] | {"accuracy_estimate": 1.0}
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(record, schema)


# ---------------------------------------------------------------- metrics


def test_metrics_carry_their_counts_and_split_abstention_from_over_refusal(small_suite, oracle):
    wrong = frozenset(c.case_id for c in small_suite.cases[::4])
    scored = run_cases(small_suite.cases, oracle(small_suite.cases, wrong=wrong))
    records = _records(scored)
    policy = AbstentionPolicy.calibrate([r for r in records if r["split"] == "calibration"])
    metrics = compute_metrics(records, policy)

    n = len(records)
    assert metrics["agent_eval_accuracy"] == {
        "value": (n - len(wrong)) / n,
        "numerator": n - len(wrong),
        "denominator": n,
    }
    over = [r for r in records if r["case_id"] in wrong and not r["expected_abstain"]]
    assert metrics["over_refusal_rate"]["numerator"] == len(over)
    assert metrics["grounding_pass_rate"]["value"] == 1.0


def test_an_unmeasured_metric_is_none_rather_than_zero(small_suite, oracle):
    """No retry facts and no grounding verdict: both rates are None."""
    scored = run_cases(small_suite.cases, oracle(small_suite.cases, grounding=None))
    records = _records(scored)
    metrics = compute_metrics(records, AbstentionPolicy.calibrate(records))
    assert metrics["retry_resolution_rate"]["value"] is None
    assert metrics["grounding_pass_rate"]["value"] is None
    assert metrics["cost_usd"] is None
    assert metrics["p50_sim_latency_us"] is None


def test_retry_resolution_counts_only_answers_that_needed_a_retry():
    from twinflow.evals.metrics import retry_rate

    base = {"needed_retry": None, "resolved_after_retry": None}
    records = [
        base,
        {"needed_retry": True, "resolved_after_retry": True},
        {"needed_retry": True, "resolved_after_retry": False},
        {"needed_retry": False, "resolved_after_retry": False},
    ]
    rate = retry_rate(records)
    assert (rate.numerator, rate.denominator) == (1, 2)


def test_an_uncalibrated_policy_abstains_on_every_test_case(small_suite, oracle):
    """Two runs hold far fewer than 189 answered cases, so 0.98 is out of reach
    and the calibrated abstention rate is the whole test split."""
    scored = run_cases(small_suite.cases, oracle(small_suite.cases))
    records = _records(scored)
    policy = AbstentionPolicy.calibrate([r for r in records if r["split"] == "calibration"])
    assert policy.threshold is None
    metrics = compute_metrics(records, policy)
    rate = metrics["calibrated_abstention_rate"]
    assert rate["numerator"] == rate["denominator"]
    assert metrics["conditional_accuracy_above_threshold"]["value"] is None


def test_a_fake_answer_with_signals_round_trips_through_the_record(small_suite):
    case = small_suite.cases[0]
    answer = EvalAnswer(
        kind="abstain",
        signals=ConfidenceSignals(agreement=0.6, repair_retries=1, grounding="pass"),
        needed_retry=True,
        resolved_after_retry=False,
        cost_usd=0.01,
        sim_latency_us=1500,
    )
    from twinflow.evals.runner import ScoredCase
    from twinflow.evals.score import score_case

    record = to_record(
        ScoredCase(case, answer, score_case(case, answer)),
        suite_version="1.0.0",
        transport_mode=TransportMode.REPLAY,
        run_seed=1,
    )
    assert record["signals"]["repair_retries"] == 1
    assert record["confidence"] == pytest.approx((0.6 + 0.5 + 1.0) / 3)
    assert record["transport_mode"] == "replay"
