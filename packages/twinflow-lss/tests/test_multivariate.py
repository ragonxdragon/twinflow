"""Hotelling T-squared charts: check VG-SPC-10 and the algebra under it.

docs/design/lss-engine.md states VG-SPC-10: each limit equals the published
formula evaluated at the F quantile, to a relative tolerance of 1e-9. The
formulas are those of the NIST/SEMATECH e-Handbook, sections 6.5.4.3.1 to
6.5.4.3.4, as the module docstring writes them.

The reference side of every limit test is built apart from the module. The
constant in front of the quantile is exact rational arithmetic on the form
the handbook prints. The F quantile is a bisection on the regularized
incomplete beta function, which is the F tail probability, and it does not
call the quantile function the module calls.

The handbook's F table, section 1.3.6.7.3, is the other half of gate
VAL-GATE-EHB-003. It is not in the tree, so no test here reads it.

A plotted value is held to exact rational arithmetic on a small baseline
whose variables are strongly correlated, and to the identities a quadratic
form in the inverse covariance obeys. The distribution each limit assumes is
measured: seeded in-control baselines are drawn, and the rate at which a
point falls outside its limit is compared with `alpha`.
"""

from __future__ import annotations

import math
from fractions import Fraction

import numpy as np
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from scipy import special, stats

from twinflow.lss.core import log_relative_error
from twinflow.lss.errors import (
    InsufficientDataError,
    LssError,
    SingularCovarianceError,
    UnsupportedChartError,
)
from twinflow.lss.multivariate import (
    T2Fit,
    fit_t2_individuals,
    fit_t2_subgroups,
    t2_limits_individuals_phase1,
    t2_ucl_individuals_phase2,
    t2_ucl_subgroups_phase1,
    t2_ucl_subgroups_phase2,
)
from twinflow.lss.spc import ChartSpec, ControlChart
from twinflow.rng import StreamRegistry

STREAM = "lss.testing.multivariate"

#: VG-SPC-10: a limit equals the published formula to this relative tolerance.
FORMULA_TOLERANCE = 1e-9

#: The roadmap asks for ten agreeing digits against a reference solve.
STATISTIC_FLOOR = 10.0

ALPHAS = (0.10, 0.05, 0.01, 0.0027)
SUBGROUP_SHAPES = [(1, 5, 4), (2, 20, 5), (3, 10, 4), (4, 25, 2), (6, 8, 3), (8, 30, 5)]
INDIVIDUAL_SHAPES = [(1, 10), (2, 25), (3, 30), (5, 40), (8, 100)]


def _stream(seed: int) -> np.random.Generator:
    registry = StreamRegistry(base_seed=seed)
    registry.register(STREAM)
    return registry.get(STREAM)


def f_upper_point(tail: float, d1: int, d2: int) -> float:
    """The point of F(d1, d2) with probability `tail` above it, by bisection.

    The probability above `x` is the regularized incomplete beta function
    `I_w(d2 / 2, d1 / 2)` at `w = d2 / (d2 + d1 x)`.
    """

    def above(x: float) -> float:
        return float(special.betainc(d2 / 2.0, d1 / 2.0, d2 / (d2 + d1 * x)))

    low, high = 0.0, 1.0
    while above(high) > tail:
        high *= 2.0
    for _ in range(200):
        middle = (low + high) / 2.0
        if above(middle) > tail:
            low = middle
        else:
            high = middle
    return (low + high) / 2.0


def relative_error(got: float, expected: float) -> float:
    return abs(got - expected) / abs(expected)


# The limits against the published formulas: VG-SPC-10.


@pytest.mark.parametrize(("p", "k", "n"), SUBGROUP_SHAPES)
@pytest.mark.parametrize("alpha", ALPHAS)
def test_the_phase_one_subgroup_limit_is_the_printed_formula(p, k, n, alpha):
    """e-Handbook 6.5.4.3.1, with the numerator as printed: knp - kp - np + p."""
    df = k * n - k - p + 1
    printed = Fraction(k * n * p - k * p - n * p + p, df)

    expected = float(printed) * f_upper_point(alpha, p, df)

    assert relative_error(t2_ucl_subgroups_phase1(p, k, n, alpha), expected) < FORMULA_TOLERANCE


@pytest.mark.parametrize(("p", "k", "n"), SUBGROUP_SHAPES)
@pytest.mark.parametrize("alpha", ALPHAS)
@pytest.mark.parametrize("discarded", [0, 1, 3])
def test_the_phase_two_subgroup_limit_is_the_printed_formula(p, k, n, alpha, discarded):
    """e-Handbook 6.5.4.3.2, as printed with `a` subgroups discarded from `k`.

    The function takes the count the baseline keeps, so it is called with
    `k` and compared with the printed form at `k + a` original subgroups.
    """
    original, a = k + discarded, discarded
    df = (original - a) * n - original + a - p + 1
    printed = Fraction(p * (original - a + 1) * (n - 1), df)

    expected = float(printed) * f_upper_point(alpha, p, df)

    assert relative_error(t2_ucl_subgroups_phase2(p, k, n, alpha), expected) < FORMULA_TOLERANCE


@pytest.mark.parametrize(("p", "m"), INDIVIDUAL_SHAPES)
@pytest.mark.parametrize("alpha", ALPHAS)
def test_the_phase_two_individual_limit_is_the_printed_formula(p, m, alpha):
    """e-Handbook 6.5.4.3.4: p (m + 1) (m - 1) / (m^2 - m p) times F(alpha; p, m - p)."""
    printed = Fraction(p * (m + 1) * (m - 1), m * m - m * p)

    expected = float(printed) * f_upper_point(alpha, p, m - p)

    assert relative_error(t2_ucl_individuals_phase2(p, m, alpha), expected) < FORMULA_TOLERANCE


@pytest.mark.parametrize(("p", "m"), INDIVIDUAL_SHAPES)
@pytest.mark.parametrize("alpha", ALPHAS)
def test_the_phase_one_individual_limits_are_the_printed_beta_points(p, m, alpha):
    """e-Handbook 6.5.4.3.3, with each beta point reached through F.

    When `X` is beta with parameters `s` and `t`, `(X / s) / ((1 - X) / t)`
    is F on `2 s` and `2 t` degrees of freedom. A beta point is therefore
    `r F / (1 + r F)` with `r = s / t = p / (m - p - 1)`, and the bisection
    for F stands in for the beta quantile the module calls.
    """
    scale = Fraction((m - 1) ** 2, m)
    ratio = p / (m - p - 1)

    def beta_upper_point(tail: float) -> float:
        f = f_upper_point(tail, p, m - p - 1)
        return ratio * f / (1.0 + ratio * f)

    lower, upper = t2_limits_individuals_phase1(p, m, alpha)

    assert relative_error(upper, float(scale) * beta_upper_point(alpha / 2.0)) < FORMULA_TOLERANCE
    assert (
        relative_error(lower, float(scale) * beta_upper_point(1.0 - alpha / 2.0))
        < FORMULA_TOLERANCE
    )
    assert 0.0 < lower < upper < float(scale)


@pytest.mark.parametrize("alpha", ALPHAS)
def test_one_variable_reduces_every_f_limit_to_a_squared_student_t(alpha):
    """With p = 1 an F point on (1, d) is the square of a two-sided t point on d."""
    k, n, m = 12, 5, 30
    pooled = stats.t.isf(alpha / 2.0, k * (n - 1)) ** 2
    single = stats.t.isf(alpha / 2.0, m - 1) ** 2

    assert t2_ucl_subgroups_phase1(1, k, n, alpha) == pytest.approx((k - 1) / k * pooled, rel=1e-9)
    assert t2_ucl_subgroups_phase2(1, k, n, alpha) == pytest.approx((k + 1) / k * pooled, rel=1e-9)
    assert t2_ucl_individuals_phase2(1, m, alpha) == pytest.approx((m + 1) / m * single, rel=1e-9)


def test_a_fit_carries_the_limit_its_shape_and_alpha_give():
    stream = _stream(1)
    subgroups = fit_t2_subgroups(stream.standard_normal((10, 4, 3)), alpha=0.01)
    individuals = fit_t2_individuals(stream.standard_normal((30, 3)), alpha=0.01)

    assert subgroups.lower_limit is None
    assert subgroups.upper_limit == t2_ucl_subgroups_phase1(3, 10, 4, 0.01)
    assert (individuals.lower_limit, individuals.upper_limit) == t2_limits_individuals_phase1(
        3, 30, 0.01
    )
    assert subgroups.monitor([[0.0, 0.0, 0.0]]).upper_limit == t2_ucl_subgroups_phase2(
        3, 10, 4, 0.01
    )
    assert individuals.monitor([[0.0, 0.0, 0.0]], alpha=0.05).upper_limit == (
        t2_ucl_individuals_phase2(3, 30, 0.05)
    )


# The plotted value against exact arithmetic.


def _exact_inverse_form(matrix: list[list[Fraction]], vector: list[Fraction]) -> Fraction:
    """`v' M^-1 v` by Gauss-Jordan elimination on rationals."""
    size = len(vector)
    rows = [[*matrix[i], vector[i]] for i in range(size)]
    for column in range(size):
        pivot = next(r for r in range(column, size) if rows[r][column] != 0)
        rows[column], rows[pivot] = rows[pivot], rows[column]
        head = rows[column][column]
        rows[column] = [entry / head for entry in rows[column]]
        for r in range(size):
            if r != column and rows[r][column] != 0:
                factor = rows[r][column]
                rows[r] = [a - factor * b for a, b in zip(rows[r], rows[column], strict=True)]
    solution = [rows[i][size] for i in range(size)]
    return sum((v * s for v, s in zip(vector, solution, strict=True)), Fraction(0))


def _correlated_subgroups() -> list[list[list[Fraction]]]:
    """Six subgroups of four rows of three variables, on a grid of thousandths.

    The second variable is close to twice the first and the third close to
    their sum, so the pooled covariance is far from diagonal.
    """
    stream = _stream(3)
    data = []
    for _ in range(6):
        subgroup = []
        for _ in range(4):
            a = round(float(stream.normal(50.0, 2.0)), 3)
            b = round(2.0 * a + float(stream.normal(0.0, 0.05)), 3)
            c = round(a + b + float(stream.normal(0.0, 0.05)), 3)
            subgroup.append([Fraction(str(a)), Fraction(str(b)), Fraction(str(c))])
        data.append(subgroup)
    return data


def _exact_mean(rows: list[list[Fraction]]) -> list[Fraction]:
    return [sum(column, Fraction(0)) / len(rows) for column in zip(*rows, strict=True)]


def _exact_covariance(rows: list[list[Fraction]]) -> list[list[Fraction]]:
    mean = _exact_mean(rows)
    size = len(mean)
    return [
        [
            sum(((row[i] - mean[i]) * (row[j] - mean[j]) for row in rows), Fraction(0))
            / (len(rows) - 1)
            for j in range(size)
        ]
        for i in range(size)
    ]


def test_a_subgroup_value_agrees_with_exact_arithmetic_to_ten_digits():
    """T2_j = n (xbar_j - xbarbar)' S_p^-1 (xbar_j - xbarbar), in rationals."""
    data = _correlated_subgroups()
    k, n = len(data), len(data[0])
    means = [_exact_mean(subgroup) for subgroup in data]
    grand = _exact_mean(means)
    covariances = [_exact_covariance(subgroup) for subgroup in data]
    pooled = [
        [sum((c[i][j] for c in covariances), Fraction(0)) / k for j in range(3)] for i in range(3)
    ]

    fit = fit_t2_subgroups(
        [[[float(v) for v in row] for row in subgroup] for subgroup in data], alpha=0.05
    )

    correlation = fit.covariance[0][1] / math.sqrt(fit.covariance[0][0] * fit.covariance[1][1])
    assert correlation > 0.999
    for j in range(k):
        deviation = [means[j][i] - grand[i] for i in range(3)]
        exact = float(n * _exact_inverse_form(pooled, deviation))
        assert log_relative_error(fit.statistics[j], exact) >= STATISTIC_FLOOR
    for i in range(3):
        assert fit.mean[i] == pytest.approx(float(grand[i]), rel=1e-14)
        for j in range(3):
            assert fit.covariance[i][j] == pytest.approx(float(pooled[i][j]), rel=1e-9)


def test_an_individual_value_agrees_with_exact_arithmetic_to_ten_digits():
    """Q_j = (x_j - xbar_m)' S_m^-1 (x_j - xbar_m), in rationals."""
    rows = [row for subgroup in _correlated_subgroups() for row in subgroup]
    mean, covariance = _exact_mean(rows), _exact_covariance(rows)

    fit = fit_t2_individuals([[float(v) for v in row] for row in rows], alpha=0.05)

    for j, row in enumerate(rows):
        deviation = [row[i] - mean[i] for i in range(3)]
        exact = float(_exact_inverse_form(covariance, deviation))
        assert log_relative_error(fit.statistics[j], exact) >= STATISTIC_FLOOR


def test_one_variable_plots_the_squared_standardized_subgroup_mean():
    data = _stream(4).normal(10.0, 2.0, size=(8, 5, 1))
    means = data.mean(axis=1)[:, 0]
    pooled = float(np.mean([np.var(group, ddof=1) for group in data]))

    fit = fit_t2_subgroups(data, alpha=0.05)

    expected = 5 * (means - means.mean()) ** 2 / pooled
    assert fit.statistics == pytest.approx(expected, rel=1e-12)


# Identities a quadratic form in the inverse covariance obeys.


@settings(max_examples=40, deadline=None)
@given(
    seed=st.integers(min_value=0, max_value=10_000),
    p=st.integers(min_value=1, max_value=5),
    extra=st.integers(min_value=2, max_value=30),
)
def test_the_baseline_values_of_an_individuals_chart_sum_to_a_known_total(seed, p, extra):
    """The sum of Q_j is the trace of S^-1 times (m - 1) S, which is (m - 1) p.

    One value is also bounded: `Q_j < (m - 1)^2 / m`, the scale of the beta
    limits.
    """
    m = p + extra
    fit = fit_t2_individuals(_stream(seed).standard_normal((m, p)), alpha=0.05)

    assert sum(fit.statistics) == pytest.approx((m - 1) * p, rel=1e-9)
    assert max(fit.statistics) < (m - 1) ** 2 / m * (1 + 1e-9)


@settings(max_examples=40, deadline=None)
@given(
    seed=st.integers(min_value=0, max_value=10_000),
    p=st.integers(min_value=1, max_value=4),
)
def test_a_change_of_units_or_of_axes_leaves_every_value_where_it_was(seed, p):
    """T-squared does not change under x -> A x + b for any invertible A."""
    stream = _stream(seed)
    data = stream.standard_normal((9, 4, p))
    later = stream.standard_normal((3, p))
    mixing = stream.standard_normal((p, p)) + 3.0 * np.eye(p)
    units = np.diag(10.0 ** stream.integers(-6, 7, size=p).astype(float))
    # The offset is in each variable's own units. One far larger than a
    # variable's spread would round that variable's digits away in this test.
    transform, offset = units @ mixing, units @ stream.normal(0.0, 100.0, size=p)

    plain = fit_t2_subgroups(data, alpha=0.05)
    moved = fit_t2_subgroups(data @ transform.T + offset, alpha=0.05)

    assert moved.statistics == pytest.approx(plain.statistics, rel=1e-7)
    assert moved.monitor(later @ transform.T + offset).statistics == pytest.approx(
        plain.monitor(later).statistics, rel=1e-7
    )


def test_a_point_given_alone_gets_the_value_monitoring_gives_it():
    stream = _stream(5)
    fit = fit_t2_individuals(stream.standard_normal((40, 3)), alpha=0.05)
    later = stream.standard_normal((4, 3))

    watched = fit.monitor(later)

    assert [fit.statistic(row) for row in later] == pytest.approx(watched.statistics, rel=1e-12)
    assert fit.statistic(fit.mean) == 0.0


def test_a_fit_read_back_from_json_monitors_as_it_did():
    stream = _stream(6)
    fit = fit_t2_subgroups(stream.standard_normal((10, 4, 3)), alpha=0.05)
    later = stream.standard_normal((5, 3))

    restored = T2Fit.model_validate_json(fit.model_dump_json())

    assert restored == fit
    assert restored.monitor(later) == fit.monitor(later)


# The distribution each limit assumes, measured.

TRIALS = 3000
RATE_ALPHA = 0.10


def _within_four_standard_errors(count: int, rate: float) -> bool:
    return abs(count / TRIALS - rate) < 4.0 * math.sqrt(rate * (1.0 - rate) / TRIALS)


def _mixing() -> np.ndarray:
    """A fixed covariance factor, so the in-control variables are correlated."""
    return np.array([[1.0, 0.0, 0.0], [0.8, 0.6, 0.0], [-0.5, 0.3, 0.4]])


def test_in_control_subgroups_exceed_each_limit_at_the_rate_alpha():
    """Phase I on the first baseline subgroup, Phase II on one later subgroup."""
    stream, mixing = _stream(11), _mixing()
    k, n, p = 10, 4, 3
    first = later = 0
    for _ in range(TRIALS):
        baseline = stream.standard_normal((k, n, p)) @ mixing.T
        fit = fit_t2_subgroups(baseline, alpha=RATE_ALPHA)
        first += fit.statistics[0] > fit.upper_limit
        future = (stream.standard_normal((n, p)) @ mixing.T).mean(axis=0)
        later += bool(fit.monitor([future]).signals)

    assert _within_four_standard_errors(first, RATE_ALPHA)
    assert _within_four_standard_errors(later, RATE_ALPHA)


def test_in_control_observations_leave_each_side_at_half_alpha_and_later_at_alpha():
    """Phase I on the first baseline observation, Phase II on one later one.

    This is the measurement behind two readings in the module docstring: the
    divisor of `S_m` is `m - 1`, and the argument of `B` is the probability
    above the point.
    """
    stream, mixing = _stream(12), _mixing()
    m, p = 25, 3
    above = below = later = 0
    for _ in range(TRIALS):
        fit = fit_t2_individuals(stream.standard_normal((m, p)) @ mixing.T, alpha=RATE_ALPHA)
        assert fit.lower_limit is not None
        above += fit.statistics[0] > fit.upper_limit
        below += fit.statistics[0] < fit.lower_limit
        later += bool(fit.monitor([stream.standard_normal(p) @ mixing.T]).signals)

    assert _within_four_standard_errors(above, RATE_ALPHA / 2.0)
    assert _within_four_standard_errors(below, RATE_ALPHA / 2.0)
    assert _within_four_standard_errors(later, RATE_ALPHA)


# What a chart flags.


def test_a_shifted_subgroup_is_flagged_in_the_baseline_and_when_monitored():
    stream = _stream(21)
    data = stream.standard_normal((15, 5, 2))
    shifted = data.copy()
    shifted[6] += [4.0, -4.0]

    fit = fit_t2_subgroups(shifted, alpha=0.01)
    clean = fit_t2_subgroups(np.delete(shifted, 6, axis=0), alpha=0.01)
    watched = clean.monitor([[0.1, -0.1], [3.0, -3.0]])

    assert fit.signals == (6,)
    assert clean.signals == ()
    assert watched.signals == (1,)
    assert watched.statistics[1] > watched.upper_limit > watched.statistics[0]


def test_a_shift_along_the_correlation_is_missed_and_one_against_it_is_caught():
    """Two variables that rise together: the same step is ordinary along the
    line they share and unusual across it, though each variable alone moves
    by the same amount either way."""
    stream = _stream(22)
    common = stream.standard_normal((60, 1))
    data = np.hstack([common, common]) + 0.1 * stream.standard_normal((60, 2))
    fit = fit_t2_individuals(data, alpha=0.01)

    watched = fit.monitor([[1.0, 1.0], [1.0, -1.0]])

    assert watched.signals == (1,)


def test_an_observation_at_the_baseline_mean_is_under_the_lower_limit():
    """The handbook's reason for a lower limit: a value that close to the
    mean in every variable at once points at how the data were recorded."""
    stream = _stream(23)
    data = stream.standard_normal((40, 3))
    data[17] = np.delete(data, 17, axis=0).mean(axis=0)

    fit = fit_t2_individuals(data, alpha=0.05)

    assert fit.lower_limit is not None
    assert fit.statistics[17] < fit.lower_limit
    assert 17 in fit.signals


# What a fit refuses.


def test_a_variable_that_is_a_combination_of_the_others_is_refused():
    data = _stream(31).standard_normal((30, 2))
    dependent = np.hstack([data, data[:, :1] - 2.0 * data[:, 1:]])

    with pytest.raises(SingularCovarianceError, match="linearly dependent"):
        fit_t2_individuals(dependent, alpha=0.05)


def test_a_variable_that_never_moves_is_refused_by_name():
    data = _stream(32).standard_normal((10, 4, 2))
    data[:, :, 1] = 7.0

    with pytest.raises(SingularCovarianceError, match="constant"):
        fit_t2_subgroups(data, alpha=0.05)


def test_variables_in_very_different_units_are_not_mistaken_for_dependent():
    data = _stream(33).standard_normal((30, 3)) * [1e-6, 1.0, 1e6]

    fit = fit_t2_individuals(data, alpha=0.05)

    assert sum(fit.statistics) == pytest.approx(29 * 3, rel=1e-9)


@pytest.mark.parametrize(
    ("shape", "said"),
    [
        ((2, 2, 3), "degrees of freedom"),
        ((1, 5, 2), "at least 2 subgroups"),
        ((6, 1, 2), "at least 2 observations"),
    ],
)
def test_a_subgroup_baseline_too_small_for_its_variables_is_refused(shape, said):
    with pytest.raises(InsufficientDataError, match=said):
        fit_t2_subgroups(_stream(34).standard_normal(shape), alpha=0.05)


def test_an_individuals_baseline_needs_two_more_observations_than_variables():
    stream = _stream(35)

    with pytest.raises(InsufficientDataError, match="at least 5 observations"):
        fit_t2_individuals(stream.standard_normal((4, 3)), alpha=0.05)
    assert fit_t2_individuals(stream.standard_normal((5, 3)), alpha=0.05).groups == 5


@pytest.mark.parametrize("alpha", [0.0, 1.0, -0.1, 1.5, "0.05", None])
def test_alpha_is_a_probability_strictly_inside_zero_and_one(alpha):
    with pytest.raises(LssError, match="alpha"):
        t2_ucl_subgroups_phase1(2, 10, 4, alpha)


@pytest.mark.parametrize(
    "rows",
    [
        [[1.0, 2.0], [3.0]],
        [[1.0, 2.0], [3.0, float("nan")]],
        [[1.0, 2.0], [3.0, float("inf")]],
        [1.0, 2.0, 3.0],
        [["a", "b"], ["c", "d"]],
    ],
)
def test_observations_that_are_not_finite_rows_of_one_length_are_refused(rows):
    with pytest.raises(LssError):
        fit_t2_individuals(rows, alpha=0.05)


def test_subgroups_of_unequal_size_are_refused():
    ragged = [[[1.0, 2.0], [2.0, 1.0]], [[1.5, 2.5], [2.5, 1.5], [0.5, 0.1]]]

    with pytest.raises(LssError, match="equal-sized"):
        fit_t2_subgroups(ragged, alpha=0.05)


def test_a_point_with_the_wrong_number_of_variables_is_refused():
    fit = fit_t2_individuals(_stream(36).standard_normal((20, 3)), alpha=0.05)

    with pytest.raises(LssError, match="2 variables and the baseline has 3"):
        fit.monitor([[1.0, 2.0]])


def test_the_univariate_chart_names_the_module_that_fits_t2():
    with pytest.raises(UnsupportedChartError, match=r"twinflow\.lss\.multivariate"):
        ControlChart(ChartSpec(chart_type="t2", data_type="continuous"))
