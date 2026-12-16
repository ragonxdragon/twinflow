"""Twin against reality: calibration in, divergence out, accepted changes back.

docs/design/twin-core.md sections 3.12, 5.14, and 5.15 specify the two halves,
and requirement 6 asks for both directions of the connector.

**Reality to twin.** `calibrate` fits a declared family to observed durations by
maximum likelihood, shrinks the estimate toward the configured prior with weight
`n / (n + pseudocount)`, runs a Pettitt change-point test on the series, and
accepts only a step inside `max_parameter_step_pct` with a relative standard
error under `max_relative_se`. An accepted estimate carries a JSON Patch against
the facility document, which is the write-back the bridge applies with its audit
trail. A rejected one carries the reason.

**Twin to reality.** `DivergenceMonitor` holds one paired signal: the twin's
predictive distribution, taken from a replication ensemble rather than a point,
against what was observed. Each window gets a standardized residual, an EWMA
with lambda 0.2 and three-sigma asymptotic limits, and a two-sided tabular CUSUM
with k = 0.5 and h = 5. Crossing either limit makes the state `diverged`, and the
finding it produces carries the evidence and the next tool to call.

The EWMA and CUSUM constants are the NIST/SEMATECH e-Handbook's (sections
6.3.2.4 and 6.3.2.3). The hard rule of 5.14 holds by construction: nothing here
takes a ground-truth parameter as input, because the only inputs are observed
values and the config's own prior.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Literal

Family = Literal["lognormal", "exponential", "gamma"]
State = Literal["in_control", "warning", "diverged"]

#: Section 5.15's default EWMA weight, and the e-Handbook's usual limit width.
EWMA_LAMBDA = 0.2
EWMA_L = 3.0
#: The e-Handbook's tabular CUSUM defaults in standard deviation units.
CUSUM_K = 0.5
CUSUM_H = 5.0
#: Below this |z| a window is in control; between it and the limit, warning.
WARNING_Z = 2.0


class ReconcileError(ValueError):
    """An observation window the estimators cannot be applied to."""


# ------------------------------------------------------------------ calibration


@dataclass(frozen=True)
class SyncPolicy:
    """The `sync.*` keys section 5.14 reads, with the defaults it names."""

    shrinkage_pseudocount: float = 30.0
    max_parameter_step_pct: float = 25.0
    max_relative_se: float = 0.10
    changepoint_alpha: float = 0.05


@dataclass(frozen=True)
class ParameterEstimate:
    """Section 3.12. `estimate` is the central value of the fitted family in
    seconds: the median for lognormal, the mean for exponential and gamma,
    which is what `DistributionSpec.scale_s` means for each after conversion."""

    parameter_path: str
    family: Family
    estimate: float
    std_error: float
    n_observations: int
    prior: float
    fitted: float
    shape: float | None
    estimator: Literal["mle", "bayes_shrunk"]
    changepoint_detected: bool
    changepoint_p: float
    accepted: bool
    rejection_reason: str | None

    def config_patch(self) -> list[dict[str, object]]:
        """RFC 6902 operations the bridge applies, empty when not accepted."""
        if not self.accepted:
            return []
        ops: list[dict[str, object]] = [
            {"op": "replace", "path": f"{self.parameter_path}/scale_s", "value": self.estimate}
        ]
        if self.shape is not None:
            ops.append(
                {"op": "replace", "path": f"{self.parameter_path}/shape", "value": self.shape}
            )
        return ops


def _digamma(x: float) -> float:
    """psi(x) by recurrence to x >= 10, then the asymptotic series to x^-8."""
    result = 0.0
    while x < 10.0:
        result -= 1.0 / x
        x += 1.0
    inv = 1.0 / x
    inv2 = inv * inv
    return (
        result
        + math.log(x)
        - 0.5 * inv
        - inv2 * (1 / 12 - inv2 * (1 / 120 - inv2 * (1 / 252 - inv2 / 240)))
    )


def _trigamma(x: float) -> float:
    result = 0.0
    while x < 10.0:
        result += 1.0 / (x * x)
        x += 1.0
    inv = 1.0 / x
    inv2 = inv * inv
    return (
        result
        + inv
        + inv2 / 2
        + inv * inv2 * (1 / 6 - inv2 * (1 / 30 - inv2 * (1 / 42 - inv2 / 30)))
    )


def fit(values: Sequence[float], family: Family) -> tuple[float, float, float | None]:
    """Maximum likelihood: (central value, its standard error, shape or None).

    Lognormal: median exp(mu) with the delta-method error exp(mu) * sigma / sqrt(n),
    shape sigma, the parameterization `DistributionSpec` uses. Exponential: the
    mean with error mean / sqrt(n). Gamma: Minka's (2002) fixed-point Newton on
    the shape, the mean with error mean / sqrt(n * shape), and the shape.
    """
    n = len(values)
    if n < 2:
        raise ReconcileError(f"{n} observations; a fit needs at least two")
    if any(v <= 0 for v in values):
        raise ReconcileError("a duration is strictly positive")
    if family == "lognormal":
        logs = [math.log(v) for v in values]
        mu = math.fsum(logs) / n
        sigma = math.sqrt(math.fsum((x - mu) ** 2 for x in logs) / n)
        median = math.exp(mu)
        return median, median * sigma / math.sqrt(n), sigma
    mean = math.fsum(values) / n
    if family == "exponential":
        return mean, mean / math.sqrt(n), None
    s = math.log(mean) - math.fsum(math.log(v) for v in values) / n
    if s <= 0:
        raise ReconcileError("every observation is equal; a gamma shape is unbounded")
    shape = (3 - s + math.sqrt((s - 3) ** 2 + 24 * s)) / (12 * s)
    for _ in range(50):
        step = (math.log(shape) - _digamma(shape) - s) / (1 / shape - _trigamma(shape))
        shape -= step
        if abs(step) < 1e-12 * shape:
            break
    return mean, mean / math.sqrt(n * shape), shape


def pettitt(values: Sequence[float]) -> tuple[int, float]:
    """Pettitt's (1979) change-point test: the split index and its p-value.

    U_t = sum over i <= t < j of sign(x_j - x_i), K = max |U_t|, and the
    approximate p = 2 exp(-6 K^2 / (n^3 + n^2)), capped at 1.
    """
    n = len(values)
    if n < 3:
        return 0, 1.0
    sign = [[(values[j] > values[i]) - (values[j] < values[i]) for j in range(n)] for i in range(n)]
    best_k, best_t, u = 0, 0, 0
    for t in range(n - 1):
        # Moving t to the left half adds its pairs with the right half and
        # removes its pairs with the left half it was on the right side of.
        u += sum(sign[t][j] for j in range(t + 1, n)) - sum(sign[i][t] for i in range(t))
        if abs(u) > best_k:
            best_k, best_t = abs(u), t + 1
    p = min(1.0, 2.0 * math.exp(-6.0 * best_k**2 / (n**3 + n**2)))
    return best_t, p


def calibrate(
    parameter_path: str,
    observed: Sequence[float],
    *,
    family: Family,
    prior: float,
    policy: SyncPolicy | None = None,
) -> ParameterEstimate:
    """One parameter through the five steps of section 5.14."""
    policy = policy or SyncPolicy()
    n = len(observed)
    fitted, se, shape = fit(observed, family)
    weight = n / (n + policy.shrinkage_pseudocount)
    estimate = weight * fitted + (1 - weight) * prior
    shrunk_se = weight * se
    _, p = pettitt(observed)
    changepoint = p < policy.changepoint_alpha

    reason = None
    step_pct = 100.0 * abs(estimate - prior) / prior
    if changepoint:
        reason = (
            f"a change point at p = {p:.4f}; a process shift is flagged rather than averaged in"
        )
    elif step_pct > policy.max_parameter_step_pct:
        reason = f"a {step_pct:.1f} % step exceeds {policy.max_parameter_step_pct} %"
    elif shrunk_se / estimate > policy.max_relative_se:
        reason = (
            f"relative standard error {shrunk_se / estimate:.3f} exceeds {policy.max_relative_se}"
        )
    return ParameterEstimate(
        parameter_path=parameter_path,
        family=family,
        estimate=estimate,
        std_error=shrunk_se,
        n_observations=n,
        prior=prior,
        fitted=fitted,
        shape=shape,
        estimator="bayes_shrunk",
        changepoint_detected=changepoint,
        changepoint_p=p,
        accepted=reason is None,
        rejection_reason=reason,
    )


# ------------------------------------------------------------------- divergence


@dataclass(frozen=True)
class DivergenceSignal:
    """Section 3.12, one window of one paired signal."""

    signal_id: str
    window: int
    predicted_mean: float
    predicted_sd: float
    observed: float
    standardized_residual: float
    ewma: float
    ewma_limit: float
    cusum_high: float
    cusum_low: float
    state: State


@dataclass(frozen=True)
class DivergenceFinding:
    """The payload the LSS engine wraps as a `TWIN_DIVERGENCE` finding."""

    signal_id: str
    window: int
    severity: Literal["warning", "critical"]
    evidence: DivergenceSignal
    suggested_next_tool: Literal["recalibrate", "investigate_assignable_cause"]
    finding_type: str = "TWIN_DIVERGENCE"


@dataclass
class DivergenceMonitor:
    """EWMA and two-sided CUSUM over standardized residuals of one signal."""

    signal_id: str
    ewma_lambda: float = EWMA_LAMBDA
    _ewma: float = 0.0
    _high: float = 0.0
    _low: float = 0.0
    _window: int = 0
    history: list[DivergenceSignal] = field(default_factory=list)

    def ewma_limit(self, window: int) -> float:
        """The exact, not asymptotic, limit at window `window` (1-based)."""
        lam = self.ewma_lambda
        return EWMA_L * math.sqrt(lam / (2 - lam) * (1 - (1 - lam) ** (2 * window)))

    def observe(self, predicted: Sequence[float], observed: float) -> DivergenceSignal:
        """One window: the ensemble's predictions and the value reality produced."""
        if len(predicted) < 2:
            raise ReconcileError("a predictive distribution needs at least two replications")
        mean = math.fsum(predicted) / len(predicted)
        sd = math.sqrt(math.fsum((x - mean) ** 2 for x in predicted) / (len(predicted) - 1))
        if sd == 0:
            raise ReconcileError("the replications agree exactly, so no residual is defined")
        z = (observed - mean) / sd
        self._window += 1
        lam = self.ewma_lambda
        self._ewma = lam * z + (1 - lam) * self._ewma
        self._high = max(0.0, self._high + z - CUSUM_K)
        self._low = max(0.0, self._low - z - CUSUM_K)
        limit = self.ewma_limit(self._window)
        if abs(self._ewma) > limit or max(self._high, self._low) > CUSUM_H:
            state: State = "diverged"
        elif abs(z) > WARNING_Z:
            state = "warning"
        else:
            state = "in_control"
        signal = DivergenceSignal(
            signal_id=self.signal_id,
            window=self._window,
            predicted_mean=mean,
            predicted_sd=sd,
            observed=observed,
            standardized_residual=z,
            ewma=self._ewma,
            ewma_limit=limit,
            cusum_high=self._high,
            cusum_low=self._low,
            state=state,
        )
        self.history.append(signal)
        return signal

    def finding(self, *, input_changed: bool = False) -> DivergenceFinding | None:
        """A finding for the latest window when it diverged, else None.

        Section 5.15's chaining: a level shift with no change in the inputs
        suggests `recalibrate`; one that coincides with an input change suggests
        `investigate_assignable_cause`.
        """
        if not self.history or self.history[-1].state != "diverged":
            return None
        latest = self.history[-1]
        severity: Literal["warning", "critical"] = (
            "critical" if abs(latest.standardized_residual) > EWMA_L else "warning"
        )
        return DivergenceFinding(
            signal_id=self.signal_id,
            window=latest.window,
            severity=severity,
            evidence=latest,
            suggested_next_tool="investigate_assignable_cause" if input_changed else "recalibrate",
        )
