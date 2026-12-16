"""Behavior of the numerical core outside the certified datasets."""

from __future__ import annotations

import pytest

from twinflow.lss.core import least_squares, log_relative_error, polynomial_fit, summarize
from twinflow.lss.errors import InsufficientDataError, LssError, RankDeficientError


def test_decimal_inputs_are_read_as_written() -> None:
    """1e12 + 0.4 is not representable, and the mean still comes out exact."""
    values = [1000000000000.4, 1000000000000.6]
    assert summarize(values).mean == 1000000000000.5
    assert summarize(values).sd == pytest.approx(0.2 / 2**0.5, rel=1e-15)


def test_non_finite_and_non_numeric_inputs_are_refused() -> None:
    with pytest.raises(LssError, match="not finite"):
        summarize([1.0, float("nan")])
    with pytest.raises(LssError, match="bool"):
        summarize([True, 2.0])
    with pytest.raises(InsufficientDataError):
        summarize([])


def test_collinear_columns_are_refused_rather_than_solved() -> None:
    design = [[1.0, 2.0], [2.0, 4.0], [3.0, 6.0], [4.0, 8.0]]
    with pytest.raises(RankDeficientError):
        least_squares(design, [1.0, 2.0, 3.0, 4.1])


def test_an_exact_polynomial_is_recovered_exactly() -> None:
    xs = [float(x) for x in range(-5, 6)]
    ys = [3.0 - 2.0 * x + 0.5 * x * x for x in xs]
    fit = polynomial_fit(xs, ys, 2)
    assert fit.coefficients == (3.0, -2.0, 0.5)
    assert fit.residual_sd < 1e-30


def test_log_relative_error_counts_agreeing_digits() -> None:
    assert log_relative_error(1.0, 1.0) == 15.0
    assert log_relative_error(1.001, 1.0) == pytest.approx(3.0)
    assert log_relative_error(1e-9, 0.0) == pytest.approx(9.0)
