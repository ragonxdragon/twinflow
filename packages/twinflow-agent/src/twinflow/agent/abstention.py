"""Abstain on a calibrated threshold: the rule that reads a fitted policy.

Section 5.3.2(g) of `docs/design/ai-layer.md`. An eval run scores every answer
with a combined confidence, sweeps a threshold over it, and writes the lowest
threshold whose answered questions reach the target accuracy to
`configs/abstention_policy.json`. `CalibratedAbstention` is the pipeline's
`AbstentionRule` that holds a question to that threshold:

    rule = CalibratedAbstention.load("configs/abstention_policy.json")
    pipeline = AnswerPipeline(registry=registry, adapter=adapter, abstention=rule)

The rule decides in two steps. A failed signal abstains first, exactly as
`ConservativeAbstention` does: no tool result, a verification failure, or a
grounding refusal stops an answer at any threshold. An answer that passes
those is then scored, and it abstains with `below_threshold` when its
confidence is under the threshold.

The confidence is `twinflow.accuracy.combined_confidence` over the signals the
answer carries, which is the one function the eval run scored its answers
with. `confidence_signals` turns an answer's `AnswerSignals` into that
function's input, and the eval harness calls it too, so a threshold fitted on
a run is read against the quantity it was fitted on.

Three limits hold:

    no threshold     A policy whose run earned no threshold abstains on every
                     question. A threshold that was never earned is not a
                     threshold of zero.
    one threshold    The document also holds a threshold per eval class. A
                     question asked of the pipeline carries no eval class, so
                     the rule reads the global threshold alone.
    one combination  A document written under another combination version is
                     refused. Its threshold is a cut on another quantity.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from twinflow.accuracy import (
    COMBINATION_VERSION,
    AbstentionDecision,
    AbstentionPolicy,
    ConfidenceSignals,
)
from twinflow.agent.answer import AbstainReason, AnswerSignals, ConservativeAbstention

#: Where an eval run writes the policy, relative to the repository root.
DEFAULT_ABSTENTION_POLICY = "configs/abstention_policy.json"


class AbstentionPolicyError(ValueError):
    """An abstention policy document that this rule cannot read a threshold from."""


def confidence_signals(signals: AnswerSignals) -> ConfidenceSignals:
    """An answer's signals as the five the combined confidence reads.

    The agreement is the share of the samples drawn that stand with the
    answer, and a single sample has none to report. No rubric verifier runs,
    so the rubric score is absent. A grounding check that did not run is
    absent, and not a refusal.
    """
    grounding = signals.grounding_passed
    return ConfidenceSignals(
        agreement=signals.agreeing_samples / signals.samples if signals.samples > 1 else None,
        rubric_score=None,
        repair_retries=signals.repair_retries,
        governed_metric=signals.governed_metric,
        grounding=None if grounding is None else ("pass" if grounding else "refuse"),
    )


class CalibratedAbstention:
    """The `AbstentionRule` that holds an answer to a fitted threshold."""

    def __init__(self, policy: AbstentionPolicy) -> None:
        self._policy = policy
        self._failed = ConservativeAbstention()

    @classmethod
    def from_document(cls, document: Mapping[str, Any]) -> CalibratedAbstention:
        """The rule for one `configs/abstention_policy.json` document."""
        version = document.get("combination_version")
        if version != COMBINATION_VERSION:
            raise AbstentionPolicyError(
                f"the policy was fitted under combination version {version!r}, and this rule "
                f"scores an answer under version {COMBINATION_VERSION}"
            )
        thresholds = document.get("thresholds")
        if not isinstance(thresholds, Mapping) or "global" not in thresholds:
            raise AbstentionPolicyError("the policy holds no thresholds.global")
        threshold = thresholds["global"]
        if threshold is not None and not _is_share(threshold):
            raise AbstentionPolicyError(
                f"thresholds.global is a number from 0 to 1 or null, not {threshold!r}"
            )
        target: Any = document.get("target_conditional_accuracy")
        support = document.get("min_support")
        if not _is_share(target) or isinstance(support, bool) or not isinstance(support, int):
            raise AbstentionPolicyError(
                "the policy states no target_conditional_accuracy or no min_support"
            )
        return cls(
            AbstentionPolicy(
                target=float(target),
                min_support=support,
                threshold=None if threshold is None else float(threshold),
                n_records=int(document.get("n_records") or 0),
            )
        )

    @classmethod
    def load(cls, path: Path | str = DEFAULT_ABSTENTION_POLICY) -> CalibratedAbstention:
        try:
            document = json.loads(Path(path).read_text(encoding="utf-8"))
        except FileNotFoundError:
            raise AbstentionPolicyError(
                f"no abstention policy at {path}: an eval run writes it, and no threshold "
                f"exists before one has"
            ) from None
        except json.JSONDecodeError as error:
            raise AbstentionPolicyError(f"{path} is not JSON: {error}") from None
        if not isinstance(document, Mapping):
            raise AbstentionPolicyError(f"{path} holds no policy object")
        return cls.from_document(document)

    @property
    def threshold(self) -> float | None:
        """The fitted threshold, or None when the run earned none."""
        return self._policy.threshold

    def explain(self, signals: AnswerSignals) -> AbstentionDecision:
        """The confidence, the threshold, and which side of it the answer is on."""
        return self._policy.decide(confidence_signals(signals))

    def decide(self, signals: AnswerSignals) -> AbstainReason | None:
        failed = self._failed.decide(signals)
        if failed is not None:
            return failed
        return AbstainReason.BELOW_THRESHOLD if self.explain(signals).abstain else None

    def why(self, signals: AnswerSignals) -> str:
        """The sentence an abstention with `below_threshold` carries."""
        decision = self.explain(signals)
        if decision.threshold is None:
            return f"no answer ships under this policy: {decision.reason}"
        if decision.confidence is None:
            return f"the answer carries no confidence signal to hold to {decision.threshold:g}"
        return (
            f"the answer's confidence is {decision.confidence:.3f}, under the calibrated "
            f"threshold of {decision.threshold:g}"
        )


def _is_share(value: object) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and 0.0 <= float(value) <= 1.0
    )
