"""Trend fits, and the time at which a trend reaches a threshold.

docs/design/lss-engine.md section 2 lists the two calls, and section 7.5.6
lists the checks VG-TRD-01 to VG-TRD-03:

    fit_trend(series, model)            linear, exponential, weibull_hazard
    time_to_threshold(fit, threshold)   a point estimate and an interval

Three models:

    linear          level(t) = a + b t              least squares on (t, y)
    exponential     level(t) = exp(a + b t)         least squares on (t, ln y)
    weibull_hazard  h(t) = (k / s) (t / s)^(k - 1)  maximum likelihood on failure times

The two straight-line models run on `least_squares`, the regression core that
gate VAL-GATE-NIST-003 holds to the certified datasets. The exponential model
is the same fit on the logarithm of the level, so its errors are multiplicative
and every level must be positive.

The time to a threshold comes from the prediction interval of a new
observation. At time `t` that interval is

    a + b t  +/-  q s sqrt(1 + 1/n + (t - tbar)^2 / Sxx)

with `s` the residual standard deviation, `Sxx` the sum of squares of the
times about their mean `tbar`, and `q` the Student t quantile on `n - 2`
degrees of freedom. The interval for the time is every `t` whose prediction
interval contains the threshold. That set is the solution of a quadratic in
`t - tbar`. It is one bounded interval exactly when `b^2 > q^2 s^2 / Sxx`,
which is the slope differing from zero at the same level. Otherwise the data
also support a trend that never reaches the threshold, and the result is
`unbounded` with no ends.

For any fixed time `t0`, the interval built for the threshold `y0` contains
`t0` exactly when the prediction interval at `t0` contains `y0`. A new
observation at `t0` falls in its prediction interval with the stated
probability, under independent normal errors of one variance. That is the
coverage the tests measure.

The Weibull fit takes failure times and no levels. The shape `k` solves the
likelihood equation in one unknown, and the scale `s` follows in closed form.
The two intervals are profile likelihood intervals: every value whose profile
log likelihood is within half a chi-squared quantile, one degree of freedom,
of the maximum.

Choices the design leaves open:

- The design gives two signatures and no field list. `TrendFit` and
  `ThresholdTime` are this module's.
- The design names Draper and Smith, Applied Regression Analysis, 3rd edition,
  chapter 3, for the prediction interval, and marks the book as not read. It
  was not read here either. The interval above is the standard one, and the
  tests check each end against the algebra it is derived from.
- A Weibull fit has no time to a threshold here. The design does not say
  which quantity of a hazard fit meets a threshold.
- Censored failure times are not handled. Every time is a failure.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable, Sequence
from numbers import Real
from typing import Literal

import numpy as np
from pydantic import BaseModel, ConfigDict
from scipy import optimize, stats

from twinflow.lss._exact import as_fraction
from twinflow.lss.core import least_squares
from twinflow.lss.errors import InsufficientDataError, LssError
from twinflow.lss.hypothesis import Interval

__all__ = [
    "ThresholdTime",
    "TrendFit",
    "TrendModel",
    "fit_trend",
    "time_to_threshold",
]

TrendModel = Literal["linear", "exponential", "weibull_hazard"]

#: A straight line needs a slope, an intercept, and one degree of freedom for the spread.
_MIN_LINE_POINTS = 3

#: A Weibull fit needs two parameters and something left over to bound them.
_MIN_FAILURE_TIMES = 3


class TrendFit(BaseModel):
    """One fitted trend. The fields of the other models are None."""

    model_config = ConfigDict(frozen=True)

    model: TrendModel
    n: int
    #: The level of the intervals this fit carries, and the default for a time to threshold.
    confidence: float

    #: The straight line, on the scale it was fitted: the level for `linear`,
    #: its natural logarithm for `exponential`.
    intercept: float | None = None
    slope: float | None = None
    intercept_se: float | None = None
    slope_se: float | None = None
    residual_sd: float | None = None
    df_residual: int | None = None
    r_squared: float | None = None
    t_mean: float | None = None
    t_sum_squares: float | None = None

    #: The Weibull hazard, with a profile likelihood interval for each parameter.
    shape: float | None = None
    scale: float | None = None
    shape_interval: Interval | None = None
    scale_interval: Interval | None = None
    log_likelihood: float | None = None

    def level(self, t: float) -> float:
        """The fitted level at time `t`, for a `linear` or `exponential` fit."""
        if self.intercept is None or self.slope is None:
            raise LssError(f"a {self.model} fit has no level; it describes a hazard")
        line = self.intercept + self.slope * t
        return math.exp(line) if self.model == "exponential" else line

    def hazard(self, t: float) -> float:
        """The fitted hazard rate at time `t`, for a `weibull_hazard` fit."""
        if self.shape is None or self.scale is None:
            raise LssError(f"a {self.model} fit has no hazard; it describes a level")
        if t <= 0:
            raise LssError(f"the hazard is defined for a time above zero, got {t}")
        return (self.shape / self.scale) * (t / self.scale) ** (self.shape - 1.0)


class ThresholdTime(BaseModel):
    """When a fitted trend reaches a threshold.

    `status` is `bounded` when the interval has both ends. It is `unbounded`
    when the slope does not differ from zero at `level`, and then the ends are
    None. `point` is None only for a slope of exactly zero.
    """

    model_config = ConfigDict(frozen=True)

    threshold: float
    point: float | None
    lower: float | None
    upper: float | None
    level: float
    status: Literal["bounded", "unbounded"]


def _check_level(name: str, value: float) -> None:
    if not 0.0 < value < 1.0:
        raise LssError(f"{name} must lie strictly between 0 and 1, got {value}")


def _number(value: object, what: str) -> float:
    if isinstance(value, bool) or not isinstance(value, Real):
        raise LssError(f"{what} must be a number, got {value!r}")
    return float(value)


def _fit_line(series: Sequence[object], model: TrendModel, confidence: float) -> TrendFit:
    pairs: list[tuple[object, ...]] = []
    for pair in series:
        if not isinstance(pair, Iterable) or isinstance(pair, (str, bytes)):
            raise LssError(f"a {model} trend takes (time, level) pairs, got {pair!r}")
        pairs.append(tuple(pair))
    if any(len(pair) != 2 for pair in pairs):
        raise LssError(f"a {model} trend takes (time, level) pairs")
    if len(pairs) < _MIN_LINE_POINTS:
        raise InsufficientDataError(
            f"a {model} trend needs at least {_MIN_LINE_POINTS} points, got {len(pairs)}"
        )
    times = [_number(pair[0], "a time") for pair in pairs]
    levels = [_number(pair[1], "a level") for pair in pairs]
    if not all(math.isfinite(value) for value in (*times, *levels)):
        raise LssError("every time and every level must be finite")
    if model == "exponential":
        if min(levels) <= 0:
            raise LssError(
                f"an exponential trend needs every level above zero, and the smallest is "
                f"{min(levels)}"
            )
        levels = [math.log(value) for value in levels]
    exact_times = [as_fraction(value) for value in times]
    mean = sum(exact_times) / len(exact_times)
    sum_squares = sum((value - mean) ** 2 for value in exact_times)
    if sum_squares == 0:
        raise LssError("every point has the same time, so there is no trend to fit")
    fit = least_squares([[value] for value in times], levels)
    return TrendFit(
        model=model,
        n=fit.n,
        confidence=confidence,
        intercept=fit.coefficients[0],
        slope=fit.coefficients[1],
        intercept_se=fit.standard_errors[0],
        slope_se=fit.standard_errors[1],
        residual_sd=fit.residual_sd,
        df_residual=fit.df_residual,
        r_squared=fit.r_squared,
        t_mean=float(mean),
        t_sum_squares=float(sum_squares),
    )


def _weibull_shape(logs: np.ndarray) -> float:
    """The shape that solves the likelihood equation, for log times centered at zero."""

    def equation(shape: float) -> float:
        weights = np.exp(shape * logs)
        return float(np.sum(weights * logs) / np.sum(weights) - 1.0 / shape)

    low, high = 1e-3, 1.0
    while equation(high) < 0:
        high *= 2.0
        if high > 1e6:
            raise LssError("the failure times are too alike to bound a Weibull shape")
    return float(optimize.brentq(equation, low, high, xtol=1e-14, rtol=1e-14))


def _profile_shape(shape: float, logs: np.ndarray) -> float:
    """The log likelihood at `shape` with the scale at its best value for that shape."""
    n = logs.size
    return float(
        n * math.log(shape)
        - n * math.log(float(np.mean(np.exp(shape * logs))))
        + (shape - 1.0) * float(np.sum(logs))
        - n
    )


def _profile_scale(log_scale: float, logs: np.ndarray) -> float:
    """The log likelihood at a scale with the shape at its best value for that scale."""
    n = logs.size
    shifted = logs - log_scale

    def equation(shape: float) -> float:
        with np.errstate(over="ignore"):
            pull = np.sum(np.exp(shape * shifted) * shifted)
        return float(n / shape + np.sum(shifted) - pull)

    low, high = 1e-6, 1.0
    while equation(high) > 0:
        high *= 2.0
        if high > 1e8:
            break
    shape = float(optimize.brentq(equation, low, high, xtol=1e-14, rtol=1e-14))
    return float(
        n * math.log(shape)
        - n * shape * log_scale
        + (shape - 1.0) * float(np.sum(logs))
        - float(np.sum(np.exp(shape * shifted)))
    )


def _crossing(
    profile: Callable[[float], float], best: float, target: float, *, step: float, upward: bool
) -> float:
    """Where `profile` falls to `target`, searched away from `best` in one direction."""
    inner = best
    for _ in range(200):
        outer = inner + step if upward else inner - step
        if profile(outer) < target:
            return float(
                optimize.brentq(lambda value: profile(value) - target, *sorted((inner, outer)))
            )
        inner = outer
        step *= 2.0
    raise LssError("the profile likelihood interval has no end inside the search range")


def _fit_weibull(series: Sequence[object], confidence: float) -> TrendFit:
    times = [_number(value, "a failure time") for value in series]
    if len(times) < _MIN_FAILURE_TIMES:
        raise InsufficientDataError(
            f"a weibull_hazard trend needs at least {_MIN_FAILURE_TIMES} failure times, got "
            f"{len(times)}"
        )
    if not all(math.isfinite(value) and value > 0 for value in times):
        raise LssError("every failure time must be finite and above zero")
    if max(times) == min(times):
        raise LssError("every failure time is the same, so the shape has no finite estimate")

    raw_logs = np.log(np.array(times))
    center = float(np.mean(raw_logs))
    logs = raw_logs - center
    shape = _weibull_shape(logs)
    log_scale = math.log(float(np.mean(np.exp(shape * logs)))) / shape
    best = _profile_shape(shape, logs)
    target = best - float(stats.chi2.ppf(confidence, 1)) / 2.0

    def shape_profile(log_shape: float) -> float:
        return _profile_shape(math.exp(log_shape), logs)

    def scale_profile(value: float) -> float:
        return _profile_scale(value, logs)

    log_shape = math.log(shape)
    shape_low = _crossing(shape_profile, log_shape, target, step=0.05, upward=False)
    shape_high = _crossing(shape_profile, log_shape, target, step=0.05, upward=True)
    scale_low = _crossing(scale_profile, log_scale, target, step=0.05, upward=False)
    scale_high = _crossing(scale_profile, log_scale, target, step=0.05, upward=True)

    n = len(times)
    # The likelihood of the times as given, which the centering shifts by a constant.
    log_likelihood = best - n * center
    return TrendFit(
        model="weibull_hazard",
        n=n,
        confidence=confidence,
        shape=shape,
        scale=math.exp(log_scale + center),
        shape_interval=Interval(
            lower=math.exp(shape_low), upper=math.exp(shape_high), level=confidence
        ),
        scale_interval=Interval(
            lower=math.exp(scale_low + center),
            upper=math.exp(scale_high + center),
            level=confidence,
        ),
        log_likelihood=log_likelihood,
    )


def fit_trend(
    series: Sequence[Sequence[float]] | Sequence[float],
    model: TrendModel = "linear",
    *,
    confidence: float = 0.95,
) -> TrendFit:
    """Fit one trend model to a series.

    For `linear` and `exponential`, `series` is a sequence of (time, level)
    pairs. For `weibull_hazard` it is a sequence of failure times. `confidence`
    is the level of the Weibull intervals, and the default level of a time to
    threshold taken from the fit.
    """
    _check_level("confidence", confidence)
    if model == "weibull_hazard":
        return _fit_weibull(series, confidence)
    if model in ("linear", "exponential"):
        return _fit_line(series, model, confidence)
    raise LssError(f"model {model!r} is not one of linear, exponential, weibull_hazard")


def time_to_threshold(
    fit: TrendFit, threshold: float, *, level: float | None = None
) -> ThresholdTime:
    """The time at which the fitted trend reaches `threshold`, with an interval.

    The interval holds every time whose prediction interval, at `level`,
    contains the threshold. `level` defaults to the fit's `confidence`.
    """
    if fit.model == "weibull_hazard":
        raise LssError(
            "a weibull_hazard fit has no time to threshold here; the design does not say "
            "which quantity of a hazard meets the threshold"
        )
    level = fit.confidence if level is None else level
    _check_level("level", level)
    if not math.isfinite(threshold):
        raise LssError(f"the threshold must be finite, got {threshold}")
    target = threshold
    if fit.model == "exponential":
        if threshold <= 0:
            raise LssError(
                f"an exponential trend stays above zero, so it never reaches {threshold}"
            )
        target = math.log(threshold)
    if (
        fit.intercept is None
        or fit.slope is None
        or fit.residual_sd is None
        or fit.df_residual is None
        or fit.t_mean is None
        or fit.t_sum_squares is None
    ):
        raise LssError("the fit carries no straight line")

    slope = fit.slope
    point = (target - fit.intercept) / slope if slope != 0 else None
    quantile = float(stats.t.ppf((1.0 + level) / 2.0, fit.df_residual))
    spread = (quantile * fit.residual_sd) ** 2
    # With d = t - tbar and c the threshold less the fitted level at tbar, the
    # prediction interval contains the threshold when
    #     (c - b d)^2 <= spread * (1 + 1/n + d^2 / Sxx),
    # which is  lead d^2 - 2 b c d + (c^2 - spread (1 + 1/n)) <= 0.
    offset = target - (fit.intercept + slope * fit.t_mean)
    lead = slope * slope - spread / fit.t_sum_squares
    if lead <= 0:
        return ThresholdTime(
            threshold=threshold,
            point=point,
            lower=None,
            upper=None,
            level=level,
            status="unbounded",
        )
    constant = offset * offset - spread * (1.0 + 1.0 / fit.n)
    root = math.sqrt(max(slope * slope * offset * offset - lead * constant, 0.0))
    first = (slope * offset - root) / lead
    second = (slope * offset + root) / lead
    return ThresholdTime(
        threshold=threshold,
        point=point,
        lower=fit.t_mean + min(first, second),
        upper=fit.t_mean + max(first, second),
        level=level,
        status="bounded",
    )
