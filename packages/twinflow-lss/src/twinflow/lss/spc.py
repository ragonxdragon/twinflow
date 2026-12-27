"""Statistical process control as code.

Chart selection by data type, phase I fits, phase II evaluation, and Western
Electric and Nelson rule evaluation producing typed violations, as design
sections 5.1, 5.3, and 5.4 of docs/design/lss-engine.md specify.

Gates:

- VAL-GATE-EHB-001 checks the unbiasing constants against the e-Handbook
  factor table and the individuals chart against the e-Handbook flow-rate
  example.
- VAL-GATE-EHB-005 checks the EWMA statistic and limits against the e-Handbook
  EWMA example.
- VAL-GATE-MTB-001 checks the p chart against the e-Handbook wafer example.
- VAL-GATE-WE-001 checks every rule on hand-built firing and near-miss series.

Every plotted point is reduced to a signed distance from the center line in
units of its own sigma, and every rule reads those distances (or, for the two
trend rules, the plotted values). That is what makes the rules equivariant to
location and scale by construction.
"""

from __future__ import annotations

import hashlib
import math
from collections.abc import Callable, Mapping, Sequence
from functools import cache
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from scipy import integrate
from scipy.special import ndtr

from twinflow.lss._exact import as_fraction
from twinflow.lss._series import flat, nested
from twinflow.lss.core import summarize
from twinflow.lss.errors import InsufficientDataError, LssError, UnsupportedChartError
from twinflow.lss.findings import EvidenceWindow, FindingSeverity

__all__ = [
    "CONSTANTS",
    "DEFAULT_SEVERITY",
    "RULE_SETS",
    "ChartFit",
    "ChartPoints",
    "ChartSpec",
    "ChartType",
    "Constants",
    "ControlChart",
    "DataType",
    "DispersionChart",
    "LimitPolicy",
    "Rule",
    "RuleSet",
    "Stream",
    "Violation",
    "evaluate_rules",
    "select_chart",
]

ChartType = Literal["i_mr", "xbar_r", "xbar_s", "p", "np", "c", "u", "ewma", "cusum", "t2"]
DataType = Literal["continuous", "binary", "count"]
Stream = Literal["observed", "predicted", "residual"]
Estimator = Literal[
    "mr_d2", "rbar_d2", "sbar_c4", "sample_sd", "binomial", "poisson", "standard_given"
]
Direction = Literal["above", "below", "both", "trend_up", "trend_down", "none"]

_CONTINUOUS = frozenset({"i_mr", "xbar_r", "xbar_s", "ewma", "cusum", "t2"})
_BINARY = frozenset({"p", "np"})
_COUNT = frozenset({"c", "u"})


# --------------------------------------------------------------------------
# Unbiasing constants
# --------------------------------------------------------------------------


@cache
def _d2(n: int) -> float:
    """Expected range of n standard normals: the integral of 1 - (1-Phi)^n - Phi^n."""
    value, _ = integrate.quad(
        lambda x: 1.0 - ndtr(-x) ** n - ndtr(x) ** n,
        -math.inf,
        math.inf,
        epsabs=1e-13,
        epsrel=1e-13,
        limit=200,
    )
    return value


@cache
def _d3(n: int) -> float:
    """Standard deviation of the range of n standard normals.

    E[R^2] = 2 * double integral over x < y of
    1 - Phi(y)^n - (1 - Phi(x))^n + (Phi(y) - Phi(x))^n, and d3 = sqrt(E[R^2] - d2^2).
    The limits stop at 12 sigma, where every term of the integrand is below the
    smallest double.
    """

    def integrand(y: float, x: float) -> float:
        fy = ndtr(y)
        return 1.0 - fy**n - ndtr(-x) ** n + (fy - ndtr(x)) ** n

    second, _ = integrate.dblquad(integrand, -12.0, 12.0, lambda x: x, 12.0, epsabs=1e-12)
    return math.sqrt(2.0 * second - _d2(n) ** 2)


def _c4(n: int) -> float:
    """c4(n) = sqrt(2/(n-1)) Gamma(n/2) / Gamma((n-1)/2), the e-Handbook 6.3.2 form."""
    return math.sqrt(2.0 / (n - 1)) * math.exp(math.lgamma(n / 2) - math.lgamma((n - 1) / 2))


class Constants:
    """The control chart constants, computed analytically unless a table is given.

    ``Constants()`` computes every constant from its definition: d2 and d3 by
    quadrature over the normal distribution, c4 in closed form, and the rest
    from those three. ``Constants(d2={2: 1.128})`` substitutes tabulated values,
    which is how a calculation that follows a printed worked example reproduces
    the example's own rounding.
    """

    def __init__(self, **tables: Mapping[int, float]) -> None:
        unknown = sorted(set(tables) - set(_DERIVED) - {"d2", "d3", "c4"})
        if unknown:
            raise LssError(f"unknown constant table {unknown}; known: d2, d3, c4, {_DERIVED}")
        self._tables = {name: dict(values) for name, values in tables.items()}

    def _lookup(self, name: str, n: int, compute: Callable[[int], float]) -> float:
        if n < 2:
            raise LssError(f"{name} is defined for subgroup size 2 and above, got {n}")
        table = self._tables.get(name)
        if table is not None and n in table:
            return float(table[n])
        return compute(n)

    def d2(self, n: int) -> float:
        return self._lookup("d2", n, _d2)

    def d3(self, n: int) -> float:
        return self._lookup("d3", n, _d3)

    def c4(self, n: int) -> float:
        return self._lookup("c4", n, _c4)

    def A2(self, n: int) -> float:  # noqa: N802 - the published symbol
        return self._lookup("A2", n, lambda m: 3.0 / (self.d2(m) * math.sqrt(m)))

    def A3(self, n: int) -> float:  # noqa: N802
        return self._lookup("A3", n, lambda m: 3.0 / (self.c4(m) * math.sqrt(m)))

    def D3(self, n: int) -> float:  # noqa: N802
        return self._lookup("D3", n, lambda m: max(0.0, 1.0 - 3.0 * self.d3(m) / self.d2(m)))

    def D4(self, n: int) -> float:  # noqa: N802
        return self._lookup("D4", n, lambda m: 1.0 + 3.0 * self.d3(m) / self.d2(m))

    def B3(self, n: int) -> float:  # noqa: N802
        def compute(m: int) -> float:
            c4 = self.c4(m)
            return max(0.0, 1.0 - 3.0 * math.sqrt(1.0 - c4 * c4) / c4)

        return self._lookup("B3", n, compute)

    def B4(self, n: int) -> float:  # noqa: N802
        def compute(m: int) -> float:
            c4 = self.c4(m)
            return 1.0 + 3.0 * math.sqrt(1.0 - c4 * c4) / c4

        return self._lookup("B4", n, compute)


_DERIVED = ("A2", "A3", "B3", "B4", "D3", "D4")

#: The analytic constants. Cached per n, computed on first use.
CONSTANTS = Constants()


# --------------------------------------------------------------------------
# Rules
# --------------------------------------------------------------------------


class Rule(BaseModel):
    model_config = ConfigDict(frozen=True)

    rule_id: str
    number: int
    statement: str


class RuleSet(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: Literal["western_electric", "nelson"]
    source: str
    rules: tuple[Rule, ...]


RULE_SETS: Mapping[str, RuleSet] = {
    "western_electric": RuleSet(
        name="western_electric",
        source="Western Electric Company, Statistical Quality Control Handbook, 1956",
        rules=(
            Rule(rule_id="we.1", number=1, statement="one point beyond 3 sigma"),
            Rule(
                rule_id="we.2",
                number=2,
                statement="two of three consecutive points beyond 2 sigma, same side",
            ),
            Rule(
                rule_id="we.3",
                number=3,
                statement="four of five consecutive points beyond 1 sigma, same side",
            ),
            Rule(
                rule_id="we.4",
                number=4,
                statement="eight consecutive points on the same side of the center line",
            ),
        ),
    ),
    "nelson": RuleSet(
        name="nelson",
        source=(
            "Nelson, The Shewhart Control Chart: Tests for Special Causes, "
            "Journal of Quality Technology 16(4), 1984"
        ),
        rules=(
            Rule(rule_id="nelson.1", number=1, statement="one point beyond 3 sigma"),
            Rule(
                rule_id="nelson.2",
                number=2,
                statement="nine points in a row on the same side of the center line",
            ),
            Rule(
                rule_id="nelson.3",
                number=3,
                statement="six points in a row, all increasing or all decreasing",
            ),
            Rule(
                rule_id="nelson.4",
                number=4,
                statement="fourteen points in a row alternating up and down",
            ),
            Rule(
                rule_id="nelson.5",
                number=5,
                statement="two of three consecutive points beyond 2 sigma, same side",
            ),
            Rule(
                rule_id="nelson.6",
                number=6,
                statement="four of five consecutive points beyond 1 sigma, same side",
            ),
            Rule(
                rule_id="nelson.7",
                number=7,
                statement="fifteen points in a row within 1 sigma, either side",
            ),
            Rule(
                rule_id="nelson.8",
                number=8,
                statement="eight points in a row beyond 1 sigma, both sides, none within 1 sigma",
            ),
        ),
    ),
}

#: FindingSeverity per rule when a chart's ``severity_map`` does not override it. A
#: point beyond the limits is the strongest single signal; the short-run zone
#: rules come next; the long-run pattern rules are the weakest evidence.
DEFAULT_SEVERITY: Mapping[str, FindingSeverity] = {
    "we.1": FindingSeverity.HIGH,
    "we.2": FindingSeverity.MEDIUM,
    "we.3": FindingSeverity.MEDIUM,
    "we.4": FindingSeverity.LOW,
    "nelson.1": FindingSeverity.HIGH,
    "nelson.2": FindingSeverity.LOW,
    "nelson.3": FindingSeverity.LOW,
    "nelson.4": FindingSeverity.LOW,
    "nelson.5": FindingSeverity.MEDIUM,
    "nelson.6": FindingSeverity.MEDIUM,
    "nelson.7": FindingSeverity.LOW,
    "nelson.8": FindingSeverity.LOW,
}

#: Rules that stay armed when the normal-approximation zones are unusable,
#: per design section 5.4: the single-point rule and the alternation rule.
_ZONE_FREE_RULES = frozenset({"we.1", "nelson.1", "nelson.4"})

Firing = tuple[str, int, int, Direction]


def _windows(n: int, length: int) -> range:
    return range(max(n - length + 1, 0))


def _k_of_m(z: Sequence[float], rule_id: str, k: int, m: int, bound: float) -> list[Firing]:
    found: list[Firing] = []
    for start in _windows(len(z), m):
        window = z[start : start + m]
        if sum(value > bound for value in window) >= k:
            found.append((rule_id, start, start + m - 1, "above"))
        if sum(value < -bound for value in window) >= k:
            found.append((rule_id, start, start + m - 1, "below"))
    return found


def _same_side(z: Sequence[float], rule_id: str, length: int) -> list[Firing]:
    found: list[Firing] = []
    for start in _windows(len(z), length):
        window = z[start : start + length]
        if all(value > 0 for value in window):
            found.append((rule_id, start, start + length - 1, "above"))
        elif all(value < 0 for value in window):
            found.append((rule_id, start, start + length - 1, "below"))
    return found


def _beyond(z: Sequence[float], rule_id: str, limit: float) -> list[Firing]:
    found: list[Firing] = []
    for index, value in enumerate(z):
        if value > limit:
            found.append((rule_id, index, index, "above"))
        elif value < -limit:
            found.append((rule_id, index, index, "below"))
    return found


def _trend(values: Sequence[float], rule_id: str, length: int) -> list[Firing]:
    """Strict monotone runs. An equal neighbor breaks the run (design 5.4)."""
    found: list[Firing] = []
    for start in _windows(len(values), length):
        window = values[start : start + length]
        steps = [window[i + 1] - window[i] for i in range(length - 1)]
        if all(step > 0 for step in steps):
            found.append((rule_id, start, start + length - 1, "trend_up"))
        elif all(step < 0 for step in steps):
            found.append((rule_id, start, start + length - 1, "trend_down"))
    return found


def _alternating(values: Sequence[float], rule_id: str, length: int) -> list[Firing]:
    """Strict alternation. An equal neighbor breaks it (design 5.4)."""
    found: list[Firing] = []
    for start in _windows(len(values), length):
        window = values[start : start + length]
        steps = [window[i + 1] - window[i] for i in range(length - 1)]
        if all(step != 0 for step in steps) and all(
            (steps[i] > 0) != (steps[i + 1] > 0) for i in range(len(steps) - 1)
        ):
            found.append((rule_id, start, start + length - 1, "both"))
    return found


def _stratified(z: Sequence[float], rule_id: str, length: int) -> list[Firing]:
    return [
        (rule_id, start, start + length - 1, "none")
        for start in _windows(len(z), length)
        if all(abs(value) < 1.0 for value in z[start : start + length])
    ]


def _mixture(z: Sequence[float], rule_id: str, length: int) -> list[Firing]:
    found: list[Firing] = []
    for start in _windows(len(z), length):
        window = z[start : start + length]
        if all(abs(value) > 1.0 for value in window) and (
            any(value > 0 for value in window) and any(value < 0 for value in window)
        ):
            found.append((rule_id, start, start + length - 1, "both"))
    return found


#: A rule over the sigma units, the plotted values, and the control limit in sigma units.
Scanner = Callable[[Sequence[float], Sequence[float], float], list[Firing]]

_SCANNERS: Mapping[str, Scanner] = {
    "we.1": lambda z, v, limit: _beyond(z, "we.1", limit),
    "we.2": lambda z, v, limit: _k_of_m(z, "we.2", 2, 3, 2.0),
    "we.3": lambda z, v, limit: _k_of_m(z, "we.3", 4, 5, 1.0),
    "we.4": lambda z, v, limit: _same_side(z, "we.4", 8),
    "nelson.1": lambda z, v, limit: _beyond(z, "nelson.1", limit),
    "nelson.2": lambda z, v, limit: _same_side(z, "nelson.2", 9),
    "nelson.3": lambda z, v, limit: _trend(v, "nelson.3", 6),
    "nelson.4": lambda z, v, limit: _alternating(v, "nelson.4", 14),
    "nelson.5": lambda z, v, limit: _k_of_m(z, "nelson.5", 2, 3, 2.0),
    "nelson.6": lambda z, v, limit: _k_of_m(z, "nelson.6", 4, 5, 1.0),
    "nelson.7": lambda z, v, limit: _stratified(z, "nelson.7", 15),
    "nelson.8": lambda z, v, limit: _mixture(z, "nelson.8", 8),
}


def _merge(firings: list[Firing]) -> list[Firing]:
    """Union the windows of one rule's firings that share any point (design 5.4)."""
    merged: list[Firing] = []
    by_rule: dict[str, list[Firing]] = {}
    for firing in firings:
        by_rule.setdefault(firing[0], []).append(firing)
    for rule_id in sorted(by_rule):
        current: Firing | None = None
        for firing in sorted(by_rule[rule_id], key=lambda f: (f[1], f[2])):
            if current is not None and firing[1] <= current[2]:
                direction = current[3] if current[3] == firing[3] else "both"
                current = (rule_id, current[1], max(current[2], firing[2]), direction)
            else:
                if current is not None:
                    merged.append(current)
                current = firing
        if current is not None:
            merged.append(current)
    return merged


def evaluate_rules(
    sigma_units: Sequence[float],
    values: Sequence[float],
    rule_ids: Sequence[str],
    *,
    limit: float = 3.0,
) -> list[Firing]:
    """Run the named rules over a zone-encoded series.

    ``sigma_units`` is each point's signed distance from the center line in
    units of that point's sigma; ``values`` are the plotted values, read only
    by the trend and alternation rules. ``limit`` is the control limit in the
    same units, which rule 1 of either set reads; the published rules put it at
    3. The zone rules keep their published 1 and 2 sigma. Returns merged firings as
    ``(rule_id, start_index, end_index, direction)``, sorted by start then id.
    """
    if len(sigma_units) != len(values):
        raise LssError("sigma_units and values must have the same length")
    firings: list[Firing] = []
    for rule_id in rule_ids:
        if rule_id not in _SCANNERS:
            raise LssError(f"unknown rule {rule_id!r}; known: {sorted(_SCANNERS)}")
        firings.extend(_SCANNERS[rule_id](sigma_units, values, limit))
    return sorted(_merge(firings), key=lambda f: (f[1], f[0], f[2]))


# --------------------------------------------------------------------------
# Specs, fits, and violations
# --------------------------------------------------------------------------


class ChartSpec(BaseModel):
    """What to chart and how. Immutable, config-derived (design 3.1)."""

    model_config = ConfigDict(frozen=True)

    chart_id: str = "chart"
    chart_type: ChartType
    data_type: DataType
    subgroup_size: int | None = None
    stream: Stream = "observed"
    params: Mapping[str, float | str] = Field(default_factory=dict)
    rule_sets: tuple[Literal["western_electric", "nelson"], ...] = ("western_electric", "nelson")
    severity_map: Mapping[str, FindingSeverity] = Field(default_factory=dict)
    rationale: str = ""

    @model_validator(mode="after")
    def _compatible(self) -> ChartSpec:
        allowed = {"continuous": _CONTINUOUS, "binary": _BINARY, "count": _COUNT}[self.data_type]
        if self.chart_type not in allowed:
            raise LssError(
                f"chart_type {self.chart_type!r} cannot chart {self.data_type} data; "
                f"use one of {sorted(allowed)}"
            )
        if self.chart_type in ("xbar_r", "xbar_s") and (
            self.subgroup_size is None or self.subgroup_size < 2
        ):
            raise LssError(f"{self.chart_type} needs subgroup_size of at least 2")
        if self.chart_type == "i_mr" and self.subgroup_size not in (None, 1):
            raise LssError("i_mr charts individual values; subgroup_size must be 1")
        if self.chart_type == "ewma":
            lam = float(self.params.get("lambda", 0.2))
            if not 0.0 < lam <= 1.0:
                raise LssError(f"EWMA lambda must satisfy 0 < lambda <= 1, got {lam}")
        return self

    def rule_ids(self) -> tuple[str, ...]:
        return tuple(rule.rule_id for name in self.rule_sets for rule in RULE_SETS[name].rules)

    def severity_for(self, rule_id: str) -> FindingSeverity:
        return self.severity_map.get(rule_id, DEFAULT_SEVERITY[rule_id])


def select_chart(
    data_type: DataType,
    subgroup_size: int = 1,
    *,
    defect_kind: Literal["defectives", "defects"] | None = None,
    constant_size: bool = True,
    stream: Stream = "observed",
    chart_id: str = "chart",
    xbar_s_min_n: int = 9,
) -> ChartSpec:
    """Pick the chart the design section 5.1 decision tree names, and say why.

    Continuous data: n == 1 gives I-MR, 2 <= n < ``xbar_s_min_n`` gives X-bar
    and R, and larger subgroups give X-bar and s. Attribute data: defectives
    give np at constant subgroup size and p otherwise; defects give c at
    constant opportunity and u otherwise. The stream does not change the tree.
    """
    if data_type == "continuous":
        if subgroup_size < 1:
            raise LssError(f"subgroup_size must be at least 1, got {subgroup_size}")
        if subgroup_size == 1:
            chart: ChartType = "i_mr"
            why = "continuous data in subgroups of 1, so individuals and moving range"
        elif subgroup_size < xbar_s_min_n:
            chart = "xbar_r"
            why = (
                f"continuous data in subgroups of {subgroup_size}, below {xbar_s_min_n}, "
                "where the range estimates sigma efficiently"
            )
        else:
            chart = "xbar_s"
            why = (
                f"continuous data in subgroups of {subgroup_size}, at or above "
                f"{xbar_s_min_n}, where the standard deviation beats the range"
            )
        size = subgroup_size if chart != "i_mr" else 1
        return ChartSpec(
            chart_id=chart_id,
            chart_type=chart,
            data_type="continuous",
            subgroup_size=size,
            stream=stream,
            rationale=why,
        )
    if data_type == "binary" or defect_kind == "defectives":
        chart = "np" if constant_size else "p"
        why = (
            "defectives at constant subgroup size, so the count chart np"
            if constant_size
            else "defectives at varying subgroup size, so the proportion chart p"
        )
        return ChartSpec(
            chart_id=chart_id,
            chart_type=chart,
            data_type="binary",
            subgroup_size=subgroup_size if constant_size else None,
            stream=stream,
            rationale=why,
        )
    chart = "c" if constant_size else "u"
    why = (
        "defects at constant opportunity, so the count chart c"
        if constant_size
        else "defects at varying opportunity, so the rate chart u"
    )
    return ChartSpec(
        chart_id=chart_id,
        chart_type=chart,
        data_type="count",
        subgroup_size=None,
        stream=stream,
        rationale=why,
    )


class LimitPolicy(BaseModel):
    """How limits are fitted. Only frozen limits are fitted in this release.

    Phase I refuses a baseline shorter than ``min_subgroups`` subgroups, or
    ``min_points_individuals`` points for an individuals chart (design 5.3).
    """

    model_config = ConfigDict(frozen=True)

    kind: Literal["frozen"] = "frozen"
    min_subgroups: int = 25
    min_points_individuals: int = 100
    sigma_multiplier: float = 3.0


class DispersionChart(BaseModel):
    """The companion chart of a variables chart: moving range, range, or s."""

    model_config = ConfigDict(frozen=True)

    kind: Literal["moving_range", "range", "s"]
    statistic: tuple[float, ...]
    center_line: float
    ucl: float
    lcl: float


class ChartFit(BaseModel):
    """A phase I result: the yardstick phase II measures against."""

    model_config = ConfigDict(frozen=True)

    fit_id: str
    chart_id: str
    chart_type: ChartType
    stream: Stream
    estimator: Estimator
    center_line: float
    sigma_hat: float
    sigma_multiplier: float
    subgroup_size: int | None
    params: Mapping[str, float | str]
    statistic: tuple[float, ...]
    ucl: tuple[float, ...]
    lcl: tuple[float, ...]
    point_sigma: tuple[float, ...]
    dispersion: DispersionChart | None
    lcl_clamped: bool
    zone_validity: bool
    n_points: int


class ChartPoints(BaseModel):
    """Plotted points with the limits in force at each one."""

    model_config = ConfigDict(frozen=True)

    statistic: tuple[float, ...]
    center_line: tuple[float, ...]
    ucl: tuple[float, ...]
    lcl: tuple[float, ...]
    point_sigma: tuple[float, ...]
    lcl_clamped: bool
    zone_validity: bool


class Violation(BaseModel):
    """A typed rule violation, the record design section 3.1 specifies."""

    model_config = ConfigDict(frozen=True)

    rule_set: Literal["western_electric", "nelson"]
    rule_number: int
    rule_id: str
    chart_id: str
    fit_id: str
    severity: FindingSeverity
    evidence_window: EvidenceWindow
    direction: Direction
    #: (index, sim_time, value, sigma_units) for every point in the window.
    points: tuple[tuple[int, float | None, float, float], ...]
    limits_at_detection: Mapping[str, float]
    open: bool


def _mean(values: Sequence[float]) -> float:
    return summarize(values).mean


def _fit_id(
    spec: ChartSpec, center: float, sigma: float, n: int, estimator: str, multiplier: float
) -> str:
    # The default limit and subgroup are left out, so a fit at three sigma on
    # single points has the id a recorded run holds for it.
    named = [f"multiplier={float(multiplier)!r}"] if multiplier != 3.0 else []
    if spec.subgroup_size not in (None, 1):
        named.append(f"subgroup_size={spec.subgroup_size}")
    payload = "\x1f".join(
        [
            spec.chart_id,
            spec.chart_type,
            spec.stream,
            estimator,
            repr(center),
            repr(sigma),
            str(n),
            repr(sorted((k, repr(v)) for k, v in spec.params.items())),
            *named,
        ]
    )
    return "fit-" + hashlib.blake2b(payload.encode("utf-8"), digest_size=8).hexdigest()


def _sizes(series_length: int, sizes: int | Sequence[int] | None, chart: str) -> list[int]:
    if sizes is None:
        raise LssError(f"a {chart} chart needs subgroup sizes")
    if isinstance(sizes, int):
        return [sizes] * series_length
    result = [int(size) for size in sizes]
    if len(result) != series_length:
        raise LssError(f"{len(result)} sizes for {series_length} points")
    if any(size <= 0 for size in result):
        raise LssError("every subgroup size must be positive")
    return result


class ControlChart:
    """A control chart: fit limits on a baseline, then evaluate a series against them.

    Input shapes by chart type:

    - ``i_mr`` and ``ewma``: a sequence of individual values.
    - ``xbar_r`` and ``xbar_s``: a sequence of subgroups, each a sequence of
      ``spec.subgroup_size`` values.
    - ``p`` and ``np``: defective counts, with ``sizes`` the subgroup sizes.
    - ``c``: defect counts. ``u``: defect counts with ``sizes`` the inspection units.
    """

    def __init__(
        self,
        spec: ChartSpec,
        limits: LimitPolicy | None = None,
        *,
        constants: Constants = CONSTANTS,
    ) -> None:
        if spec.chart_type == "t2":
            raise UnsupportedChartError(
                "a t2 chart takes rows of several variables, which this class does not; "
                "twinflow.lss.multivariate fits it"
            )
        if spec.chart_type == "cusum":
            raise UnsupportedChartError(
                "cusum charts are specified in design section 5.1 and not fitted in this release"
            )
        self.spec = spec
        self.limits = limits or LimitPolicy()
        self.constants = constants

    # -- phase I ----------------------------------------------------------

    def fit(
        self,
        series: Sequence[float] | Sequence[Sequence[float]],
        *,
        sizes: int | Sequence[int] | None = None,
    ) -> ChartFit:
        """Phase I: estimate the center line and sigma from a baseline."""
        chart = self.spec.chart_type
        if chart in ("i_mr", "ewma"):
            values = flat(series)
            self._require(len(values), individuals=True)
            center = _mean(values)
            moving = [abs(values[i] - values[i - 1]) for i in range(1, len(values))]
            mr_bar = _mean(moving)
            method = str(self.spec.params.get("sigma_method", "mr_d2"))
            if method == "sample_sd":
                sigma = summarize(values).sd or 0.0
                estimator: Estimator = "sample_sd"
            else:
                sigma = mr_bar / self.constants.d2(2)
                estimator = "mr_d2"
            dispersion = DispersionChart(
                kind="moving_range",
                statistic=tuple(moving),
                center_line=mr_bar,
                ucl=self.constants.D4(2) * mr_bar,
                lcl=self.constants.D3(2) * mr_bar,
            )
            return self._finish(center, sigma, estimator, series, sizes, dispersion)
        if chart in ("xbar_r", "xbar_s"):
            groups = self._groups(series)
            self._require(len(groups), individuals=False)
            n = self.spec.subgroup_size or 0
            center = _mean([_mean(group) for group in groups])
            if chart == "xbar_r":
                ranges = [max(group) - min(group) for group in groups]
                r_bar = _mean(ranges)
                sigma = r_bar / self.constants.d2(n)
                dispersion = DispersionChart(
                    kind="range",
                    statistic=tuple(ranges),
                    center_line=r_bar,
                    ucl=self.constants.D4(n) * r_bar,
                    lcl=self.constants.D3(n) * r_bar,
                )
                return self._finish(center, sigma, "rbar_d2", series, sizes, dispersion)
            sds = [summarize(group).sd or 0.0 for group in groups]
            s_bar = _mean(sds)
            sigma = s_bar / self.constants.c4(n)
            dispersion = DispersionChart(
                kind="s",
                statistic=tuple(sds),
                center_line=s_bar,
                ucl=self.constants.B4(n) * s_bar,
                lcl=self.constants.B3(n) * s_bar,
            )
            return self._finish(center, sigma, "sbar_c4", series, sizes, dispersion)
        counts = [as_fraction(v) for v in flat(series)]
        self._require(len(counts), individuals=False)
        if chart == "c":
            rate = float(sum(counts) / len(counts))
            return self._finish(rate, math.sqrt(rate), "poisson", series, sizes, None)
        size_list = _sizes(len(counts), sizes, chart)
        rate = float(sum(counts) / sum(size_list))
        if chart == "u":
            return self._finish(rate, math.sqrt(rate), "poisson", series, size_list, None)
        sigma = math.sqrt(rate * (1.0 - rate))
        if chart == "np":
            if len(set(size_list)) != 1:
                raise LssError("an np chart needs a constant subgroup size; use a p chart")
            n = size_list[0]
            return self._finish(n * rate, math.sqrt(n) * sigma, "binomial", series, size_list, None)
        return self._finish(rate, sigma, "binomial", series, size_list, None)

    def from_standard(self, center_line: float, sigma: float) -> ChartFit:
        """A fit from known standards rather than a baseline ("standard given").

        ``sigma`` is the process sigma of one observation for a variables chart,
        and the per-unit sigma for a p or u chart.
        """
        if sigma <= 0:
            raise LssError(f"sigma must be positive, got {sigma}")
        return ChartFit(
            fit_id=_fit_id(
                self.spec, center_line, sigma, 0, "standard_given", self.limits.sigma_multiplier
            ),
            chart_id=self.spec.chart_id,
            chart_type=self.spec.chart_type,
            stream=self.spec.stream,
            estimator="standard_given",
            center_line=center_line,
            sigma_hat=sigma,
            sigma_multiplier=self.limits.sigma_multiplier,
            subgroup_size=self.spec.subgroup_size,
            params=dict(self.spec.params),
            statistic=(),
            ucl=(),
            lcl=(),
            point_sigma=(),
            dispersion=None,
            lcl_clamped=False,
            zone_validity=True,
            n_points=0,
        )

    # -- phase II ---------------------------------------------------------

    def points(
        self,
        series: Sequence[float] | Sequence[Sequence[float]],
        fit: ChartFit,
        *,
        sizes: int | Sequence[int] | None = None,
    ) -> ChartPoints:
        """The plotted statistic and the limits in force at each point."""
        chart = self.spec.chart_type
        k = self._limit_multiplier(fit)
        clamp_low: float | None = None
        clamp_high: float | None = None
        if chart == "i_mr":
            stat = flat(series)
            sigmas = [fit.sigma_hat] * len(stat)
            centers = [fit.center_line] * len(stat)
        elif chart == "ewma":
            lam = float(fit.params.get("lambda", 0.2))
            form = str(fit.params.get("limit_form", "time_varying"))
            stat = []
            sigmas = []
            current = fit.center_line
            for t, value in enumerate(flat(series), start=1):
                current = lam * value + (1.0 - lam) * current
                stat.append(current)
                factor = lam / (2.0 - lam)
                if form == "time_varying":
                    factor *= 1.0 - (1.0 - lam) ** (2 * t)
                sigmas.append(fit.sigma_hat * math.sqrt(factor))
            centers = [fit.center_line] * len(stat)
        elif chart in ("xbar_r", "xbar_s"):
            groups = self._groups(series)
            n = fit.subgroup_size or 1
            stat = [_mean(group) for group in groups]
            sigmas = [fit.sigma_hat / math.sqrt(n)] * len(stat)
            centers = [fit.center_line] * len(stat)
        else:
            counts = flat(series)
            clamp_low = 0.0
            if chart == "c":
                stat = counts
                sigmas = [fit.sigma_hat] * len(stat)
            elif chart == "np":
                stat = counts
                sigmas = [fit.sigma_hat] * len(stat)
                size_list = _sizes(len(counts), sizes, chart)
                clamp_high = float(size_list[0])
            else:
                size_list = _sizes(len(counts), sizes, chart)
                stat = [count / size for count, size in zip(counts, size_list, strict=True)]
                sigmas = [fit.sigma_hat / math.sqrt(size) for size in size_list]
                if chart == "p":
                    clamp_high = 1.0
            centers = [fit.center_line] * len(stat)
        ucl = [c + k * s for c, s in zip(centers, sigmas, strict=True)]
        lcl = [c - k * s for c, s in zip(centers, sigmas, strict=True)]
        clamped = False
        if clamp_low is not None and any(value < clamp_low for value in lcl):
            lcl = [max(value, clamp_low) for value in lcl]
            clamped = True
        if clamp_high is not None:
            ucl = [min(value, clamp_high) for value in ucl]
        zone_validity = self._zone_validity(fit, sizes, len(stat))
        return ChartPoints(
            statistic=tuple(stat),
            center_line=tuple(centers),
            ucl=tuple(ucl),
            lcl=tuple(lcl),
            point_sigma=tuple(sigmas),
            lcl_clamped=clamped,
            zone_validity=zone_validity,
        )

    def evaluate(
        self,
        series: Sequence[float] | Sequence[Sequence[float]],
        fit: ChartFit,
        *,
        sizes: int | Sequence[int] | None = None,
        sim_times: Sequence[float] | None = None,
    ) -> list[Violation]:
        """Phase II: the rule violations of a series against a fit."""
        plotted = self.points(series, fit, sizes=sizes)
        n = len(plotted.statistic)
        times = None if sim_times is None else tuple(float(t) for t in sim_times)
        if times is not None and len(times) != n:
            raise LssError(f"{len(times)} sim_times for {n} points")
        units = [
            (value - center) / sigma if sigma > 0 else 0.0
            for value, center, sigma in zip(
                plotted.statistic, plotted.center_line, plotted.point_sigma, strict=True
            )
        ]
        rule_ids = self.spec.rule_ids()
        if not plotted.zone_validity:
            rule_ids = tuple(rule for rule in rule_ids if rule in _ZONE_FREE_RULES)
        violations = []
        for rule_id, start, end, direction in evaluate_rules(
            units, plotted.statistic, rule_ids, limit=self._limit_multiplier(fit)
        ):
            set_name: Literal["western_electric", "nelson"] = (
                "western_electric" if rule_id.startswith("we.") else "nelson"
            )
            window = EvidenceWindow(
                start_index=start,
                end_index=end,
                start_sim_time=None if times is None else times[start],
                end_sim_time=None if times is None else times[end],
                n_points=end - start + 1,
            )
            violations.append(
                Violation(
                    rule_set=set_name,
                    rule_number=int(rule_id.split(".")[1]),
                    rule_id=rule_id,
                    chart_id=self.spec.chart_id,
                    fit_id=fit.fit_id,
                    severity=self.spec.severity_for(rule_id),
                    evidence_window=window,
                    direction=direction,
                    points=tuple(
                        (
                            i,
                            None if times is None else times[i],
                            plotted.statistic[i],
                            units[i],
                        )
                        for i in range(start, end + 1)
                    ),
                    limits_at_detection={
                        "center_line": plotted.center_line[end],
                        "ucl": plotted.ucl[end],
                        "lcl": plotted.lcl[end],
                        "sigma": plotted.point_sigma[end],
                    },
                    open=end == n - 1,
                )
            )
        return violations

    # -- helpers ----------------------------------------------------------

    @staticmethod
    def _limit_multiplier(fit: ChartFit) -> float:
        """How many sigma of the plotted point the control limits stand from the center."""
        if fit.chart_type == "ewma":
            return float(fit.params.get("L", fit.sigma_multiplier))
        return fit.sigma_multiplier

    def _require(self, count: int, *, individuals: bool) -> None:
        floor = self.limits.min_points_individuals if individuals else self.limits.min_subgroups
        if count < max(floor, 2):
            what = "points" if individuals else "subgroups"
            raise InsufficientDataError(
                f"phase I needs at least {max(floor, 2)} {what} for a {self.spec.chart_type} "
                f"chart and got {count}; lower LimitPolicy.min_"
                f"{'points_individuals' if individuals else 'subgroups'} only for a worked "
                "example, never to make a short baseline look fitted"
            )

    def _groups(self, series: Sequence[float] | Sequence[Sequence[float]]) -> list[list[float]]:
        n = self.spec.subgroup_size
        groups = nested(series)
        bad = [i for i, group in enumerate(groups) if len(group) != n]
        if bad:
            raise LssError(f"subgroups {bad[:5]} do not have the declared size {n}")
        return groups

    def _zone_validity(self, fit: ChartFit, sizes: int | Sequence[int] | None, n: int) -> bool:
        chart = self.spec.chart_type
        if chart in ("p", "u"):
            size_list = _sizes(n, sizes, chart) if n else []
            return all(size * fit.center_line >= 5.0 for size in size_list)
        if chart in ("np", "c"):
            return fit.center_line >= 5.0
        return True

    def _finish(
        self,
        center: float,
        sigma: float,
        estimator: Estimator,
        series: Sequence[float] | Sequence[Sequence[float]],
        sizes: int | Sequence[int] | None,
        dispersion: DispersionChart | None,
    ) -> ChartFit:
        if not sigma > 0:
            raise InsufficientDataError(
                "the baseline has no variation, so sigma is zero and no limit is defined"
            )
        n = len(series)
        provisional = ChartFit(
            fit_id=_fit_id(self.spec, center, sigma, n, estimator, self.limits.sigma_multiplier),
            chart_id=self.spec.chart_id,
            chart_type=self.spec.chart_type,
            stream=self.spec.stream,
            estimator=estimator,
            center_line=center,
            sigma_hat=sigma,
            sigma_multiplier=self.limits.sigma_multiplier,
            subgroup_size=self.spec.subgroup_size,
            params=dict(self.spec.params),
            statistic=(),
            ucl=(),
            lcl=(),
            point_sigma=(),
            dispersion=dispersion,
            lcl_clamped=False,
            zone_validity=True,
            n_points=n,
        )
        plotted = self.points(series, provisional, sizes=sizes)
        return provisional.model_copy(
            update={
                "statistic": plotted.statistic,
                "ucl": plotted.ucl,
                "lcl": plotted.lcl,
                "point_sigma": plotted.point_sigma,
                "lcl_clamped": plotted.lcl_clamped,
                "zone_validity": plotted.zone_validity,
            }
        )
