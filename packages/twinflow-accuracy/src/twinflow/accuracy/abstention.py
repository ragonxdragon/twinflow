"""Calibrated abstention (E26g): a threshold fitted on scored eval results.

docs/design/ai-layer.md section 5.3.2(g) fixes the procedure. Sweep a threshold
over the combined confidence score on the eval suite's calibration split, and
select the lowest threshold whose conditional accuracy on answered questions has
a Wilson 95% lower bound at or above `target_conditional_accuracy` with at least
`min_support` answered cases. Below that threshold the pipeline abstains.

The results arrive as `EvalResultRecord` mappings, the shape published at
schemas/agent/eval_result/v1.json, and not as a class the eval harness owns.
Section 2 records why: the harness runs the agent, the agent depends on this
package, and a class owned by the harness here would close the cycle.

Nothing here invents a threshold. When no candidate clears the target with the
required support, the policy carries no threshold and abstains on everything,
and says so in its reason, because a threshold that was never earned is a guess.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, NotRequired, TypedDict

from pydantic import BaseModel, ConfigDict, Field

#: The two-sided 95% normal quantile, to the precision float64 carries.
WILSON_Z_95 = 1.959963984540054

#: ai.accuracy.abstention.target_conditional_accuracy, the shipped default.
DEFAULT_TARGET_CONDITIONAL_ACCURACY = 0.98

#: ai.accuracy.abstention.min_support, the shipped default.
DEFAULT_MIN_SUPPORT = 30

#: The version of `combined_confidence`, recorded on every policy document so a
#: threshold fitted under one combination is never applied under another.
COMBINATION_VERSION = 1


class EvalResultRecord(TypedDict):
    """One scored eval case, as schemas/agent/eval_result/v1.json publishes it.

    Only the fields calibration reads are required here. The published schema
    carries more, and a record carrying them is still this type.
    """

    case_id: str
    case_class: str
    split: Literal["calibration", "test"]
    expected_abstain: bool
    abstained: bool
    correct: bool
    confidence: float | None
    score: NotRequired[float]


class ConfidenceSignals(BaseModel):
    """The five signals section 5.3.2(g) names, each optional.

    An answerer that does not produce a signal leaves it None. A missing signal
    is not a passing one, so `combined_confidence` averages only the signals
    present and returns None when there are none.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    agreement: float | None = Field(default=None, ge=0.0, le=1.0)
    rubric_score: float | None = Field(default=None, ge=0.0, le=1.0)
    repair_retries: int | None = Field(default=None, ge=0)
    governed_metric: bool | None = None
    grounding: Literal["pass", "refuse"] | None = None


def combined_confidence(signals: ConfidenceSignals) -> float | None:
    """Combination version 1: an equal-weight mean of the signals present.

    Equal weights, because no scored run exists yet to fit weights against, and
    a weighting chosen by hand would be a claim about which signal matters with
    no measurement behind it. A grounding refusal forces zero: an answer that
    cites a number no result produced does not ship at any threshold.
    """
    if signals.grounding == "refuse":
        return 0.0
    parts: list[float] = []
    if signals.agreement is not None:
        parts.append(signals.agreement)
    if signals.rubric_score is not None:
        parts.append(signals.rubric_score)
    if signals.repair_retries is not None:
        parts.append(1.0 / (1.0 + signals.repair_retries))
    if signals.governed_metric is not None:
        parts.append(1.0 if signals.governed_metric else 0.0)
    if signals.grounding == "pass":
        parts.append(1.0)
    if not parts:
        return None
    return math.fsum(parts) / len(parts)


def wilson_lower_bound(successes: int, n: int, z: float = WILSON_Z_95) -> float:
    """The Wilson score interval's lower bound for `successes` out of `n`.

    Wilson rather than the normal approximation, because the interesting region
    is a proportion near one on a few hundred cases, where the normal interval
    runs past one and says nothing.
    """
    if n <= 0:
        raise ValueError("a bound over no trials is not a bound")
    if not 0 <= successes <= n:
        raise ValueError(f"successes must lie in [0, {n}], got {successes}")
    p = successes / n
    z2 = z * z
    center = p + z2 / (2 * n)
    spread = z * math.sqrt(p * (1 - p) / n + z2 / (4 * n * n))
    return (center - spread) / (1 + z2 / n)


def min_support_for(target: float, z: float = WILSON_Z_95) -> int:
    """The fewest answered cases, all correct, whose Wilson bound clears `target`.

    Below this support no threshold can clear the target, whatever the answerer
    does, so a suite smaller than this cannot calibrate at that target.
    """
    if not 0.0 < target < 1.0:
        raise ValueError("the target lies strictly between 0 and 1")
    n = 1
    while wilson_lower_bound(n, n, z) < target:
        n += 1
    return n


@dataclass(frozen=True, slots=True)
class RiskCoveragePoint:
    """One threshold on the sweep, with the support behind it."""

    threshold: float
    answered: int
    correct: int
    total: int
    wilson_lower: float | None

    @property
    def coverage(self) -> float:
        return self.answered / self.total if self.total else 0.0

    @property
    def risk(self) -> float | None:
        return None if self.answered == 0 else 1.0 - self.correct / self.answered


@dataclass(frozen=True, slots=True)
class RiskCoverageCurve:
    """The sweep, ascending in threshold, so descending in coverage."""

    points: tuple[RiskCoveragePoint, ...]

    def area(self) -> float | None:
        """Area under risk against coverage, by the trapezoid rule.

        None when fewer than two points carry a risk, since one point bounds no
        area and reporting zero would read as a perfect answerer.
        """
        usable = sorted(
            ((p.coverage, p.risk) for p in self.points if p.risk is not None),
            key=lambda pair: pair[0],
        )
        if len(usable) < 2:
            return None
        total = 0.0
        for (x0, y0), (x1, y1) in zip(usable, usable[1:], strict=False):
            total += (x1 - x0) * (y0 + y1) / 2.0
        return total


@dataclass(frozen=True, slots=True)
class AbstentionDecision:
    abstain: bool
    confidence: float | None
    threshold: float | None
    reason: str


def _confidence_of(record: Mapping[str, Any]) -> float | None:
    value = record.get("confidence")
    if value is None or bool(record.get("abstained")):
        return None
    return float(value)


def answered_at(results: Sequence[Mapping[str, Any]], threshold: float) -> int:
    """How many records the policy answers at `threshold`.

    A record the answerer itself abstained on, or one with no confidence score,
    is never answered: a missing score cannot clear any threshold.
    """
    count = 0
    for record in results:
        confidence = _confidence_of(record)
        if confidence is not None and confidence >= threshold:
            count += 1
    return count


def sweep(results: Sequence[Mapping[str, Any]]) -> RiskCoverageCurve:
    """Every distinct confidence value as a candidate threshold, ascending."""
    total = len(results)
    scored = sorted(
        (c, bool(r["correct"])) for r in results if (c := _confidence_of(r)) is not None
    )
    thresholds = sorted({c for c, _ in scored})
    points: list[RiskCoveragePoint] = []
    for threshold in thresholds:
        kept = [ok for c, ok in scored if c >= threshold]
        answered = len(kept)
        correct = sum(kept)
        points.append(
            RiskCoveragePoint(
                threshold=threshold,
                answered=answered,
                correct=correct,
                total=total,
                wilson_lower=wilson_lower_bound(correct, answered) if answered else None,
            )
        )
    return RiskCoverageCurve(tuple(points))


def _select(curve: RiskCoverageCurve, target: float, min_support: int) -> float | None:
    for point in curve.points:
        if (
            point.answered >= min_support
            and point.wilson_lower is not None
            and point.wilson_lower >= target
        ):
            return point.threshold
    return None


@dataclass(frozen=True)
class AbstentionPolicy:
    """A fitted threshold, per class where the class had the support for one.

    `threshold` None means no candidate cleared the target, and the policy then
    abstains on every question, which is the only honest behavior for a
    threshold that was never earned.
    """

    target: float
    min_support: int
    threshold: float | None
    per_class: Mapping[str, float] = field(default_factory=dict)
    curve: RiskCoverageCurve = field(default_factory=lambda: RiskCoverageCurve(()))
    n_records: int = 0

    @classmethod
    def calibrate(
        cls,
        results: Sequence[Mapping[str, Any]],
        target: float = DEFAULT_TARGET_CONDITIONAL_ACCURACY,
        min_support: int = DEFAULT_MIN_SUPPORT,
        *,
        per_class: bool = True,
    ) -> AbstentionPolicy:
        """Fit on `results`, which the caller restricts to the calibration split."""
        if not 0.5 <= target <= 1.0:
            raise ValueError("target_conditional_accuracy lies in [0.5, 1.0]")
        if min_support < 1:
            raise ValueError("min_support is at least one answered case")
        curve = sweep(results)
        threshold = _select(curve, target, min_support)
        fitted: dict[str, float] = {}
        if per_class:
            for name in sorted({str(r["case_class"]) for r in results}):
                subset = [r for r in results if r["case_class"] == name]
                chosen = _select(sweep(subset), target, min_support)
                if chosen is not None:
                    fitted[name] = chosen
        return cls(
            target=target,
            min_support=min_support,
            threshold=threshold,
            per_class=fitted,
            curve=curve,
            n_records=len(results),
        )

    def threshold_for(self, case_class: str | None) -> float | None:
        if case_class is not None and case_class in self.per_class:
            return self.per_class[case_class]
        return self.threshold

    def decide_score(
        self, confidence: float | None, case_class: str | None = None
    ) -> AbstentionDecision:
        threshold = self.threshold_for(case_class)
        if threshold is None:
            return AbstentionDecision(
                True,
                confidence,
                None,
                f"uncalibrated: no threshold reached a Wilson 95% lower bound of {self.target} "
                f"with {self.min_support} answered cases",
            )
        if confidence is None:
            return AbstentionDecision(True, None, threshold, "no confidence signal")
        if confidence < threshold:
            return AbstentionDecision(True, confidence, threshold, "below threshold")
        return AbstentionDecision(False, confidence, threshold, "at or above threshold")

    def decide(
        self, signals: ConfidenceSignals, case_class: str | None = None
    ) -> AbstentionDecision:
        return self.decide_score(combined_confidence(signals), case_class)

    def risk_coverage_curve(self) -> RiskCoverageCurve:
        return self.curve

    def to_document(self, *, suite_version: str, commit: str) -> dict[str, Any]:
        """The configs/abstention_policy.json shape section 6.3 lists."""
        return {
            "suite_version": suite_version,
            "commit": commit,
            "combination_version": COMBINATION_VERSION,
            "target_conditional_accuracy": self.target,
            "min_support": self.min_support,
            "n_records": self.n_records,
            "thresholds": {
                "global": self.threshold,
                "per_class": dict(sorted(self.per_class.items())),
            },
            "risk_coverage": [
                {
                    "threshold": p.threshold,
                    "coverage": p.coverage,
                    "risk": p.risk,
                    "answered": p.answered,
                    "correct": p.correct,
                    "wilson_lower": p.wilson_lower,
                }
                for p in self.curve.points
            ],
            "risk_coverage_area": self.curve.area(),
        }
