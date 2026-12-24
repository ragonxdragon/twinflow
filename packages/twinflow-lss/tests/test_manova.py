"""The multivariate comparison of several groups: check VG-HYP-25 and what surrounds it.

docs/design/lss-engine.md section 5.18 names `compare_many_multivariate`, and
check VG-HYP-25 holds it to an identity: for two groups, Wilks' lambda is an
exact function of Hotelling's two-sample T-squared,

    lambda = 1 / (1 + T2 / (n - 2))

The derivation. Take two groups of `n1` and `n2` rows, `n = n1 + n2`, with
mean vectors that differ by `d`, and the pooled covariance `S`, the within
sums of squares and cross products `E` divided by `n - 2`. The two-sample
statistic is `T2 = (n1 n2 / n) d' S^-1 d`. The between matrix of two groups
has rank one: `H = (n1 n2 / n) d d'`. For any invertible `E` and vector `u`,
`det(E + u u') = det(E) (1 + u' E^-1 u)`. With `u = sqrt(n1 n2 / n) d` that
gives

    det(E + H) = det(E) (1 + (n1 n2 / n) d' E^-1 d) = det(E) (1 + T2 / (n - 2))

and lambda is `det(E) / det(E + H)`.

The test evaluates `T2` in exact rational arithmetic on a grid of thousandths,
so the reference shares no floating point step with the function. The design
records in OQ-19 that no published worked example for three or more groups has
been retrieved. The tests cover that case three other ways: one variable
reduces lambda to the one-way analysis of variance, a change of axes leaves
lambda where it was, and seeded samples with no difference are rejected at the
rate `alpha`.
"""

from __future__ import annotations

import math
from fractions import Fraction

import numpy as np
import pytest
from scipy import stats

from twinflow.lss import compare_many_multivariate
from twinflow.lss.errors import InsufficientDataError, LssError, SingularCovarianceError
from twinflow.lss.hypothesis import TestResult as Outcome
from twinflow.lss.hypothesis import one_way_anova
from twinflow.rng import StreamRegistry

STREAM = "lss.testing.manova"

#: VG-HYP-25: the two-group identity holds to this relative tolerance.
IDENTITY_TOLERANCE = 1e-12


def _stream(seed: int) -> np.random.Generator:
    registry = StreamRegistry(base_seed=seed)
    registry.register(STREAM)
    return registry.get(STREAM)


def _f_of(result: Outcome) -> float:
    """The F the result's lambda and degrees of freedom give, as the docstring writes it."""
    df1, df2 = result.df
    assert result.effect_size is not None
    root = 1.0 - result.effect_size.value
    return (1.0 - root) / root * df2 / df1


# VG-HYP-25: two groups against Hotelling's T-squared, in exact arithmetic.


def _grid(stream: np.random.Generator, rows: int, shift: tuple[float, ...]) -> list[list[Fraction]]:
    """Rows of correlated variables on a grid of thousandths."""
    out = []
    for _ in range(rows):
        base = float(stream.normal(20.0, 1.5))
        row = [base + shift[0]]
        row.append(0.7 * base + float(stream.normal(0.0, 0.4)) + shift[1])
        row.append(base - row[1] + float(stream.normal(0.0, 0.3)) + shift[2])
        out.append([Fraction(str(round(value, 3))) for value in row])
    return out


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


def _exact_t_squared(first: list[list[Fraction]], second: list[list[Fraction]]) -> Fraction:
    """Hotelling's two-sample `T2 = (n1 n2 / n) d' S^-1 d` with the pooled `S`."""
    n1, n2, size = len(first), len(second), len(first[0])
    means = [
        [sum((row[i] for row in group), Fraction(0)) / len(group) for i in range(size)]
        for group in (first, second)
    ]
    pooled = [
        [
            sum(
                (
                    (row[i] - mean[i]) * (row[j] - mean[j])
                    for group, mean in zip((first, second), means, strict=True)
                    for row in group
                ),
                Fraction(0),
            )
            / (n1 + n2 - 2)
            for j in range(size)
        ]
        for i in range(size)
    ]
    difference = [means[0][i] - means[1][i] for i in range(size)]
    return Fraction(n1 * n2, n1 + n2) * _exact_inverse_form(pooled, difference)


@pytest.mark.parametrize(
    ("seed", "n1", "n2", "shift"),
    [
        (1, 9, 9, (0.0, 0.0, 0.0)),
        (2, 12, 7, (0.6, -0.2, 0.1)),
        (3, 30, 25, (0.1, 0.1, -0.1)),
        (4, 6, 14, (3.0, -2.0, 1.0)),
    ],
)
def test_two_groups_give_the_lambda_hotelling_t_squared_gives(seed, n1, n2, shift):
    """VG-HYP-25: lambda = 1 / (1 + T2 / (n - 2)) to a relative tolerance of 1e-12."""
    stream = _stream(seed)
    first, second = _grid(stream, n1, (0.0, 0.0, 0.0)), _grid(stream, n2, shift)
    n = n1 + n2
    t_squared = _exact_t_squared(first, second)
    expected = float(1 / (1 + t_squared / (n - 2)))

    result = compare_many_multivariate(
        [[[float(v) for v in row] for row in group] for group in (first, second)]
    )

    assert abs(result.statistic - expected) / expected < IDENTITY_TOLERANCE
    assert result.df == (3.0, float(n - 3 - 1))
    exact_f = float(t_squared) * (n - 3 - 1) / (3 * (n - 2))
    assert _f_of(result) == pytest.approx(exact_f, rel=1e-10)
    assert result.p_value == pytest.approx(float(stats.f.sf(exact_f, 3, n - 4)), rel=1e-9)


# One variable is the one-way analysis of variance.


@pytest.mark.parametrize("sizes", [(7, 9), (6, 8, 7), (5, 9, 6, 8, 7)])
def test_one_variable_gives_the_one_way_analysis_of_variance(sizes):
    stream = _stream(11)
    groups = [stream.normal(10.0 + 0.5 * i, 2.0, size=n).round(3) for i, n in enumerate(sizes)]
    table = one_way_anova([group.tolist() for group in groups])

    result = compare_many_multivariate([group.reshape(-1, 1) for group in groups])

    assert result.statistic == pytest.approx(1.0 - table.r_squared, rel=1e-12)
    assert result.df == (float(table.df_between), float(table.df_within))
    assert _f_of(result) == pytest.approx(table.f, rel=1e-10)
    assert result.p_value == pytest.approx(table.p_value, rel=1e-9)


# What does not change lambda.


@pytest.mark.parametrize(("variables", "groups"), [(2, 3), (3, 4), (4, 3)])
def test_a_change_of_units_or_of_axes_leaves_lambda_where_it_was(variables, groups):
    stream = _stream(21)
    data = [stream.standard_normal((12, variables)) + 0.3 * g for g in range(groups)]
    mixing = stream.standard_normal((variables, variables)) + 3.0 * np.eye(variables)
    units = np.diag(10.0 ** stream.integers(-4, 5, size=variables).astype(float))
    transform = units @ mixing
    offset = units @ stream.normal(0.0, 50.0, size=variables)

    plain = compare_many_multivariate(data)
    moved = compare_many_multivariate([rows @ transform.T + offset for rows in data])

    assert moved.statistic == pytest.approx(plain.statistic, rel=1e-9)
    assert moved.p_value == pytest.approx(plain.p_value, rel=1e-7)


def test_the_order_of_the_groups_does_not_matter():
    stream = _stream(22)
    data = [stream.standard_normal((10, 3)) + g for g in range(3)]

    forward, backward = compare_many_multivariate(data), compare_many_multivariate(data[::-1])

    assert backward.statistic == pytest.approx(forward.statistic, rel=1e-12)


def test_groups_with_one_mean_vector_give_a_lambda_of_one():
    """Each group is the same rows in another order, so nothing lies between them."""
    rows = _stream(23).standard_normal((9, 2))

    result = compare_many_multivariate([rows, rows[::-1], np.roll(rows, 3, axis=0)])

    assert result.statistic == pytest.approx(1.0, abs=1e-12)
    assert result.p_value == pytest.approx(1.0, abs=1e-9)
    assert result.decision == "fail_to_reject"


# The F approximation, measured on samples with no difference.

#
# One call of the public function costs a few milliseconds, most of it in the
# assumption checks. The 20,000 samples of each shape run through
# `_vector_p_values`, the same algebra on arrays with determinants in place of
# QR factors, and the first test below holds that form to the public function.

TRIALS = 20_000
SHAPES = [
    (2, 4, 8),  # two variables: the F distribution is exact
    (3, 3, 8),  # three groups: exact
    (3, 5, 6),  # neither: the approximation
]


def _vector_p_values(samples: np.ndarray) -> np.ndarray:
    """The p-value of each sample. `samples[s, g, r, j]`: sample, group, row, variable."""
    _, groups, rows, variables = samples.shape
    within = samples - samples.mean(axis=2, keepdims=True)
    total = samples - samples.mean(axis=(1, 2), keepdims=True)
    e = np.einsum("sgri,sgrj->sij", within, within)
    t = np.einsum("sgri,sgrj->sij", total, total)
    wilks = np.linalg.det(e) / np.linalg.det(t)
    h, error_df = groups - 1, groups * (rows - 1)
    spread = variables**2 + h**2 - 5
    order = math.sqrt((variables**2 * h**2 - 4) / spread) if spread > 0 else 1.0
    df1 = variables * h
    df2 = (error_df + h - (variables + h + 1) / 2.0) * order - (variables * h - 2) / 2.0
    root = wilks ** (1.0 / order)
    return stats.f.sf((1.0 - root) / root * df2 / df1, df1, df2)


def _null_samples(variables: int, groups: int, rows: int) -> np.ndarray:
    stream = _stream(31 + variables * 10 + groups)
    return stream.standard_normal((TRIALS, groups, rows, variables))


@pytest.mark.parametrize(("variables", "groups", "rows"), SHAPES)
def test_the_vector_form_is_the_public_function(variables, groups, rows):
    samples = _null_samples(variables, groups, rows)[:100]

    public = [compare_many_multivariate(list(sample)).p_value for sample in samples]

    assert _vector_p_values(samples) == pytest.approx(public, rel=1e-9)


@pytest.mark.parametrize(("variables", "groups", "rows"), SHAPES)
def test_samples_with_no_difference_are_rejected_at_the_rate_alpha(variables, groups, rows):
    p_values = _vector_p_values(_null_samples(variables, groups, rows))

    for alpha in (0.01, 0.05, 0.10):
        rate = float(np.mean(p_values < alpha))
        assert abs(rate - alpha) < 4.0 * math.sqrt(alpha * (1.0 - alpha) / TRIALS)


# The result a caller reads.


def test_a_shifted_group_is_rejected_and_the_sentence_carries_the_figures():
    stream = _stream(41)
    data = [stream.standard_normal((20, 3)) for _ in range(3)]
    data[2] = data[2] + [1.5, 0.0, -1.5]

    result = compare_many_multivariate(data)

    assert result.test == "manova_wilks"
    assert result.selection_rule == "R-MANOVA"
    assert result.family == "parametric"
    assert result.decision == "reject"
    assert 0.0 < result.statistic < 1.0
    assert result.effect_size is not None
    assert result.effect_size.name == "wilks_eta_squared"
    assert 0.0 < result.effect_size.value < 1.0
    assert result.verdict_sentence.startswith("manova_wilks: the group mean vectors differ")
    assert f"Wilks' lambda {result.statistic:.4g}" in result.verdict_sentence
    assert f"F({result.df[0]:g}, {result.df[1]:g}) = {_f_of(result):.4g}" in (
        result.verdict_sentence
    )
    assert Outcome.model_validate_json(result.model_dump_json()) == result


def test_a_difference_no_single_variable_shows_is_found_by_the_pair():
    """Two variables that rise together, and a group moved across that line.

    Each variable alone overlaps between the groups. Together they do not.
    """
    stream = _stream(42)
    common = stream.standard_normal((2, 25, 1))
    data = [np.hstack([c, c]) + 0.1 * stream.standard_normal((25, 2)) for c in common]
    data[1] = data[1] + [0.15, -0.15]

    alone = [one_way_anova([group[:, j].tolist() for group in data]).p_value for j in range(2)]
    together = compare_many_multivariate(data)

    assert min(alone) > 0.05
    assert together.p_value < 0.001


# The assumption trace.


def test_the_trace_checks_every_variable_of_every_group():
    stream = _stream(51)
    data = [stream.standard_normal((15, 3)) for _ in range(4)]

    report = compare_many_multivariate(data).why_selected

    assert report is not None
    assert report.paired is False
    assert report.n_per_group == report.n_effective == (15, 15, 15, 15)
    assert len(report.independence) == 4
    assert len(report.normality) == 4 * 3
    assert report.equal_variance is not None
    assert report.decision_trace[0].startswith("pairing: independent")
    assert sum(line.startswith("normality[") for line in report.decision_trace) == 12
    assert "covariances are not compared" in report.decision_trace[-2]


def test_a_skewed_variable_fails_normality_and_the_sentence_says_a_check_failed():
    stream = _stream(52)
    data = [stream.standard_normal((40, 2)) for _ in range(2)]
    for rows in data:
        rows[:, 1] = np.exp(2.0 * rows[:, 1])

    result = compare_many_multivariate(data)

    assert result.why_selected is not None
    verdicts = [check.verdict for check in result.why_selected.normality]
    assert verdicts[1] == verdicts[3] == "reject"
    assert result.verdict_sentence.endswith(
        "An assumption check failed, and no other test is offered here."
    )


def test_the_variance_check_reports_the_variable_whose_spread_differs_most():
    stream = _stream(53)
    data = [stream.standard_normal((40, 3)) for _ in range(2)]
    data[1][:, 2] *= 6.0

    report = compare_many_multivariate(data).why_selected

    assert report is not None and report.equal_variance is not None
    assert report.equal_variance.verdict == "unequal"
    assert "on variable 2, unequal" in report.decision_trace[-2]


def test_an_outlier_on_any_variable_is_reported_by_its_row_and_kept():
    stream = _stream(54)
    data = [stream.standard_normal((20, 2)) for _ in range(2)]
    data[0][4, 1] = 40.0
    data[1][11, 0] = -40.0

    report = compare_many_multivariate(data).why_selected

    assert report is not None
    assert 4 in report.outliers[0]
    assert 11 in report.outliers[1]
    assert report.n_effective == (20, 20)


def test_one_serially_correlated_variable_batches_every_variable_of_its_group():
    """A group of 120 rows whose first variable drifts and whose second does not."""
    stream = _stream(70)
    steady = stream.standard_normal((120, 2))
    drifting = stream.standard_normal((120, 2))
    for i in range(1, 120):
        drifting[i, 0] += 0.8 * drifting[i - 1, 0]

    report = compare_many_multivariate([steady, drifting]).why_selected

    assert report is not None
    assert report.independence[0].verdict == "independent"
    assert report.independence[1].verdict == "correlated"
    assert report.independence[1].batched is True
    assert abs(float(np.corrcoef(drifting[:-1, 1], drifting[1:, 1])[0, 1])) < 0.1
    assert report.n_per_group == (120, 120)
    assert report.n_effective == (120, 30)
    assert "on variable 0, correlated, rows batched into 30 means" in report.decision_trace[2]


def test_a_correlated_group_too_short_to_batch_is_named_in_the_sentence():
    """Twenty rows that climb steadily: correlated, and too few for 30 batches of two."""
    stream = _stream(56)
    climbing = np.cumsum(stream.standard_normal((20, 2)), axis=0)
    steady = stream.standard_normal((20, 2))

    result = compare_many_multivariate([climbing, steady])

    assert result.why_selected is not None
    first = result.why_selected.independence[0]
    assert (first.verdict, first.batched) == ("correlated", False)
    assert result.why_selected.n_effective == (20, 20)
    assert result.verdict_sentence.endswith(
        "An assumption check failed, and no other test is offered here."
    )


# What the comparison refuses.


def test_one_group_is_no_comparison():
    with pytest.raises(InsufficientDataError, match="at least two groups"):
        compare_many_multivariate([_stream(61).standard_normal((10, 2))])


def test_groups_with_different_variables_are_refused():
    stream = _stream(62)

    with pytest.raises(LssError, match="same variables"):
        compare_many_multivariate(
            [stream.standard_normal((10, 2)), stream.standard_normal((10, 3))]
        )


@pytest.mark.parametrize(
    "groups",
    [
        [[[1.0, 2.0], [2.0, float("nan")], [3.0, 1.0]], [[1.0, 2.0], [2.0, 3.0], [3.0, 1.0]]],
        [[[1.0, 2.0], [2.0]], [[1.0, 2.0], [2.0, 3.0]]],
        [[1.0, 2.0, 3.0], [2.0, 3.0, 4.0]],
        "ab",
    ],
)
def test_groups_that_are_not_finite_rows_of_one_length_are_refused(groups):
    with pytest.raises(LssError):
        compare_many_multivariate(groups)


def test_groups_too_small_for_their_variables_are_refused():
    stream = _stream(63)

    with pytest.raises(InsufficientDataError, match="at least 3 rows"):
        compare_many_multivariate([stream.standard_normal((2, 2)), stream.standard_normal((9, 2))])


def test_a_variable_that_is_a_combination_of_the_others_is_refused():
    stream = _stream(64)
    data = []
    for _ in range(3):
        rows = stream.standard_normal((12, 2))
        data.append(np.hstack([rows, rows[:, :1] + rows[:, 1:]]))

    with pytest.raises(SingularCovarianceError, match="linearly dependent"):
        compare_many_multivariate(data)
