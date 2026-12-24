"""Nonlinear least squares by Levenberg-Marquardt.

``nonlinear_least_squares`` fits ``y ~ model(x, parameters)`` from a start
value. Three decisions shape it:

1. No step forms the cross-product matrix. Each step is the least squares
   solution of the Jacobian stacked on the damping rows, which keeps the
   digits a product of the Jacobian with itself would square away.
2. The damping is scaled by the column norms of the Jacobian, so a parameter
   near 1e-4 and a parameter near 1e2 are damped alike. The largest norm each
   column has reached is kept.
3. A run that does not converge returns a fit marked ``converged=False``. It
   does not raise. A table of results from hard start values needs the
   failures in it.

4. A stop at a point where the Jacobian has lost rank is marked
   ``rank_deficient`` and not converged. There the gradient test passes on a
   column that is zero, which says the parameter stopped mattering and says
   nothing about a minimum.

Gate VAL-GATE-NIST-004 holds this module to the 14 NIST nonlinear regression
datasets it names, from both certified start values, in
``tests/test_validation_strd_nonlinear.py``. The package README carries the
per-dataset table, the two start-1 runs that miss included.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from typing import Literal

import numpy as np
import numpy.typing as npt
from pydantic import BaseModel, ConfigDict
from scipy.linalg import solve_triangular

from twinflow.lss.errors import InsufficientDataError, LssError

__all__ = [
    "NonlinearFit",
    "nonlinear_least_squares",
]

_Array = npt.NDArray[np.float64]

#: The model and its Jacobian: ``(x, parameters) -> values``.
ModelFunction = Callable[[_Array, _Array], npt.ArrayLike]

#: The relative step of a central difference: the cube root of the unit roundoff.
_DIFFERENCE_STEP = float(np.finfo(float).eps) ** (1.0 / 3.0)

#: The damping of the first step, relative to the scaled Jacobian.
_FIRST_DAMPING = 1e-3

#: Two sums of ``n`` squares closer than this times ``n``, relative, differ by rounding alone.
_ROUNDING = 8.0 * float(np.finfo(float).eps)

#: Past this the damped step is zero in floating point and the run has stalled.
_DAMPING_CEILING = 1e200


class NonlinearFit(BaseModel):
    """A nonlinear least squares fit and how the solver stopped."""

    model_config = ConfigDict(frozen=True)

    parameters: tuple[float, ...]
    #: None when there are no residual degrees of freedom, or when the
    #: Jacobian at the estimate is rank deficient.
    standard_errors: tuple[float, ...] | None
    #: None when there are no residual degrees of freedom.
    residual_sd: float | None
    residual_sum_squares: float
    n: int
    df_residual: int
    #: Trial steps taken, accepted or refused.
    iterations: int
    converged: bool
    #: ``gradient``: the residual is orthogonal to every Jacobian column to
    #: the tolerance. ``step``: no step the arithmetic can represent lowers
    #: the sum of squares. The other three are failures. ``rank_deficient``
    #: is either of the first two at a point where the Jacobian has lost rank.
    termination: Literal["gradient", "step", "max_iterations", "stalled", "rank_deficient"]
    jacobian: Literal["analytic", "central_difference"]
    solver: str = "levenberg_marquardt_stacked_least_squares"


def _central_difference(predict: Callable[[_Array], _Array], parameters: _Array) -> _Array:
    columns = []
    for j in range(parameters.size):
        size = abs(float(parameters[j])) or 1.0
        upper = parameters.copy()
        lower = parameters.copy()
        upper[j] += _DIFFERENCE_STEP * size
        lower[j] -= _DIFFERENCE_STEP * size
        # The step the arithmetic took, which is not always the step asked for.
        taken = float(upper[j] - lower[j])
        columns.append((predict(upper) - predict(lower)) / taken)
    return np.column_stack(columns)


def _column_norms(jacobian: _Array) -> _Array:
    norms = np.linalg.norm(jacobian, axis=0)
    norms[norms == 0.0] = 1.0
    return norms


def _damped_step(jacobian: _Array, residual: _Array, scale: _Array, damping: float) -> _Array:
    """The step ``d`` minimizing ``|residual - J d|^2 + damping |scale d|^2``."""
    k = jacobian.shape[1]
    stacked = np.vstack([jacobian / scale, math.sqrt(damping) * np.eye(k)])
    target = np.concatenate([residual, np.zeros(k)])
    scaled_step, *_ = np.linalg.lstsq(stacked, target, rcond=None)
    return scaled_step / scale


def _triangular_factor(jacobian: _Array, scale: _Array) -> _Array | None:
    """The R factor of the scaled Jacobian, or None when it has lost rank."""
    k = jacobian.shape[1]
    r = np.linalg.qr(jacobian / scale, mode="r")
    diagonal = np.abs(np.diag(r))
    if diagonal.min() <= k * np.finfo(float).eps * diagonal.max():
        return None
    return r


def _standard_errors(
    jacobian: _Array, scale: _Array, residual_sd: float
) -> tuple[float, ...] | None:
    k = jacobian.shape[1]
    r = _triangular_factor(jacobian, scale)
    if r is None:
        return None
    inverse = solve_triangular(r, np.eye(k))
    return tuple(float(v) for v in residual_sd * np.linalg.norm(inverse, axis=1) / scale)


def _checked_inputs(
    x: npt.ArrayLike, y: npt.ArrayLike, start: Sequence[float]
) -> tuple[_Array, _Array, _Array]:
    xs = np.asarray(x, dtype=float)
    ys = np.asarray(y, dtype=float).ravel()
    parameters = np.asarray(start, dtype=float).ravel()
    if ys.size == 0 or parameters.size == 0:
        raise InsufficientDataError("a nonlinear fit needs one observation and one parameter")
    if xs.shape[0] != ys.size:
        raise LssError(f"x has {xs.shape[0]} rows but y has {ys.size} values")
    if ys.size < parameters.size:
        raise InsufficientDataError(
            f"{ys.size} observations cannot identify {parameters.size} parameters"
        )
    for name, values in (("x", xs), ("y", ys), ("start", parameters)):
        if not np.all(np.isfinite(values)):
            raise LssError(f"{name} holds a value that is not finite")
    return xs, ys, parameters


def nonlinear_least_squares(
    model: ModelFunction,
    x: npt.ArrayLike,
    y: npt.ArrayLike,
    start: Sequence[float],
    *,
    jacobian: ModelFunction | None = None,
    max_iterations: int = 1000,
    gradient_tolerance: float = 1e-11,
    step_tolerance: float = 1e-14,
) -> NonlinearFit:
    """Fit ``y ~ model(x, parameters)`` by least squares, starting at ``start``.

    ``model(x, parameters)`` returns one value per observation. ``jacobian``,
    when given, returns one row per observation and one column per parameter:
    the derivative of the model in each parameter. Without it the derivative
    is a central difference.

    ``gradient_tolerance`` bounds the cosine of the angle between the residual
    and each Jacobian column. ``step_tolerance`` bounds a step against the
    parameters, both scaled by the column norms. Raises ``LssError`` when the
    model cannot be evaluated at the start. A run that fails later returns a
    fit with ``converged`` false.
    """
    xs, ys, parameters = _checked_inputs(x, y, start)
    if max_iterations < 1:
        raise LssError(f"max_iterations must be at least 1, got {max_iterations}")
    if not gradient_tolerance > 0 or not step_tolerance > 0:
        raise LssError("gradient_tolerance and step_tolerance must be positive")
    n, k = ys.size, parameters.size

    def predict(at: _Array) -> _Array:
        # A trial step can overflow the model. The caller reads that as a
        # refused step, so the floating-point warning is not raised here.
        with np.errstate(all="ignore"):
            values = np.asarray(model(xs, at), dtype=float)
        if values.shape != ys.shape:
            raise LssError(f"the model returned shape {values.shape} for {n} observations")
        return values

    def slope(at: _Array) -> _Array:
        if jacobian is None:
            return _central_difference(predict, at)
        with np.errstate(all="ignore"):
            values = np.asarray(jacobian(xs, at), dtype=float)
        if values.shape != (n, k):
            raise LssError(f"the Jacobian returned shape {values.shape}, expected {(n, k)}")
        return values

    residual = ys - predict(parameters)
    current = slope(parameters)
    if not np.all(np.isfinite(residual)) or not np.all(np.isfinite(current)):
        raise LssError("the model or its Jacobian is not finite at the start")
    sum_squares = float(residual @ residual)
    scale = _column_norms(current)
    damping, growth = _FIRST_DAMPING, 2.0
    termination: Literal["gradient", "step", "max_iterations", "stalled", "rank_deficient"] = (
        "max_iterations"
    )
    iterations = 0

    while True:
        gradient = current.T @ residual
        steepness = float(np.max(np.abs(gradient) / scale))
        if steepness <= gradient_tolerance * math.sqrt(sum_squares):
            termination = "gradient"
            break
        if iterations == max_iterations:
            break
        iterations += 1
        step = _damped_step(current, residual, scale, damping)
        scaled_step = float(np.linalg.norm(scale * step))
        if scaled_step <= step_tolerance * (
            float(np.linalg.norm(scale * parameters)) + step_tolerance
        ):
            termination = "step"
            break
        trial = parameters + step
        trial_residual = ys - predict(trial)
        # A residual too large to square is a refused step, like an overflow
        # of the model, so no floating-point warning leaves this either.
        with np.errstate(over="ignore"):
            trial_squares = float(trial_residual @ trial_residual)
        predicted = float(step @ (gradient + damping * scale**2 * step))
        gain = -1.0
        trial_slope = None
        if math.isfinite(trial_squares) and predicted > 0:
            gain = (sum_squares - trial_squares) / predicted
            if abs(sum_squares - trial_squares) <= _ROUNDING * n * sum_squares:
                # The two sums of squares differ by less than their own
                # rounding, so their order says nothing. The gradient still
                # does: the step is taken when it brings the residual closer
                # to orthogonal. Without this the estimate stops at half the
                # digits the arithmetic holds.
                trial_slope = slope(trial)
                closer = bool(np.all(np.isfinite(trial_slope))) and (
                    float(np.max(np.abs(trial_slope.T @ trial_residual) / scale)) < steepness
                )
                gain = 1.0 if closer else -1.0
        if gain > 0:
            if trial_slope is None:
                trial_slope = slope(trial)
            if not np.all(np.isfinite(trial_slope)):
                termination = "stalled"
                break
            parameters, residual, sum_squares, current = (
                trial,
                trial_residual,
                trial_squares,
                trial_slope,
            )
            scale = np.maximum(scale, _column_norms(current))
            damping *= max(1.0 / 3.0, 1.0 - (2.0 * gain - 1.0) ** 3)
            growth = 2.0
        else:
            damping *= growth
            growth *= 2.0
            if damping > _DAMPING_CEILING:
                termination = "stalled"
                break

    if termination in ("gradient", "step") and _triangular_factor(current, scale) is None:
        termination = "rank_deficient"
    df = n - k
    residual_sd = math.sqrt(sum_squares / df) if df > 0 else None
    return NonlinearFit(
        parameters=tuple(float(v) for v in parameters),
        standard_errors=(
            None if residual_sd is None else _standard_errors(current, scale, residual_sd)
        ),
        residual_sd=residual_sd,
        residual_sum_squares=sum_squares,
        n=n,
        df_residual=df,
        iterations=iterations,
        converged=termination in ("gradient", "step"),
        termination=termination,
        jacobian="central_difference" if jacobian is None else "analytic",
    )
