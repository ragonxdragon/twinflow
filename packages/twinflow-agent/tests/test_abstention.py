"""The calibrated abstention rule holds an answer to a fitted threshold.

Section 5.3.2(g) of `docs/design/ai-layer.md`. A failed signal abstains at any
threshold, an answer under the threshold abstains with `below_threshold`, and
a policy whose run earned no threshold ships nothing.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Sequence
from typing import Any

import pytest
from pydantic import ValidationError

from twinflow.accuracy import (
    COMBINATION_VERSION,
    AbstentionPolicy,
    ConfidenceSignals,
    combined_confidence,
)
from twinflow.agent import (
    DEFAULT_ABSTENTION_POLICY,
    AbstainReason,
    AbstentionPolicyError,
    AbstentionRule,
    AnswerPipeline,
    AnswerSignals,
    CalibratedAbstention,
    ConservativeAbstention,
    SelfConsistency,
    TimeWindow,
    build_default_registry,
    confidence_signals,
)

METRICS = "profiles/starter_dc.metrics.yaml"
WINDOW = {"start_sim_ticks": 0, "end_sim_ticks": 3_600_000_000}
QUESTION = "How many findings of HIGH severity or above did the run raise?"
RESULT_ID = re.compile(r"\[(r\d{4}-[0-9a-f]{12})\]")


def document(threshold: float | None, **changes: Any) -> dict[str, Any]:
    """A `configs/abstention_policy.json` document with one global threshold."""
    policy = AbstentionPolicy(target=0.98, min_support=30, threshold=threshold, n_records=720)
    return {**policy.to_document(suite_version="1.0.0", commit="0" * 40), **changes}


def signals(**changes: Any) -> AnswerSignals:
    base: dict[str, Any] = {
        "samples": 1,
        "agreeing_samples": 1,
        "tool_results": 1,
        "repair_retries": 0,
        "verification_passed": True,
        "grounding_passed": True,
        "governed_metric": True,
    }
    return AnswerSignals(**{**base, **changes})


# --------------------------------------------------------------------------
# The signals and the rule
# --------------------------------------------------------------------------


def test_the_signals_of_an_answer_are_the_five_the_confidence_reads():
    one = confidence_signals(signals())
    assert one == ConfidenceSignals(
        agreement=None, rubric_score=None, repair_retries=0, governed_metric=True, grounding="pass"
    )
    assert combined_confidence(one) == 1.0

    voted = confidence_signals(signals(samples=5, agreeing_samples=3, repair_retries=1))
    assert (voted.agreement, voted.repair_retries) == (0.6, 1)
    assert combined_confidence(voted) == pytest.approx((0.6 + 0.5 + 1.0 + 1.0) / 4)

    unchecked = confidence_signals(signals(grounding_passed=None, governed_metric=None))
    assert (unchecked.grounding, unchecked.governed_metric) == (None, None)
    assert confidence_signals(signals(grounding_passed=False)).grounding == "refuse"


def test_an_answer_at_the_threshold_ships_and_one_under_it_abstains():
    rule = CalibratedAbstention.from_document(document(0.8))

    assert rule.threshold == 0.8
    assert rule.decide(signals()) is None
    # One repair retry and no governed metric: (0.5 + 0 + 1) / 3.
    low = signals(repair_retries=1, governed_metric=False)
    assert rule.decide(low) is AbstainReason.BELOW_THRESHOLD
    assert (
        rule.why(low) == "the answer's confidence is 0.500, under the calibrated threshold of 0.8"
    )
    # One repair retry alone: (0.5 + 1 + 1) / 3 is above 0.8.
    assert rule.decide(signals(repair_retries=1)) is None

    # A vote of three that agrees, with no governed metric: (1 + 1 + 0 + 1) / 4
    # is the threshold itself, and an answer at the threshold ships.
    exact = CalibratedAbstention.from_document(document(0.75))
    at = signals(samples=3, agreeing_samples=3, governed_metric=False)
    assert exact.explain(at).confidence == 0.75
    assert exact.decide(at) is None
    under = signals(samples=3, agreeing_samples=2, governed_metric=False)
    assert exact.decide(under) is AbstainReason.BELOW_THRESHOLD


def test_a_failed_signal_abstains_at_any_threshold_with_its_own_reason():
    """A threshold of zero ships every score. It does not ship an answer whose
    grounding was refused or whose citations failed."""
    rule = CalibratedAbstention.from_document(document(0.0))

    assert rule.decide(signals(repair_retries=9, governed_metric=False)) is None
    assert rule.decide(signals(tool_results=0)) is AbstainReason.NO_TOOL_RESULT
    assert rule.decide(signals(verification_passed=False)) is AbstainReason.VERIFICATION_FAILED
    assert rule.decide(signals(grounding_passed=False)) is AbstainReason.GROUNDING_FAILED
    assert rule.decide(signals(grounding_passed=None)) is AbstainReason.GROUNDING_FAILED
    for failed in (signals(tool_results=0), signals(grounding_passed=False)):
        assert rule.decide(failed) is ConservativeAbstention().decide(failed)


def test_a_policy_that_earned_no_threshold_ships_nothing():
    """A threshold that was never earned is not a threshold of zero."""
    rule = CalibratedAbstention.from_document(document(None))

    assert rule.threshold is None
    assert rule.decide(signals()) is AbstainReason.BELOW_THRESHOLD
    assert rule.why(signals()).startswith("no answer ships under this policy: uncalibrated")


def test_a_document_this_rule_cannot_read_is_refused(tmp_path):
    good = document(0.8)
    with pytest.raises(AbstentionPolicyError, match="combination version 2"):
        CalibratedAbstention.from_document({**good, "combination_version": COMBINATION_VERSION + 1})
    with pytest.raises(AbstentionPolicyError, match="no thresholds.global"):
        CalibratedAbstention.from_document({**good, "thresholds": {"per_class": {}}})
    for wrong in (1.5, -0.1, "0.8", True):
        with pytest.raises(AbstentionPolicyError, match="from 0 to 1 or null"):
            CalibratedAbstention.from_document({**good, "thresholds": {"global": wrong}})
    with pytest.raises(AbstentionPolicyError, match="no target_conditional_accuracy"):
        CalibratedAbstention.from_document({**good, "min_support": None})

    with pytest.raises(AbstentionPolicyError, match="an eval run writes it"):
        CalibratedAbstention.load(tmp_path / "absent.json")
    (tmp_path / "torn.json").write_text("{", encoding="utf-8")
    with pytest.raises(AbstentionPolicyError, match="is not JSON"):
        CalibratedAbstention.load(tmp_path / "torn.json")
    (tmp_path / "list.json").write_text("[]", encoding="utf-8")
    with pytest.raises(AbstentionPolicyError, match="no policy object"):
        CalibratedAbstention.load(tmp_path / "list.json")


def test_the_rule_reads_the_global_threshold_of_a_written_policy(tmp_path):
    """The document also holds a threshold per eval class. A question asked of
    the pipeline carries no class, so those are not read."""
    path = tmp_path / "abstention_policy.json"
    held = document(0.9)
    held["thresholds"]["per_class"] = {"lookup": 0.2}
    path.write_text(json.dumps(held), encoding="utf-8")

    rule = CalibratedAbstention.load(path)
    assert rule.threshold == 0.9
    assert rule.decide(signals(repair_retries=1)) is AbstainReason.BELOW_THRESHOLD
    assert isinstance(rule, AbstentionRule)
    assert DEFAULT_ABSTENTION_POLICY == "configs/abstention_policy.json"


def test_a_threshold_fitted_on_scored_answers_is_the_one_the_rule_holds():
    """Calibrate on records scored with the rule's own confidence, write the
    document, read it back: the rule ships what the fit answered."""
    clean = signals()
    shaky = signals(repair_retries=2, governed_metric=False)
    records = [
        {
            "case_id": f"c{i}",
            "case_class": "metric",
            "correct": s is clean,
            "abstained": False,
            "confidence": combined_confidence(confidence_signals(s)),
        }
        for i in range(60)
        for s in (clean, shaky)
    ]
    policy = AbstentionPolicy.calibrate(records, target=0.9, min_support=30, per_class=False)
    rule = CalibratedAbstention.from_document(policy.to_document(suite_version="1", commit="c"))

    assert rule.threshold is not None and rule.threshold > 0.5
    assert rule.decide(clean) is None
    assert rule.decide(shaky) is AbstainReason.BELOW_THRESHOLD


# --------------------------------------------------------------------------
# The pipeline
# --------------------------------------------------------------------------


class NoFindings:
    def findings(self, window: TimeWindow | None) -> list[dict[str, Any]]:
        return []


class Scripted:
    def __init__(self, script: Sequence[object]) -> None:
        self.script = list(script)

    def structured(self, model, emit, *, max_retries=2):  # noqa: ANN001, ANN201
        feedback = None
        for attempt in range(max_retries + 1):
            prompt = emit(feedback)
            entry = self.script.pop(0)
            try:
                return model.model_validate(entry(prompt) if callable(entry) else entry)
            except ValidationError as error:
                if attempt == max_retries:
                    raise
                feedback = f"rejected: {error.error_count()} errors"
        raise AssertionError("unreachable")


PLAN = {"steps": [{"tool": "get_findings", "args": {"window": WINDOW, "severity_min": "HIGH"}}]}
NONE = "The run raised 0 findings at HIGH severity or above."


def draft(text: str) -> Callable[[str], dict[str, Any]]:
    def emit(prompt: str) -> dict[str, Any]:
        cited = RESULT_ID.findall(prompt)
        return {"answerable": True, "facts": [], "text": text, "cited_result_ids": cited}

    return emit


def ask(repo_root, threshold: float | None, script: Sequence[object], **kwargs: Any):  # noqa: ANN001, ANN201
    registry = build_default_registry(metrics_path=repo_root / METRICS, findings=NoFindings())
    rule = CalibratedAbstention.from_document(document(threshold))
    pipeline = AnswerPipeline(
        registry=registry, adapter=Scripted(script), abstention=rule, **kwargs
    )
    return pipeline(QUESTION)


def test_the_pipeline_ships_an_answer_at_the_threshold_and_names_one_under_it(repo_root):
    """A findings call reads no governed metric, so the answer scores
    (1 + 0 + 1) / 3 with no repair: over 0.6 and under 0.7."""
    shipped = ask(repo_root, 0.6, [PLAN, draft(NONE)])
    assert shipped.status == "answered", shipped.abstain_detail
    assert shipped.confidence.governed_metric is False

    held = ask(repo_root, 0.7, [PLAN, draft(NONE)])
    assert held.abstain_reason is AbstainReason.BELOW_THRESHOLD
    assert held.abstain_detail == (
        "the answer's confidence is 0.667, under the calibrated threshold of 0.7"
    )
    assert held.text is None and held.confidence.grounding_passed is True


def test_the_agreement_of_a_vote_reaches_the_threshold(repo_root):
    """Three samples that agree add an agreement of 1 to the score:
    (1 + 1 + 0 + 1) / 4 is over 0.7, where one sample's 0.667 is under it."""
    voted = ask(repo_root, 0.7, [PLAN, PLAN, PLAN, draft(NONE)], consensus=SelfConsistency(3))

    assert voted.status == "answered", voted.abstain_detail
    assert (voted.confidence.samples, voted.confidence.agreeing_samples) == (3, 3)


def test_a_grounding_refusal_keeps_its_own_reason_under_the_rule(repo_root):
    seven = draft("The run raised 7 findings.")
    refused = ask(repo_root, 0.0, [PLAN, seven, seven])

    assert refused.abstain_reason is AbstainReason.GROUNDING_FAILED
    assert "'7'" in str(refused.abstain_detail)


def test_a_question_that_ran_no_tool_reports_no_governed_metric(repo_root):
    answer = ask(repo_root, 0.0, [{"steps": [], "data_needed": ["a tool"]}])

    assert answer.abstain_reason is AbstainReason.NO_TOOL_RESULT
    assert answer.confidence.governed_metric is None
