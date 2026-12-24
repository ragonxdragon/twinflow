"""Predictive maintenance: a trend on a corrected signal, and how long until it reaches a limit.

docs/design/iot-fleet.md 5.14 names the steps, and this module holds the
statistical ones, in the order a reading meets them.

    DutyCycleRegression   remove what the schedule explains, so the residual is
                          the health signal and not the shift pattern
    extract_features      mean, RMS, kurtosis, and crest factor of one window
    BearingGeometry       the four bearing defect frequencies of a geometry
    band_energies         spectral energy near a set of named frequencies
    MannKendall           whether a series has a monotone trend
    TheilSen              the slope of that trend and its confidence interval
    OrdinaryLeastSquares  the parametric slope on the same series, for comparison
    EwmaResidual          a faster change detector on the same residual
    TimeToThreshold       the interval in which the trend reaches a limit
    PowerRamp             the same interval for a ramp that may speed up
    predict               the steps above, as one `pdm.prediction.v1` record
    predict_ramp          the same record from the ramp model
    assess                detect the change, then predict from where it began
    assess_ramp           detect the change, then fit a ramp to the whole series

The statistical baseline comes first (ARCH-4). `bakeoff` scores every detector
on labeled incidents, and `IsolationForestDetector` is the learned detector it
is compared with. The table is reported whichever detector wins.

Nothing here reads a ground-truth record. A detector sees a reading and the
twin state the reading was taken in, and nothing else (5.12).
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from statistics import NormalDist
from typing import Literal

import numpy as np
import numpy.typing as npt
from pydantic import BaseModel, ConfigDict, Field

#: A run of readings: a sequence of floats or a one-dimensional array.
FloatSeries = Sequence[float] | npt.NDArray[np.float64]

#: Rows of features: a sequence of rows or a two-dimensional array.
FloatRows = Sequence[Sequence[float]] | npt.NDArray[np.float64]

#: The subject `predict` returns a record of.
PREDICTION_SUBJECT = "pdm.prediction.v1"

#: Below this many points a slope has no usable confidence interval: the rank
#: of the lower bound falls off the bottom of the sorted pairwise slopes.
MIN_TREND_POINTS = 10

#: Mann-Kendall uses the exact null distribution below this length when the
#: series holds no tie, and the normal approximation at or above it (6.8).
EXACT_BELOW_N = 20


class PdmError(ValueError):
    """A predictive-maintenance input that cannot be analyzed as given."""


class InsufficientSamplesError(PdmError):
    """Too few samples for the statistic asked for."""


def _floats(values: FloatSeries, name: str) -> list[float]:
    out = [float(value) for value in values]
    if any(not math.isfinite(value) for value in out):
        raise PdmError(f"{name} holds a value that is not finite")
    return out


def _series(times: FloatSeries, values: FloatSeries) -> tuple[list[float], list[float]]:
    x = _floats(times, "times")
    y = _floats(values, "values")
    if len(x) != len(y):
        raise PdmError(f"{len(x)} times for {len(y)} values")
    if any(later <= earlier for earlier, later in zip(x, x[1:], strict=False)):
        raise PdmError("times must be strictly increasing")
    return x, y


# Step 1: duty-cycle correction.


class DutyCycleFit(BaseModel):
    """What the twin state explains of a reading, fitted on a reference span."""

    model_config = ConfigDict(frozen=True)

    #: Factor name to its levels, each sorted. The first level of a factor is
    #: its reference: the intercept carries it and no column does.
    levels: Mapping[str, tuple[str, ...]]
    #: The intercept, then one coefficient per non-reference level, in the
    #: order of `levels`.
    coefficients: tuple[float, ...]
    residual_sd: float
    n: int

    def expected(self, state: Mapping[str, str]) -> float:
        """The reading this fit expects in one twin state."""
        value = self.coefficients[0]
        index = 1
        for factor, levels in self.levels.items():
            level = state[factor]
            if level not in levels:
                raise PdmError(
                    f"{factor}={level!r} was not in the reference span; "
                    f"the fit knows {list(levels)}"
                )
            position = levels.index(level)
            if position > 0:
                value += self.coefficients[index + position - 1]
            index += len(levels) - 1
        return value

    def residuals(
        self, values: FloatSeries, factors: Mapping[str, Sequence[str]]
    ) -> tuple[float, ...]:
        """Each reading minus what its twin state explains."""
        y = _floats(values, "values")
        _check_factors(factors, len(y))
        names = list(self.levels)
        if sorted(factors) != sorted(names):
            raise PdmError(f"the fit has factors {names}, and was given {sorted(factors)}")
        return tuple(
            value - self.expected({name: factors[name][i] for name in names})
            for i, value in enumerate(y)
        )


def _check_factors(factors: Mapping[str, Sequence[str]], n: int) -> None:
    if not factors:
        raise PdmError("a duty-cycle correction needs at least one twin-state factor")
    for name, labels in factors.items():
        if len(labels) != n:
            raise PdmError(f"factor {name!r} has {len(labels)} labels for {n} readings")


class DutyCycleRegression:
    """Ordinary least squares of a reading on indicators of the twin state.

    A motor's temperature and vibration are dominated by whether the motor is
    running. Fitted on a reference span, the model gives the reading each twin
    state explains, and a reading minus that value is the health signal. A
    trend test on the uncorrected reading measures the shift pattern.

    The design holds an intercept and one indicator per level of each factor
    but the first, so its columns span the constant. The residual of the span
    the model was fitted on sums to zero for that reason, whatever the
    schedule (INV-PDM-2).

    The fit is numpy's least squares on a design of zeros and ones. A domain
    package imports no other domain package, so the solver `twinflow-lss`
    checks against the NIST certified values is out of reach from here.
    """

    @staticmethod
    def fit(values: FloatSeries, factors: Mapping[str, Sequence[str]]) -> DutyCycleFit:
        y = _floats(values, "values")
        _check_factors(factors, len(y))
        levels = {name: tuple(sorted(set(factors[name]))) for name in sorted(factors)}
        columns = sum(len(found) - 1 for found in levels.values())
        if columns == 0:
            if not y:
                raise InsufficientSamplesError("a duty-cycle correction needs readings")
            mean = math.fsum(y) / len(y)
            spread = math.fsum((value - mean) ** 2 for value in y)
            sd = math.sqrt(spread / (len(y) - 1)) if len(y) > 1 else 0.0
            return DutyCycleFit(levels=levels, coefficients=(mean,), residual_sd=sd, n=len(y))
        design = [
            [
                1.0 if factors[name][i] == level else 0.0
                for name, found in levels.items()
                for level in found[1:]
            ]
            for i in range(len(y))
        ]
        matrix = np.column_stack([np.ones(len(y)), np.asarray(design, dtype=float)])
        if len(y) <= matrix.shape[1]:
            raise InsufficientSamplesError(
                f"{len(y)} readings cannot fit {matrix.shape[1]} twin-state coefficients"
            )
        response = np.asarray(y)
        coefficients, _, rank, _ = np.linalg.lstsq(matrix, response, rcond=None)
        if rank < matrix.shape[1]:
            raise PdmError(
                "the twin-state factors are collinear over this span, so no one "
                "coefficient belongs to each level"
            )
        residual = response - matrix @ coefficients
        freedom = len(y) - matrix.shape[1]
        return DutyCycleFit(
            levels=levels,
            coefficients=tuple(float(value) for value in coefficients),
            residual_sd=math.sqrt(float(residual @ residual) / freedom),
            n=len(y),
        )


# Step 2: features.


class FeatureWindow(BaseModel):
    """One window of a sampled waveform."""

    model_config = ConfigDict(frozen=True)

    samples: tuple[float, ...]
    sample_rate_hz: float = Field(gt=0)


class Features(BaseModel):
    """The time-domain features of one window."""

    model_config = ConfigDict(frozen=True)

    n: int
    mean: float
    rms: float
    #: The fourth standardized moment. A normal signal gives 3.
    kurtosis: float
    #: Peak magnitude over RMS.
    crest_factor: float


def extract_features(window: FeatureWindow, *, min_samples: int = 2) -> Features:
    """Mean, RMS, kurtosis, and crest factor of one window."""
    samples = np.asarray(window.samples, dtype=float)
    if samples.size < max(2, min_samples):
        raise InsufficientSamplesError(
            f"a window of {samples.size} samples is below the minimum of {max(2, min_samples)}"
        )
    mean = float(samples.mean())
    rms = float(np.sqrt(np.mean(samples**2)))
    centered = samples - mean
    variance = float(np.mean(centered**2))
    if variance == 0.0 or rms == 0.0:
        raise PdmError("a constant window has no kurtosis and no crest factor")
    kurtosis = float(np.mean(centered**4)) / variance**2
    return Features(
        n=int(samples.size),
        mean=mean,
        rms=rms,
        kurtosis=kurtosis,
        crest_factor=float(np.max(np.abs(samples))) / rms,
    )


class BearingFrequencies(BaseModel):
    """The four defect frequencies of a rolling bearing, in hertz."""

    model_config = ConfigDict(frozen=True)

    #: Fundamental train frequency: the cage.
    ftf: float
    #: Ball pass frequency of the outer race.
    bpfo: float
    #: Ball pass frequency of the inner race.
    bpfi: float
    #: Ball spin frequency.
    bsf: float


class BearingGeometry(BaseModel):
    """The geometry the defect frequencies are computed from.

    The two diameters share a unit, and only their ratio enters. A ball as
    wide as the pitch circle, or a contact angle of a quarter turn, is not a
    bearing, and each is refused.
    """

    model_config = ConfigDict(frozen=True)

    ball_count: int = Field(ge=2)
    ball_diameter: float = Field(gt=0)
    pitch_diameter: float = Field(gt=0)
    contact_angle_rad: float = 0.0

    def frequencies(self, shaft_rate_hz: float) -> BearingFrequencies:
        """The defect frequencies at one shaft rate (5.14 step 2).

        `bpfo` is computed as the ball count times `ftf`, which is what the
        two formulas of 5.14 reduce to, so the identity of INV-PDM-3 holds to
        the last bit and not to a rounding.
        """
        if not shaft_rate_hz > 0 or not math.isfinite(shaft_rate_hz):
            raise PdmError(f"a shaft rate must be positive and finite, got {shaft_rate_hz}")
        if not self.ball_diameter < self.pitch_diameter:
            raise PdmError("the ball diameter must be below the pitch diameter")
        if not abs(self.contact_angle_rad) < math.pi / 2:
            raise PdmError("the contact angle must be inside a quarter turn")
        ratio = self.ball_diameter / self.pitch_diameter * math.cos(self.contact_angle_rad)
        ftf = shaft_rate_hz / 2 * (1 - ratio)
        return BearingFrequencies(
            ftf=ftf,
            bpfo=self.ball_count * ftf,
            bpfi=self.ball_count / 2 * shaft_rate_hz * (1 + ratio),
            bsf=self.pitch_diameter / (2 * self.ball_diameter) * shaft_rate_hz * (1 - ratio**2),
        )


def band_energies(
    window: FeatureWindow, bands: Mapping[str, float], *, half_width_hz: float
) -> dict[str, float]:
    """Mean-square signal within `half_width_hz` of each named frequency.

    The values are in the square of the signal's unit. A sine of amplitude `a`
    whose frequency sits inside a band contributes `a**2 / 2` to it, which is
    the mean square of that sine. A band that reaches past the Nyquist
    frequency is refused, since the window cannot resolve it.
    """
    samples = np.asarray(window.samples, dtype=float)
    n = samples.size
    if n < 2:
        raise InsufficientSamplesError("a spectrum needs at least two samples")
    if not half_width_hz > 0:
        raise PdmError("half_width_hz must be positive")
    nyquist = window.sample_rate_hz / 2
    spectrum = np.fft.rfft(samples - samples.mean())
    # One-sided mean-square per bin: every bin but the zero and Nyquist bins
    # stands for itself and its mirror.
    power = np.abs(spectrum) ** 2 / n**2
    power[1:] *= 2
    if n % 2 == 0:
        power[-1] /= 2
    frequencies = np.fft.rfftfreq(n, d=1 / window.sample_rate_hz)
    out: dict[str, float] = {}
    for name in sorted(bands):
        center = bands[name]
        if not center > 0 or center + half_width_hz > nyquist:
            raise PdmError(
                f"band {name!r} at {center} Hz does not fit below the Nyquist frequency {nyquist}"
            )
        inside = np.abs(frequencies - center) <= half_width_hz
        out[name] = float(power[inside].sum())
    return out


def harmonic_bands(
    shaft_rate_hz: float, bearing: BearingGeometry | None = None
) -> dict[str, float]:
    """The bands of 5.14 step 2: three shaft harmonics, then the defect frequencies."""
    bands = {f"{k}x": k * shaft_rate_hz for k in (1, 2, 3)}
    if bearing is not None:
        bands.update(bearing.frequencies(shaft_rate_hz).model_dump())
    return bands


# Step 3: trend.


class MannKendallResult(BaseModel):
    """The Mann-Kendall statistic of one series."""

    model_config = ConfigDict(frozen=True)

    n: int
    #: Concordant pairs minus discordant pairs.
    s: int
    #: `s` over the number of pairs.
    tau: float
    #: Variance of `s` under no trend, with the tie correction.
    variance: float
    #: Two-sided p-value.
    p_value: float
    method: Literal["exact", "normal_approximation"]
    alpha: float
    trend: Literal["increasing", "decreasing", "none"]


def _sign_sum(y: Sequence[float]) -> int:
    values = np.asarray(y, dtype=float)
    total = 0
    for i in range(len(values) - 1):
        total += int(np.sign(values[i + 1 :] - values[i]).sum())
    return total


def _tie_counts(y: Sequence[float]) -> list[int]:
    counts: dict[float, int] = {}
    for value in y:
        counts[value] = counts.get(value, 0) + 1
    return [count for count in counts.values() if count > 1]


def _s_variance(n: int, ties: Sequence[int]) -> float:
    total = n * (n - 1) * (2 * n + 5)
    total -= sum(t * (t - 1) * (2 * t + 5) for t in ties)
    return total / 18


def _exact_two_sided(n: int, s: int) -> float:
    """P(|S| >= |s|) over all orderings of n distinct values.

    An ordering with k discordant pairs has S = n(n-1)/2 - 2k, and the number
    of orderings with k discordant pairs is counted by adding one value at a
    time: the value placed last can add 0 to m discordant pairs to an ordering
    of m values.
    """
    counts = [1]
    for m in range(1, n):
        grown = [0] * (len(counts) + m)
        for k, count in enumerate(counts):
            for extra in range(m + 1):
                grown[k + extra] += count
        counts = grown
    pairs = n * (n - 1) // 2
    total = sum(counts)
    extreme = sum(count for k, count in enumerate(counts) if abs(pairs - 2 * k) >= abs(s))
    return extreme / total


class MannKendall:
    """The Mann-Kendall test for a monotone trend.

    It compares every pair of values in time order and makes no assumption
    about their distribution. The null distribution is exact for a short
    series with no tie, and normal with the tie correction and a continuity
    correction otherwise.
    """

    def __init__(self, *, alpha: float = 0.05, exact_below_n: int = EXACT_BELOW_N) -> None:
        if not 0 < alpha < 1:
            raise PdmError(f"alpha must be inside (0, 1), got {alpha}")
        self.alpha = alpha
        self.exact_below_n = exact_below_n

    def test(self, values: FloatSeries) -> MannKendallResult:
        y = _floats(values, "values")
        n = len(y)
        if n < 3:
            raise InsufficientSamplesError(f"a trend test needs at least 3 values, got {n}")
        s = _sign_sum(y)
        ties = _tie_counts(y)
        variance = _s_variance(n, ties)
        pairs = n * (n - 1) // 2
        if n < self.exact_below_n and not ties:
            p_value = _exact_two_sided(n, s)
            method: Literal["exact", "normal_approximation"] = "exact"
        else:
            method = "normal_approximation"
            if variance <= 0 or s == 0:
                p_value = 1.0
            else:
                z = (s - math.copysign(1, s)) / math.sqrt(variance)
                p_value = 2 * (1 - NormalDist().cdf(abs(z)))
        trend: Literal["increasing", "decreasing", "none"] = "none"
        if p_value < self.alpha and s != 0:
            trend = "increasing" if s > 0 else "decreasing"
        return MannKendallResult(
            n=n,
            s=s,
            tau=s / pairs,
            variance=variance,
            p_value=min(1.0, p_value),
            method=method,
            alpha=self.alpha,
            trend=trend,
        )


class TheilSenFit(BaseModel):
    """The Theil-Sen line through one series."""

    model_config = ConfigDict(frozen=True)

    n: int
    #: The median of the slopes between every pair of points.
    slope: float
    #: The median of `value - slope * time`.
    intercept: float
    slope_lower: float
    slope_upper: float
    #: The median of `value - slope_lower * time`, and the same for the upper
    #: slope: the line of each bound through the same points.
    intercept_at_lower: float
    intercept_at_upper: float
    ci_level: float

    def level(self, time: float) -> float:
        """The fitted value at one time."""
        return self.intercept + self.slope * time

    def level_at_lower(self, time: float) -> float:
        """The value at one time on the line of the lower slope bound."""
        return self.intercept_at_lower + self.slope_lower * time

    def level_at_upper(self, time: float) -> float:
        """The value at one time on the line of the upper slope bound."""
        return self.intercept_at_upper + self.slope_upper * time

    @property
    def straddles_zero(self) -> bool:
        """Whether the slope interval holds zero."""
        return self.slope_lower <= 0 <= self.slope_upper


def _order_statistic(ordered: np.ndarray, rank: float) -> float:
    """The value at a one-based rank, interpolated between its neighbors."""
    clamped = min(max(rank, 1.0), float(ordered.size))
    below = math.floor(clamped)
    fraction = clamped - below
    value = float(ordered[below - 1])
    if fraction > 0 and below < ordered.size:
        value += fraction * (float(ordered[below]) - value)
    return value


class TheilSen:
    """The Theil-Sen slope and its rank-based confidence interval.

    The slope is the median of the slopes between every pair of points, so a
    minority of outliers cannot move it. The interval is read off the sorted
    pairwise slopes at ranks set by the variance of the Mann-Kendall
    statistic, and assumes nothing about the distribution of the values.
    """

    def __init__(self, *, ci_level: float = 0.95) -> None:
        if not 0 < ci_level < 1:
            raise PdmError(f"ci_level must be inside (0, 1), got {ci_level}")
        self.ci_level = ci_level

    def fit(self, times: FloatSeries, values: FloatSeries) -> TheilSenFit:
        x, y = _series(times, values)
        n = len(x)
        if n < MIN_TREND_POINTS:
            raise InsufficientSamplesError(
                f"a slope interval needs at least {MIN_TREND_POINTS} points, got {n}"
            )
        xs = np.asarray(x)
        ys = np.asarray(y)
        upper = np.triu_indices(n, k=1)
        slopes = np.sort((ys[upper[1]] - ys[upper[0]]) / (xs[upper[1]] - xs[upper[0]]))
        slope = float(np.median(slopes))
        intercept = float(np.median(ys - slope * xs))
        z = NormalDist().inv_cdf(0.5 + self.ci_level / 2)
        reach = z * math.sqrt(_s_variance(n, _tie_counts(y)))
        count = slopes.size
        if reach >= count:
            raise InsufficientSamplesError(
                f"{n} points give {count} pairwise slopes, too few for a {self.ci_level} interval"
            )
        lower = min(_order_statistic(slopes, (count - reach) / 2), slope)
        higher = max(_order_statistic(slopes, (count + reach) / 2 + 1), slope)
        return TheilSenFit(
            n=n,
            slope=slope,
            intercept=intercept,
            slope_lower=lower,
            slope_upper=higher,
            intercept_at_lower=float(np.median(ys - lower * xs)),
            intercept_at_upper=float(np.median(ys - higher * xs)),
            ci_level=self.ci_level,
        )


class OlsLine(BaseModel):
    """The least squares line through one series."""

    model_config = ConfigDict(frozen=True)

    n: int
    slope: float
    intercept: float
    slope_standard_error: float
    residual_sd: float


class OrdinaryLeastSquares:
    """The least squares slope, the parametric comparator of `TheilSen`.

    Time and value are centered on their means before the sums are taken, so
    a series stamped in seconds since an epoch does not lose digits to the
    size of its timestamps.
    """

    @staticmethod
    def fit(times: FloatSeries, values: FloatSeries) -> OlsLine:
        x, y = _series(times, values)
        n = len(x)
        if n < 3:
            raise InsufficientSamplesError(f"a line needs at least 3 points, got {n}")
        x_mean = math.fsum(x) / n
        y_mean = math.fsum(y) / n
        sxx = math.fsum((value - x_mean) ** 2 for value in x)
        sxy = math.fsum((a - x_mean) * (b - y_mean) for a, b in zip(x, y, strict=True))
        slope = sxy / sxx
        intercept = y_mean - slope * x_mean
        rss = math.fsum((b - intercept - slope * a) ** 2 for a, b in zip(x, y, strict=True))
        residual_sd = math.sqrt(rss / (n - 2))
        return OlsLine(
            n=n,
            slope=slope,
            intercept=intercept,
            slope_standard_error=residual_sd / math.sqrt(sxx),
            residual_sd=residual_sd,
        )


# Step 5: change detection.


class EwmaAlarm(BaseModel):
    """Where an EWMA of a residual first leaves its limits."""

    model_config = ConfigDict(frozen=True)

    #: Index into the monitored series of the first point outside the limits,
    #: or None when every point is inside.
    first_alarm_index: int | None
    direction: Literal["above", "below"] | None
    statistic: tuple[float, ...]
    ucl: tuple[float, ...]
    lcl: tuple[float, ...]
    center_line: float
    sigma_hat: float

    @property
    def change_index(self) -> int | None:
        """Where the shift behind the alarm most likely began.

        The statistic left the center line some points before it left the
        limits. The estimate is the last point, at or before the alarm, where
        the statistic stood on the far side of the center line from the
        alarm, or the first point when it never did. None with no alarm.
        """
        if self.first_alarm_index is None:
            return None
        index = self.first_alarm_index
        above = self.direction == "above"
        while index > 0 and (self.statistic[index] > self.center_line) == above:
            index -= 1
        return index


class EwmaResidual:
    """An EWMA chart on the duty-cycle-corrected residual (5.14 step 5).

    It reacts to a small sustained shift faster than a trend test collects
    enough pairs to call a slope.

    The center line is the baseline mean, and sigma is the mean moving range
    of the baseline over `2 / sqrt(pi)`, the expected range of two normal
    draws in units of sigma. The limits at point `t` are the center line plus
    and minus `L * sigma * sqrt(lam / (2 - lam) * (1 - (1 - lam) ** (2 * t)))`,
    which widen from the first point to their steady value.
    """

    def __init__(self, *, lam: float = 0.2, L: float = 3.0, min_baseline: int = 30) -> None:  # noqa: N803
        if not 0 < lam <= 1:
            raise PdmError(f"lambda must satisfy 0 < lambda <= 1, got {lam}")
        if not L > 0:
            raise PdmError(f"L must be positive, got {L}")
        self.lam = lam
        self.L = L
        self.min_baseline = max(2, min_baseline)

    def monitor(
        self,
        baseline: FloatSeries,
        series: FloatSeries,
        *,
        side: Literal["both", "above", "below"] = "both",
    ) -> EwmaAlarm:
        """Fit limits on `baseline`, then chart `series` against them.

        `side` names the limit that can alarm. A watch for a rise toward an
        upper limit has no use for a chance run below the center line.
        """
        reference = _floats(baseline, "baseline")
        if len(reference) < self.min_baseline:
            raise InsufficientSamplesError(
                f"an EWMA baseline needs {self.min_baseline} values, got {len(reference)}"
            )
        center = math.fsum(reference) / len(reference)
        ranges = [abs(b - a) for a, b in zip(reference, reference[1:], strict=False)]
        sigma = math.fsum(ranges) / len(ranges) / (2 / math.sqrt(math.pi))
        statistic: list[float] = []
        ucl: list[float] = []
        lcl: list[float] = []
        first: int | None = None
        direction: Literal["above", "below"] | None = None
        current = center
        steady = self.lam / (2 - self.lam)
        for t, value in enumerate(_floats(series, "series"), start=1):
            current = self.lam * value + (1 - self.lam) * current
            reach = self.L * sigma * math.sqrt(steady * (1 - (1 - self.lam) ** (2 * t)))
            statistic.append(current)
            ucl.append(center + reach)
            lcl.append(center - reach)
            if first is None and side != "below" and current > center + reach:
                first, direction = t - 1, "above"
            elif first is None and side != "above" and current < center - reach:
                first, direction = t - 1, "below"
        return EwmaAlarm(
            first_alarm_index=first,
            direction=direction,
            statistic=tuple(statistic),
            ucl=tuple(ucl),
            lcl=tuple(lcl),
            center_line=center,
            sigma_hat=sigma,
        )


# Step 4: time to threshold.

TimeToThresholdStatus = Literal["crossed", "bounded", "unbounded", "receding"]


class TimeToThresholdInterval(BaseModel):
    """How long until a trend reaches a limit, as an interval.

    `status` says which case holds.

    - `crossed`: the level is already at or past the limit. All three times are 0.
    - `bounded`: the whole slope interval points at the limit. `lower_s`,
      `point_s`, and `upper_s` are finite and ordered.
    - `unbounded`: the slope interval holds zero, so the data also supports a
      trend that never arrives. `upper_s` is None, which stands for no upper
      bound, and `point_s` is None, since the interval does not support one.
      `lower_s` is the time the steepest supported slope takes.
    - `receding`: the whole slope interval points away from the limit. No
      time is given.
    """

    model_config = ConfigDict(frozen=True)

    status: TimeToThresholdStatus
    point_s: float | None
    lower_s: float | None
    upper_s: float | None

    @property
    def unbounded(self) -> bool:
        return self.status == "unbounded"

    def contains(self, seconds: float) -> bool:
        """Whether a time from now, in seconds, is inside the interval."""
        if self.lower_s is None:
            return False
        if seconds < self.lower_s:
            return False
        return self.upper_s is None or seconds <= self.upper_s


class TimeToThreshold:
    """`tt = (limit - level_now) / slope`, with the slope's interval carried through.

    A slope interval that holds zero gives an interval with no upper bound,
    and no point estimate is printed for it (5.14 step 4, INV-PDM-1).

    A different slope through the same points is a different line, and it
    stands at a different level now. `level_at_lower` and `level_at_upper`
    are the level now on the line of each slope bound. Left out, each bound
    is taken from the one `level`, which reads the level as known exactly and
    gives an interval that is too narrow for a fitted line.
    """

    @staticmethod
    def estimate(
        level: float,
        slope: float,
        slope_lower: float,
        slope_upper: float,
        limit: float,
        *,
        level_at_lower: float | None = None,
        level_at_upper: float | None = None,
    ) -> TimeToThresholdInterval:
        low_level = level if level_at_lower is None else level_at_lower
        high_level = level if level_at_upper is None else level_at_upper
        for name, value in (
            ("level", level),
            ("slope", slope),
            ("limit", limit),
            ("level_at_lower", low_level),
            ("level_at_upper", high_level),
        ):
            if not math.isfinite(value):
                raise PdmError(f"{name} must be finite, got {value}")
        if not slope_lower <= slope <= slope_upper:
            raise PdmError(
                f"the slope {slope} is outside its own interval [{slope_lower}, {slope_upper}]"
            )
        gap = limit - level
        if gap == 0:
            return TimeToThresholdInterval(status="crossed", point_s=0.0, lower_s=0.0, upper_s=0.0)
        # Work toward the limit: a speed is a slope read in the direction of
        # the limit, and each speed has the gap its own line leaves.
        sign = 1.0 if gap > 0 else -1.0
        bounds = sorted(
            [
                (sign * slope_lower, sign * (limit - low_level)),
                (sign * slope_upper, sign * (limit - high_level)),
            ]
        )
        (slow, slow_gap), (fast, fast_gap) = bounds

        def time(speed: float, distance: float) -> float:
            # A line already past the limit is crossing now.
            return 0.0 if distance <= 0 else distance / speed

        if slope_lower <= 0 <= slope_upper:
            lower = time(fast, fast_gap) if fast > 0 else None
            return TimeToThresholdInterval(
                status="unbounded", point_s=None, lower_s=lower, upper_s=None
            )
        if fast < 0:
            return TimeToThresholdInterval(
                status="receding", point_s=None, lower_s=None, upper_s=None
            )
        point = sign * gap / (sign * slope)
        return TimeToThresholdInterval(
            status="bounded",
            point_s=point,
            lower_s=min(time(fast, fast_gap), point),
            upper_s=max(time(slow, slow_gap), point),
        )


# Step 4 on a curve: a ramp that may speed up.

#: Exponents the ramp fit tries: 0.5 to 4.0 in steps of 0.1. Below 1 the rise
#: slows, at 1 it is a straight ramp, above 1 it speeds up.
RAMP_EXPONENTS: tuple[float, ...] = tuple(round(0.5 + 0.1 * step, 1) for step in range(36))

#: Onsets the ramp fit tries, evenly spaced from the first time of the window.
RAMP_ONSETS = 64


class RampFit(BaseModel):
    """A power-law ramp fitted to a series, and when it reaches a limit.

    The curve is flat at `center` until `onset_ts`, and from there

        level(t) = center + scale * ((t - onset_ts) / time_unit_s) ** exponent

    `time_to_threshold` counts from the last time of the series. Its interval
    is every crossing time of a curve the data supports at `ci_level`: a
    profile region over the onset, the exponent, and the scale. Its statuses
    read as they do for a line, with one difference in `unbounded`: the
    region holds a curve that never rises toward the limit.
    """

    model_config = ConfigDict(frozen=True)

    onset_ts: float
    exponent: float
    #: The rise one `time_unit_s` after the onset. Its sign is the direction
    #: of the limit when the fit points at it.
    scale: float
    #: The length of the fitted window, which the exponent is taken against.
    time_unit_s: float
    center: float
    residual_sum_squares: float
    n_samples: int
    ci_level: float
    #: True when a supported curve has the smallest or the largest exponent
    #: tried. The interval is then cut where the exponents stop.
    exponent_at_edge: bool
    time_to_threshold: TimeToThresholdInterval

    def level(self, time: float) -> float:
        """The fitted level at `time`."""
        elapsed = (time - self.onset_ts) / self.time_unit_s
        if elapsed <= 0:
            return self.center
        return self.center + self.scale * elapsed**self.exponent


class PowerRamp:
    """A ramp from an onset, `scale * (t - onset) ** exponent`, fitted by least squares.

    A straight line is late on wear that speeds up, and a line through the
    quiet stretch before a fault is late on any ramp. This model holds both:
    the onset and the exponent are fitted with the scale.

    For each onset and exponent tried, the best scale has a closed form, so
    the fit is a search over a fixed grid and uses no iterative solver. The
    interval is a profile region. A curve is supported when its sum of squares
    is at most `best * (1 + z**2 / (n - 3))`, with `z` the normal quantile of
    `ci_level`. The interval runs from the earliest crossing of a supported
    curve to the latest. Within one onset and exponent the supported scales
    are an interval, which is taken exactly.

    Two assumptions carry the interval. The wear follows a power law from one
    onset, which is the shape `F-MECH-BEARING` declares. The noise has one
    spread and no memory from reading to reading.
    """

    def __init__(
        self,
        *,
        ci_level: float = 0.95,
        exponents: Sequence[float] = RAMP_EXPONENTS,
        onsets: int = RAMP_ONSETS,
    ) -> None:
        if not 0 < ci_level < 1:
            raise PdmError(f"ci_level must be inside (0, 1), got {ci_level}")
        if not exponents or any(not exponent > 0 for exponent in exponents):
            raise PdmError("every ramp exponent must be positive")
        if onsets < 1:
            raise PdmError(f"onsets must be at least 1, got {onsets}")
        self.ci_level = ci_level
        self.exponents = tuple(sorted(float(exponent) for exponent in exponents))
        self.onsets = onsets

    def fit(
        self, times: FloatSeries, values: FloatSeries, limit: float, *, center: float = 0.0
    ) -> RampFit:
        """Fit the ramp to a series that stands at `center` before its onset."""
        x, y = _series(times, values)
        n = len(x)
        if n < MIN_TREND_POINTS:
            raise InsufficientSamplesError(
                f"a ramp fit needs at least {MIN_TREND_POINTS} points, got {n}"
            )
        if not math.isfinite(limit) or not math.isfinite(center):
            raise PdmError("limit and center must be finite")
        if limit == center:
            raise PdmError("the limit is the level the series starts from")
        # Work toward the limit, on a clock that runs from 0 to 1 over the window.
        sign = 1.0 if limit > center else -1.0
        span = x[-1] - x[0]
        clock = (np.asarray(x) - x[0]) / span
        rise = sign * (np.asarray(y) - center)
        target = sign * (limit - center)
        onsets = np.arange(self.onsets) / self.onsets
        elapsed = np.maximum(clock[None, :] - onsets[:, None], 0.0)
        total = float(rise @ rise)
        # One row per onset, one column per exponent. The last reading is
        # after every onset tried, so no curve is zero at every reading.
        squares = np.empty((self.onsets, len(self.exponents)))
        products = np.empty_like(squares)
        for column, exponent in enumerate(self.exponents):
            curve = elapsed**exponent
            squares[:, column] = np.einsum("ij,ij->i", curve, curve)
            products[:, column] = curve @ rise
        scales = products / squares
        misfit = np.maximum(total - products**2 / squares, 0.0)
        best = np.unravel_index(int(np.argmin(misfit)), misfit.shape)
        z = NormalDist().inv_cdf(0.5 + self.ci_level / 2)
        ceiling = float(misfit[best]) * (1.0 + z * z / (n - 3))
        supported = misfit <= ceiling
        reach = np.sqrt(np.where(supported, (ceiling - misfit) / squares, 0.0))
        fastest, slowest = scales + reach, scales - reach
        onset_grid = np.broadcast_to(onsets[:, None], misfit.shape)
        inverse = 1.0 / np.broadcast_to(np.asarray(self.exponents)[None, :], misfit.shape)

        def crossing(scale: npt.NDArray[np.float64]) -> npt.NDArray[np.float64]:
            # On the 0 to 1 clock. A scale that does not rise never crosses.
            rising = scale > 0
            with np.errstate(over="ignore"):
                return np.where(
                    rising,
                    onset_grid + (target / np.where(rising, scale, 1.0)) ** inverse,
                    math.inf,
                )

        earliest = float(np.min(np.where(supported, crossing(fastest), math.inf)))
        latest = float(np.max(np.where(supported, crossing(slowest), -math.inf)))
        point = float(crossing(scales)[best])

        def ahead(at: float) -> float:
            # From the 0 to 1 clock to seconds after the last reading.
            return max(0.0, (at - 1.0) * span)

        if not math.isfinite(earliest):
            interval = TimeToThresholdInterval(
                status="receding", point_s=None, lower_s=None, upper_s=None
            )
        elif not math.isfinite(latest):
            interval = TimeToThresholdInterval(
                status="unbounded", point_s=None, lower_s=ahead(earliest), upper_s=None
            )
        elif point <= 1.0:
            interval = TimeToThresholdInterval(
                status="crossed", point_s=0.0, lower_s=0.0, upper_s=0.0
            )
        else:
            interval = TimeToThresholdInterval(
                status="bounded",
                point_s=ahead(point),
                lower_s=ahead(earliest),
                upper_s=ahead(latest),
            )
        edges = supported[:, 0].any() or supported[:, -1].any()
        return RampFit(
            onset_ts=x[0] + float(onsets[best[0]]) * span,
            exponent=self.exponents[best[1]],
            scale=sign * float(scales[best]),
            time_unit_s=span,
            center=center,
            residual_sum_squares=float(misfit[best]),
            n_samples=n,
            ci_level=self.ci_level,
            exponent_at_edge=bool(edges),
            time_to_threshold=interval,
        )


# Step 7: the prediction.


class PdmConfig(BaseModel):
    """The `pdm:` settings a prediction reads (6.8)."""

    model_config = ConfigDict(frozen=True)

    alpha: float = Field(default=0.05, gt=0, lt=1)
    exact_below_n: int = Field(default=EXACT_BELOW_N, ge=3)
    ci_level: float = Field(default=0.95, gt=0, lt=1)
    planning_horizon_days: float = Field(default=30.0, gt=0)

    @property
    def planning_horizon_s(self) -> float:
        return self.planning_horizon_days * 86400.0


class PdmPrediction(BaseModel):
    """One `pdm.prediction.v1` record.

    Every time is sim time in seconds. `time_to_threshold` counts from
    `predicted_at`, and `crossing_lower_ts` and `crossing_upper_ts` are the
    same interval as instants. `crossing_upper_ts` is None when the interval
    has no upper bound.
    """

    model_config = ConfigDict(frozen=True)

    subject: Literal["pdm.prediction.v1"] = "pdm.prediction.v1"
    device_id: str
    channel_id: str
    predicted_at: float
    window_start: float
    n_samples: int
    level: float
    limit: float
    slope_per_s: float
    slope_lower_per_s: float
    slope_upper_per_s: float
    ci_level: float
    mann_kendall: MannKendallResult
    ols_slope_per_s: float
    time_to_threshold: TimeToThresholdInterval
    crossing_lower_ts: float | None
    crossing_upper_ts: float | None
    #: True when the whole interval ends inside the planning horizon, which is
    #: when a work order is worth raising.
    inside_planning_horizon: bool


def predict(
    times: FloatSeries,
    values: FloatSeries,
    *,
    limit: float,
    device_id: str,
    channel_id: str,
    config: PdmConfig | None = None,
) -> PdmPrediction:
    """Trend one corrected series and say when it reaches `limit`.

    `values` is the health signal after duty-cycle correction, and `limit` is
    in the same unit. The level is the Theil-Sen line at the last time, which
    one noisy last reading does not move. Each end of the interval is taken
    on the line of its own slope bound through the same points.
    """
    settings = config or PdmConfig()
    x, y = _series(times, values)
    trend = MannKendall(alpha=settings.alpha, exact_below_n=settings.exact_below_n).test(y)
    line = TheilSen(ci_level=settings.ci_level).fit(x, y)
    ols = OrdinaryLeastSquares.fit(x, y)
    now = x[-1]
    level = line.level(now)
    interval = TimeToThreshold.estimate(
        level,
        line.slope,
        line.slope_lower,
        line.slope_upper,
        limit,
        level_at_lower=line.level_at_lower(now),
        level_at_upper=line.level_at_upper(now),
    )
    lower_ts = None if interval.lower_s is None else now + interval.lower_s
    upper_ts = None if interval.upper_s is None else now + interval.upper_s
    return PdmPrediction(
        device_id=device_id,
        channel_id=channel_id,
        predicted_at=now,
        window_start=x[0],
        n_samples=len(x),
        level=level,
        limit=limit,
        slope_per_s=line.slope,
        slope_lower_per_s=line.slope_lower,
        slope_upper_per_s=line.slope_upper,
        ci_level=line.ci_level,
        mann_kendall=trend,
        ols_slope_per_s=ols.slope,
        time_to_threshold=interval,
        crossing_lower_ts=lower_ts,
        crossing_upper_ts=upper_ts,
        inside_planning_horizon=(
            interval.upper_s is not None and interval.upper_s <= settings.planning_horizon_s
        ),
    )


class PdmRampPrediction(BaseModel):
    """One `pdm.prediction.v1` record from the ramp model.

    The times read as they do on `PdmPrediction`. In place of a slope and its
    interval the record carries the fitted onset and exponent.
    """

    model_config = ConfigDict(frozen=True)

    subject: Literal["pdm.prediction.v1"] = "pdm.prediction.v1"
    model: Literal["power_ramp"] = "power_ramp"
    device_id: str
    channel_id: str
    predicted_at: float
    window_start: float
    n_samples: int
    #: The fitted curve at `predicted_at`.
    level: float
    limit: float
    onset_ts: float
    exponent: float
    #: True when the interval is cut where the exponents tried stop.
    exponent_at_edge: bool
    ci_level: float
    time_to_threshold: TimeToThresholdInterval
    crossing_lower_ts: float | None
    crossing_upper_ts: float | None
    inside_planning_horizon: bool


def predict_ramp(
    times: FloatSeries,
    values: FloatSeries,
    *,
    limit: float,
    device_id: str,
    channel_id: str,
    center: float = 0.0,
    config: PdmConfig | None = None,
) -> PdmRampPrediction:
    """Fit a ramp to one corrected series and say when it reaches `limit`.

    `values` is the whole watched series, quiet stretch included: the ramp
    finds its own onset. `center` is the level the series stands at before
    the onset.
    """
    settings = config or PdmConfig()
    fit = PowerRamp(ci_level=settings.ci_level).fit(times, values, limit, center=center)
    now = float(times[-1])
    interval = fit.time_to_threshold
    return PdmRampPrediction(
        device_id=device_id,
        channel_id=channel_id,
        predicted_at=now,
        window_start=float(times[0]),
        n_samples=fit.n_samples,
        level=fit.level(now),
        limit=limit,
        onset_ts=fit.onset_ts,
        exponent=fit.exponent,
        exponent_at_edge=fit.exponent_at_edge,
        ci_level=fit.ci_level,
        time_to_threshold=interval,
        crossing_lower_ts=None if interval.lower_s is None else now + interval.lower_s,
        crossing_upper_ts=None if interval.upper_s is None else now + interval.upper_s,
        inside_planning_horizon=(
            interval.upper_s is not None and interval.upper_s <= settings.planning_horizon_s
        ),
    )


class TrendAssessment(BaseModel):
    """What the statistical baseline says of one corrected series."""

    model_config = ConfigDict(frozen=True)

    #: Index into the monitored series of the EWMA alarm, or None with none.
    alarm_index: int | None
    #: Index the trend was fitted from: the change the alarm points back to.
    change_index: int | None
    #: None until there is an alarm and enough points after the change.
    prediction: PdmPrediction | None


class RampAssessment(BaseModel):
    """What the ramp model says of one corrected series."""

    model_config = ConfigDict(frozen=True)

    #: Index into the monitored series of the EWMA alarm, or None with none.
    alarm_index: int | None
    #: Index the alarm points back to as the change. The ramp fits its own onset.
    change_index: int | None
    #: None until there is an alarm and enough points after the change.
    prediction: PdmRampPrediction | None


def _alarm(
    baseline: FloatSeries, values: Sequence[float], limit: float, ewma: EwmaResidual | None
) -> tuple[EwmaAlarm, float]:
    """The EWMA alarm toward the limit, and the level the baseline stands at."""
    reference = _floats(baseline, "baseline")
    center = math.fsum(reference) / len(reference) if reference else 0.0
    alarm = (ewma or EwmaResidual()).monitor(
        reference, values, side="above" if limit > center else "below"
    )
    return alarm, center


def assess(
    baseline: FloatSeries,
    times: FloatSeries,
    values: FloatSeries,
    *,
    limit: float,
    device_id: str,
    channel_id: str,
    config: PdmConfig | None = None,
    ewma: EwmaResidual | None = None,
) -> TrendAssessment:
    """Detect a change in a corrected series, then trend what came after it.

    The trend is fitted from the change the EWMA alarm points back to, and
    not from the start of the series. A line through the quiet stretch before
    a fault and the rise after it has a slope below the rise, and it reaches
    the limit late. Only an alarm on the side of the limit counts: a watch
    for a rise is not started by a chance run of low readings.

    The line is straight. On a fault that accelerates, it is late as well:
    the true crossing comes before the interval this gives. `assess_ramp`
    fits a curve in its place.
    """
    x, y = _series(times, values)
    alarm, _ = _alarm(baseline, y, limit, ewma)
    change = alarm.change_index
    if change is None or len(x) - change < MIN_TREND_POINTS:
        return TrendAssessment(
            alarm_index=alarm.first_alarm_index, change_index=change, prediction=None
        )
    prediction = predict(
        x[change:],
        y[change:],
        limit=limit,
        device_id=device_id,
        channel_id=channel_id,
        config=config,
    )
    return TrendAssessment(
        alarm_index=alarm.first_alarm_index, change_index=change, prediction=prediction
    )


def assess_ramp(
    baseline: FloatSeries,
    times: FloatSeries,
    values: FloatSeries,
    *,
    limit: float,
    device_id: str,
    channel_id: str,
    config: PdmConfig | None = None,
    ewma: EwmaResidual | None = None,
) -> RampAssessment:
    """Detect a change in a corrected series, then fit a ramp to all of it.

    The alarm and the wait are those of `assess`: no prediction until the
    EWMA alarms toward the limit and enough points follow the change. The
    fit then takes the whole series, quiet stretch included, because the ramp
    has its own onset. The level before the onset is the baseline's mean.
    """
    x, y = _series(times, values)
    alarm, center = _alarm(baseline, y, limit, ewma)
    change = alarm.change_index
    if change is None or len(x) - change < MIN_TREND_POINTS:
        return RampAssessment(
            alarm_index=alarm.first_alarm_index, change_index=change, prediction=None
        )
    prediction = predict_ramp(
        x,
        y,
        limit=limit,
        device_id=device_id,
        channel_id=channel_id,
        center=center,
        config=config,
    )
    return RampAssessment(
        alarm_index=alarm.first_alarm_index, change_index=change, prediction=prediction
    )


# Step 6: the bakeoff.


class IsolationForestDetector:
    """An isolation forest over feature vectors, the learned detector of step 6.

    Each tree splits a subsample on a random feature at a random value until
    every point stands alone. A point that few splits isolate is unlike the
    rest, and its score is near 1. A point as deep as the average is near 0.5.

    Every draw comes from the generator the caller passes, so a fit is a
    function of its seed and its rows (D-04). The trees are plain arrays and
    the fit runs on one thread.
    """

    def __init__(self, *, n_trees: int = 100, subsample: int = 256) -> None:
        if n_trees < 1 or subsample < 2:
            raise PdmError("an isolation forest needs at least 1 tree and a subsample of 2")
        self.n_trees = n_trees
        self.subsample = subsample
        self._trees: list[list[tuple[int, float, int, int, int]]] = []
        self._size = 0

    def fit(self, rows: FloatRows, rng: np.random.Generator) -> None:
        data = np.asarray(rows, dtype=float)
        if data.ndim != 2 or data.shape[0] < 2:
            raise InsufficientSamplesError("an isolation forest needs at least two rows")
        self._size = min(self.subsample, data.shape[0])
        height = math.ceil(math.log2(self._size))
        self._trees = []
        for _ in range(self.n_trees):
            chosen = rng.choice(data.shape[0], size=self._size, replace=False)
            nodes: list[tuple[int, float, int, int, int]] = []
            self._grow(data[chosen], 0, height, rng, nodes)
            self._trees.append(nodes)

    def _grow(
        self,
        data: np.ndarray,
        depth: int,
        height: int,
        rng: np.random.Generator,
        nodes: list[tuple[int, float, int, int, int]],
    ) -> int:
        """Append the subtree of `data` and return the index of its root.

        A node is (feature, split, left, right, size). A leaf has feature -1
        and carries the number of rows that reached it.
        """
        index = len(nodes)
        nodes.append((-1, 0.0, -1, -1, int(data.shape[0])))
        if depth >= height or data.shape[0] <= 1:
            return index
        spans = data.max(axis=0) - data.min(axis=0)
        open_features = np.flatnonzero(spans > 0)
        if open_features.size == 0:
            return index
        feature = int(open_features[int(rng.integers(open_features.size))])
        low = float(data[:, feature].min())
        split = low + float(rng.random()) * float(spans[feature])
        goes_left = data[:, feature] < split
        left = self._grow(data[goes_left], depth + 1, height, rng, nodes)
        right = self._grow(data[~goes_left], depth + 1, height, rng, nodes)
        nodes[index] = (feature, split, left, right, int(data.shape[0]))
        return index

    def artifact(self) -> bytes:
        """The fitted forest as bytes: the same bytes for the same seed and rows.

        Each split is written in the hexadecimal form of its float, so no
        digit is rounded on the way out. The model registry pins the sha256
        of these bytes.
        """
        if not self._trees:
            raise PdmError("artifact needs a fitted forest")
        body = {
            "n_trees": self.n_trees,
            "subsample": self.subsample,
            "size": self._size,
            "trees": [
                [
                    [feature, float(split).hex(), left, right, size]
                    for feature, split, left, right, size in tree
                ]
                for tree in self._trees
            ],
        }
        return json.dumps(body, sort_keys=True, separators=(",", ":")).encode("ascii")

    def score(self, rows: FloatRows) -> tuple[float, ...]:
        """The anomaly score of each row, in (0, 1). Higher is more unusual."""
        if not self._trees:
            raise PdmError("score needs a fitted forest")
        data = np.asarray(rows, dtype=float)
        normal = _average_path_length(self._size)
        scores = []
        for row in data:
            depth = math.fsum(self._path_length(tree, row) for tree in self._trees)
            scores.append(2.0 ** (-(depth / len(self._trees)) / normal))
        return tuple(scores)

    @staticmethod
    def _path_length(tree: list[tuple[int, float, int, int, int]], row: np.ndarray) -> float:
        index = 0
        depth = 0
        while True:
            feature, split, left, right, size = tree[index]
            if feature < 0:
                return depth + _average_path_length(size)
            index = left if row[feature] < split else right
            depth += 1


def _average_path_length(n: int) -> float:
    """The mean depth of an unsuccessful search in a binary search tree of n keys.

    It stands in for the depth a leaf holding n rows would have reached had
    the tree kept splitting.
    """
    if n <= 1:
        return 0.0
    if n == 2:
        return 1.0
    harmonic = math.log(n - 1) + 0.5772156649015329
    return 2 * harmonic - 2 * (n - 1) / n


class Incident(BaseModel):
    """One labeled series a detector is scored on.

    `onset_index` is the first sample at which the fault can be detected, or
    None for a fault-free series. `failure_index` is the sample at which the
    fault becomes a functional failure, so the gap between the two is the
    P-F interval in samples.
    """

    model_config = ConfigDict(frozen=True)

    incident_id: str
    onset_index: int | None = None
    failure_index: int | None = None
    n_samples: int = Field(ge=1)
    sample_period_s: float = Field(gt=0)


class DetectorReport(BaseModel):
    """How one detector did over a set of labeled incidents."""

    model_config = ConfigDict(frozen=True)

    detector_id: str
    n_faulted: int
    n_fault_free: int
    #: Faulted series with an alarm at or after onset, over faulted series.
    detection_rate: float
    #: Alarms before onset or on a fault-free series.
    false_alarms: int
    #: False alarms per device-week of fault-free time. None with no such time.
    fp_per_device_week: float | None
    #: Seconds from onset to alarm, over the detected faults. None with none.
    mttd_p50_s: float | None
    mttd_p90_s: float | None
    #: Seconds from alarm to failure, the warning the alarm gives. None with none.
    prognostic_horizon_p50_s: float | None
    #: Faults never detected, which the latency figures leave out.
    censored_n: int


def _percentile(values: Sequence[float], q: float) -> float | None:
    if not values:
        return None
    return float(np.percentile(np.asarray(values, dtype=float), q))


def bakeoff(
    incidents: Sequence[Incident], alarms: Mapping[str, Mapping[str, int | None]]
) -> tuple[DetectorReport, ...]:
    """Score every detector on the same labeled incidents (5.14 step 6).

    `alarms` maps a detector id to the index of its first alarm on each
    incident, or None where it raised none. The reports come back sorted by
    detector id, one per detector, whichever of them did best: the table is
    published either way.

    An alarm before onset is a false alarm and does not count as a detection.
    """
    reports = []
    for detector_id in sorted(alarms):
        raised = alarms[detector_id]
        missing = [i.incident_id for i in incidents if i.incident_id not in raised]
        if missing:
            raise PdmError(f"detector {detector_id!r} has no result for {missing}")
        latencies: list[float] = []
        horizons: list[float] = []
        false_alarms = 0
        detected = 0
        clean_seconds = 0.0
        faulted = [i for i in incidents if i.onset_index is not None]
        for incident in incidents:
            alarm = raised[incident.incident_id]
            onset = incident.onset_index
            clean_samples = incident.n_samples if onset is None else onset
            clean_seconds += clean_samples * incident.sample_period_s
            if alarm is None:
                continue
            if onset is None or alarm < onset:
                false_alarms += 1
                continue
            detected += 1
            latencies.append((alarm - onset) * incident.sample_period_s)
            if incident.failure_index is not None:
                horizons.append((incident.failure_index - alarm) * incident.sample_period_s)
        weeks = clean_seconds / (7 * 86400.0)
        reports.append(
            DetectorReport(
                detector_id=detector_id,
                n_faulted=len(faulted),
                n_fault_free=len(incidents) - len(faulted),
                detection_rate=detected / len(faulted) if faulted else 0.0,
                false_alarms=false_alarms,
                fp_per_device_week=false_alarms / weeks if weeks > 0 else None,
                mttd_p50_s=_percentile(latencies, 50),
                mttd_p90_s=_percentile(latencies, 90),
                prognostic_horizon_p50_s=_percentile(horizons, 50),
                censored_n=len(faulted) - detected,
            )
        )
    return tuple(reports)
