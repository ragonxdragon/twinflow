"""Correlation: Pearson and Spearman with the Fisher interval.

docs/design/lss-engine.md section 5.17.6 states the call and names no check for
it. The checks here are a hand-worked example, agreement with scipy on the
coefficient, the p-value, and the interval, the identities a correlation must
keep, and the interval's measured coverage on seeded samples.
"""

from __future__ import annotations

import math

import numpy as np
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from scipy import stats

from twinflow.lss.errors import InsufficientDataError, LssError
from twinflow.lss.hypothesis import CorrelationMethod, HypothesisConfig, adjust, correlate
from twinflow.lss.hypothesis import TestResult as Outcome
from twinflow.lss.ranking import (
    ImpactBand,
    RankingConfig,
    RankingCriterion,
    StoplightRule,
    WhatIfCandidate,
    WhatIfCost,
    rank_whatifs,
)
from twinflow.rng import StreamRegistry

STREAM = "lss.testing.correlate"


def _stream(seed: int) -> np.random.Generator:
    registry = StreamRegistry(base_seed=seed)
    registry.register(STREAM)
    return registry.get(STREAM)


def _normal_pairs(rng: np.random.Generator, rho: float, n: int) -> tuple[list, list]:
    draws = rng.multivariate_normal([0.0, 0.0], [[1.0, rho], [rho, 1.0]], size=n)
    return draws[:, 0].tolist(), draws[:, 1].tolist()


# The hand example. x = 1, 2, 3, 4, 5 and y = 2, 4, 5, 4, 5, with means 3 and 4.
#
#   deviations of x   -2  -1   0   1   2      sum of squares 10
#   deviations of y   -2   0   1   0   1      sum of squares 6
#   products           4   0   0   0   2      sum 6
#
# r = 6 / sqrt(10 * 6) = 6 / sqrt(60) = 0.774597.
# t = r sqrt(3 / (1 - 0.6)) = sqrt(0.6 * 7.5) = sqrt(4.5) = 2.121320 on 3 degrees of freedom.
# Fisher: atanh(r) = 1.031720, and 1.959964 / sqrt(5 - 3) = 1.385904, so the ends
# are tanh(-0.354184) = -0.340082 and tanh(2.417624) = 0.984236.
HAND_X = [1, 2, 3, 4, 5]
HAND_Y = [2, 4, 5, 4, 5]


def test_a_pearson_correlation_matches_the_hand_values() -> None:
    result = correlate(HAND_X, HAND_Y, method="pearson")

    assert result.test == "pearson"
    assert result.family == "parametric"
    assert result.statistic == pytest.approx(6.0 / math.sqrt(60.0), rel=1e-15)
    assert result.estimate == result.statistic
    assert result.df == (3.0,)
    assert result.p_value == pytest.approx(2.0 * stats.t.sf(math.sqrt(4.5), 3), rel=1e-12)
    assert result.estimate_ci is not None
    assert result.estimate_ci.lower == pytest.approx(-0.340082, abs=5e-7)
    assert result.estimate_ci.upper == pytest.approx(0.984236, abs=5e-7)
    assert result.estimate_ci.level == 0.95
    assert result.decision == "fail_to_reject"
    assert result.n_effective == (5,)


def test_the_verdict_sentence_states_the_coefficient_the_interval_and_the_finding() -> None:
    weak = correlate(HAND_X, HAND_Y, method="pearson")
    strong = correlate(list(range(12)), [v * v for v in range(12)], method="pearson")

    assert weak.verdict_sentence == (
        "pearson: r = 0.774597 (95% CI -0.340082 to 0.984236), "
        "no significant correlation at alpha 0.05 (p = 0.124)."
    )
    assert strong.decision == "reject"
    assert "a statistically significant correlation" in strong.verdict_sentence


# Agreement with scipy, which is a second implementation of the same formulas.


@pytest.mark.parametrize("seed", [0, 1, 2])
@pytest.mark.parametrize("rho", [-0.8, 0.0, 0.5])
def test_pearson_agrees_with_scipy(seed: int, rho: float) -> None:
    x, y = _normal_pairs(_stream(seed), rho, 25)

    result = correlate(x, y, method="pearson")
    reference = stats.pearsonr(x, y)
    interval = reference.confidence_interval(0.95)

    assert result.statistic == pytest.approx(float(reference.statistic), rel=1e-12, abs=1e-14)
    assert result.p_value == pytest.approx(float(reference.pvalue), rel=1e-9)
    assert result.estimate_ci is not None
    assert result.estimate_ci.lower == pytest.approx(float(interval.low), rel=1e-12, abs=1e-14)
    assert result.estimate_ci.upper == pytest.approx(float(interval.high), rel=1e-12, abs=1e-14)


@pytest.mark.parametrize("seed", [0, 1, 2])
def test_spearman_agrees_with_scipy_with_ties(seed: int) -> None:
    rng = _stream(seed)
    x = rng.integers(0, 6, size=30).tolist()
    y = (np.array(x) + rng.integers(0, 4, size=30)).tolist()
    assert len(set(x)) < len(x)

    result = correlate(x, y, method="spearman")
    reference = stats.spearmanr(x, y)

    assert result.test == "spearman"
    assert result.family == "nonparametric"
    assert result.statistic == pytest.approx(float(reference.statistic), rel=1e-12)
    assert result.p_value == pytest.approx(float(reference.pvalue), rel=1e-9)
    assert result.effect_size is not None
    assert result.effect_size.name == "spearman_rho"


# What the checker selects


def test_two_normal_series_get_pearson() -> None:
    x, y = _normal_pairs(_stream(3), 0.5, 60)

    result = correlate(x, y)

    assert result.test == "pearson"
    assert result.selection_rule == "R-PEARSON"
    assert result.why_selected is not None
    assert [check.verdict for check in result.why_selected.normality] == ["accept", "accept"]


def test_a_skewed_series_gets_spearman() -> None:
    x, y = _normal_pairs(_stream(3), 0.5, 60)
    skewed = [math.exp(3.0 * value) for value in x]

    result = correlate(skewed, y)

    assert result.test == "spearman"
    assert result.selection_rule == "R-SPEARMAN"
    assert result.why_selected is not None
    assert result.why_selected.normality[0].verdict == "reject"


def test_a_named_method_overrides_the_checker_and_keeps_its_report() -> None:
    x, y = _normal_pairs(_stream(3), 0.5, 60)

    result = correlate(x, y, method="spearman")

    assert result.test == "spearman"
    assert result.selection_rule == "R-CALLER-OVERRIDE"
    assert result.why_selected is not None
    assert result.why_selected.paired
    assert result.why_selected.n_per_group == (60, 60)


def test_a_trending_series_is_reported_and_not_adjusted_for() -> None:
    rng = _stream(4)
    x = [float(i) for i in range(50)]
    y = [value + float(noise) for value, noise in zip(x, rng.normal(0, 5, 50), strict=True)]

    result = correlate(x, y, method="pearson")

    assert result.why_selected is not None
    first = result.why_selected.independence[0]
    assert first.verdict == "correlated"
    assert not first.batched
    assert result.n_effective == (50,)
    assert any(
        "reported and not adjusted for" in step for step in result.why_selected.decision_trace
    )


# Identities


def test_a_perfect_line_is_exactly_one_with_a_p_value_of_zero() -> None:
    up = correlate([0.1, 0.2, 0.3, 0.4], [1.1, 1.2, 1.3, 1.4], method="pearson")
    down = correlate([0.1, 0.2, 0.3, 0.4], [-0.3, -0.6, -0.9, -1.2], method="pearson")

    assert (up.statistic, up.p_value) == (1.0, 0.0)
    assert (down.statistic, down.p_value) == (-1.0, 0.0)
    assert up.estimate_ci is not None
    assert (up.estimate_ci.lower, up.estimate_ci.upper) == (1.0, 1.0)
    assert up.decision == "reject"


def test_any_rising_curve_is_a_spearman_of_exactly_one() -> None:
    x = [0.5, 1.0, 2.5, 4.0, 7.0, 9.5]

    result = correlate(x, [math.exp(value) for value in x], method="spearman")

    assert result.statistic == 1.0


values = st.integers(min_value=-1000, max_value=1000)
pairs = st.lists(st.tuples(values, values), min_size=4, max_size=30).filter(
    lambda rows: len({a for a, _ in rows}) > 1 and len({b for _, b in rows}) > 1
)


@pytest.mark.property
@settings(max_examples=100, deadline=None)
@given(rows=pairs, scale=st.integers(min_value=1, max_value=50), shift=values)
def test_a_correlation_keeps_its_identities(
    rows: list[tuple[int, int]], scale: int, shift: int
) -> None:
    x, y = [a for a, _ in rows], [b for _, b in rows]
    for method in ("pearson", "spearman"):
        base = correlate(x, y, method=method)

        assert -1.0 <= base.statistic <= 1.0
        assert base.estimate_ci is not None
        assert base.estimate_ci.lower <= base.statistic <= base.estimate_ci.upper
        assert 0.0 <= base.p_value <= 1.0
        assert correlate(y, x, method=method).statistic == base.statistic
        moved = correlate([scale * a + shift for a in x], y, method=method)
        assert moved.statistic == pytest.approx(base.statistic, abs=1e-12)
        flipped = correlate([-a for a in x], y, method=method)
        assert flipped.statistic == pytest.approx(-base.statistic, abs=1e-12)
    cubed = correlate([a**3 for a in x], y, method="spearman")
    assert cubed.statistic == correlate(x, y, method="spearman").statistic


# Coverage of the interval


def test_the_rank_correlation_of_a_bivariate_normal_is_its_closed_form() -> None:
    # A bivariate normal with correlation rho has the rank correlation
    # (6 / pi) asin(rho / 2). The next test takes that as the true value the
    # Spearman interval should hold, so it is checked here on a large sample.
    x, y = _normal_pairs(_stream(5), 0.6, 200_000)

    measured = float(stats.spearmanr(x, y).statistic)

    assert measured == pytest.approx(6.0 / math.pi * math.asin(0.3), abs=0.005)


@pytest.mark.slow
def test_the_fisher_interval_holds_the_true_value_near_its_level() -> None:
    rng = _stream(20261224)
    rho, n, samples = 0.6, 40, 600
    truth: dict[CorrelationMethod, float] = {
        "pearson": rho,
        "spearman": 6.0 / math.pi * math.asin(rho / 2.0),
    }
    hits: dict[str, int] = {"pearson": 0, "spearman": 0}
    for _ in range(samples):
        x, y = _normal_pairs(rng, rho, n)
        for method, value in truth.items():
            interval = correlate(x, y, method=method).estimate_ci
            assert interval is not None
            hits[method] += interval.lower <= value <= interval.upper

    # Measured: 568 and 566 of 600, which is 0.9467 and 0.9433. The standard
    # error of a coverage at 0.95 over 600 samples is 0.0089, so both are
    # within one standard error of the level.
    assert hits == {"pearson": 568, "spearman": 566}
    assert all(abs(count / samples - 0.95) < 0.0089 for count in hits.values())


# Use with the rest of the layer


def test_a_correlation_adjusts_as_part_of_a_family_and_writes_to_json() -> None:
    x, y = _normal_pairs(_stream(6), 0.7, 30)
    result = correlate(x, y)

    first, second = adjust([result, correlate(x, y[::-1])], "bonferroni")

    assert first.p_adjusted == pytest.approx(min(1.0, 2 * result.p_value))
    assert second.family_size == 2
    assert Outcome.model_validate_json(result.model_dump_json()) == result


def test_alpha_sets_the_level_of_the_interval_and_the_decision() -> None:
    x, y = _normal_pairs(_stream(7), 0.4, 30)
    wide = correlate(x, y, HypothesisConfig(alpha=0.01), method="pearson")
    narrow = correlate(x, y, HypothesisConfig(alpha=0.10), method="pearson")

    assert wide.estimate_ci is not None
    assert narrow.estimate_ci is not None
    assert wide.estimate_ci.level == 0.99
    assert wide.estimate_ci.lower < narrow.estimate_ci.lower
    assert wide.estimate_ci.upper > narrow.estimate_ci.upper
    assert wide.p_value == narrow.p_value


# What the call refuses


@pytest.mark.parametrize(
    ("x", "y", "kwargs", "error", "message"),
    [
        ([1, 2, 3, 4], [1, 2, 3], {}, LssError, "same length, got 4 and 3"),
        ([1, 2, 3], [3, 1, 2], {}, InsufficientDataError, "four or more pairs"),
        ([2, 2, 2, 2], [1, 2, 3, 4], {}, InsufficientDataError, "x is constant"),
        ([1, 2, 3, 4], [5, 5, 5, 5], {}, InsufficientDataError, "y is constant"),
        ([1, 2, float("nan"), 4], [1, 2, 3, 4], {}, LssError, "non-finite"),
        ([1, 2, 3, 4], [1, 2, 3, float("inf")], {}, LssError, "non-finite"),
        ([1, 2, 3, 4], [1, 3, 2, 4], {"method": "kendall"}, LssError, "not one of pearson"),
    ],
)
def test_a_correlation_refuses_what_it_cannot_compute(x, y, kwargs, error, message) -> None:
    with pytest.raises(error, match=message):
        correlate(x, y, **kwargs)


def test_the_readme_example_prints_what_the_readme_shows() -> None:
    queue_m = [1, 2, 3, 4, 5]

    line = correlate(queue_m, [2, 4, 5, 4, 5], method="pearson")
    curve = correlate(queue_m, [1, 8, 27, 64, 125], method="spearman")

    assert line.estimate is not None
    assert (line.test, round(line.estimate, 4), line.decision, round(line.p_value, 3)) == (
        "pearson",
        0.7746,
        "fail_to_reject",
        0.124,
    )
    assert (curve.estimate, curve.p_value) == (1.0, 0.0)


def test_a_significant_correlation_scores_zero_in_a_ranking() -> None:
    strong = correlate(list(range(12)), [v * v for v in range(12)], method="pearson")
    costs: tuple[WhatIfCost, ...] = ("low", "medium", "high")
    bands: tuple[ImpactBand, ...] = ("positive", "zero", "negative")
    cfg = RankingConfig(
        criteria=[RankingCriterion(metric_id="throughput", direction="higher_is_better")],
        stoplight=[
            StoplightRule(impact_band=band, cost_class=cost, stoplight="yellow")
            for band in bands
            for cost in costs
        ],
    )

    table = rank_whatifs(
        [WhatIfCandidate(whatif_id="wf", cost_class="low", results={"throughput": strong})], cfg
    )

    assert strong.decision == "reject"
    assert strong.practically_significant is None
    assert table.rows[0].scores == (0,)
