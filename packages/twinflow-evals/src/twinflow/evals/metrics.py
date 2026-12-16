"""The four eval metrics, computed from scored records and nothing else.

    agent_eval_accuracy          correct over scored, abstentions scored as 5.14 says
    calibrated_abstention_rate   test-split cases abstained on under the policy
                                 fitted on the calibration split
    grounding_pass_rate          grounding passes over answers that report a verdict
    retry_resolution_rate        resolved after retry over needed a retry

Every metric carries its numerator and denominator. A metric whose denominator
is zero is None, never zero or one: a rate over nothing is not a measurement,
and the README marker it would feed stays TBD until a run supplies one.
"""

from __future__ import annotations

import math
import statistics
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from twinflow.accuracy import AbstentionPolicy


@dataclass(frozen=True, slots=True)
class Rate:
    numerator: int
    denominator: int

    @property
    def value(self) -> float | None:
        return None if self.denominator == 0 else self.numerator / self.denominator

    def as_dict(self) -> dict[str, Any]:
        return {"value": self.value, "numerator": self.numerator, "denominator": self.denominator}


def accuracy(records: Sequence[Mapping[str, Any]]) -> Rate:
    return Rate(sum(bool(r["correct"]) for r in records), len(records))


def grounding_rate(records: Sequence[Mapping[str, Any]]) -> Rate:
    """Over answers that carry a verdict. An answer with no verdict is unmeasured."""
    verdicts = [r["grounding"] for r in records if r.get("grounding") is not None]
    return Rate(sum(v == "pass" for v in verdicts), len(verdicts))


def retry_rate(records: Sequence[Mapping[str, Any]]) -> Rate:
    """The definition of `twinflow.accuracy.retry_resolution_rate`, over records."""
    needed = [r for r in records if r.get("needed_retry")]
    return Rate(sum(bool(r.get("resolved_after_retry")) for r in needed), len(needed))


def policy_abstains(policy: AbstentionPolicy, record: Mapping[str, Any]) -> bool:
    if record["abstained"]:
        return True
    return policy.decide_score(record.get("confidence"), str(record["case_class"])).abstain


def abstention_rate(policy: AbstentionPolicy, records: Sequence[Mapping[str, Any]]) -> Rate:
    return Rate(sum(policy_abstains(policy, r) for r in records), len(records))


def conditional_accuracy(policy: AbstentionPolicy, records: Sequence[Mapping[str, Any]]) -> Rate:
    """Accuracy on the cases the policy answers: the figure VAL-GATE-AGT-001 bounds."""
    answered = [r for r in records if not policy_abstains(policy, r)]
    return Rate(sum(bool(r["correct"]) for r in answered), len(answered))


def over_refusal(records: Sequence[Mapping[str, Any]]) -> Rate:
    """Abstentions on cases that had an answer, over cases that had one."""
    answerable = [r for r in records if not r["expected_abstain"]]
    return Rate(sum(bool(r["abstained"]) for r in answerable), len(answerable))


def abstention_recall(records: Sequence[Mapping[str, Any]]) -> Rate:
    required = [r for r in records if r["expected_abstain"]]
    return Rate(sum(bool(r["abstained"]) for r in required), len(required))


def _total_cost(records: Sequence[Mapping[str, Any]]) -> float | None:
    costs = [r.get("cost_usd") for r in records]
    if not costs or any(c is None for c in costs):
        return None
    return math.fsum(float(c) for c in costs if c is not None)


def _p50_latency(records: Sequence[Mapping[str, Any]]) -> int | None:
    values = [r["sim_latency_us"] for r in records if r.get("sim_latency_us") is not None]
    if not values or len(values) != len(records):
        return None
    return int(statistics.median_low(values))


def split(records: Sequence[Mapping[str, Any]], name: str) -> list[Mapping[str, Any]]:
    return [r for r in records if r["split"] == name]


def compute_metrics(
    records: Sequence[Mapping[str, Any]],
    policy: AbstentionPolicy,
) -> dict[str, Any]:
    """The four metrics, the companions that keep them honest, and per class."""
    test = split(records, "test")
    per_class: dict[str, dict[str, Any]] = {}
    for name in sorted({str(r["case_class"]) for r in records}):
        subset = [r for r in records if r["case_class"] == name]
        per_class[name] = {
            "accuracy": accuracy(subset).as_dict(),
            "grounding_pass_rate": grounding_rate(subset).as_dict(),
        }
    return {
        "agent_eval_accuracy": accuracy(records).as_dict(),
        "calibrated_abstention_rate": abstention_rate(policy, test).as_dict(),
        "grounding_pass_rate": grounding_rate(records).as_dict(),
        "retry_resolution_rate": retry_rate(records).as_dict(),
        "conditional_accuracy_above_threshold": conditional_accuracy(policy, test).as_dict(),
        "over_refusal_rate": over_refusal(records).as_dict(),
        "abstention_recall": abstention_recall(records).as_dict(),
        "cost_usd": _total_cost(records),
        "p50_sim_latency_us": _p50_latency(records),
        "per_class": per_class,
    }
