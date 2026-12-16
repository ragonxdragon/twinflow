"""The runner: select cases, ask the answerer, score, and write records.

A run is fixed by the suite, the selection, and the seed. The fast subset is
stratified across the classes that have cases, and the order inside a class is a
hash of the seed and the case id, so two runs at one seed ask the same questions
in the same order and a replay against one cassette scores the same.
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from twinflow.accuracy import combined_confidence
from twinflow.evals.answer import Answerer, EvalAnswer, EvalQuestion, TransportMode
from twinflow.evals.cases import CaseClass, EvalCase, Suite
from twinflow.evals.score import CaseScore, score_case

#: The record version this runner writes, schemas/agent/eval_result/v1.json.
RECORD_SCHEMA_VERSION = "1.0"


def _order_key(seed: int, case_id: str) -> str:
    return hashlib.blake2b(f"{seed}\x1f{case_id}".encode(), digest_size=16).hexdigest()


def fast_subset(cases: Sequence[EvalCase], size: int, seed: int) -> tuple[EvalCase, ...]:
    """`size` cases, round-robin across the classes present, in a seeded order.

    Round-robin is the stratification: every class with cases is drawn from in
    turn until the subset is full or the class runs out, so a class with few
    cases is not crowded out by one with many.
    """
    if size < 1:
        raise ValueError("a subset holds at least one case")
    buckets: dict[CaseClass, list[EvalCase]] = {}
    for case in cases:
        buckets.setdefault(case.case_class, []).append(case)
    queues = {
        name: sorted(bucket, key=lambda c: _order_key(seed, c.case_id))
        for name, bucket in buckets.items()
    }
    order = [c for c in CaseClass if c in queues]
    chosen: list[EvalCase] = []
    depth = 0
    while len(chosen) < size and any(depth < len(queues[c]) for c in order):
        for name in order:
            if depth < len(queues[name]) and len(chosen) < size:
                chosen.append(queues[name][depth])
        depth += 1
    return tuple(sorted(chosen, key=lambda c: c.case_id))


@dataclass(frozen=True)
class ScoredCase:
    case: EvalCase
    answer: EvalAnswer
    score: CaseScore


def to_record(
    scored: ScoredCase,
    *,
    suite_version: str,
    transport_mode: TransportMode,
    run_seed: int,
) -> dict[str, Any]:
    """One `EvalResultRecord`, in the shape schemas/agent/eval_result/v1.json publishes."""
    case, answer, score = scored.case, scored.answer, scored.score
    return {
        "schema_version": RECORD_SCHEMA_VERSION,
        "suite": case.suite,
        "suite_version": suite_version,
        "case_id": case.case_id,
        "case_class": case.case_class.value,
        "split": case.split.value,
        "run_seed": run_seed,
        "case_seed": case.run.seed,
        "transport_mode": transport_mode.value,
        "expected_abstain": case.expected_abstain,
        "abstained": answer.kind == "abstain",
        "outcome": score.outcome.value,
        "correct": score.correct,
        "score": score.score,
        "kendall_tau": score.kendall_tau,
        "top1": score.top1,
        "f1": score.f1,
        "confidence": combined_confidence(answer.signals),
        "signals": answer.signals.model_dump(mode="json"),
        "grounding": answer.signals.grounding,
        "needed_retry": answer.needed_retry,
        "resolved_after_retry": answer.resolved_after_retry,
        "cost_usd": answer.cost_usd,
        "sim_latency_us": answer.sim_latency_us,
        "model_id": answer.model_id,
    }


def run_cases(cases: Sequence[EvalCase], answerer: Answerer) -> list[ScoredCase]:
    """Ask, then score, in case id order. Nothing here reads the truth early."""
    scored: list[ScoredCase] = []
    for case in sorted(cases, key=lambda c: c.case_id):
        answer = answerer.answer(EvalQuestion.of(case))
        scored.append(ScoredCase(case, answer, score_case(case, answer)))
    return scored


def select(suite: Suite, *, fast: bool, size: int, seed: int) -> tuple[EvalCase, ...]:
    if not fast:
        return tuple(sorted(suite.cases, key=lambda c: c.case_id))
    return fast_subset(suite.cases, size, seed)
