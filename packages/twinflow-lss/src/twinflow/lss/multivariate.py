"""Hotelling T-squared control charts for a group of correlated variables.

docs/design/lss-engine.md section 5.1 routes a multivariate metric, a
correlated sensor group on one asset, to the `t2` chart, and check VG-SPC-10
of that document holds the limits to the published formulas. The formulas are
the four of the NIST/SEMATECH e-Handbook of Statistical Methods, sections
6.5.4.3.1 to 6.5.4.3.4, read on 2026-12-24:

    fit_t2_subgroups(subgroups, alpha=...)        Phase I, k subgroups of n
    fit_t2_individuals(observations, alpha=...)   Phase I, m single observations
    T2Fit.monitor(new, alpha=...)                 Phase II, against that baseline

With `p` variables, `k` subgroups of size `n`, the grand mean `xbarbar`, and
the pooled covariance `S_p`, the average of the `k` subgroup covariances, the
plotted value of subgroup `j` is

    T2_j = n (xbar_j - xbarbar)' S_p^-1 (xbar_j - xbarbar)

and the upper control limits are, with `F(a; d1, d2)` the point of the F
distribution that has probability `a` above it,

    Phase I    (p (k - 1) (n - 1) / (k n - k - p + 1))  F(alpha; p, k n - k - p + 1)
    Phase II   (p (k + 1) (n - 1) / (k n - k - p + 1))  F(alpha; p, k n - k - p + 1)

The handbook prints the Phase I numerator as `knp - kp - np + p`, which is
`p (k - 1) (n - 1)`. It prints Phase II with `a` subgroups discarded from an
original `k`. Every `k - a` there is the count of subgroups the baseline
keeps, so the form above is the handbook's with `k` read as that count.

With `m` single observations, their mean `xbar_m`, and their sample
covariance `S_m`, the plotted value is

    Q_j = (x_j - xbar_m)' S_m^-1 (x_j - xbar_m)

and the limits are, with `B(a; s, t)` the point of the beta distribution that
has probability `a` above it,

    Phase I    LCL = ((m - 1)^2 / m)  B(1 - alpha / 2; p / 2, (m - p - 1) / 2)
               UCL = ((m - 1)^2 / m)  B(alpha / 2;     p / 2, (m - p - 1) / 2)
    Phase II   UCL = (p (m + 1) (m - 1) / (m^2 - m p))  F(alpha; p, m - p)

A subgroup chart has no lower limit. The individuals chart has one in Phase
I, and the handbook says a value under it "could signal problems in data
recording".

Three readings of the handbook that are this module's:

- The handbook writes the tail probability as the argument of `F` and of `B`.
  The module reads both as the probability above the point. Under the other
  reading of `B` the lower limit would sit above the upper one.
- The handbook does not define `S_m`. The module takes the sample covariance
  with divisor `m - 1`. The tests measure the rate at which an in-control
  observation falls outside each limit, and that rate is `alpha / 2` on each
  side under this reading.
- A subgroup covariance uses divisor `n - 1`, as the handbook prints, and
  every subgroup has the same size, as the handbook's `k` and `n` assume.

The covariance is never inverted. The rows of the baseline, each centered on
its own subgroup mean, are factored as `Q R`, so `S_p = R' R / (k (n - 1))`
and a plotted value is a sum of squares after one triangular solve. The
condition number of `R` is the square root of that of the covariance. A
baseline whose variables are linearly dependent to working precision is
refused with `SingularCovarianceError`.

Choices the design leaves open:

- The design gives the chart type `t2` and the parameter `alpha`, with no
  default and no field list. `alpha` is required here, and `T2Fit` and
  `T2Monitoring` are this module's.
- Open question 12 of the design scopes the chart to per-equipment sensor
  groups "with an optional PCA reduction and a stated maximum dimension".
  Neither is built. The dimension is bounded by the degrees of freedom each
  limit needs, and the fit says which one is short.
- A signal names the point and not the variable that moved it. The design
  asks for no decomposition.
- Deleting a point whose cause was found and removed is a second fit on the
  rows that remain.

The gate VAL-GATE-EHB-003 also holds the F quantile to the handbook's printed
table, section 1.3.6.7.3. That table is not in the tree, so the tests check
the quantile against a bisection on the F tail probability instead.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from typing import Literal

import numpy as np
from pydantic import BaseModel, ConfigDict
from scipy import stats
from scipy.linalg import solve_triangular

from twinflow.lss.errors import InsufficientDataError, LssError, SingularCovarianceError

__all__ = [
    "T2Fit",
    "T2Kind",
    "T2Monitoring",
    "fit_t2_individuals",
    "fit_t2_subgroups",
    "t2_limits_individuals_phase1",
    "t2_ucl_individuals_phase2",
    "t2_ucl_subgroups_phase1",
    "t2_ucl_subgroups_phase2",
]

T2Kind = Literal["subgroups", "individuals"]

#: One point, rows of points, and subgroups of rows: nested sequences or an array.
_Point = Sequence[float] | np.ndarray
_Rows = Sequence[Sequence[float]] | np.ndarray
_Subgroups = Sequence[Sequence[Sequence[float]]] | np.ndarray

#: A covariance needs two rows, and a chart needs two points to compare.
_MIN_GROUPS = 2
_MIN_SUBGROUP_SIZE = 2


def _alpha(alpha: float) -> float:
    if not (isinstance(alpha, (int, float)) and 0.0 < alpha < 1.0):
        raise LssError(f"alpha is a probability strictly between 0 and 1, got {alpha!r}")
    return float(alpha)


def _counts(**named: int) -> None:
    for name, value in named.items():
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise LssError(f"{name} is a count of at least 1, got {value!r}")


def _subgroup_df(variables: int, groups: int, size: int) -> int:
    """The denominator degrees of freedom both subgroup limits share."""
    _counts(variables=variables, groups=groups, subgroup_size=size)
    if groups < _MIN_GROUPS or size < _MIN_SUBGROUP_SIZE:
        raise InsufficientDataError(
            f"a subgroup chart needs at least {_MIN_GROUPS} subgroups of at least "
            f"{_MIN_SUBGROUP_SIZE} observations, got {groups} of {size}"
        )
    df = groups * size - groups - variables + 1
    if df < 1:
        raise InsufficientDataError(
            f"{groups} subgroups of {size} leave {groups * (size - 1)} degrees of freedom for "
            f"the covariance, and {variables} variables need at least {variables}"
        )
    return df


def t2_ucl_subgroups_phase1(variables: int, groups: int, subgroup_size: int, alpha: float) -> float:
    """The limit each baseline subgroup is tested against, e-Handbook 6.5.4.3.1."""
    level = _alpha(alpha)
    df = _subgroup_df(variables, groups, subgroup_size)
    scale = variables * (groups - 1) * (subgroup_size - 1) / df
    return float(scale * stats.f.isf(level, variables, df))


def t2_ucl_subgroups_phase2(variables: int, groups: int, subgroup_size: int, alpha: float) -> float:
    """The limit a later subgroup is tested against, e-Handbook 6.5.4.3.2.

    `groups` is the count of subgroups the baseline keeps: the handbook's
    `k - a`.
    """
    level = _alpha(alpha)
    df = _subgroup_df(variables, groups, subgroup_size)
    scale = variables * (groups + 1) * (subgroup_size - 1) / df
    return float(scale * stats.f.isf(level, variables, df))


def t2_limits_individuals_phase1(
    variables: int, observations: int, alpha: float
) -> tuple[float, float]:
    """The lower and upper limits of a baseline observation, e-Handbook 6.5.4.3.3."""
    level = _alpha(alpha)
    _counts(variables=variables, observations=observations)
    if observations - variables - 1 < 1:
        raise InsufficientDataError(
            f"{variables} variables need at least {variables + 2} observations for the Phase I "
            f"limits, got {observations}"
        )
    first, second = variables / 2.0, (observations - variables - 1) / 2.0
    scale = (observations - 1) ** 2 / observations
    lower = scale * stats.beta.ppf(level / 2.0, first, second)
    upper = scale * stats.beta.isf(level / 2.0, first, second)
    return float(lower), float(upper)


def t2_ucl_individuals_phase2(variables: int, observations: int, alpha: float) -> float:
    """The limit a later observation is tested against, e-Handbook 6.5.4.3.4."""
    level = _alpha(alpha)
    _counts(variables=variables, observations=observations)
    if observations - variables < 1:
        raise InsufficientDataError(
            f"{variables} variables need more than {variables} observations for the Phase II "
            f"limit, got {observations}"
        )
    scale = (
        variables
        * (observations + 1)
        * (observations - 1)
        / (observations**2 - observations * variables)
    )
    return float(scale * stats.f.isf(level, variables, observations - variables))


class T2Monitoring(BaseModel):
    """Later points tested against a baseline: Phase II."""

    model_config = ConfigDict(frozen=True)

    alpha: float
    #: One plotted value for each point, in the order given.
    statistics: tuple[float, ...]
    upper_limit: float
    #: The positions of the points above the limit.
    signals: tuple[int, ...]


class T2Fit(BaseModel):
    """A baseline and its own points tested against it: Phase I.

    `groups` is the count of subgroups, or of single observations for an
    `individuals` fit, where `subgroup_size` is 1. `factor` is the upper
    triangular `R` with `covariance = R' R / df_covariance`, in the scaled
    coordinates `scale` gives, one power of two for each variable.
    """

    model_config = ConfigDict(frozen=True)

    kind: T2Kind
    variables: int
    groups: int
    subgroup_size: int
    alpha: float
    mean: tuple[float, ...]
    covariance: tuple[tuple[float, ...], ...]
    df_covariance: int
    scale: tuple[float, ...]
    factor: tuple[tuple[float, ...], ...]
    #: One plotted value for each baseline point, in the order given.
    statistics: tuple[float, ...]
    lower_limit: float | None
    upper_limit: float
    #: The positions of the baseline points outside the limits.
    signals: tuple[int, ...]

    def statistic(self, point: _Point) -> float:
        """The plotted value of one point: a subgroup mean, or one observation."""
        return float(self._statistics(_matrix([point], self.variables, "a point"))[0])

    def monitor(self, new: _Rows, *, alpha: float | None = None) -> T2Monitoring:
        """Test later points against this baseline.

        For a `subgroups` fit each row of `new` is the mean of one later
        subgroup of the baseline's size. For an `individuals` fit each row is
        one later observation. `alpha` defaults to the baseline's.
        """
        level = self.alpha if alpha is None else _alpha(alpha)
        points = _matrix(new, self.variables, "the points to monitor")
        if self.kind == "subgroups":
            limit = t2_ucl_subgroups_phase2(self.variables, self.groups, self.subgroup_size, level)
        else:
            limit = t2_ucl_individuals_phase2(self.variables, self.groups, level)
        values = self._statistics(points)
        return T2Monitoring(
            alpha=level,
            statistics=tuple(float(value) for value in values),
            upper_limit=limit,
            signals=tuple(int(i) for i in np.flatnonzero(values > limit)),
        )

    def _statistics(self, points: np.ndarray) -> np.ndarray:
        scale = np.array(self.scale)
        deviations = (points - np.array(self.mean)) / scale
        return _sums_of_squares(
            np.array(self.factor), deviations, self.subgroup_size * self.df_covariance
        )


def _matrix(rows: object, variables: int | None, what: str) -> np.ndarray:
    try:
        matrix = np.asarray(rows, dtype=float)
    except (TypeError, ValueError) as error:
        raise LssError(f"{what} must be rows of numbers of one length") from error
    if matrix.ndim != 2 or matrix.shape[1] < 1:
        raise LssError(f"{what} must be rows of numbers of one length, one row for each point")
    if variables is not None and matrix.shape[1] != variables:
        raise LssError(f"{what} carry {matrix.shape[1]} variables and the baseline has {variables}")
    if not np.all(np.isfinite(matrix)):
        raise LssError(f"{what} hold a value that is not a finite number")
    return matrix


def _factor(centered: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """`R` of the centered rows in scaled coordinates, and the scale of each variable.

    The scales are powers of two, so dividing by one is exact and the rank
    test does not depend on the units a variable is recorded in.
    """
    peaks = np.max(np.abs(centered), axis=0)
    if np.any(peaks == 0):
        raise SingularCovarianceError(
            "a variable is constant across the baseline, so the covariance has no inverse; "
            "drop that variable"
        )
    scale = np.array([2.0 ** math.ceil(math.log2(peak)) for peak in peaks])
    r = np.linalg.qr(centered / scale, mode="r")
    diagonal = np.abs(np.diag(r))
    variables = centered.shape[1]
    if diagonal.min() <= diagonal.max() * variables * np.finfo(float).eps:
        raise SingularCovarianceError(
            "the variables are linearly dependent across the baseline to working precision, so "
            "the covariance has no inverse; drop or combine the dependent variables"
        )
    return r, scale


def _sums_of_squares(r: np.ndarray, deviations: np.ndarray, multiplier: float) -> np.ndarray:
    """`multiplier * d' (R' R)^-1 d` for each row `d`: one triangular solve, then squares."""
    solved = solve_triangular(r, deviations.T, trans="T")
    return multiplier * np.sum(solved * solved, axis=0)


def _fit(
    kind: T2Kind,
    points: np.ndarray,
    centered: np.ndarray,
    size: int,
    df: int,
    alpha: float,
    limits: tuple[float | None, float],
) -> T2Fit:
    r, scale = _factor(centered)
    mean = points.mean(axis=0)
    values = _sums_of_squares(r, (points - mean) / scale, size * df)
    lower, upper = limits
    outside = values > upper
    if lower is not None:
        outside |= values < lower
    covariance = (centered.T @ centered) / df
    return T2Fit(
        kind=kind,
        variables=points.shape[1],
        groups=points.shape[0],
        subgroup_size=size,
        alpha=alpha,
        mean=tuple(float(value) for value in mean),
        covariance=tuple(tuple(float(value) for value in row) for row in covariance),
        df_covariance=df,
        scale=tuple(float(value) for value in scale),
        factor=tuple(tuple(float(value) for value in row) for row in r),
        statistics=tuple(float(value) for value in values),
        lower_limit=lower,
        upper_limit=upper,
        signals=tuple(int(i) for i in np.flatnonzero(outside)),
    )


def fit_t2_subgroups(subgroups: _Subgroups, *, alpha: float) -> T2Fit:
    """Fit a baseline on subgroups and test each one against it: Phase I.

    `subgroups[l][r][i]` is variable `i` of observation `r` in subgroup `l`.
    Every subgroup holds the same number of observations.
    """
    level = _alpha(alpha)
    try:
        data = np.asarray(subgroups, dtype=float)
    except (TypeError, ValueError) as error:
        raise LssError(
            "subgroups must be equal-sized groups of rows of numbers of one length"
        ) from error
    if data.ndim != 3 or data.shape[2] < 1:
        raise LssError(
            "subgroups must be equal-sized groups of rows of numbers of one length: "
            "subgroups, then observations, then variables"
        )
    if not np.all(np.isfinite(data)):
        raise LssError("the subgroups hold a value that is not a finite number")
    groups, size, variables = data.shape
    limit = t2_ucl_subgroups_phase1(variables, groups, size, level)
    means = data.mean(axis=1)
    centered = (data - means[:, None, :]).reshape(groups * size, variables)
    return _fit("subgroups", means, centered, size, groups * (size - 1), level, (None, limit))


def fit_t2_individuals(observations: _Rows, *, alpha: float) -> T2Fit:
    """Fit a baseline on single observations and test each one against it: Phase I.

    `observations[j][i]` is variable `i` of observation `j`.
    """
    level = _alpha(alpha)
    points = _matrix(observations, None, "the observations")
    count, variables = points.shape
    limits = t2_limits_individuals_phase1(variables, count, level)
    centered = points - points.mean(axis=0)
    return _fit("individuals", points, centered, 1, count - 1, level, limits)
