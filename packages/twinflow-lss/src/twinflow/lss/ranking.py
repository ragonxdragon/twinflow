"""What-if ranking: a Pugh matrix against the current state, and a stoplight class.

docs/design/lss-engine.md section 2.3 lists the call, 3.9 lists the fields of
the result, 5.16 states the behavior, rule 18 of 6.7 states what the stoplight
matrix must cover, and 7.5.9 states the checks VG-RNK-01 to VG-RNK-03:

    rank_whatifs(candidates, cfg)   scores, net scores, stoplight classes, and the order

The datum is the current state. Each candidate is one what-if, and it brings
one `TestResult` per criterion, the outcome of comparing the what-if with the
current state on that metric. A score is read off the result and nothing is
tested here:

    +1   the change is statistically and practically significant, and it is an
         improvement in the criterion's direction
    -1   the same two bars are met, and it is a worsening
     0   anything else, a missing result included

Statistically significant means the result's decision is `reject` after its
p-value is adjusted across the family. The family is every result in the call,
over all candidates and criteria, so ranking ten what-ifs does not give ten
unadjusted chances. Practically significant means the result says so itself,
which it does when its confidence interval clears the margin the test was run
with. A result with no such verdict scores 0. An equivalence result scores 0.

The estimate of a result is the what-if minus the current state. A positive
estimate improves a `higher_is_better` criterion and worsens a
`lower_is_better` one.

The net score is the sum of a candidate's scores, with no weights. Its sign is
the impact band, `positive`, `zero`, or `negative`. The stoplight class comes
from the configured matrix of impact band by cost class. A candidate with no
score of +1 is never `green`: where the matrix says `green` for it, the class
is `yellow`.

`order` lists the what-if ids by net score, highest first, ties by id.

Choices the design leaves open:

- The design does not say which way a result's estimate points. Here it is the
  what-if minus the current state, which is `compare(whatif, current)`.
- The design says a candidate with no +1 is never `green` and does not say what
  it is. Here it is `yellow`.
- A result with `practically_significant` of None scores 0. The rank tests of
  `twinflow.lss.hypothesis` return None there, so a criterion compared by a
  rank test cannot score.
- `test_result_ids` holds a content address of each result as it was passed
  in, 16 hexadecimal characters of blake2b over its JSON. `TestResult` has no
  id field of its own.
- The result adds `impact_band` to each row, and `adjustment_method` and
  `family_size` in place of the design's `provenance`.
- The call takes results that are already computed. It reads no
  `whatif_result/v1` record, no `ranking/criteria.yaml`, and no metric
  registry, so rule 17 of 6.7 is not checked.
"""

from __future__ import annotations

import hashlib
import math
from collections.abc import Mapping, Sequence
from typing import Literal

from pydantic import BaseModel, ConfigDict, model_validator

from twinflow.lss.errors import LssError
from twinflow.lss.hypothesis import TestResult, adjust

__all__ = [
    "CriterionDirection",
    "ImpactBand",
    "RankingConfig",
    "RankingCriterion",
    "Stoplight",
    "StoplightRule",
    "WhatIfCandidate",
    "WhatIfCost",
    "WhatIfRanking",
    "WhatIfRow",
    "rank_whatifs",
]

CriterionDirection = Literal["higher_is_better", "lower_is_better"]
ImpactBand = Literal["positive", "zero", "negative"]
WhatIfCost = Literal["low", "medium", "high"]
Stoplight = Literal["green", "yellow", "red"]

_BANDS: tuple[ImpactBand, ...] = ("positive", "zero", "negative")
_COSTS: tuple[WhatIfCost, ...] = ("low", "medium", "high")


class RankingCriterion(BaseModel):
    """One metric the candidates are scored on, and which way is better."""

    model_config = ConfigDict(frozen=True)

    metric_id: str
    direction: CriterionDirection


class StoplightRule(BaseModel):
    """One cell of the stoplight matrix."""

    model_config = ConfigDict(frozen=True)

    impact_band: ImpactBand
    cost_class: WhatIfCost
    stoplight: Stoplight


class RankingConfig(BaseModel):
    """The criteria in order, the stoplight matrix, and how the family is adjusted.

    The matrix holds each of the nine pairs of impact band and cost class
    exactly once.
    """

    model_config = ConfigDict(frozen=True)

    criteria: tuple[RankingCriterion, ...]
    stoplight: tuple[StoplightRule, ...]
    adjustment: Literal["bh", "bonferroni"] = "bh"
    datum: str = "current_state"

    @model_validator(mode="after")
    def _complete(self) -> RankingConfig:
        if not self.criteria:
            raise LssError("a ranking needs at least one criterion")
        seen: set[str] = set()
        for criterion in self.criteria:
            if not criterion.metric_id:
                raise LssError("a criterion's metric id is a non-empty string")
            if criterion.metric_id in seen:
                raise LssError(f"criterion {criterion.metric_id!r} appears more than once")
            seen.add(criterion.metric_id)
        cells = [(rule.impact_band, rule.cost_class) for rule in self.stoplight]
        for band in _BANDS:
            for cost in _COSTS:
                count = cells.count((band, cost))
                if count == 0:
                    raise LssError(f"the stoplight matrix has no cell for ({band}, {cost})")
                if count > 1:
                    raise LssError(f"the stoplight matrix has {count} cells for ({band}, {cost})")
        return self


class WhatIfCandidate(BaseModel):
    """One what-if: its cost class, and its test result on each criterion it has one for."""

    model_config = ConfigDict(frozen=True)

    whatif_id: str
    cost_class: WhatIfCost
    results: Mapping[str, TestResult] = {}


class WhatIfRow(BaseModel):
    """One candidate's scores, in the order of the criteria, and its class."""

    model_config = ConfigDict(frozen=True)

    whatif_id: str
    scores: tuple[int, ...]
    net_score: int
    cost_class: WhatIfCost
    impact_band: ImpactBand
    stoplight: Stoplight
    test_result_ids: tuple[str | None, ...]


class WhatIfRanking(BaseModel):
    """The Pugh table: a row per candidate in the order given, and the ranked ids."""

    model_config = ConfigDict(frozen=True)

    datum: str
    criteria: tuple[str, ...]
    rows: tuple[WhatIfRow, ...]
    order: tuple[str, ...]
    adjustment_method: Literal["bh", "bonferroni"]
    family_size: int


def rank_whatifs(candidates: Sequence[WhatIfCandidate], cfg: RankingConfig) -> WhatIfRanking:
    """Score each candidate against the current state, class it, and rank the ids.

    Raises `LssError` for a repeated or empty what-if id, a result under a
    metric id that is not a criterion, and a result that meets both bars with
    no estimate or an estimate of zero, whose direction cannot be read.
    """
    if isinstance(candidates, (str, bytes)) or not isinstance(candidates, Sequence):
        raise LssError("rank_whatifs takes a sequence of candidates")
    metric_ids = [criterion.metric_id for criterion in cfg.criteria]
    seen: set[str] = set()
    family: list[TestResult] = []
    places: list[tuple[int, int]] = []
    for row, candidate in enumerate(candidates):
        if not isinstance(candidate, WhatIfCandidate):
            raise LssError(f"candidate {row} is {type(candidate).__name__}, not a WhatIfCandidate")
        if not candidate.whatif_id:
            raise LssError("a what-if id is a non-empty string")
        if candidate.whatif_id in seen:
            raise LssError(f"what-if id {candidate.whatif_id!r} appears more than once")
        seen.add(candidate.whatif_id)
        extra = sorted(name for name in candidate.results if name not in metric_ids)
        if extra:
            raise LssError(
                f"what-if {candidate.whatif_id!r} has results for metrics that are not "
                f"criteria: {', '.join(extra)}"
            )
        for column, metric_id in enumerate(metric_ids):
            if metric_id in candidate.results:
                family.append(candidate.results[metric_id])
                places.append((row, column))

    adjusted = dict(zip(places, adjust(family, cfg.adjustment), strict=True))
    matrix = {(rule.impact_band, rule.cost_class): rule.stoplight for rule in cfg.stoplight}

    rows = []
    for row, candidate in enumerate(candidates):
        scores = []
        ids: list[str | None] = []
        for column, criterion in enumerate(cfg.criteria):
            result = adjusted.get((row, column))
            if result is None:
                scores.append(0)
                ids.append(None)
                continue
            scores.append(_score(result, criterion, candidate.whatif_id))
            ids.append(_content_id(candidate.results[criterion.metric_id]))
        net = sum(scores)
        band: ImpactBand = "positive" if net > 0 else "negative" if net < 0 else "zero"
        light = matrix[(band, candidate.cost_class)]
        if light == "green" and 1 not in scores:
            light = "yellow"
        rows.append(
            WhatIfRow(
                whatif_id=candidate.whatif_id,
                scores=tuple(scores),
                net_score=net,
                cost_class=candidate.cost_class,
                impact_band=band,
                stoplight=light,
                test_result_ids=tuple(ids),
            )
        )
    ranked = sorted(rows, key=lambda entry: (-entry.net_score, entry.whatif_id))
    return WhatIfRanking(
        datum=cfg.datum,
        criteria=tuple(metric_ids),
        rows=tuple(rows),
        order=tuple(entry.whatif_id for entry in ranked),
        adjustment_method=cfg.adjustment,
        family_size=len(family),
    )


def _score(result: TestResult, criterion: RankingCriterion, whatif_id: str) -> int:
    """+1, -1, or 0 for one result whose decision already reflects the family adjustment."""
    if result.family == "equivalence" or result.decision != "reject":
        return 0
    if result.practically_significant is not True:
        return 0
    if result.estimate is None or result.estimate == 0 or math.isnan(result.estimate):
        raise LssError(
            f"what-if {whatif_id!r} on {criterion.metric_id!r} is significant with no "
            "estimate above or below zero, so its direction cannot be read"
        )
    higher = result.estimate > 0
    better = higher if criterion.direction == "higher_is_better" else not higher
    return 1 if better else -1


def _content_id(result: TestResult) -> str:
    """A content address of a result: blake2b over its JSON, 16 hex characters."""
    return hashlib.blake2b(result.model_dump_json().encode("utf-8"), digest_size=8).hexdigest()
