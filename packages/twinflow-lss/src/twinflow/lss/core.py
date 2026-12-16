"""The numerical core every statistic in this package stands on.

Gates VAL-GATE-NIST-001 and VAL-GATE-NIST-003 check this module against the
certified values of the NIST Statistical Reference Datasets. Two decisions make
those gates pass at 13 or more digits rather than the 4 to 8 a textbook formula
reaches on the hard sets:

1. Inputs are read as the decimals they print as, and every sum is exact. See
   ``twinflow.lss._exact`` for why a binary float cannot carry the hard sets.
2. Least squares never forms the cross-product matrix. The estimate comes from a
   Householder QR factorization of the column-scaled design, then iterative
   refinement by the corrected semi-normal equations of Bjorck (1987): the
   gradient ``X^T (y - X b)`` is computed exactly, and each correction is solved
   through the triangular factor of that same QR. At the least squares solution
   the exact gradient is zero, so the refinement converges to the solution
   itself rather than to the solution of a rounded problem.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from fractions import Fraction
from math import comb

import numpy as np
from pydantic import BaseModel, ConfigDict
from scipy.linalg import solve_triangular

from twinflow.lss._exact import (
    as_fraction,
    power_of_ten,
    scaled_integers,
    sqrt_fraction,
)
from twinflow.lss.errors import InsufficientDataError, LssError, RankDeficientError

__all__ = [
    "LeastSquaresFit",
    "Summary",
    "least_squares",
    "log_relative_error",
    "polynomial_fit",
    "summarize",
]

#: The refinement stops once a correction is below this fraction of the
#: coefficient it corrects, which is beyond what a double can resolve.
_REFINEMENT_TOLERANCE = 2.0**-60
_MAX_REFINEMENT_STEPS = 40


class Summary(BaseModel):
    """Univariate summary statistics, each rounded once from an exact value."""

    model_config = ConfigDict(frozen=True)

    n: int
    mean: float
    variance: float | None
    sd: float | None
    lag1_autocorrelation: float | None


def summarize(values: Sequence[float]) -> Summary:
    """Mean, sample standard deviation (n - 1), and lag-1 autocorrelation.

    The autocorrelation is the StRD definition,
    ``sum((x_i - xbar)(x_{i+1} - xbar)) / sum((x_i - xbar)^2)``.
    Variance and standard deviation are None for a single value, and the
    autocorrelation is None when every value is equal.
    """
    integers, exponent = scaled_integers(values)
    n = len(integers)
    if n == 0:
        raise InsufficientDataError("summarize needs at least one value")
    total = sum(integers)
    scale = power_of_ten(exponent)
    mean = Fraction(total, n) * scale
    if n == 1:
        return Summary(n=1, mean=float(mean), variance=None, sd=None, lag1_autocorrelation=None)
    # n * x_i - sum(x), an exact integer multiple of the deviation from the mean.
    deviations = [n * value - total for value in integers]
    sum_squares = sum(d * d for d in deviations)
    variance = Fraction(sum_squares, n * n * (n - 1)) * scale * scale
    lag1 = None
    if sum_squares:
        cross = sum(deviations[i] * deviations[i + 1] for i in range(n - 1))
        lag1 = float(Fraction(cross, sum_squares))
    return Summary(
        n=n,
        mean=float(mean),
        variance=float(variance),
        sd=sqrt_fraction(variance),
        lag1_autocorrelation=lag1,
    )


class LeastSquaresFit(BaseModel):
    """A linear least squares fit and the solver that produced it."""

    model_config = ConfigDict(frozen=True)

    coefficients: tuple[float, ...]
    standard_errors: tuple[float, ...]
    residual_sd: float
    residual_sum_squares: float
    r_squared: float | None
    n: int
    df_residual: int
    refinement_steps: int
    solver: str = "householder_qr_with_csne_refinement"


def _solve(
    design: list[list[Fraction]], response: list[Fraction]
) -> tuple[list[Fraction], list[Fraction], np.ndarray, np.ndarray, int]:
    n = len(response)
    p = len(design[0])
    floats = np.array([[float(entry) for entry in row] for row in design])
    peaks = np.max(np.abs(floats), axis=0)
    if np.any(peaks == 0):
        raise RankDeficientError("a design column is identically zero")
    # Powers of two, so dividing by a scale is exact in both float and Fraction.
    scale = np.array([2.0 ** math.ceil(math.log2(peak)) for peak in peaks])
    exact_scale = [Fraction(value) for value in scale]
    q, r = np.linalg.qr(floats / scale)
    diagonal = np.abs(np.diag(r))
    if diagonal.min() <= diagonal.max() * p * np.finfo(float).eps:
        raise RankDeficientError(
            "the design columns are linearly dependent to working precision; drop or "
            "combine the collinear columns"
        )
    start = solve_triangular(r, q.T @ np.array([float(v) for v in response]))
    coefficients = [Fraction(float(start[j])) / exact_scale[j] for j in range(p)]
    scaled_design = [[row[j] / exact_scale[j] for j in range(p)] for row in design]
    steps = 0
    while steps < _MAX_REFINEMENT_STEPS:
        steps += 1
        residuals = [
            response[i] - sum(design[i][j] * coefficients[j] for j in range(p)) for i in range(n)
        ]
        gradient = np.array(
            [float(sum(scaled_design[i][j] * residuals[i] for i in range(n))) for j in range(p)]
        )
        correction = solve_triangular(r, solve_triangular(r, gradient, trans="T"))
        deltas = [Fraction(float(correction[j])) / exact_scale[j] for j in range(p)]
        coefficients = [coefficients[j] + deltas[j] for j in range(p)]
        if all(
            abs(float(deltas[j])) <= abs(float(coefficients[j])) * _REFINEMENT_TOLERANCE
            for j in range(p)
        ):
            break
    residuals = [
        response[i] - sum(design[i][j] * coefficients[j] for j in range(p)) for i in range(n)
    ]
    return coefficients, residuals, r, scale, steps


def _fit(
    coefficients: list[Fraction],
    residuals: list[Fraction],
    response: list[Fraction],
    r: np.ndarray,
    scale: np.ndarray,
    steps: int,
    *,
    intercept: bool,
) -> LeastSquaresFit:
    n = len(response)
    p = len(coefficients)
    df = n - p
    rss = sum((value * value for value in residuals), Fraction(0))
    residual_sd = sqrt_fraction(rss / df) if df > 0 else 0.0
    if intercept:
        mean = sum(response) / n
        tss = sum((value - mean) ** 2 for value in response)
    else:
        tss = sum(value * value for value in response)
    r_squared = float(1 - rss / tss) if tss else None
    # Standard errors from the triangular factor: cov = s^2 (R^T R)^-1 in the
    # scaled coordinates. These are float accurate, not certified, and the
    # gate does not claim them.
    r_inverse = solve_triangular(r, np.eye(p))
    diagonal = np.sum(r_inverse * r_inverse, axis=1)
    errors = tuple(float(residual_sd * math.sqrt(diagonal[j]) / scale[j]) for j in range(p))
    return LeastSquaresFit(
        coefficients=tuple(float(value) for value in coefficients),
        standard_errors=errors,
        residual_sd=residual_sd,
        residual_sum_squares=float(rss),
        r_squared=r_squared,
        n=n,
        df_residual=df,
        refinement_steps=steps,
    )


def least_squares(
    design: Sequence[Sequence[float]], response: Sequence[float], *, intercept: bool = True
) -> LeastSquaresFit:
    """Fit ``response ~ design`` by least squares.

    ``design`` is the full matrix, one row per observation. When ``intercept``
    is true a column of ones is prepended, so the first coefficient is the
    intercept. Raises ``RankDeficientError`` rather than returning an arbitrary
    solution when the columns are collinear.
    """
    rows = [[as_fraction(value) for value in row] for row in design]
    y = [as_fraction(value) for value in response]
    if len(rows) != len(y):
        raise LssError(f"design has {len(rows)} rows but response has {len(y)} values")
    if intercept:
        rows = [[Fraction(1), *row] for row in rows]
    if not rows or not rows[0]:
        raise InsufficientDataError("least squares needs at least one row and one column")
    if len({len(row) for row in rows}) != 1:
        raise LssError("every design row must have the same number of columns")
    if len(rows) < len(rows[0]):
        raise InsufficientDataError(
            f"{len(rows)} observations cannot identify {len(rows[0])} coefficients"
        )
    coefficients, residuals, r, scale, steps = _solve(rows, y)
    return _fit(coefficients, residuals, y, r, scale, steps, intercept=intercept)


def polynomial_fit(
    x: Sequence[float], y: Sequence[float], degree: int, *, intercept: bool = True
) -> LeastSquaresFit:
    """Fit ``y = b0 + b1 x + ... + b_degree x^degree`` by least squares.

    The solve runs in the shifted and scaled variable ``t = (x - c) / h``, where
    the power basis is far better conditioned, and the coefficients are mapped
    back to powers of ``x`` exactly by binomial expansion. The fitted polynomial
    is the same function in either basis, so the mapped coefficients are the
    least squares coefficients in ``x``. Without an intercept the model is
    ``y = b1 x + ... + b_degree x^degree`` and no shift is applied, because a
    shift would reintroduce the constant term the model excludes.

    The returned standard errors are in the basis the solve used, so for a
    polynomial with an intercept they describe the ``t`` basis, not ``x``.
    """
    if degree < 1:
        raise LssError(f"degree must be at least 1, got {degree}")
    xs = [as_fraction(value) for value in x]
    ys = [as_fraction(value) for value in y]
    if len(xs) != len(ys):
        raise LssError(f"x has {len(xs)} values but y has {len(ys)}")
    terms = degree + 1 if intercept else degree
    if len(xs) < terms:
        raise InsufficientDataError(f"{len(xs)} points cannot identify {terms} coefficients")
    if not intercept:
        design = [[value**k for k in range(1, degree + 1)] for value in xs]
        coefficients, residuals, r, scale, steps = _solve(design, ys)
        return _fit(coefficients, residuals, ys, r, scale, steps, intercept=False)
    low, high = min(xs), max(xs)
    center = Fraction(float((low + high) / 2))
    half_range = float((high - low) / 2) or 1.0
    width = Fraction(2.0 ** math.ceil(math.log2(half_range)))
    ts = [(value - center) / width for value in xs]
    design = [[t**k for k in range(degree + 1)] for t in ts]
    shifted, residuals, r, scale, steps = _solve(design, ys)
    coefficients = [Fraction(0)] * (degree + 1)
    for k, a_k in enumerate(shifted):
        for j in range(k + 1):
            coefficients[j] += a_k * comb(k, j) * (-center) ** (k - j) / width**k
    fit = _fit(shifted, residuals, ys, r, scale, steps, intercept=True)
    return fit.model_copy(update={"coefficients": tuple(float(c) for c in coefficients)})


def log_relative_error(computed: float, certified: float, *, cap: float = 15.0) -> float:
    """McCullough's log relative error, the number of agreeing significant digits.

    ``LRE = -log10(|computed - certified| / |certified|)``, capped at ``cap``.
    When the certified value is zero the log absolute error is used instead, as
    McCullough (1998) prescribes.
    """
    if computed == certified:
        return cap
    if certified == 0:
        return min(cap, -math.log10(abs(computed)))
    return min(cap, -math.log10(abs(computed - certified) / abs(certified)))
