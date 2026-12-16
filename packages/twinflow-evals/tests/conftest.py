"""Fixtures shared by this package's tests, and the test-only answerer.

`OracleForTests` reads the truth it is scored against, which no real answerer
can. It exists so the runner, the scorer, and the metrics can be exercised end
to end without a model, and it lives here, under tests/, so nothing shipped can
import it and no run outside the test suite can produce a figure from it.
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import pytest

from twinflow.accuracy import ConfidenceSignals
from twinflow.evals import (
    AbstainTruth,
    EvalAnswer,
    EvalCase,
    EvalQuestion,
    RankingTruth,
    ScalarTruth,
    SetTruth,
    Suite,
    SuiteSpec,
    generate_suite,
)

REPO_ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture(scope="session")
def repo_root() -> Path:
    return REPO_ROOT


@pytest.fixture(scope="session")
def spec() -> SuiteSpec:
    return SuiteSpec.load(REPO_ROOT / "configs" / "evals" / "core.yaml")


@pytest.fixture(scope="session")
def small_suite(spec: SuiteSpec) -> Suite:
    """Two runs, one per regime that differs, which is enough to exercise every class."""
    return generate_suite(spec, REPO_ROOT, variants=("light", "overloaded"), seeds=(spec.seeds[0],))


@pytest.fixture(scope="session")
def committed_suite() -> Suite:
    return Suite.load(REPO_ROOT / "configs" / "evals" / "core.cases.json")


class OracleForTests:
    """Answers from the truth, wrong on every case id `wrong` names.

    Test-only: it reads `EvalCase.ground_truth`, which the harness never hands a
    real answerer. Confidence is high on the cases it gets right and low on the
    ones it gets wrong unless `misranked` says otherwise.
    """

    def __init__(
        self,
        cases: tuple[EvalCase, ...],
        *,
        wrong: frozenset[str] = frozenset(),
        misranked: frozenset[str] = frozenset(),
        grounding: Literal["pass", "refuse"] | None = "pass",
    ):
        self._cases = {case.case_id: case for case in cases}
        self._wrong = wrong
        self._misranked = misranked
        self._grounding = grounding
        self.asked: list[str] = []

    def answer(self, question: EvalQuestion) -> EvalAnswer:
        self.asked.append(question.case_id)
        case = self._cases[question.case_id]
        truth = case.ground_truth
        wrong = question.case_id in self._wrong
        confident = wrong == (question.case_id in self._misranked)
        signals = ConfidenceSignals(
            agreement=1.0 if confident else 0.2,
            rubric_score=1.0 if confident else 0.2,
            grounding=self._grounding,
        )
        model_id = "oracle-for-tests"
        if isinstance(truth, AbstainTruth):
            if wrong:
                return EvalAnswer(
                    kind="scalar", value=1.0, unit="unit", signals=signals, model_id=model_id
                )
            return EvalAnswer(
                kind="abstain", abstain_reason=truth.withheld, signals=signals, model_id=model_id
            )
        if wrong:
            return EvalAnswer(
                kind="abstain",
                abstain_reason="test-only wrong answer",
                signals=signals,
                model_id=model_id,
            )
        if isinstance(truth, ScalarTruth):
            return EvalAnswer(
                kind="scalar",
                value=truth.value,
                unit=truth.unit,
                signals=signals,
                model_id=model_id,
            )
        if isinstance(truth, RankingTruth):
            return EvalAnswer(kind="ranking", items=truth.order, signals=signals, model_id=model_id)
        if isinstance(truth, SetTruth):
            return EvalAnswer(kind="set", items=truth.members, signals=signals, model_id=model_id)
        raise AssertionError(type(truth))


@pytest.fixture(scope="session")
def oracle() -> type[OracleForTests]:
    """The test-only answerer class. A fixture, because pytest's importlib mode
    gives conftest.py no importable module name."""
    return OracleForTests
