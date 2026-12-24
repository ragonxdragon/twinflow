"""The maintenance queue: a work order, its priority, and what deferring it costs.

docs/design/production-quality.md 5.16, the mini CMMS of component 6b. A
predictive maintenance finding becomes a work order. The order carries a
priority whose every term is recorded, and a curve that says what each day of
deferral is expected to cost.

THE COST OF DEFERRAL
--------------------
For a deferral of d days the design gives

    total(d) = P_fail(<= d) * E[cost of an unplanned failure]
             + (1 - P_fail(<= d)) * cost of the planned intervention on day d

`P_fail` comes from a distribution of the time to failure. The expected cost
of an unplanned failure comes from running the twin twice per seed, once with
the failure and once without, and taking the difference. The two runs share
their random numbers, so the difference is the failure and what follows from
it, and its interval is narrower than two unrelated samples give. Before the
paired estimator is used, the draws each arm took from each stream are
compared. When they differ, the unpaired estimator runs, and the record says
which one ran and why.

MODELING ASSUMPTIONS
--------------------
These are choices of this module, and the design states none of them.

- A prediction interval becomes a lognormal time to failure whose two tail
  quantiles are the two ends of the interval. A lognormal hazard rises and
  then falls. `WeibullFailureTime` is the distribution for a hazard that only
  rises.
- The band of the curve moves only the unplanned cost between the ends of its
  interval. The failure probability and the planned cost are taken as known.
- The priority terms are scaled as follows. The risk priority number is
  divided by 1000, the product of three ratings of at most 10. A deferral
  slope x scores x / (x + scale), where the scale is the slope that scores
  one half, and a slope at or below zero scores nothing.
- The slope of a curve is the cost of its first day: total(1) - total(0).
- Mean time to repair is the mean repair time of an asset's completed orders.
  Mean time between failures is the mean gap between the completions of
  consecutive orders of one asset, and it is None until there are two.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from statistics import NormalDist
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator

from twinflow.twin.station import StationLineSpec, StationOutage, StationRun, run_station_line

_IDENTIFIER = r"^[a-z0-9][a-z0-9-]{0,63}$"

WORK_ORDER_CREATED_SUBJECT = "cmms.work_order.created"
WORK_ORDER_SCHEDULED_SUBJECT = "cmms.work_order.scheduled"
WORK_ORDER_COMPLETED_SUBJECT = "cmms.work_order.completed"
DEFERRAL_COST_SUBJECT = "cmms.deferral_cost.estimated"

#: Three ratings of at most 10 multiply to at most this.
RPN_MAX = 1000

#: The fewest replications a deferral estimate accepts, per `cmms.deferral.replications`.
MIN_REPLICATIONS = 10

SECONDS_PER_DAY = 86_400.0

WorkOrderKind = Literal["predictive", "corrective", "preventive"]
EstimatorMethod = Literal["paired_crn_twin_runs", "independent_samples"]

_COMPLETED = "twinflow.twin.activity_completed"
_CREATED = "twinflow.twin.pallet_created"


class CmmsError(ValueError):
    """A weight, an estimate, or a queue operation the module cannot accept."""


def _regularized_incomplete_beta(a: float, b: float, x: float) -> float:
    """I_x(a, b) by the continued fraction, evaluated with the modified Lentz method."""
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    if x > (a + 1.0) / (a + b + 2.0):
        return 1.0 - _regularized_incomplete_beta(b, a, 1.0 - x)

    log_front = (
        math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b) + a * math.log(x) + b * math.log1p(-x)
    )
    tiny = 1e-300
    c = 1.0
    d = 1.0 - (a + b) * x / (a + 1.0)
    d = 1.0 / (d if abs(d) > tiny else tiny)
    fraction = d
    for m in range(1, 500):
        even = m * (b - m) * x / ((a + 2 * m - 1.0) * (a + 2 * m))
        d = 1.0 + even * d
        d = 1.0 / (d if abs(d) > tiny else tiny)
        c = 1.0 + even / c
        c = c if abs(c) > tiny else tiny
        fraction *= d * c

        odd = -(a + m) * (a + b + m) * x / ((a + 2 * m) * (a + 2 * m + 1.0))
        d = 1.0 + odd * d
        d = 1.0 / (d if abs(d) > tiny else tiny)
        c = 1.0 + odd / c
        c = c if abs(c) > tiny else tiny
        step = d * c
        fraction *= step
        if abs(step - 1.0) < 1e-15:
            break
    return math.exp(log_front) * fraction / a


def _student_t_cdf(t: float, dof: float) -> float:
    tail = 0.5 * _regularized_incomplete_beta(dof / 2.0, 0.5, dof / (dof + t * t))
    return 1.0 - tail if t > 0 else tail


def student_t_quantile(p: float, dof: float) -> float:
    """The quantile of Student's t at probability `p`, for any positive degrees of freedom.

    The package depends on numpy and not on scipy, so the quantile is found
    here: the distribution function is the regularized incomplete beta
    function, and the quantile is the point where it reaches `p`, found by
    bisection.
    """
    if not 0.0 < p < 1.0:
        raise CmmsError(f"a probability lies strictly between 0 and 1, and this one is {p}")
    if dof <= 0:
        raise CmmsError(f"degrees of freedom are positive, and these are {dof}")
    if p == 0.5:
        return 0.0
    if p < 0.5:
        return -student_t_quantile(1.0 - p, dof)

    low, high = 0.0, 1.0
    while _student_t_cdf(high, dof) < p:
        low, high = high, high * 2.0
    for _ in range(200):
        middle = 0.5 * (low + high)
        if _student_t_cdf(middle, dof) < p:
            low = middle
        else:
            high = middle
    return 0.5 * (low + high)


class FailureTime(Protocol):
    """A distribution of the time to failure, read as P(failure within `days`)."""

    def p_fail(self, days: float) -> float: ...


class LognormalFailureTime(BaseModel):
    """A lognormal time to failure, in days."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    median_days: float = Field(gt=0)
    sigma: float = Field(gt=0)

    @classmethod
    def from_interval(
        cls, low_days: float, high_days: float, *, ci_level: float = 0.95
    ) -> LognormalFailureTime:
        """The lognormal whose two tail quantiles are the two ends of a prediction interval."""
        if not 0.0 < low_days < high_days:
            raise CmmsError(
                f"an interval runs from a positive day to a later one, "
                f"not {low_days} to {high_days}"
            )
        if not 0.0 < ci_level < 1.0:
            raise CmmsError(f"a confidence level lies strictly between 0 and 1, not {ci_level}")
        z = NormalDist().inv_cdf(0.5 + ci_level / 2.0)
        return cls(
            median_days=math.sqrt(low_days * high_days),
            sigma=(math.log(high_days) - math.log(low_days)) / (2.0 * z),
        )

    def p_fail(self, days: float) -> float:
        if days <= 0:
            return 0.0
        return NormalDist().cdf((math.log(days) - math.log(self.median_days)) / self.sigma)


class WeibullFailureTime(BaseModel):
    """A Weibull time to failure, in days. A shape of at least 1 gives a hazard that never falls."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    scale_days: float = Field(gt=0)
    shape: float = Field(gt=0)

    def p_fail(self, days: float) -> float:
        if days <= 0:
            return 0.0
        return -math.expm1(-((days / self.scale_days) ** self.shape))


class Replication(BaseModel):
    """One run of the twin: what it cost, and how many values it drew per stream."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    cost: float
    draws: Mapping[str, int] = Field(default_factory=dict)


class UnplannedCost(BaseModel):
    """The expected cost of an unplanned failure, as an interval, and how it was estimated."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    mean: float
    ci_low: float
    ci_high: float
    ci_level: float
    replications: int
    method: EstimatorMethod
    #: Why this estimator ran, in one sentence.
    reason: str
    seeds: tuple[int, ...]

    @property
    def half_width(self) -> float:
        return (self.ci_high - self.ci_low) / 2.0


def _mean_and_variance(values: Sequence[float]) -> tuple[float, float]:
    mean = math.fsum(values) / len(values)
    variance = math.fsum((value - mean) ** 2 for value in values) / (len(values) - 1)
    return mean, variance


def _paired(differences: Sequence[float], ci_level: float) -> tuple[float, float]:
    mean, variance = _mean_and_variance(differences)
    n = len(differences)
    return mean, student_t_quantile(0.5 + ci_level / 2.0, n - 1) * math.sqrt(variance / n)


def _unpaired(
    failing: Sequence[float], healthy: Sequence[float], ci_level: float
) -> tuple[float, float]:
    """Welch's interval for a difference of two means with unequal variances."""
    mean_f, var_f = _mean_and_variance(failing)
    mean_h, var_h = _mean_and_variance(healthy)
    part_f, part_h = var_f / len(failing), var_h / len(healthy)
    squared_error = part_f + part_h
    if squared_error == 0.0:
        return mean_f - mean_h, 0.0
    dof = squared_error**2 / (part_f**2 / (len(failing) - 1) + part_h**2 / (len(healthy) - 1))
    return mean_f - mean_h, student_t_quantile(0.5 + ci_level / 2.0, dof) * math.sqrt(squared_error)


def estimate_unplanned_cost(
    replicate: Callable[[int, bool], Replication],
    *,
    seeds: Sequence[int],
    use_common_random_numbers: bool = True,
    independent_seeds: Sequence[int] | None = None,
    ci_level: float = 0.95,
) -> UnplannedCost:
    """The cost of the failure, from runs with it against runs without it.

    `replicate(seed, fails)` runs the twin once. With common random numbers
    the healthy arm reuses each seed of the failing arm, and the paired
    estimator runs when every pair drew the same count from every stream.
    Without them the healthy arm runs on `independent_seeds`, and the
    unpaired estimator runs.
    """
    if len(seeds) < MIN_REPLICATIONS:
        raise CmmsError(f"an estimate needs at least {MIN_REPLICATIONS} replications")
    if len(set(seeds)) != len(seeds):
        raise CmmsError("a seed appears twice, so two replications would be one")
    if not 0.0 < ci_level < 1.0:
        raise CmmsError(f"a confidence level lies strictly between 0 and 1, not {ci_level}")

    if use_common_random_numbers:
        healthy_seeds = tuple(seeds)
    else:
        if independent_seeds is None or len(independent_seeds) != len(seeds):
            raise CmmsError("the independent arm needs its own seeds, one per replication")
        if set(independent_seeds) & set(seeds) or len(set(independent_seeds)) != len(seeds):
            raise CmmsError("the independent arm shares no seed with the failing arm")
        healthy_seeds = tuple(independent_seeds)

    failing = [replicate(seed, True) for seed in seeds]
    healthy = [replicate(seed, False) for seed in healthy_seeds]
    failing_costs = [run.cost for run in failing]
    healthy_costs = [run.cost for run in healthy]

    if not use_common_random_numbers:
        method: EstimatorMethod = "independent_samples"
        reason = (
            "Common random numbers are off, so the arms are unrelated samples "
            "and the interval is wider."
        )
        mean, half = _unpaired(failing_costs, healthy_costs, ci_level)
    else:
        broken = next(
            (
                seed
                for seed, f, h in zip(seeds, failing, healthy, strict=True)
                if f.draws != h.draws
            ),
            None,
        )
        if broken is None:
            method = "paired_crn_twin_runs"
            reason = "Every pair drew the same count from every stream."
            differences = [f - h for f, h in zip(failing_costs, healthy_costs, strict=True)]
            mean, half = _paired(differences, ci_level)
        else:
            method = "independent_samples"
            reason = f"The pair for seed {broken} drew different counts, so pairing is not exact."
            mean, half = _unpaired(failing_costs, healthy_costs, ci_level)

    return UnplannedCost(
        mean=mean,
        ci_low=mean - half,
        ci_high=mean + half,
        ci_level=ci_level,
        replications=len(seeds),
        method=method,
        reason=reason,
        seeds=tuple(seeds),
    )


def flow_time_cost(run: StationRun, *, cost_per_pallet_hour: float) -> float:
    """What the pallets of a run cost in waiting: hours from arrival to storage, at a rate.

    A pallet not stored by the end of the run is charged up to the end.
    """
    created: dict[str, int] = {}
    stored: dict[str, int] = {}
    for event in run.events:
        if event.type == _CREATED:
            created[event.subject or ""] = int(event.twinflowsimts)
        elif event.type == _COMPLETED and event.data["activity"] == "putaway":
            stored[event.subject or ""] = int(event.twinflowsimts)
    ticks = sum(stored.get(pallet, run.end_tick) - born for pallet, born in created.items())
    return ticks / run.tick_hz / 3600.0 * cost_per_pallet_hour


def station_outage_replicator(
    spec: StationLineSpec,
    outage: StationOutage,
    *,
    cost: Callable[[StationRun], float],
    horizon_ticks: int | None = None,
) -> Callable[[int, bool], Replication]:
    """A `replicate` for `estimate_unplanned_cost` that runs the station line.

    The failing arm runs with `outage` and the healthy arm without it. The
    draws of a run are counted off its tape: one per pallet a station finished.
    """

    def replicate(seed: int, fails: bool) -> Replication:
        run = run_station_line(
            spec, seed=seed, horizon_ticks=horizon_ticks, outages=(outage,) if fails else ()
        )
        draws: dict[str, int] = {}
        for event in run.events:
            if event.type == _COMPLETED:
                station = event.data["station_id"]
                draws[station] = draws.get(station, 0) + 1
        return Replication(cost=cost(run), draws=draws)

    return replicate


class DeferralPoint(BaseModel):
    """One day of the deferral curve."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    defer_days: int
    p_failure: float
    #: The share of the total that failing first accounts for.
    expected_cost: float
    #: The planned intervention on this day, before it is weighted.
    planned_cost: float
    total_expected_cost: float
    ci_low: float
    ci_high: float


class DeferralCurve(BaseModel):
    """One `cmms.deferral_cost.estimated` record."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    subject: Literal["cmms.deferral_cost.estimated"] = DEFERRAL_COST_SUBJECT
    wo_id: str
    curve: tuple[DeferralPoint, ...]
    #: The day with the lowest total among the days allowed, earliest on a tie.
    recommended_window: int
    method: EstimatorMethod
    replications: int
    seeds: tuple[int, ...]

    @property
    def slope_per_day(self) -> float:
        """What the first day of deferral costs."""
        return self.curve[1].total_expected_cost - self.curve[0].total_expected_cost

    def point(self, defer_days: int) -> DeferralPoint:
        return self.curve[defer_days]


def deferral_cost_curve(
    wo_id: str,
    failure_time: FailureTime,
    unplanned: UnplannedCost,
    planned_cost: Callable[[int], float],
    *,
    horizon_days: int = 30,
    candidate_days: Sequence[int] | None = None,
) -> DeferralCurve:
    """The expected total cost of each deferral from 0 to `horizon_days` days.

    `candidate_days` are the days the work may be done, where parts, skills,
    or a production window rule the others out. The recommendation is the
    cheapest of them, and with none given every day is a candidate.
    """
    if horizon_days < 1:
        raise CmmsError("the horizon is at least one day")
    allowed = sorted(set(range(horizon_days + 1) if candidate_days is None else candidate_days))
    if not allowed or allowed[0] < 0 or allowed[-1] > horizon_days:
        raise CmmsError(f"the candidate days lie within 0 and {horizon_days}, and one is needed")

    points: list[DeferralPoint] = []
    previous = 0.0
    for day in range(horizon_days + 1):
        p = failure_time.p_fail(float(day))
        if not 0.0 <= p <= 1.0 or p < previous:
            raise CmmsError(f"P(failure within {day} days) is {p}, after {previous}")
        previous = p
        planned = planned_cost(day)
        kept = (1.0 - p) * planned
        points.append(
            DeferralPoint(
                defer_days=day,
                p_failure=p,
                expected_cost=p * unplanned.mean,
                planned_cost=planned,
                total_expected_cost=p * unplanned.mean + kept,
                ci_low=p * unplanned.ci_low + kept,
                ci_high=p * unplanned.ci_high + kept,
            )
        )

    best = min(allowed, key=lambda day: (points[day].total_expected_cost, day))
    return DeferralCurve(
        wo_id=wo_id,
        curve=tuple(points),
        recommended_window=best,
        method=unplanned.method,
        replications=unplanned.replications,
        seeds=unplanned.seeds,
    )


class PriorityWeights(BaseModel):
    """The four weights of `cmms.priority_weights`: none negative, summing to 1."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    w_rpn: float = Field(ge=0)
    w_deferral: float = Field(ge=0)
    w_safety: float = Field(ge=0)
    w_criticality: float = Field(ge=0)

    @model_validator(mode="after")
    def _sums_to_one(self) -> PriorityWeights:
        total = self.w_rpn + self.w_deferral + self.w_safety + self.w_criticality
        if not math.isclose(total, 1.0, abs_tol=1e-9):
            raise ValueError(f"the four weights sum to 1, and these sum to {total}")
        return self


class PriorityTerms(BaseModel):
    """A priority score with each weighted term it is the sum of."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    rpn_term: float
    deferral_term: float
    safety_term: float
    criticality_term: float
    score: float


def priority_score(
    *,
    rpn: int,
    deferral_cost_slope_per_day: float,
    safety_multiplier: float,
    asset_criticality: float,
    weights: PriorityWeights,
    deferral_slope_scale: float,
) -> PriorityTerms:
    """The weighted sum of 5.16, with every term kept.

    `safety_multiplier` and `asset_criticality` lie in [0, 1].
    `deferral_slope_scale` is the cost per day that scores one half.
    """
    if not 1 <= rpn <= RPN_MAX:
        raise CmmsError(f"a risk priority number lies in 1 to {RPN_MAX}, and this one is {rpn}")
    for name, value in (
        ("safety_multiplier", safety_multiplier),
        ("asset_criticality", asset_criticality),
    ):
        if not 0.0 <= value <= 1.0:
            raise CmmsError(f"{name} lies in 0 to 1, and this one is {value}")
    if deferral_slope_scale <= 0:
        raise CmmsError("the deferral slope scale is a positive cost per day")

    slope = deferral_cost_slope_per_day
    scaled_slope = slope / (slope + deferral_slope_scale) if slope > 0 else 0.0
    terms = (
        weights.w_rpn * rpn / RPN_MAX,
        weights.w_deferral * scaled_slope,
        weights.w_safety * safety_multiplier,
        weights.w_criticality * asset_criticality,
    )
    return PriorityTerms(
        rpn_term=terms[0],
        deferral_term=terms[1],
        safety_term=terms[2],
        criticality_term=terms[3],
        score=math.fsum(terms),
    )


class WorkOrder(BaseModel):
    """One `cmms.work_order.created` record."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    subject: Literal["cmms.work_order.created"] = WORK_ORDER_CREATED_SUBJECT
    wo_id: str
    asset_id: str = Field(pattern=_IDENTIFIER)
    wo_type: WorkOrderKind
    source_finding_id: str = Field(min_length=1)
    #: Sim time in seconds.
    created_at: float = Field(ge=0)
    priority_score: float
    priority_terms: PriorityTerms
    rpn: int
    #: The interval the failure is predicted in, in sim seconds. The upper
    #: end is None when the prediction has none.
    predicted_failure_window: tuple[float, float | None]
    required_skills: tuple[str, ...] = ()
    required_parts: tuple[str, ...] = ()
    estimated_duration_s: float = Field(gt=0)
    runbook_ref: str | None = None
    sop_refs: tuple[str, ...] = ()
    #: The asset had an order completed within the repeat-failure window.
    repeat_failure: bool = False


class WorkOrderScheduled(BaseModel):
    """One `cmms.work_order.scheduled` record."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    subject: Literal["cmms.work_order.scheduled"] = WORK_ORDER_SCHEDULED_SUBJECT
    wo_id: str
    window_start: float
    window_end: float
    production_impact_units: int = Field(ge=0)
    approved_by: str = Field(min_length=1)


class WorkOrderCompleted(BaseModel):
    """One `cmms.work_order.completed` record."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    subject: Literal["cmms.work_order.completed"] = WORK_ORDER_COMPLETED_SUBJECT
    wo_id: str
    completed_at: float
    actual_duration_s: float = Field(gt=0)
    parts_used: tuple[str, ...] = ()
    findings_closed: tuple[str, ...]
    runbook_ref: str | None = None
    mtbf_after_s: float | None
    mttr_after_s: float


class MaintenanceQueue:
    """Open work orders ranked by priority, and the history that closes them."""

    def __init__(self, *, repeat_failure_window_s: float) -> None:
        if repeat_failure_window_s <= 0:
            raise CmmsError("the repeat-failure window is a positive number of seconds")
        self._window_s = repeat_failure_window_s
        self._orders: dict[str, WorkOrder] = {}
        self._scheduled: dict[str, WorkOrderScheduled] = {}
        self._completed: dict[str, WorkOrderCompleted] = {}
        self._history: dict[str, list[WorkOrderCompleted]] = {}

    def create(
        self,
        *,
        asset_id: str,
        wo_type: WorkOrderKind,
        source_finding_id: str,
        created_at: float,
        priority: PriorityTerms,
        rpn: int,
        predicted_failure_window: tuple[float, float | None],
        estimated_duration_s: float,
        required_skills: Sequence[str] = (),
        required_parts: Sequence[str] = (),
        runbook_ref: str | None = None,
        sop_refs: Sequence[str] = (),
    ) -> WorkOrder:
        """Open a work order. Its id counts up from the first, so it is a function of the order."""
        history = self._history.get(asset_id, [])
        repeat = bool(history) and created_at - history[-1].completed_at <= self._window_s
        order = WorkOrder(
            wo_id=f"wo-{len(self._orders) + 1:06d}",
            asset_id=asset_id,
            wo_type=wo_type,
            source_finding_id=source_finding_id,
            created_at=created_at,
            priority_score=priority.score,
            priority_terms=priority,
            rpn=rpn,
            predicted_failure_window=predicted_failure_window,
            required_skills=tuple(sorted(required_skills)),
            required_parts=tuple(sorted(required_parts)),
            estimated_duration_s=estimated_duration_s,
            runbook_ref=runbook_ref,
            sop_refs=tuple(sorted(sop_refs)),
            repeat_failure=repeat,
        )
        self._orders[order.wo_id] = order
        return order

    def _open(self, wo_id: str) -> WorkOrder:
        if wo_id not in self._orders:
            raise CmmsError(f"no work order {wo_id}")
        if wo_id in self._completed:
            raise CmmsError(f"work order {wo_id} is completed")
        return self._orders[wo_id]

    def ranked(self) -> tuple[WorkOrder, ...]:
        """The open orders, highest priority first, then by id."""
        open_orders = [o for o in self._orders.values() if o.wo_id not in self._completed]
        return tuple(sorted(open_orders, key=lambda o: (-o.priority_score, o.wo_id)))

    def schedule(
        self,
        wo_id: str,
        *,
        window_start: float,
        window_end: float,
        production_impact_units: int,
        approved_by: str,
    ) -> WorkOrderScheduled:
        order = self._open(wo_id)
        if window_end <= window_start:
            raise CmmsError("a window ends after it starts")
        if window_end - window_start < order.estimated_duration_s:
            raise CmmsError(
                f"the window is shorter than the {order.estimated_duration_s} s of work"
            )
        record = WorkOrderScheduled(
            wo_id=wo_id,
            window_start=window_start,
            window_end=window_end,
            production_impact_units=production_impact_units,
            approved_by=approved_by,
        )
        self._scheduled[wo_id] = record
        return record

    def complete(
        self,
        wo_id: str,
        *,
        completed_at: float,
        actual_duration_s: float,
        parts_used: Sequence[str] = (),
        runbook_ref: str | None = None,
    ) -> WorkOrderCompleted:
        """Close an order and its finding, and bring the asset's two means up to date."""
        order = self._open(wo_id)
        history = self._history.setdefault(order.asset_id, [])
        if history and completed_at < history[-1].completed_at:
            raise CmmsError("an order completes after the asset's last one")
        durations = [past.actual_duration_s for past in history] + [actual_duration_s]
        instants = [past.completed_at for past in history] + [completed_at]
        gaps = [later - earlier for earlier, later in zip(instants, instants[1:], strict=False)]
        record = WorkOrderCompleted(
            wo_id=wo_id,
            completed_at=completed_at,
            actual_duration_s=actual_duration_s,
            parts_used=tuple(sorted(parts_used)),
            findings_closed=(order.source_finding_id,),
            runbook_ref=runbook_ref if runbook_ref is not None else order.runbook_ref,
            mtbf_after_s=math.fsum(gaps) / len(gaps) if gaps else None,
            mttr_after_s=math.fsum(durations) / len(durations),
        )
        history.append(record)
        self._completed[wo_id] = record
        return record

    def scheduled(self, wo_id: str) -> WorkOrderScheduled | None:
        return self._scheduled.get(wo_id)
