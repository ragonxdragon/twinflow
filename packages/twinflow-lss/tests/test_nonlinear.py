"""Behavior of the nonlinear least squares solver, on problems with a known answer.

The certified check of gate VAL-GATE-NIST-004 is in
test_validation_strd_nonlinear.py. These tests hold the solver to data built
from known parameters, to the linear core of this package, and to an
independent solver from scipy.
"""

from __future__ import annotations

import math

import numpy as np
import pytest
from scipy.optimize import least_squares as scipy_least_squares

from twinflow.lss.core import least_squares
from twinflow.lss.errors import InsufficientDataError, LssError
from twinflow.lss.nonlinear import NonlinearFit, nonlinear_least_squares

X = np.linspace(0.5, 12.0, 24)


def _saturating(x: np.ndarray, b: np.ndarray) -> np.ndarray:
    """``b0 * (1 - exp(-b1 x))``: a rise toward a ceiling."""
    return b[0] * (1.0 - np.exp(-b[1] * x))


def _saturating_slope(x: np.ndarray, b: np.ndarray) -> np.ndarray:
    decay = np.exp(-b[1] * x)
    return np.column_stack([1.0 - decay, b[0] * x * decay])


def _wobble(n: int, size: float) -> np.ndarray:
    """A fixed disturbance with no trend. It stands in for noise without a generator."""
    return size * np.sin(37.0 * np.arange(1, n + 1))


def test_exact_data_gives_back_the_parameters_it_was_built_from() -> None:
    truth = np.array([240.0, 5.5e-1])
    fit = nonlinear_least_squares(_saturating, X, _saturating(X, truth), [100.0, 0.1])

    assert fit.converged
    assert fit.parameters == pytest.approx(tuple(truth), rel=1e-10)
    assert fit.residual_sum_squares < 1e-18
    assert fit.jacobian == "central_difference"


def test_parameters_on_scales_six_decades_apart_are_both_recovered() -> None:
    truth = np.array([238.9, 5.5e-4])
    x = np.linspace(77.0, 760.0, 14)
    fit = nonlinear_least_squares(_saturating, x, _saturating(x, truth), [250.0, 5e-4])

    assert fit.converged
    assert fit.parameters == pytest.approx(tuple(truth), rel=1e-9)


def test_at_the_estimate_the_residual_is_orthogonal_to_the_jacobian() -> None:
    y = _saturating(X, np.array([240.0, 0.55])) + _wobble(X.size, 3.0)
    fit = nonlinear_least_squares(_saturating, X, y, [100.0, 0.1], jacobian=_saturating_slope)

    estimate = np.array(fit.parameters)
    residual = y - _saturating(X, estimate)
    slope = _saturating_slope(X, estimate)
    cosines = (slope.T @ residual) / (np.linalg.norm(slope, axis=0) * np.linalg.norm(residual))

    assert fit.converged
    assert fit.termination == "gradient"
    assert fit.jacobian == "analytic"
    assert np.max(np.abs(cosines)) < 1e-10


def test_the_fit_agrees_with_an_independent_solver() -> None:
    y = _saturating(X, np.array([240.0, 0.55])) + _wobble(X.size, 3.0)
    fit = nonlinear_least_squares(_saturating, X, y, [100.0, 0.1])

    other = scipy_least_squares(
        lambda b: _saturating(X, b) - y,
        [100.0, 0.1],
        jac=lambda b: _saturating_slope(X, b),
        method="lm",
        xtol=1e-15,
        ftol=1e-15,
        gtol=1e-15,
    )

    assert fit.parameters == pytest.approx(tuple(other.x), rel=1e-8)
    assert fit.residual_sum_squares == pytest.approx(2.0 * other.cost, rel=1e-10)


def test_the_difference_jacobian_and_the_analytic_one_reach_the_same_estimate() -> None:
    y = _saturating(X, np.array([240.0, 0.55])) + _wobble(X.size, 3.0)

    by_difference = nonlinear_least_squares(_saturating, X, y, [100.0, 0.1])
    by_formula = nonlinear_least_squares(
        _saturating, X, y, [100.0, 0.1], jacobian=_saturating_slope
    )

    assert by_difference.parameters == pytest.approx(by_formula.parameters, rel=1e-8)
    assert by_difference.standard_errors == pytest.approx(by_formula.standard_errors, rel=1e-6)


def test_a_linear_model_matches_the_linear_core() -> None:
    """The linear core is the one held to NIST certified values, so it is the reference."""
    x = np.linspace(1.0, 20.0, 20)
    y = 3.0 + 0.75 * x + _wobble(x.size, 0.4)

    linear = least_squares([[float(v)] for v in x], [float(v) for v in y])
    fit = nonlinear_least_squares(lambda at, b: b[0] + b[1] * at, x, y, [0.0, 0.0])

    assert fit.converged
    assert fit.parameters == pytest.approx(linear.coefficients, rel=1e-10)
    assert fit.standard_errors == pytest.approx(linear.standard_errors, rel=1e-8)
    assert fit.residual_sd == pytest.approx(linear.residual_sd, rel=1e-10)
    assert fit.residual_sum_squares == pytest.approx(linear.residual_sum_squares, rel=1e-10)
    assert fit.df_residual == linear.df_residual == 18


def test_a_curved_valley_is_followed_to_its_floor() -> None:
    """Rosenbrock's function as two residuals, from its usual start."""

    def residuals(_: np.ndarray, b: np.ndarray) -> np.ndarray:
        return np.array([10.0 * (b[1] - b[0] ** 2), 1.0 - b[0]])

    fit = nonlinear_least_squares(residuals, [0.0, 0.0], [0.0, 0.0], [-1.2, 1.0])

    assert fit.converged
    assert fit.parameters == pytest.approx((1.0, 1.0), abs=1e-8)
    # Two residuals and two parameters leave nothing to estimate a spread from.
    assert fit.df_residual == 0
    assert fit.residual_sd is None
    assert fit.standard_errors is None


def test_a_run_cut_short_is_returned_and_marked_not_converged() -> None:
    y = _saturating(X, np.array([240.0, 0.55])) + _wobble(X.size, 3.0)
    fit = nonlinear_least_squares(_saturating, X, y, [100.0, 0.1], max_iterations=2)

    assert isinstance(fit, NonlinearFit)
    assert not fit.converged
    assert fit.termination == "max_iterations"
    assert fit.iterations == 2
    assert math.isfinite(fit.residual_sum_squares)


def test_a_step_that_overflows_the_model_is_refused_and_the_run_goes_on() -> None:
    """From this start the first step sends the exponent past what a float holds."""
    x = np.linspace(1.0, 10.0, 10)
    truth = np.array([2.0, 0.3])

    def growth(at: np.ndarray, b: np.ndarray) -> np.ndarray:
        return b[0] * np.exp(b[1] * at)

    fit = nonlinear_least_squares(growth, x, growth(x, truth), [1e-3, 5.0])

    assert math.isfinite(fit.residual_sum_squares)
    assert all(math.isfinite(value) for value in fit.parameters)


def test_a_parameter_the_data_cannot_see_gets_no_standard_errors() -> None:
    """Two parameters that only ever appear as a sum: the Jacobian has rank one."""
    x = np.linspace(1.0, 8.0, 8)
    y = 5.0 * x + _wobble(x.size, 0.2)

    fit = nonlinear_least_squares(lambda at, b: (b[0] + b[1]) * at, x, y, [1.0, 1.0])

    assert fit.parameters[0] + fit.parameters[1] == pytest.approx(5.0, abs=0.1)
    assert fit.standard_errors is None
    # The sum is found and no single pair is, so the run is not called converged.
    assert fit.termination == "rank_deficient"
    assert not fit.converged


def test_the_same_inputs_give_the_same_fit() -> None:
    y = _saturating(X, np.array([240.0, 0.55])) + _wobble(X.size, 3.0)

    first = nonlinear_least_squares(_saturating, X, y, [100.0, 0.1])
    again = nonlinear_least_squares(_saturating, X, y, [100.0, 0.1])

    assert first == again


def test_inputs_that_cannot_be_fitted_are_refused() -> None:
    with pytest.raises(InsufficientDataError, match="cannot identify"):
        nonlinear_least_squares(_saturating, [1.0], [2.0], [1.0, 1.0])
    with pytest.raises(InsufficientDataError):
        nonlinear_least_squares(_saturating, [], [], [1.0, 1.0])
    with pytest.raises(LssError, match="rows"):
        nonlinear_least_squares(_saturating, [1.0, 2.0, 3.0], [1.0, 2.0], [1.0, 1.0])
    with pytest.raises(LssError, match="not finite"):
        nonlinear_least_squares(_saturating, [1.0, 2.0, 3.0], [1.0, math.nan, 2.0], [1.0, 1.0])
    with pytest.raises(LssError, match="max_iterations"):
        nonlinear_least_squares(_saturating, X, X, [1.0, 1.0], max_iterations=0)
    with pytest.raises(LssError, match="positive"):
        nonlinear_least_squares(_saturating, X, X, [1.0, 1.0], step_tolerance=0.0)


def test_a_model_that_cannot_be_evaluated_at_the_start_is_refused() -> None:
    with pytest.raises(LssError, match="not finite at the start"):
        nonlinear_least_squares(lambda at, b: b[0] * np.log(b[1] * at), X, X, [1.0, -1.0])
    with pytest.raises(LssError, match="shape"):
        nonlinear_least_squares(lambda at, b: b[0] * at[:3], X, X, [1.0])
    with pytest.raises(LssError, match="Jacobian"):
        nonlinear_least_squares(
            _saturating, X, X, [1.0, 1.0], jacobian=lambda at, b: np.ones((at.size, 3))
        )
