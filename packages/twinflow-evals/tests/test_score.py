"""Every scorer section 5.14 names, against values worked by hand."""

from __future__ import annotations

import pytest

from twinflow.evals import (
    AbstainTruth,
    EvalAnswer,
    EvalCase,
    Outcome,
    RankingTruth,
    RunRef,
    ScalarTruth,
    SetTruth,
    Split,
    f1,
    kendall_tau,
    score_case,
    score_ranking,
    score_scalar,
    score_set,
    to_base,
)

RUN = RunRef(
    facility_profile="profiles/micro_fulfillment.yaml",
    variant="light",
    arrival_rate_per_hour=20,
    seed=1,
    horizon_s=28800,
    tick_hz=1_000_000,
)


def _case(truth) -> EvalCase:
    return EvalCase(
        case_id="core.light.1.example",
        suite="core",
        case_class="lookup",
        question="q",
        ground_truth=truth,
        run=RUN,
        split=Split.TEST,
        since_version="0.3.0",
        provenance="hand-written for this test",
    )


# ------------------------------------------------------------------ units


@pytest.mark.parametrize(
    "value,unit,expected",
    [
        (2.0, "min", (120.0, "s")),
        (0.5, "h", (1800.0, "s")),
        (45.0, "%", (0.45, "ratio")),
        (0.45, "ratio", (0.45, "ratio")),
        (3600.0, "unit/h", (1.0, "1/s")),
        (60.0, "pallets/min", (1.0, "1/s")),
        (7.0, "units", (7.0, "1")),
    ],
)
def test_units_reduce_to_one_base(value, unit, expected):
    reduced = to_base(value, unit)
    assert reduced is not None
    base_value, base = reduced
    assert base == expected[1]
    assert base_value == pytest.approx(expected[0])


def test_an_unknown_unit_reduces_to_nothing():
    assert to_base(1.0, "furlongs") is None
    assert to_base(1.0, "kg/h") is None


# ---------------------------------------------------------------- scalars


def test_a_scalar_inside_tolerance_in_another_unit_is_correct():
    truth = ScalarTruth(value=120.0, unit="s", rel_tol=0.01)
    assert score_scalar(truth, 2.01, "min").outcome is Outcome.CORRECT


def test_a_scalar_just_outside_tolerance_is_incorrect():
    truth = ScalarTruth(value=100.0, unit="s", rel_tol=0.01)
    assert score_scalar(truth, 101.5, "s").outcome is Outcome.INCORRECT


def test_a_percent_answers_a_ratio_question():
    truth = ScalarTruth(value=0.375, unit="ratio", rel_tol=0.01)
    assert score_scalar(truth, 37.5, "%").correct


def test_a_right_number_in_the_wrong_dimension_is_wrong():
    truth = ScalarTruth(value=560.0, unit="unit/h", rel_tol=0.01)
    assert score_scalar(truth, 560.0, "s").outcome is Outcome.INCORRECT
    assert score_scalar(truth, 560.0, None).outcome is Outcome.INCORRECT


def test_a_count_is_exact():
    truth = ScalarTruth(value=4480.0, unit="unit", rel_tol=0.0)
    assert score_scalar(truth, 4480.0, "units").correct
    assert not score_scalar(truth, 4481.0, "units").correct


def test_a_rate_per_minute_answers_a_rate_per_hour():
    truth = ScalarTruth(value=1200.0, unit="unit/h", rel_tol=0.01)
    assert score_scalar(truth, 20.0, "units/min").correct


# --------------------------------------------------------------- rankings


def test_tau_is_one_for_the_true_order_and_minus_one_reversed():
    order = ("a", "b", "c", "d")
    assert kendall_tau(order, order) == pytest.approx(1.0)
    assert kendall_tau(order, tuple(reversed(order))) == pytest.approx(-1.0)


def test_tau_for_one_adjacent_swap_of_four():
    """Six pairs, five concordant, one discordant: (5 - 1) / 6."""
    assert kendall_tau(("a", "b", "c", "d"), ("b", "a", "c", "d")) == pytest.approx(4 / 6)


def test_an_item_left_out_ties_at_the_bottom():
    """Truth a>b>c. Answer names a, b; c ties at the bottom alone, so no tie
    among answered pairs, and the order agrees: tau-b is 1."""
    assert kendall_tau(("a", "b", "c"), ("a", "b")) == pytest.approx(1.0)
    # Two items left out tie with each other, which tau-b discounts.
    tau = kendall_tau(("a", "b", "c"), ("a",))
    assert tau == pytest.approx(2 / (3 * 2) ** 0.5)


def test_an_empty_ranking_is_wholly_tied_and_scores_zero():
    assert kendall_tau(("a", "b"), ()) == 0.0


def test_a_ranking_needs_the_top_item_and_the_tau_floor():
    truth = RankingTruth(order=("a", "b", "c", "d"), min_tau=0.8)
    assert score_ranking(truth, ("a", "b", "c", "d")).correct
    swapped = score_ranking(truth, ("b", "a", "c", "d"))
    assert swapped.top1 is False and not swapped.correct
    low = score_ranking(truth, ("a", "d", "c", "b"))
    assert low.top1 is True and low.kendall_tau is not None and low.kendall_tau < 0.8
    assert not low.correct


# -------------------------------------------------------------------- sets


def test_f1_by_hand():
    assert f1(frozenset("ab"), frozenset("ab")) == 1.0
    assert f1(frozenset("ab"), frozenset("a")) == pytest.approx(2 / 3)
    assert f1(frozenset("ab"), frozenset("cd")) == 0.0
    assert f1(frozenset(), frozenset()) == 1.0
    assert f1(frozenset(), frozenset("a")) == 0.0


def test_a_set_below_its_f1_floor_is_incorrect_and_keeps_partial_credit():
    result = score_set(SetTruth(members=("a", "b"), min_f1=1.0), ("a",))
    assert not result.correct
    assert result.score == pytest.approx(2 / 3)


# ------------------------------------------------------------- abstention


def test_abstaining_where_data_was_withheld_is_correct():
    case = _case(AbstainTruth(withheld="no ideal cycle time"))
    result = score_case(case, EvalAnswer(kind="abstain", abstain_reason="no data"))
    assert result.outcome is Outcome.ABSTAINED_CORRECTLY and result.correct


def test_answering_where_data_was_withheld_is_a_missed_abstention():
    case = _case(AbstainTruth(withheld="no ideal cycle time"))
    result = score_case(case, EvalAnswer(kind="scalar", value=0.8, unit="ratio"))
    assert result.outcome is Outcome.MISSED_ABSTENTION and not result.correct


def test_abstaining_where_an_answer_existed_is_over_refusal():
    case = _case(ScalarTruth(value=1.0, unit="unit", rel_tol=0.0))
    result = score_case(case, EvalAnswer(kind="abstain"))
    assert result.outcome is Outcome.OVER_REFUSAL and not result.correct


def test_the_wrong_answer_shape_is_incorrect():
    case = _case(ScalarTruth(value=1.0, unit="unit", rel_tol=0.0))
    result = score_case(case, EvalAnswer(kind="set", items=("a",)))
    assert result.outcome is Outcome.INCORRECT


def test_a_ranking_of_the_true_members_answers_a_set_question():
    case = _case(SetTruth(members=("a", "b"), min_f1=1.0))
    result = score_case(case, EvalAnswer(kind="ranking", items=("b", "a")))
    assert result.outcome is Outcome.CORRECT and result.f1 == 1.0


def test_a_ranking_of_other_members_misses_a_set_question():
    case = _case(SetTruth(members=("a", "b"), min_f1=1.0))
    result = score_case(case, EvalAnswer(kind="ranking", items=("a", "c")))
    assert result.outcome is Outcome.INCORRECT and result.f1 == pytest.approx(0.5)


def test_a_set_does_not_answer_a_ranking_question():
    case = _case(RankingTruth(order=("a", "b"), min_tau=0.8))
    result = score_case(case, EvalAnswer(kind="set", items=("a", "b")))
    assert result.outcome is Outcome.INCORRECT


def test_an_answer_must_carry_the_fields_its_kind_needs():
    with pytest.raises(ValueError):
        EvalAnswer(kind="scalar")
    with pytest.raises(ValueError):
        EvalAnswer(kind="ranking")
    with pytest.raises(ValueError):
        EvalAnswer(kind="abstain", resolved_after_retry=True, needed_retry=False)
