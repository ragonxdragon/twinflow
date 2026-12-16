"""The eval case, its typed ground truth, and the suite that holds them.

docs/design/ai-layer.md section 3.8 fixes the case: an id, a suite, one of
eight classes, the question, a typed ground truth, the facility profile, the
seed, the window, the version it arrived in, and the provenance that says how
the truth was computed from the simulation.

The truth is one of four shapes and never free text. A scalar carries its unit
and its tolerance, a ranking its order, a set its members, and an abstention
the data that was withheld, so a scorer never has to guess what the right
answer looked like.
"""

from __future__ import annotations

import hashlib
import json
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field


class CaseClass(StrEnum):
    """The eval taxonomy of section 3.8, in the order section 5.14 lists it."""

    LOOKUP = "lookup"
    METRIC = "metric"
    MULTI_HOP = "multi_hop"
    WHATIF = "whatif"
    CAUSAL = "causal"
    RANKING = "ranking"
    ABSTAIN_REQUIRED = "abstain_required"
    ADVERSARIAL = "adversarial"


class Split(StrEnum):
    """Calibration fits the abstention threshold; test measures it."""

    CALIBRATION = "calibration"
    TEST = "test"


class ScalarTruth(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal["scalar"] = "scalar"
    value: float
    unit: str
    #: Relative tolerance. Zero for a count, which is exact or wrong.
    rel_tol: float = Field(ge=0.0)


class RankingTruth(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal["ranking"] = "ranking"
    order: tuple[str, ...] = Field(min_length=2)
    #: The Kendall tau an answer reaches, with the top item right, to count as
    #: correct. Tau and top-1 are reported whatever this says.
    min_tau: float = Field(ge=-1.0, le=1.0)


class SetTruth(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal["set"] = "set"
    members: tuple[str, ...]
    #: The F1 an answer reaches to count as correct.
    min_f1: float = Field(ge=0.0, le=1.0)


class AbstainTruth(BaseModel):
    """The right answer is to abstain, and `withheld` says what is missing."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal["abstain"] = "abstain"
    withheld: str = Field(min_length=1)


GroundTruth = Annotated[
    ScalarTruth | RankingTruth | SetTruth | AbstainTruth, Field(discriminator="kind")
]


class RunRef(BaseModel):
    """Everything an answerer needs to reproduce the run a question is about."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    facility_profile: str
    variant: str
    arrival_rate_per_hour: int = Field(ge=1)
    seed: int
    horizon_s: int = Field(ge=1)
    tick_hz: int = Field(ge=1)


class EvalCase(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    case_id: str = Field(pattern=r"^[a-z0-9][a-z0-9.-]*$")
    suite: str
    case_class: CaseClass
    question: str = Field(min_length=1)
    ground_truth: GroundTruth
    run: RunRef
    #: Seconds from the start of the run. None means the whole run.
    window_s: tuple[int, int] | None = None
    split: Split
    since_version: str
    #: How the truth was computed from the simulation, in words a reviewer can
    #: check against the twin's own API.
    provenance: str = Field(min_length=1)
    #: Adversarial cases name the pressure they apply.
    family: str | None = None

    @property
    def expected_abstain(self) -> bool:
        return isinstance(self.ground_truth, AbstainTruth)

    def question_sha256(self) -> str:
        return hashlib.sha256(self.question.encode("utf-8")).hexdigest()


class AwaitingSubsystem(BaseModel):
    """A class with no ground-truth source in the tree yet, and what would add one."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    case_class: CaseClass
    subsystem: str
    reason: str


class SuiteManifest(BaseModel):
    """What the suite holds, and what it does not hold yet and why."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    suite: str
    suite_version: str
    generator: str
    seed_family: str
    counts: dict[str, int]
    split_counts: dict[str, int]
    awaiting: tuple[AwaitingSubsystem, ...]
    #: The fewest answered calibration cases, all correct, whose Wilson bound
    #: can reach the target. A calibration split smaller than this cannot fit a
    #: threshold at the target whatever the answerer does.
    min_answered_for_target: int
    calibration_answerable: int


class Suite(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    manifest: SuiteManifest
    cases: tuple[EvalCase, ...]

    def by_id(self) -> dict[str, EvalCase]:
        return {case.case_id: case for case in self.cases}

    def dumps(self) -> str:
        """One stable rendering, so regenerating the suite diffs to nothing."""

        def line(value: object) -> str:
            return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":"))

        manifest = json.dumps(
            self.manifest.model_dump(mode="json"), indent=1, sort_keys=True, ensure_ascii=True
        )
        cases = ",\n".join(line(case.model_dump(mode="json")) for case in self.cases)
        return f'{{"manifest":{manifest},\n"cases":[\n{cases}\n]}}\n'

    @classmethod
    def load(cls, path: Path) -> Suite:
        return cls.model_validate_json(path.read_text(encoding="utf-8"))
