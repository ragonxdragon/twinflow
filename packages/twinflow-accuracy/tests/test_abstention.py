"""Calibrated abstention (E26g): the Wilson bound, the sweep, and the policy.

The Wilson values are worked by hand from the closed form. The selection rule
is the one section 5.3.2(g) states: the lowest threshold whose Wilson 95% lower
bound on conditional accuracy clears the target with at least min_support
answered cases. Property 10 of section 7.2 closes the file.
"""

from __future__ import annotations

import math

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from twinflow.accuracy import (
    AbstentionPolicy,
    ConfidenceSignals,
    answered_at,
    combined_confidence,
    min_support_for,
    sweep,
    wilson_lower_bound,
)


def _record(i: int, confidence: float | None, correct: bool, *, cls="metric", abstained=False):
    return {
        "case_id": f"c{i}",
        "case_class": cls,
        "split": "calibration",
        "expected_abstain": False,
        "abstained": abstained,
        "correct": correct,
        "confidence": confidence,
    }


# ------------------------------------------------------------------ Wilson


def test_wilson_lower_bound_of_ten_out_of_ten():
    z2 = 1.959963984540054**2
    expected = (1 + z2 / 20 - 1.959963984540054 * math.sqrt(z2 / 400)) / (1 + z2 / 10)
    assert wilson_lower_bound(10, 10) == pytest.approx(expected)
    assert wilson_lower_bound(10, 10) == pytest.approx(0.7225, abs=1e-4)


def test_wilson_lower_bound_of_none_correct_is_zero():
    assert wilson_lower_bound(0, 25) == pytest.approx(0.0, abs=1e-12)


def test_wilson_refuses_an_empty_sample():
    with pytest.raises(ValueError):
        wilson_lower_bound(0, 0)


def test_the_support_a_target_of_098_needs():
    """189 straight correct answers is the least that clears 0.98."""
    assert min_support_for(0.98) == 189
    assert wilson_lower_bound(188, 188) < 0.98 <= wilson_lower_bound(189, 189)


# -------------------------------------------------------------- the signals


def test_a_grounding_refusal_forces_zero_confidence():
    signals = ConfidenceSignals(agreement=1.0, rubric_score=1.0, grounding="refuse")
    assert combined_confidence(signals) == 0.0


def test_no_signal_is_no_confidence():
    assert combined_confidence(ConfidenceSignals()) is None


def test_the_combination_averages_the_signals_present():
    signals = ConfidenceSignals(agreement=0.8, repair_retries=1, governed_metric=True)
    assert combined_confidence(signals) == pytest.approx((0.8 + 0.5 + 1.0) / 3)


# -------------------------------------------------------------- the policy


def test_calibration_selects_the_lowest_threshold_that_clears_the_target():
    """200 correct at 0.9, then 5 wrong at 0.5. At 0.5 the bound is under
    0.98; at 0.9 it is the 200-of-200 bound, which clears it."""
    records = [_record(i, 0.9, True) for i in range(200)]
    records += [_record(200 + i, 0.5, False) for i in range(5)]
    policy = AbstentionPolicy.calibrate(records, target=0.98, min_support=30)
    assert policy.threshold == 0.9
    assert policy.decide_score(0.95).abstain is False
    assert policy.decide_score(0.6).abstain is True


def test_no_threshold_clears_the_target_on_too_little_support():
    records = [_record(i, 0.9, True) for i in range(50)]
    policy = AbstentionPolicy.calibrate(records, target=0.98, min_support=30)
    assert policy.threshold is None
    decision = policy.decide(ConfidenceSignals(agreement=1.0))
    assert decision.abstain and decision.reason.startswith("uncalibrated")


def test_a_class_with_its_own_support_gets_its_own_threshold():
    records = [_record(i, 0.9, True, cls="lookup") for i in range(200)]
    records += [_record(300 + i, 0.7, True, cls="metric") for i in range(10)]
    policy = AbstentionPolicy.calibrate(records, target=0.98, min_support=30)
    assert policy.per_class == {"lookup": 0.9}
    assert policy.threshold_for("metric") == policy.threshold


def test_an_answerer_abstention_is_never_answered():
    records = [_record(0, 0.99, True, abstained=True), _record(1, None, True)]
    assert answered_at(records, 0.0) == 0


def test_the_policy_document_carries_its_provenance():
    records = [_record(i, 0.9, True) for i in range(200)]
    document = AbstentionPolicy.calibrate(records).to_document(
        suite_version="1.0.0", commit="a" * 40
    )
    assert document["suite_version"] == "1.0.0"
    assert document["thresholds"]["global"] == 0.9
    assert document["risk_coverage"][0]["answered"] == 200


# ---------------------------------------------- property 10 of section 7.2

confidences = st.one_of(st.none(), st.floats(min_value=0.0, max_value=1.0, allow_nan=False))
result_sets = st.lists(
    st.tuples(confidences, st.booleans(), st.booleans()), min_size=1, max_size=60
)


@pytest.mark.property
@settings(max_examples=200, deadline=None)
@given(
    rows=result_sets,
    low=st.floats(min_value=0.0, max_value=1.0, allow_nan=False),
    high=st.floats(min_value=0.0, max_value=1.0, allow_nan=False),
)
def test_prop_abstention_coverage_monotone(rows, low, high):
    """Raising the threshold never increases coverage. Only coverage is
    asserted: conditional accuracy is not monotone on a finite sample."""
    if high < low:
        low, high = high, low
    records = [_record(i, conf, ok, abstained=abst) for i, (conf, ok, abst) in enumerate(rows)]
    assert answered_at(records, high) <= answered_at(records, low)
    points = sweep(records).points
    coverages = [p.coverage for p in points]
    assert coverages == sorted(coverages, reverse=True)
