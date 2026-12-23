"""Self-consistency votes over what the sampled plans executed.

Section 5.3.2(e) of `docs/design/ai-layer.md`. The vote is over executed
results and never over sentences, the winner is a sample that ran, and under
the strict rule a largest cluster that is not more than half of the draw wins
nothing.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from fractions import Fraction
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError

from twinflow.agent import (
    AbstainReason,
    AnswerPipeline,
    ConsensusPolicy,
    MajorityRule,
    Sample,
    SelfConsistency,
    SingleSample,
    TimeWindow,
    build_default_registry,
)
from twinflow.agent.self_consistency import NONCE_STREAM

METRICS = "profiles/starter_dc.metrics.yaml"
WINDOW = {"start_sim_ticks": 0, "end_sim_ticks": 3_600_000_000}
QUESTION = "How many findings of HIGH severity or above did the run raise?"
RESULT_ID = re.compile(r"\[(r\d{4}-[0-9a-f]{12})\]")
NONCE = re.compile(r"\n\nSample nonce: ([0-9a-f]{16})$")


# --------------------------------------------------------------------------
# The vote
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Returned:
    tool: str
    value: Any


@dataclass(frozen=True)
class Ran:
    result: Returned


def sample(index: int, *values: Any, tool: str = "query_metric") -> Sample:
    """A sample whose calls returned `values`, one call to a value."""
    ran: Any = tuple(Ran(Returned(tool, value)) for value in values)
    return Sample(index, (), ran)


def scalars(*values: float) -> list[Sample]:
    return [sample(i, {"value": v, "unit": "unit"}) for i, v in enumerate(values)]


def test_three_of_five_within_the_tolerance_win_and_the_winner_is_one_that_ran():
    vote = SelfConsistency(5).vote(scalars(40.0, 100.0, 100.4, 7.0, 99.6))

    assert vote.clusters == ((0,), (1, 2, 4), (3,))
    assert vote.cluster_sizes == (1, 3, 1)
    assert (vote.winner, vote.agreeing, vote.no_majority) == (1, 3, False)
    assert vote.agreement == Fraction(3, 5)


def test_a_value_outside_the_tolerance_is_another_cluster():
    """0.5 percent of the larger value: 100 and 100.6 are apart, 100 and 100.5 are not."""
    policy = SelfConsistency(3)

    assert policy.vote(scalars(100.0, 100.6, 100.5)).clusters == ((0, 2), (1,))
    assert SelfConsistency(3, numeric_cluster_rel_tol="0.01").vote(
        scalars(100.0, 100.6, 100.5)
    ).clusters == ((0, 1, 2),)
    assert policy.vote(scalars(0.0, 0.0, 0.001)).clusters == ((0, 1), (2,))


def test_under_the_strict_rule_a_largest_cluster_of_two_in_five_wins_nothing():
    """A plurality winner among five samples can hold two votes. Reported as
    consensus, it is two samples against three."""
    split = scalars(1.0, 2.0, 1.0, 3.0, 2.0)

    strict = SelfConsistency(5).vote(split)
    assert (strict.winner, strict.agreeing, strict.no_majority) == (None, 2, True)
    assert strict.agreement == Fraction(2, 5)

    plurality = SelfConsistency(5, majority_rule=MajorityRule.PLURALITY).vote(split)
    assert (plurality.winner, plurality.agreeing) == (0, 2)
    assert plurality.majority_rule is MajorityRule.PLURALITY


def test_a_sample_that_did_not_execute_is_drawn_and_votes_for_nothing():
    """Two samples that agree, of five drawn, are no majority, though they are
    every sample that ran."""
    policy = SelfConsistency(5)
    two = policy.vote(scalars(8.0, 8.0))
    assert (two.winner, two.agreeing, two.agreement) == (None, 2, Fraction(2, 5))

    three = policy.vote(scalars(8.0, 8.0, 8.0))
    assert (three.winner, three.agreeing) == (0, 3)

    none = policy.vote([])
    assert (none.winner, none.agreeing, none.clusters) == (None, 0, ())
    with pytest.raises(ValueError, match="draws 5 samples and was given 6"):
        policy.vote(scalars(1, 1, 1, 1, 1, 1))


def test_an_identifier_agrees_only_with_itself():
    def named(index: int, station: str) -> Sample:
        return sample(index, {"station": station, "utilization": 0.91})

    vote = SelfConsistency(3).vote(
        [named(0, "putaway-01"), named(1, "putaway-02"), named(2, "putaway-01")]
    )

    assert vote.clusters == ((0, 2), (1,))
    flags = SelfConsistency(3).vote(
        [sample(0, {"ok": True}), sample(1, {"ok": 1}), sample(2, {"ok": None})]
    )
    assert flags.clusters == ((0,), (1,), (2,))


def ranking(index: int, *rows: tuple[str, float]) -> Sample:
    return sample(index, {"rows": [{"members": [name], "value": value} for name, value in rows]})


SIX = (("a", 60.0), ("b", 50.0), ("c", 40.0), ("d", 30.0), ("e", 20.0), ("f", 10.0))


def test_two_near_ties_in_either_order_are_one_ranking():
    """Rows whose values sit inside the tolerance come back in either order.
    One swap among six rows is a tau of 13/15, above the 0.8 threshold."""
    tied = (("a", 60.0), ("b", 50.0), ("c", 40.0), ("d", 30.0), ("e", 20.0), ("f", 20.05))
    swapped = (*tied[:4], tied[5], tied[4])
    policy = SelfConsistency(3)

    assert policy.vote([ranking(0, *tied), ranking(1, *swapped)]).clusters == ((0, 1),)
    assert SelfConsistency(3, rank_cluster_tau=1).vote(
        [ranking(0, *tied), ranking(1, *swapped)]
    ).clusters == ((0,), (1,))


def test_a_ranking_with_other_members_values_or_order_is_another_cluster():
    policy = SelfConsistency(5)
    other_member = (*SIX[:5], ("g", 10.0))
    other_value = (*SIX[:5], ("f", 12.0))
    backwards = tuple(
        (name, value) for (name, _), (_, value) in zip(reversed(SIX), SIX, strict=True)
    )
    shorter = SIX[:5]

    vote = policy.vote(
        [
            ranking(0, *SIX),
            ranking(1, *other_member),
            ranking(2, *other_value),
            ranking(3, *backwards),
            ranking(4, *shorter),
        ]
    )
    assert vote.clusters == ((0,), (1,), (2,), (3,), (4,))


def test_samples_that_called_other_tools_or_another_count_of_them_disagree():
    one = sample(0, {"value": 5})
    other_tool = sample(1, {"value": 5}, tool="get_findings")
    two_calls = sample(2, {"value": 5}, {"value": 5})

    assert SelfConsistency(3).vote([one, other_tool, two_calls]).clusters == ((0,), (1,), (2,))


def test_the_results_a_result_cites_are_no_part_of_the_vote():
    """A result id names the call that made it. Two calls that differ in an
    argument the result does not echo return one value under two ids."""
    left = sample(0, {"value": 5, "result_ids": ["r0001-aaaaaaaaaaaa"]})
    right = sample(1, {"value": 5, "result_ids": ["r0002-bbbbbbbbbbbb"]})

    assert SelfConsistency(3).vote([left, right]).clusters == ((0, 1),)


@pytest.mark.parametrize("n", [0, 2, 4, 13, -1, True])
def test_the_count_of_samples_is_odd_and_bounded(n):
    with pytest.raises(ValueError, match="odd count of samples from 1 to 11"):
        SelfConsistency(n)


def test_the_tolerance_and_the_threshold_are_bounded():
    for tolerance in (0, 0.1, -0.01):
        with pytest.raises(ValueError, match="above 0 and below 0.1"):
            SelfConsistency(3, numeric_cluster_rel_tol=tolerance)
    for tau in (-0.1, 1.5):
        with pytest.raises(ValueError, match="from 0 to 1"):
            SelfConsistency(3, rank_cluster_tau=tau)
    with pytest.raises(ValueError):
        SelfConsistency(3, majority_rule="most")  # ty: ignore[invalid-argument-type]


def test_a_nonce_names_the_sample_and_the_first_sample_has_none():
    policy = SelfConsistency(5, seed=7)
    nonces = [policy.nonce("q-1", index) for index in range(5)]

    assert nonces[0] is None
    assert len(set(nonces)) == 5
    assert all(re.fullmatch(r"[0-9a-f]{16}", str(nonce)) for nonce in nonces[1:])
    assert nonces == [SelfConsistency(5, seed=7).nonce("q-1", index) for index in range(5)]
    assert policy.nonce("q-2", 1) != nonces[1]
    assert SelfConsistency(5, seed=8).nonce("q-1", 1) != nonces[1]
    assert NONCE_STREAM == "agent.accuracy.self_consistency_nonce"
    with pytest.raises(ValueError, match="samples 0 to 4"):
        policy.nonce("q-1", 5)


def test_both_policies_fill_the_consensus_seam():
    assert isinstance(SelfConsistency(3), ConsensusPolicy)
    assert isinstance(SingleSample(), ConsensusPolicy)
    assert SelfConsistency(1).vote(scalars(4.0)).winner == 0


@given(
    values=st.lists(st.sampled_from([1.0, 2.0, 3.0]), min_size=0, max_size=7),
    rule=st.sampled_from(list(MajorityRule)),
)
def test_prop_selfconsistency_modal_is_a_sample(values, rule):
    """Property 9 of the design: the winner is a sample that executed. Under
    the strict rule there is none unless a cluster holds more than half of the
    draw, and under plurality the agreement is the largest cluster's share."""
    n = 7
    vote = SelfConsistency(n, majority_rule=rule).vote(scalars(*values))
    largest = max((values.count(v) for v in sorted(set(values))), default=0)

    assert vote.agreeing == largest
    assert vote.agreement == Fraction(largest, n)
    assert sorted(position for cluster in vote.clusters for position in cluster) == list(
        range(len(values))
    )
    if vote.winner is not None:
        assert 0 <= vote.winner < len(values)
        assert values.count(values[vote.winner]) == largest
    if rule is MajorityRule.STRICT:
        assert (vote.winner is None) == (2 * largest <= n)
    else:
        assert (vote.winner is None) == (not values)


# --------------------------------------------------------------------------
# The pipeline
# --------------------------------------------------------------------------

SEVERITY = {"LOW": (1, "square"), "HIGH": (3, "triangle"), "CRITICAL": (4, "octagon")}


def finding(finding_id: str, level: str, detected: float) -> dict[str, Any]:
    ordinal, shape = SEVERITY[level]
    return {
        "schema_version": "1.0.0",
        "finding_id": finding_id,
        "run_id": "run-0",
        "producer_id": "lss.spc",
        "kind": "SPC_RULE_VIOLATION",
        "subject": {"type": "metric", "value": "twin.flow.cycle_time_seconds"},
        "detected_sim_time": detected,
        "evidence_window": {
            "start_index": 0,
            "end_index": 7,
            "start_sim_time": None,
            "end_sim_time": detected,
            "n_points": 8,
            "query_result_id": None,
        },
        "severity": {"level": level, "ordinal": ordinal, "shape": shape, "label": level.title()},
        "evidence": {"kind": "spc_violation", "rule_id": "we.1"},
        "suggested_next_tool": [],
        "state": "NEW",
    }


RECORDS = [
    finding("000000000000000a", "LOW", 5.0),
    finding("000000000000000b", "CRITICAL", 50.0),
    finding("000000000000000c", "HIGH", 20.0),
    finding("000000000000000d", "HIGH", 30.0),
]


class FakeFindings:
    def findings(self, window: TimeWindow | None) -> list[dict[str, Any]]:
        return list(RECORDS)


class Scripted:
    """An adapter that answers from a script, one entry to a model attempt."""

    def __init__(self, script: Sequence[object]) -> None:
        self.script = list(script)
        self.prompts: list[str] = []

    def structured(self, model, emit, *, max_retries=2):  # noqa: ANN001, ANN201
        feedback = None
        for attempt in range(max_retries + 1):
            prompt = emit(feedback)
            self.prompts.append(prompt)
            entry = self.script.pop(0)
            try:
                return model.model_validate(entry(prompt) if callable(entry) else entry)
            except ValidationError as error:
                if attempt == max_retries:
                    raise
                feedback = f"rejected: {error.error_count()} errors"
        raise AssertionError("unreachable")


def at_least(level: str) -> dict[str, Any]:
    """A plan of one call: the findings at `level` or above."""
    step = {"tool": "get_findings", "args": {"window": WINDOW, "severity_min": level}}
    return {"steps": [step]}


def draft(text: str) -> Callable[[str], dict[str, Any]]:
    def emit(prompt: str) -> dict[str, Any]:
        cited = RESULT_ID.findall(prompt)
        return {"answerable": True, "facts": [], "text": text, "cited_result_ids": cited}

    return emit


def ask(repo_root, n: int, script: Sequence[object]):  # noqa: ANN001, ANN201
    registry = build_default_registry(metrics_path=repo_root / METRICS, findings=FakeFindings())
    adapter = Scripted(script)
    pipeline = AnswerPipeline(registry=registry, adapter=adapter, consensus=SelfConsistency(n))
    return pipeline(QUESTION), adapter


THREE = "The run raised 3 findings at HIGH severity or above."


def test_three_plans_that_agree_are_one_answer_with_its_agreement(repo_root):
    answer, adapter = ask(repo_root, 3, [at_least("HIGH")] * 3 + [draft(THREE)])

    assert answer.status == "answered", answer.abstain_detail
    assert (answer.confidence.samples, answer.confidence.agreeing_samples) == (3, 3)
    assert answer.notes == ("samples: 3 drawn, 3 executed, 3 agree",)
    assert [call.sample for call in answer.tool_calls] == [0, 1, 2]
    first, second, third, compose = adapter.prompts
    assert NONCE.search(first) is None
    nonces = [NONCE.findall(second), NONCE.findall(third)]
    assert all(len(found) == 1 for found in nonces) and nonces[0] != nonces[1]
    assert second.startswith(first) and NONCE.search(compose) is None


def test_the_answer_is_written_from_the_majority_and_grounded_on_it_alone(repo_root):
    """One sample of three asked for every finding and counted 4. The composer
    is shown the majority's result, and a draft that states the 4 is refused:
    the trace holds it, and the sample the answer is written from does not."""
    plans = [at_least("LOW"), at_least("HIGH"), at_least("HIGH")]
    answer, adapter = ask(repo_root, 3, [*plans, draft(THREE)])

    assert answer.status == "answered", answer.abstain_detail
    assert answer.confidence.agreeing_samples == 2
    assert answer.notes == ("samples: 3 drawn, 3 executed, 2 agree",)
    winner = next(call for call in answer.tool_calls if call.sample == 1)
    assert answer.result_ids == (winner.result_id,)
    assert RESULT_ID.findall(adapter.prompts[-1]) == [winner.result_id]

    four = draft("The run raised 4 findings.")
    loser, _ = ask(repo_root, 3, [*plans, four, four])
    assert loser.abstain_reason is AbstainReason.GROUNDING_FAILED

    def citing_the_minority(prompt: str) -> dict[str, Any]:
        other = next(c.result_id for c in answer.tool_calls if c.sample == 0)
        return {"answerable": True, "facts": [], "text": THREE, "cited_result_ids": [other]}

    cited, _ = ask(repo_root, 3, [*plans, citing_the_minority])
    assert cited.abstain_reason is AbstainReason.VERIFICATION_FAILED
    assert "a sample the answer is not written from" in str(cited.abstain_detail)


def test_three_plans_that_disagree_abstain_with_no_majority(repo_root):
    plans = [at_least("LOW"), at_least("HIGH"), at_least("CRITICAL")]
    answer, adapter = ask(repo_root, 3, plans)

    assert answer.abstain_reason is AbstainReason.NO_MAJORITY
    assert "held 1 of the 3 drawn" in str(answer.abstain_detail)
    assert (answer.confidence.samples, answer.confidence.agreeing_samples) == (3, 1)
    assert answer.notes == ("samples: 3 drawn, 3 executed, 1 agree",)
    assert len(adapter.prompts) == 3


def test_a_sample_that_plans_nothing_is_drawn_and_does_not_vote(repo_root):
    empty = {"steps": [], "data_needed": ["nothing"]}

    answer, _ = ask(repo_root, 3, [empty, at_least("HIGH"), at_least("HIGH"), draft(THREE)])
    assert answer.status == "answered", answer.abstain_detail
    assert answer.notes == ("samples: 3 drawn, 2 executed, 2 agree",)

    short, _ = ask(repo_root, 5, [empty, empty, empty, at_least("HIGH"), at_least("HIGH")])
    assert short.abstain_reason is AbstainReason.NO_MAJORITY
    assert "held 2 of the 5 drawn" in str(short.abstain_detail)

    nothing, _ = ask(repo_root, 3, [empty, empty, empty])
    assert nothing.abstain_reason is AbstainReason.NO_TOOL_RESULT
