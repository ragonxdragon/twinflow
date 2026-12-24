"""What-if ranking: checks VG-RNK-01 to VG-RNK-03.

docs/design/lss-engine.md section 7.5.9 states the three checks. The candidate
sets here are constructed, and each expected score, net score, and position is
worked by hand in the comment above the test that uses it.
"""

from __future__ import annotations

from typing import Any, get_args

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from twinflow.lss import ranking
from twinflow.lss.errors import LssError
from twinflow.lss.hypothesis import HypothesisConfig, compare, equivalence
from twinflow.lss.hypothesis import TestResult as Outcome
from twinflow.lss.ranking import (
    RankingConfig,
    RankingCriterion,
    StoplightRule,
    WhatIfCandidate,
    rank_whatifs,
)

BANDS = get_args(ranking.ImpactBand)
COSTS = get_args(ranking.WhatIfCost)
LIGHTS = get_args(ranking.Stoplight)

CRITERIA = (
    RankingCriterion(metric_id="throughput", direction="higher_is_better"),
    RankingCriterion(metric_id="lead_time", direction="lower_is_better"),
    RankingCriterion(metric_id="defects", direction="lower_is_better"),
)

# The matrix of the examples: impact down the side, cost across.
#
#              low      medium   high
#   positive   green    green    yellow
#   zero       yellow   red      red
#   negative   red      red      red
MATRIX = {
    ("positive", "low"): "green",
    ("positive", "medium"): "green",
    ("positive", "high"): "yellow",
    ("zero", "low"): "yellow",
    ("zero", "medium"): "red",
    ("zero", "high"): "red",
    ("negative", "low"): "red",
    ("negative", "medium"): "red",
    ("negative", "high"): "red",
}


def _rules(matrix: dict) -> tuple[StoplightRule, ...]:
    return tuple(
        StoplightRule(impact_band=band, cost_class=cost, stoplight=light)
        for (band, cost), light in matrix.items()
    )


def _config(**changes: Any) -> RankingConfig:
    fields: dict[str, Any] = {"criteria": CRITERIA, "stoplight": _rules(MATRIX), **changes}
    return RankingConfig(**fields)


def _result(
    p_value: float, estimate: float | None, practical: bool | None, alpha: float = 0.05
) -> Outcome:
    """A t test result with the fields a score reads, and plain values in the rest."""
    return Outcome(
        test="welch_t",
        family="parametric",
        selection_rule="R-TEST",
        why_selected=None,
        statistic=0.0,
        df=(10.0,),
        p_value=p_value,
        alpha=alpha,
        critical_value=None,
        estimate=estimate,
        estimate_ci=None,
        effect_size=None,
        mde=None,
        practically_significant=practical,
        decision="reject" if p_value < alpha else "fail_to_reject",
        verdict_sentence="",
        n_effective=(6, 6),
    )


# VG-RNK-01. Three what-ifs, three criteria, eight results, alpha 0.05.
#
#   what-if  criterion    p      estimate  practical
#   wf-b     throughput   0.001  +40       yes
#   wf-b     lead_time    0.030  -5        yes
#   wf-b     defects      0.200  +0.1      no
#   wf-a     throughput   0.004  +25       yes
#   wf-a     lead_time    0.049  +3        yes
#   wf-a     defects      none: the checker refused the test
#   wf-c     throughput   0.010  -30       yes
#   wf-c     lead_time    0.600  +1        no
#   wf-c     defects      0.002  -0.5      no
#
# Benjamini-Hochberg over the family of 8. Sorted, p times 8 over its rank:
#   0.001 -> 0.008     0.002 -> 0.008     0.004 -> 0.010667   0.010 -> 0.020
#   0.030 -> 0.048     0.049 -> 0.065333  0.200 -> 0.228571   0.600 -> 0.600
# The values already rise, so each is its own adjusted p. Below 0.05: the first
# five. The 0.049 of wf-a on lead_time is significant alone and not in the family.
#
# Scores, as (throughput, lead_time, defects):
#   wf-b   +1 (up, higher is better)   +1 (down, lower is better)   0 (not significant)   net 2
#   wf-a   +1                          0 (lost to the adjustment)   0 (no result)         net 1
#   wf-c   -1 (down, higher is better)  0 (not significant)         0 (not practical)     net -1
# Order: wf-b, wf-a, wf-c.
#
# Bonferroni over the same family, p times 8, below 0.05:
#   0.001 -> 0.008 yes   0.002 -> 0.016 yes   0.004 -> 0.032 yes   0.010 -> 0.080 no
#   0.030 -> 0.240 no
# Scores: wf-b (+1, 0, 0) net 1, wf-a (+1, 0, 0) net 1, wf-c (0, 0, 0) net 0.
# Order: wf-a and wf-b tie at 1 and go by id, then wf-c.
CANDIDATES = (
    WhatIfCandidate(
        whatif_id="wf-b",
        cost_class="low",
        results={
            "throughput": _result(0.001, 40.0, True),
            "lead_time": _result(0.030, -5.0, True),
            "defects": _result(0.200, 0.1, False),
        },
    ),
    WhatIfCandidate(
        whatif_id="wf-a",
        cost_class="high",
        results={
            "throughput": _result(0.004, 25.0, True),
            "lead_time": _result(0.049, 3.0, True),
        },
    ),
    WhatIfCandidate(
        whatif_id="wf-c",
        cost_class="low",
        results={
            "throughput": _result(0.010, -30.0, True),
            "lead_time": _result(0.600, 1.0, False),
            "defects": _result(0.002, -0.5, False),
        },
    ),
)


def test_vg_rnk_01_scores_net_scores_and_order_match_the_hand_values() -> None:
    result = rank_whatifs(CANDIDATES, _config())

    assert result.datum == "current_state"
    assert result.criteria == ("throughput", "lead_time", "defects")
    assert result.family_size == 8
    assert result.adjustment_method == "bh"
    assert [row.whatif_id for row in result.rows] == ["wf-b", "wf-a", "wf-c"]
    assert [row.scores for row in result.rows] == [(1, 1, 0), (1, 0, 0), (-1, 0, 0)]
    assert [row.net_score for row in result.rows] == [2, 1, -1]
    assert result.order == ("wf-b", "wf-a", "wf-c")


def test_vg_rnk_01_a_tie_on_net_score_goes_by_what_if_id() -> None:
    result = rank_whatifs(CANDIDATES, _config(adjustment="bonferroni"))

    assert [row.scores for row in result.rows] == [(1, 0, 0), (1, 0, 0), (0, 0, 0)]
    assert [row.net_score for row in result.rows] == [1, 1, 0]
    assert result.order == ("wf-a", "wf-b", "wf-c")


def test_vg_rnk_01_the_family_adjustment_takes_a_score_a_lone_test_would_give() -> None:
    lone = WhatIfCandidate(
        whatif_id="wf-a", cost_class="high", results={"lead_time": _result(0.049, 3.0, True)}
    )

    alone = rank_whatifs([lone], _config())
    together = rank_whatifs(CANDIDATES, _config())

    assert alone.rows[0].scores == (0, -1, 0)
    assert together.rows[1].scores == (1, 0, 0)


def test_the_order_candidates_are_given_in_changes_no_score_and_no_rank() -> None:
    forward = rank_whatifs(CANDIDATES, _config())
    backward = rank_whatifs(CANDIDATES[::-1], _config())

    assert backward.order == forward.order
    assert {row.whatif_id: row for row in backward.rows} == {
        row.whatif_id: row for row in forward.rows
    }


# VG-RNK-02. The classes of the hand example, from the matrix above:
#   wf-b   net 2, positive, low cost     green
#   wf-a   net 1, positive, high cost    yellow
#   wf-c   net -1, negative, low cost    red


def test_vg_rnk_02_the_hand_example_classifies_as_the_matrix_declares() -> None:
    result = rank_whatifs(CANDIDATES, _config())

    assert [row.impact_band for row in result.rows] == ["positive", "positive", "negative"]
    assert [row.stoplight for row in result.rows] == ["green", "yellow", "red"]


def _scored(whatif_id: str, cost: Any, scores: tuple[int, ...]) -> WhatIfCandidate:
    """A candidate whose results score exactly `scores` on the three criteria.

    A score of +1 or -1 comes from a p-value small enough to stay significant
    in any family these tests build, with the estimate on the side the
    criterion's direction asks for. A score of 0 comes from a p-value of 0.9.
    """
    results = {}
    for criterion, score in zip(CRITERIA, scores, strict=True):
        if score == 0:
            results[criterion.metric_id] = _result(0.9, 1.0, False)
            continue
        up = (score == 1) == (criterion.direction == "higher_is_better")
        results[criterion.metric_id] = _result(1e-12, 5.0 if up else -5.0, True)
    return WhatIfCandidate(whatif_id=whatif_id, cost_class=cost, results=results)


@pytest.mark.parametrize("cost", COSTS)
@pytest.mark.parametrize(
    ("scores", "band"),
    [
        ((1, 1, 0), "positive"),
        ((1, 0, 0), "positive"),
        ((1, -1, 0), "zero"),
        ((0, 0, 0), "zero"),
        ((-1, 0, 0), "negative"),
        ((-1, -1, 1), "negative"),
    ],
)
def test_vg_rnk_02_each_side_of_each_band_boundary_classifies_as_the_matrix_declares(
    scores: tuple[int, ...], band: str, cost: str
) -> None:
    (row,) = rank_whatifs([_scored("wf", cost, scores)], _config()).rows

    assert row.scores == scores
    assert row.net_score == sum(scores)
    assert row.impact_band == band
    assert row.stoplight == MATRIX[(band, cost)]


# VG-RNK-03


@pytest.mark.parametrize("cost", COSTS)
@pytest.mark.parametrize("scores", [(0, 0, 0), (-1, 0, 0), (-1, -1, -1)])
def test_vg_rnk_03_no_score_of_plus_one_is_never_green(scores: tuple[int, ...], cost: str) -> None:
    all_green = _config(stoplight=_rules(dict.fromkeys(MATRIX, "green")))

    (row,) = rank_whatifs([_scored("wf", cost, scores)], all_green).rows

    assert row.stoplight == "yellow"


def test_vg_rnk_03_a_net_of_zero_with_a_plus_one_takes_the_class_the_matrix_declares() -> None:
    all_green = _config(stoplight=_rules(dict.fromkeys(MATRIX, "green")))

    (row,) = rank_whatifs([_scored("wf", "low", (1, -1, 0))], all_green).rows

    assert row.net_score == 0
    assert row.stoplight == "green"


def test_vg_rnk_03_a_candidate_with_no_results_is_zero_and_never_green() -> None:
    all_green = _config(stoplight=_rules(dict.fromkeys(MATRIX, "green")))

    result = rank_whatifs([WhatIfCandidate(whatif_id="wf", cost_class="low")], all_green)

    assert result.family_size == 0
    assert result.rows[0].scores == (0, 0, 0)
    assert result.rows[0].test_result_ids == (None, None, None)
    assert result.rows[0].stoplight == "yellow"


matrices = st.fixed_dictionaries(
    {(band, cost): st.sampled_from(LIGHTS) for band in BANDS for cost in COSTS}
)
score_rows = st.lists(
    st.tuples(st.sampled_from(COSTS), st.tuples(*[st.sampled_from([-1, 0, 1])] * len(CRITERIA))),
    max_size=8,
)


@pytest.mark.property
@settings(max_examples=200, deadline=None)
@given(matrix=matrices, drawn=score_rows, data=st.data())
def test_the_three_checks_hold_for_any_matrix_and_any_scores(
    matrix: dict, drawn: list[tuple[str, tuple[int, ...]]], data: st.DataObject
) -> None:
    names = data.draw(
        st.lists(
            st.text(alphabet="abc", min_size=1, max_size=3),
            min_size=len(drawn),
            max_size=len(drawn),
            unique=True,
        )
    )
    candidates = [
        _scored(name, cost, scores) for name, (cost, scores) in zip(names, drawn, strict=True)
    ]

    result = rank_whatifs(candidates, _config(stoplight=_rules(matrix)))

    assert [row.scores for row in result.rows] == [scores for _, scores in drawn]
    for row in result.rows:
        assert row.net_score == sum(row.scores)
        band = "positive" if row.net_score > 0 else "negative" if row.net_score < 0 else "zero"
        assert row.impact_band == band
        declared = matrix[(band, row.cost_class)]
        if declared == "green" and 1 not in row.scores:
            assert row.stoplight == "yellow"
        else:
            assert row.stoplight == declared
    net = {row.whatif_id: row.net_score for row in result.rows}
    assert sorted(result.order) == sorted(names)
    assert list(result.order) == sorted(names, key=lambda name: (-net[name], name))


# What a score reads


def test_a_significant_change_below_the_margin_scores_zero() -> None:
    candidate = WhatIfCandidate(
        whatif_id="wf", cost_class="low", results={"throughput": _result(1e-9, 3.0, False)}
    )

    assert rank_whatifs([candidate], _config()).rows[0].scores == (0, 0, 0)


def test_a_result_with_no_practical_verdict_scores_zero() -> None:
    candidate = WhatIfCandidate(
        whatif_id="wf", cost_class="low", results={"throughput": _result(1e-9, 3.0, None)}
    )

    assert rank_whatifs([candidate], _config()).rows[0].scores == (0, 0, 0)


def test_the_direction_of_a_criterion_decides_the_sign() -> None:
    rise = _result(1e-9, 4.0, True)
    candidate = WhatIfCandidate(
        whatif_id="wf", cost_class="low", results={"throughput": rise, "lead_time": rise}
    )

    assert rank_whatifs([candidate], _config()).rows[0].scores == (1, -1, 0)


def test_each_result_is_judged_at_its_own_alpha() -> None:
    candidate = WhatIfCandidate(
        whatif_id="wf",
        cost_class="low",
        results={
            "throughput": _result(0.02, 4.0, True, alpha=0.05),
            "lead_time": _result(0.02, -4.0, True, alpha=0.01),
        },
    )

    # Benjamini-Hochberg over two equal p-values leaves both at 0.02.
    assert rank_whatifs([candidate], _config()).rows[0].scores == (1, 0, 0)


def test_real_comparisons_score_through_the_same_path() -> None:
    cfg = HypothesisConfig(min_meaningful_difference=5.0)
    current = [100.0, 101.0, 99.0, 100.5, 99.5, 100.2, 99.8, 100.1, 100.4, 99.6]
    faster = [value + 20.0 for value in current]
    much_the_same = [value + 0.1 for value in current[::-1]]
    candidates = [
        WhatIfCandidate(
            whatif_id="add_lane",
            cost_class="medium",
            results={"throughput": compare(faster, current, cfg)},
        ),
        WhatIfCandidate(
            whatif_id="relabel",
            cost_class="low",
            results={
                "throughput": compare(much_the_same, current, cfg),
                "lead_time": equivalence(much_the_same, current, margin=5.0),
            },
        ),
    ]

    result = rank_whatifs(candidates, _config())

    assert [row.scores for row in result.rows] == [(1, 0, 0), (0, 0, 0)]
    assert [row.stoplight for row in result.rows] == ["green", "yellow"]
    assert result.order == ("add_lane", "relabel")
    assert result.family_size == 3


def test_an_equivalence_result_scores_zero_whatever_it_holds() -> None:
    shown = _result(1e-9, 4.0, True).model_copy(update={"family": "equivalence"})
    candidate = WhatIfCandidate(whatif_id="wf", cost_class="low", results={"throughput": shown})

    assert rank_whatifs([candidate], _config()).rows[0].scores == (0, 0, 0)


# Identity and determinism


def test_a_result_id_is_a_content_address_of_the_result_passed_in() -> None:
    first = rank_whatifs(CANDIDATES, _config())
    second = rank_whatifs(CANDIDATES, _config(adjustment="bonferroni"))

    ids = first.rows[0].test_result_ids
    assert all(isinstance(value, str) and len(value) == 16 for value in ids)
    assert len(set(ids)) == 3
    assert first.rows[1].test_result_ids[2] is None
    assert [row.test_result_ids for row in first.rows] == [
        row.test_result_ids for row in second.rows
    ]


def test_the_same_call_gives_the_same_ranking_and_it_writes_to_json() -> None:
    first, second = rank_whatifs(CANDIDATES, _config()), rank_whatifs(CANDIDATES, _config())

    assert first == second
    assert ranking.WhatIfRanking.model_validate_json(first.model_dump_json()) == first


def test_no_candidates_rank_to_an_empty_table() -> None:
    result = rank_whatifs([], _config())

    assert result.rows == ()
    assert result.order == ()
    assert result.family_size == 0


# What the call and the config refuse


def test_the_matrix_must_hold_each_pair_exactly_once() -> None:
    missing = {key: light for key, light in MATRIX.items() if key != ("zero", "medium")}
    with pytest.raises(ValidationError, match=r"no cell for \(zero, medium\)"):
        _config(stoplight=_rules(missing))

    doubled = (
        *_rules(MATRIX),
        StoplightRule(impact_band="zero", cost_class="low", stoplight="red"),
    )
    with pytest.raises(ValidationError, match=r"2 cells for \(zero, low\)"):
        _config(stoplight=doubled)


@pytest.mark.parametrize(
    ("criteria", "message"),
    [
        ((), "at least one criterion"),
        ((CRITERIA[0], CRITERIA[0]), "more than once"),
        ((RankingCriterion(metric_id="", direction="higher_is_better"),), "non-empty"),
    ],
)
def test_the_criteria_must_be_named_once_each(criteria: tuple, message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        _config(criteria=criteria)


def test_a_repeated_what_if_id_is_refused() -> None:
    twice = [_scored("wf", "low", (0, 0, 0)), _scored("wf", "high", (1, 0, 0))]

    with pytest.raises(LssError, match="more than once"):
        rank_whatifs(twice, _config())


def test_an_empty_what_if_id_is_refused() -> None:
    with pytest.raises(LssError, match="non-empty"):
        rank_whatifs([_scored("", "low", (0, 0, 0))], _config())


def test_a_result_under_a_metric_that_is_not_a_criterion_is_refused() -> None:
    candidate = WhatIfCandidate(
        whatif_id="wf", cost_class="low", results={"througput": _result(0.001, 4.0, True)}
    )

    with pytest.raises(LssError, match="not criteria: througput"):
        rank_whatifs([candidate], _config())


@pytest.mark.parametrize("estimate", [None, 0.0, float("nan")])
def test_a_significant_result_with_no_direction_is_refused(estimate) -> None:
    candidate = WhatIfCandidate(
        whatif_id="wf", cost_class="low", results={"throughput": _result(1e-9, estimate, True)}
    )

    with pytest.raises(LssError, match="direction cannot be read"):
        rank_whatifs([candidate], _config())


@pytest.mark.parametrize("candidates", ["wf-a", [{"whatif_id": "wf"}], None])
def test_the_call_takes_a_sequence_of_candidates(candidates) -> None:
    with pytest.raises(LssError, match="candidate"):
        rank_whatifs(candidates, _config())


def test_the_readme_example_prints_what_the_readme_shows() -> None:
    margin = HypothesisConfig(min_meaningful_difference=5.0)
    current = [100.0, 101.0, 99.0, 100.5, 99.5, 100.2, 99.8, 100.1, 100.4, 99.6]
    add_lane = [value + 20.0 for value in current]
    relabel = [value + 0.1 for value in current[::-1]]
    cfg = RankingConfig(criteria=CRITERIA[:1], stoplight=_rules(MATRIX))

    table = rank_whatifs(
        [
            WhatIfCandidate(
                whatif_id="relabel",
                cost_class="low",
                results={"throughput": compare(relabel, current, margin)},
            ),
            WhatIfCandidate(
                whatif_id="add_lane",
                cost_class="medium",
                results={"throughput": compare(add_lane, current, margin)},
            ),
        ],
        cfg,
    )

    assert table.order == ("add_lane", "relabel")
    assert [(row.whatif_id, row.scores, row.net_score, row.stoplight) for row in table.rows] == [
        ("relabel", (0,), 0, "yellow"),
        ("add_lane", (1,), 1, "green"),
    ]
