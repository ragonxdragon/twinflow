"""Self-consistency: draw several plans, execute them all, and vote on the results.

Section 5.3.2(e) of `docs/design/ai-layer.md`. Programs are sampled, and not
answers: each sample is a plan, every plan is executed, and the vote is over
what the tools returned. A model that would write five different sentences
about one number casts one vote five times, and a model that plans five
different calls is seen to disagree before a word of the answer is written.

    policy = SelfConsistency(n=5)
    pipeline = AnswerPipeline(registry=registry, adapter=adapter, consensus=policy)

Two samples agree when they called the same tools in the same order and each
pair of results agrees:

    a number      within `numeric_cluster_rel_tol` of the other, relative to
                  the larger of the two
    an identifier exactly equal, as is any other string, flag, or null
    a ranking     the same members, each member's value within the tolerance,
                  and a Kendall tau between the two orders of at least
                  `rank_cluster_tau`

A ranking is a list of rows that each hold `members` and a `value`, which is
the shape the metric tool returns its rows in. Two rows whose values sit
inside the tolerance of each other can come back in either order, and the tau
threshold is what lets those two samples share a cluster.

The samples are clustered in the order they were drawn, each joining the first
cluster whose first member it agrees with. The winner is the first sample of
the largest cluster, so the result an answer is written from is one a sample
executed and never a blend. Under `MajorityRule.STRICT` the largest cluster
wins only when it holds more than half of the samples drawn. A sample that
failed to execute is drawn and votes for nothing, so two agreeing samples of
five, with three failures, is no majority.

A sample after the first carries a nonce in its plan request. The model path
runs at a fixed temperature and seed, so the same request returns the same
plan, and the nonce is what makes the second request a different one. It is
derived by hash from the stream name `agent.accuracy.self_consistency_nonce`,
the policy's seed, the question, and the sample's index, so a question asked
twice draws the same samples. The first sample carries none: its request is
the one a single-sample pipeline sends.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from fractions import Fraction
from typing import Any

from pydantic import BaseModel

from twinflow.agent.answer import Sample

#: The stream the sample nonces are derived under, as section 5.3 names it.
NONCE_STREAM = "agent.accuracy.self_consistency_nonce"

#: The defaults of the `accuracy` block in section 7 of the design.
DEFAULT_SAMPLES = 5
DEFAULT_NUMERIC_CLUSTER_REL_TOL = Decimal("0.005")
DEFAULT_RANK_CLUSTER_TAU = Decimal("0.8")

#: The most samples one question may draw.
MAX_SAMPLES = 11

#: Keys of a result that cite other results and hold no value of their own.
_NOT_VALUES = frozenset({"result_ids"})


class MajorityRule(StrEnum):
    """Which largest cluster wins.

    `PLURALITY` exists for the sensitivity study the design's open question 3
    asks for. Among five samples a plurality winner can hold two votes, so a
    release profile runs `STRICT`.
    """

    STRICT = "strict"
    PLURALITY = "plurality"


@dataclass(frozen=True, slots=True)
class ConsensusResult:
    """One vote: the clusters, the winner, and how much of the draw agreed.

    `clusters` holds the candidates' positions, each cluster in draw order and
    the clusters in the order their first member was drawn. `winner` is a
    position in the candidates, or None when no cluster won under the rule.
    `agreeing` counts the largest cluster whether or not it won, and
    `agreement` is that count over `n`, the samples drawn.
    """

    n: int
    clusters: tuple[tuple[int, ...], ...]
    winner: int | None
    agreeing: int
    majority_rule: MajorityRule

    @property
    def cluster_sizes(self) -> tuple[int, ...]:
        return tuple(len(cluster) for cluster in self.clusters)

    @property
    def agreement(self) -> Fraction:
        return Fraction(self.agreeing, self.n)

    @property
    def no_majority(self) -> bool:
        return self.winner is None


class SelfConsistency:
    """The `ConsensusPolicy` that votes over executed results.

    `n` is odd, from 1 to `MAX_SAMPLES`. `seed` names the draw: two policies
    with one seed send one question the same nonces.
    """

    def __init__(
        self,
        n: int = DEFAULT_SAMPLES,
        *,
        majority_rule: MajorityRule = MajorityRule.STRICT,
        numeric_cluster_rel_tol: Decimal | float | str = DEFAULT_NUMERIC_CLUSTER_REL_TOL,
        rank_cluster_tau: Decimal | float | str = DEFAULT_RANK_CLUSTER_TAU,
        seed: int = 0,
    ) -> None:
        if isinstance(n, bool) or not 1 <= n <= MAX_SAMPLES or n % 2 == 0:
            raise ValueError(f"n is an odd count of samples from 1 to {MAX_SAMPLES}, not {n!r}")
        tolerance = Decimal(str(numeric_cluster_rel_tol))
        if not 0 < tolerance < Decimal("0.1"):
            raise ValueError(
                f"numeric_cluster_rel_tol is above 0 and below 0.1, not {numeric_cluster_rel_tol!r}"
            )
        tau = Decimal(str(rank_cluster_tau))
        if not 0 <= tau <= 1:
            raise ValueError(f"rank_cluster_tau is from 0 to 1, not {rank_cluster_tau!r}")
        self._n = n
        self._rule = MajorityRule(majority_rule)
        self._tolerance = tolerance
        self._tau = tau
        self._seed = seed

    @property
    def samples(self) -> int:
        return self._n

    @property
    def majority_rule(self) -> MajorityRule:
        return self._rule

    def nonce(self, question_id: str, index: int) -> str | None:
        """The nonce of sample `index` of a question. None for the first."""
        if not 0 <= index < self._n:
            raise ValueError(f"this policy draws samples 0 to {self._n - 1}, not {index}")
        if index == 0:
            return None
        material = f"{NONCE_STREAM}|{self._seed}|{question_id}|{index}"
        return hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]

    def vote(self, candidates: Sequence[Sample]) -> ConsensusResult:
        """Cluster the samples that executed and name the winner, if one won."""
        if len(candidates) > self._n:
            raise ValueError(
                f"this policy draws {self._n} samples and was given {len(candidates)} to vote on"
            )
        values = [_executed(sample) for sample in candidates]
        clusters: list[list[int]] = []
        for position, value in enumerate(values):
            for cluster in clusters:
                if self._agree(values[cluster[0]], value):
                    cluster.append(position)
                    break
            else:
                clusters.append([position])
        # max keeps the first of equal sizes, so a tie under plurality goes to
        # the cluster drawn first.
        largest = max(clusters, key=len, default=[])
        won = bool(largest) and (self._rule is MajorityRule.PLURALITY or 2 * len(largest) > self._n)
        return ConsensusResult(
            n=self._n,
            clusters=tuple(tuple(cluster) for cluster in clusters),
            winner=largest[0] if won else None,
            agreeing=len(largest),
            majority_rule=self._rule,
        )

    def select(self, candidates: Sequence[Sample]) -> int | None:
        return self.vote(candidates).winner

    def agreeing(self, candidates: Sequence[Sample]) -> int:
        return self.vote(candidates).agreeing

    # -- agreement ------------------------------------------------------------

    def _agree(self, left: Any, right: Any) -> bool:
        if _is_number(left) and _is_number(right):
            return self._close(Decimal(str(left)), Decimal(str(right)))
        if isinstance(left, Mapping) and isinstance(right, Mapping):
            return left.keys() == right.keys() and all(
                self._agree(left[key], right[key]) for key in left
            )
        if isinstance(left, list) and isinstance(right, list):
            if _is_ranking(left) and _is_ranking(right):
                return self._rankings_agree(left, right)
            return len(left) == len(right) and all(
                self._agree(a, b) for a, b in zip(left, right, strict=True)
            )
        return type(left) is type(right) and left == right

    def _close(self, left: Decimal, right: Decimal) -> bool:
        if not (left.is_finite() and right.is_finite()):
            return left.is_nan() == right.is_nan() and (left.is_nan() or left == right)
        return abs(left - right) <= self._tolerance * max(abs(left), abs(right))

    def _rankings_agree(self, left: list[Any], right: list[Any]) -> bool:
        ours = {_member_key(row): row for row in left}
        theirs = {_member_key(row): row for row in right}
        if len(ours) != len(left) or len(theirs) != len(right) or ours.keys() != theirs.keys():
            return False
        if not all(self._agree(ours[key], theirs[key]) for key in ours):
            return False
        order = {key: position for position, key in enumerate(theirs)}
        return _kendall_tau([order[key] for key in ours]) >= self._tau


def _executed(sample: Sample) -> list[Any]:
    """What a sample's calls returned, as plain data, citations left out."""
    executed: list[Any] = []
    for outcome in sample.outcomes:
        result = outcome.result
        executed.append(
            {
                "tool": getattr(result, "tool", None),
                "value": _plain(getattr(result, "value", result)),
            }
        )
    return executed


def _plain(value: Any) -> Any:
    if isinstance(value, BaseModel):
        return _plain(value.model_dump(mode="json"))
    if isinstance(value, Mapping):
        return {
            str(key): _plain(inner) for key, inner in value.items() if str(key) not in _NOT_VALUES
        }
    if isinstance(value, (list, tuple)):
        return [_plain(inner) for inner in value]
    return value


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float, Decimal)) and not isinstance(value, bool)


def _is_ranking(rows: list[Any]) -> bool:
    return len(rows) > 1 and all(
        isinstance(row, Mapping) and "members" in row and "value" in row for row in rows
    )


def _member_key(row: Mapping[str, Any]) -> str:
    members = row["members"]
    if isinstance(members, (list, tuple)):
        return "\x1f".join(str(member) for member in members)
    return str(members)


def _kendall_tau(positions: Sequence[int]) -> Decimal:
    """Kendall's tau of an order against the identity order, with no ties.

    `positions` holds, for each item in one order, its place in the other.
    """
    count = len(positions)
    pairs = count * (count - 1) // 2
    if pairs == 0:
        return Decimal(1)
    concordant = sum(
        1
        for first in range(count)
        for second in range(first + 1, count)
        if positions[first] < positions[second]
    )
    return Decimal(2 * concordant - pairs) / Decimal(pairs)
