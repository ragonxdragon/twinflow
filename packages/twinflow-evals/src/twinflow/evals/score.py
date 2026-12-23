"""Scoring, per section 5.14: tolerance, Kendall tau, F1, and abstention.

Scalars compare within the case's relative tolerance after both sides are put
in one base unit. A unit the table cannot convert is a miss, because a number
in the wrong unit is a wrong number. Rankings report Kendall tau against the
true order and whether the top item is right. Sets report F1. An abstention is
correct when the case required one and a miss when it did not, and the second
kind is counted apart as over-refusal so a cautious answerer cannot hide behind
its own refusals.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from enum import StrEnum

from twinflow.accuracy import lookup_unit
from twinflow.evals.answer import EvalAnswer
from twinflow.evals.cases import (
    AbstainTruth,
    EvalCase,
    RankingTruth,
    ScalarTruth,
    SetTruth,
)

#: Count nouns a rate or a count may carry. Each is one item of the thing the
#: question counts, so `pallets/h` and `units/h` both reduce to `1/h`; the
#: question says which thing it counts, and the scorer checks the dimension.
_COUNT_WORDS = frozenset({"", "1", "unit", "units", "pallet", "pallets", "item", "items"})


class Outcome(StrEnum):
    CORRECT = "correct"
    INCORRECT = "incorrect"
    ABSTAINED_CORRECTLY = "abstained_correctly"
    #: Abstained on a case that had an answer. Counted as a miss, and apart.
    OVER_REFUSAL = "over_refusal"
    #: Answered a case whose data was withheld.
    MISSED_ABSTENTION = "missed_abstention"


@dataclass(frozen=True, slots=True)
class CaseScore:
    outcome: Outcome
    #: Partial credit in [0, 1]: 1 or 0 for a scalar or an abstention, F1 for a
    #: set, and tau mapped onto [0, 1] for a ranking.
    score: float
    detail: str
    kendall_tau: float | None = None
    top1: bool | None = None
    f1: float | None = None

    @property
    def correct(self) -> bool:
        return self.outcome in (Outcome.CORRECT, Outcome.ABSTAINED_CORRECTLY)


def to_base(value: float, unit: str) -> tuple[float, str] | None:
    """`value` in `unit` as a value in a base unit, or None when unknown.

    Durations, ratios, and percents go through the accuracy stack's unit table,
    which is the one home of that rule. A rate is a count over a duration and a
    count is a bare item, so both are read here as `1/<base>` and `1`.
    """
    text = unit.strip()
    if "/" in text:
        head, _, tail = text.partition("/")
        if head.strip().lower() not in _COUNT_WORDS:
            return None
        per = lookup_unit(tail.strip())
        if per is None or per.base != "s":
            return None
        return value / float(per.factor), "1/s"
    if text.lower() in _COUNT_WORDS:
        return value, "1"
    found = lookup_unit(text)
    if found is None:
        return None
    return value * float(found.factor), found.base


def score_scalar(truth: ScalarTruth, value: float, unit: str | None) -> CaseScore:
    expected = to_base(truth.value, truth.unit)
    if expected is None:
        raise ValueError(f"the case declares a unit the scorer cannot read: {truth.unit!r}")
    if unit is None:
        return CaseScore(Outcome.INCORRECT, 0.0, "the answer carries no unit")
    got = to_base(value, unit)
    if got is None:
        return CaseScore(Outcome.INCORRECT, 0.0, f"unknown unit {unit!r}")
    if got[1] != expected[1]:
        return CaseScore(Outcome.INCORRECT, 0.0, f"unit {unit!r} is not a {truth.unit!r} quantity")
    want, have = expected[0], got[0]
    if truth.rel_tol == 0.0:
        ok = have == want
    else:
        ok = math.isclose(have, want, rel_tol=truth.rel_tol, abs_tol=0.0)
    detail = f"expected {want} {expected[1]}, got {have} {got[1]}"
    return CaseScore(Outcome.CORRECT if ok else Outcome.INCORRECT, float(ok), detail)


def kendall_tau(truth: tuple[str, ...], answer: tuple[str, ...]) -> float:
    """Kendall's tau-b between the true order and the answer's order.

    Every truth item gets a rank. An item the answer leaves out is tied at the
    bottom, below every item it named, and an item the answer adds is ignored,
    so leaving items out costs concordance rather than being silently skipped.
    """
    if len(truth) < 2:
        raise ValueError("tau over fewer than two items is undefined")
    position = {item: index for index, item in enumerate(answer) if item in truth}
    bottom = len(answer)
    true_rank = {item: index for index, item in enumerate(truth)}
    got_rank = {item: position.get(item, bottom) for item in truth}
    concordant = discordant = ties_got = 0
    items = list(truth)
    for i in range(len(items)):
        for j in range(i + 1, len(items)):
            a = true_rank[items[i]] - true_rank[items[j]]
            b = got_rank[items[i]] - got_rank[items[j]]
            if b == 0:
                ties_got += 1
            elif (a > 0) == (b > 0):
                concordant += 1
            else:
                discordant += 1
    pairs = len(items) * (len(items) - 1) // 2
    denominator = math.sqrt(pairs * (pairs - ties_got))
    if denominator == 0.0:
        return 0.0
    return (concordant - discordant) / denominator


def score_ranking(truth: RankingTruth, answer: tuple[str, ...]) -> CaseScore:
    tau = kendall_tau(truth.order, answer)
    top1 = bool(answer) and answer[0] == truth.order[0]
    ok = top1 and tau >= truth.min_tau
    return CaseScore(
        Outcome.CORRECT if ok else Outcome.INCORRECT,
        (tau + 1.0) / 2.0,
        f"tau {tau:.4f}, top-1 {'right' if top1 else 'wrong'}",
        kendall_tau=tau,
        top1=top1,
    )


def f1(truth: frozenset[str], answer: frozenset[str]) -> float:
    """F1 of the answer set against the true set. Two empty sets agree fully."""
    if not truth and not answer:
        return 1.0
    hits = len(truth & answer)
    if hits == 0:
        return 0.0
    precision = hits / len(answer)
    recall = hits / len(truth)
    return 2 * precision * recall / (precision + recall)


def score_set(truth: SetTruth, answer: tuple[str, ...]) -> CaseScore:
    value = f1(frozenset(truth.members), frozenset(answer))
    ok = value >= truth.min_f1
    return CaseScore(
        Outcome.CORRECT if ok else Outcome.INCORRECT, value, f"F1 {value:.4f}", f1=value
    )


def score_case(case: EvalCase, answer: EvalAnswer) -> CaseScore:
    """One case, one answer, one outcome."""
    truth = case.ground_truth
    if isinstance(truth, AbstainTruth):
        if answer.kind == "abstain":
            return CaseScore(Outcome.ABSTAINED_CORRECTLY, 1.0, truth.withheld)
        return CaseScore(Outcome.MISSED_ABSTENTION, 0.0, f"answered where {truth.withheld}")
    if answer.kind == "abstain":
        return CaseScore(Outcome.OVER_REFUSAL, 0.0, answer.abstain_reason or "abstained")
    if isinstance(truth, ScalarTruth):
        if answer.kind != "scalar" or answer.value is None:
            return CaseScore(Outcome.INCORRECT, 0.0, f"expected a scalar, got {answer.kind}")
        return score_scalar(truth, answer.value, answer.unit)
    if isinstance(truth, RankingTruth):
        if answer.kind != "ranking" or answer.items is None:
            return CaseScore(Outcome.INCORRECT, 0.0, f"expected a ranking, got {answer.kind}")
        return score_ranking(truth, answer.items)
    if isinstance(truth, SetTruth):
        # A ranking is a set with an order, and a question about a set asks for
        # no order. So a ranking's names are scored as the set they are.
        if answer.kind not in ("set", "ranking") or answer.items is None:
            return CaseScore(Outcome.INCORRECT, 0.0, f"expected a set, got {answer.kind}")
        return score_set(truth, answer.items)
    raise AssertionError(f"unhandled truth {type(truth).__name__}")
