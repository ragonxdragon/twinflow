"""Chart statistics: Pareto, histogram, run chart, box plot, pie, calendar grid, concentration.

docs/design/lss-engine.md section 2.3 lists the calls, 3.10 lists the fields of
five of the results, 5.17 states the behavior, and 7.5.6 and 7.5.9 state the
checks VG-CHT-01 to VG-CHT-07:

    pareto(counts)              categories by descending count, with cumulative shares
    histogram(sample, spec, rule)   bins by sturges, freedman_diaconis, or scott
    run_chart(series)           runs about the median and the longest run
    box_plot(samples)           the five-number summary, fences, and outliers of each group
    pie(counts)                 shares of a whole, for a few slices
    hoddow(series)              counts, means, and spread over a calendar grid
    concentration(events, layout)   defect counts per station and defect kind

Each function returns the numbers a chart draws. Nothing here draws.

Shares and quartiles are computed in exact rational arithmetic and rounded
once, so a cumulative share ends on exactly 1.0 and a value on a bin edge lands
in the same bin on every platform.

Histogram rules, for a sample of `n` values with range `R`:

    sturges             k = ceil(log2 n) + 1 bins
    freedman_diaconis   width h = 2 IQR n^(-1/3),               k = ceil(R / h)
    scott               width h = (24 sqrt(pi))^(1/3) s n^(-1/3), k = ceil(R / h)

`s` is the sample standard deviation on `n - 1`, and `IQR` follows the stated
quantile method. The `k` bins are equal and span the sample from its smallest
value to its largest, so the drawn width `R / k` is at most `h`. A bin holds its
lower edge and not its upper edge, and the last bin holds both.

Quartiles follow one of two named methods, and each result says which:

    tukey_hinges   the median of each half of the sorted sample, with the middle
                   value in both halves when `n` is odd
    linear         linear interpolation at position (n - 1) q of the sorted sample

A run chart reads a series against its median. A point on the median belongs to
no run and does not end one. With `n1` points above and `n2` below, the expected
count of runs is `1 + 2 n1 n2 / (n1 + n2)`. The two verdicts come from the exact
distribution of the arrangements of `n1` and `n2` points, all equally likely
under no pattern:

    runs_about_median   too_few when P(runs <= observed) <= alpha / 2
                        too_many when P(runs >= observed) <= alpha / 2
    longest_run         long when P(longest >= observed) <= alpha

`hoddow` sorts timestamped values into one of two calendar grids and gives each
cell its count, its mean, and its sample standard deviation on `n - 1`:

    hoddow   7 rows, the days mon to sun, by 24 columns, the hours 00 to 23
    womsoy   4 rows, the seasons dec_feb, mar_may, jun_aug, and sep_nov, by
             5 columns, the weeks of the month 1 to 5

The week of the month is `(day - 1) // 7 + 1`, so days 1 to 7 are week 1 and
days 29 to 31 are week 5. A cell with no value has a count of 0 and no mean. A
cell with one value has no standard deviation. The grid reads each timestamp's
own calendar fields and converts no time zone.

`concentration` counts defects into one cell per station and defect kind. The
stations come from the layout, in its order, so a station with no defect keeps
its row of zeros. Each cell also carries its share of all defects.

Choices the design leaves open:

- The design gives no fields for `ParetoResult` and `HistogramResult`, and no
  rule for a run chart's verdicts. The fields and the two exact tests above are
  this module's.
- The design's calls take a `cfg` object. These take keyword arguments.
- `box_plot` takes its groups already split, as a mapping of group to values,
  and the design's `by` argument is not taken.
- The three papers gate VG-CHT-02 names for the histogram rules were not read.
  The design marks them unread. The formulas above are the ones the tests
  check, against numpy's estimators of the same names.
- A total of zero has no shares. `pareto` and `pie` then return each count with
  a share of 0.0.
- A sample of one distinct value gets one bin of width 1 centered on it.
- The count of bins takes a ratio `R / h` within one part in 10^12 of a whole
  number as that number.
- The design gives a calendar grid "cell counts and per-cell dispersion" and
  says no more. The row and column labels, the mean, the standard deviation on
  `n - 1` as the dispersion, the week of the month by sevens from day 1, and
  the four seasons as three-month blocks named by their months are this
  module's. The seasons are not named winter or summer, because those names
  swap between hemispheres.

- `concentration` takes `(station_id, defect_kind)` pairs and the layout as an
  ordered list of station ids. The defect kinds are the ones the events hold,
  in sorted order, unless the caller declares them, and a declared kind with
  no defect keeps its column of zeros. An event at a station the layout lacks,
  or of a kind the caller did not declare, is refused. The design does not say
  what such an event does.

Not built here: the X-Y map and rendering.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from datetime import datetime
from fractions import Fraction
from functools import lru_cache
from itertools import pairwise
from numbers import Integral, Real
from typing import Literal

from pydantic import BaseModel, ConfigDict

from twinflow.lss._exact import as_fraction, sqrt_fraction, to_float
from twinflow.lss.capability import SpecLimits
from twinflow.lss.core import summarize
from twinflow.lss.errors import InsufficientDataError, LssError

__all__ = [
    "BoxPlotGroup",
    "BoxPlotResult",
    "ConcentrationResult",
    "GridKind",
    "HistogramResult",
    "HistogramRule",
    "HoddowResult",
    "ParetoResult",
    "ParetoRow",
    "PieResult",
    "QuantileMethod",
    "RunChartResult",
    "box_plot",
    "concentration",
    "histogram",
    "hoddow",
    "pareto",
    "pie",
    "run_chart",
]

HistogramRule = Literal["sturges", "freedman_diaconis", "scott"]
QuantileMethod = Literal["tukey_hinges", "linear"]
GridKind = Literal["hoddow", "womsoy"]

_DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_HOURS = tuple(f"{hour:02d}" for hour in range(24))
_SEASONS = ("dec_feb", "mar_may", "jun_aug", "sep_nov")
_WEEKS = ("1", "2", "3", "4", "5")

#: Scott's constant, (24 sqrt(pi))^(1/3), about 3.4908.
_SCOTT = (24.0 * math.sqrt(math.pi)) ** (1.0 / 3.0)

#: A ratio this close to a whole number, relative to itself, counts as that number.
_WHOLE_TOLERANCE = 1e-12


class ParetoRow(BaseModel):
    model_config = ConfigDict(frozen=True)

    category: str
    count: int
    share: float
    cumulative_share: float


class ParetoResult(BaseModel):
    """Categories by descending count, ties by name, each with its cumulative share."""

    model_config = ConfigDict(frozen=True)

    rows: tuple[ParetoRow, ...]
    total: int


class PieResult(BaseModel):
    """Shares of a whole, in the order the counts were given."""

    model_config = ConfigDict(frozen=True)

    labels: tuple[str, ...]
    counts: tuple[int, ...]
    shares: tuple[float, ...]
    total: int


class HistogramResult(BaseModel):
    """Equal bins over a sample, and the rule that set their count.

    `rule_width` is the width the rule's formula gives. It is None for
    `sturges`, whose formula gives a count. `bin_width` is the width drawn.
    `quantile_method` is set for `freedman_diaconis` alone. `below_lsl` and
    `above_usl` count the values outside a spec, and are None where the spec
    has no such limit.
    """

    model_config = ConfigDict(frozen=True)

    rule: HistogramRule
    n: int
    bin_count: int
    bin_width: float
    rule_width: float | None
    edges: tuple[float, ...]
    counts: tuple[int, ...]
    quantile_method: QuantileMethod | None
    spec: SpecLimits | None
    below_lsl: int | None
    above_usl: int | None


class RunChartResult(BaseModel):
    """A series against its median: how many runs, how many expected, how long the longest."""

    model_config = ConfigDict(frozen=True)

    n: int
    median: float
    #: Points above the median, points below it, and points on it.
    n1: int
    n2: int
    on_median: int
    runs_about_median: int
    expected_runs: float
    longest_run: int
    #: P(runs <= observed) and P(runs >= observed) over equally likely arrangements.
    runs_p_few: float
    runs_p_many: float
    #: P(longest run >= observed) over the same arrangements.
    longest_run_p: float
    alpha: float
    #: `runs_about_median` is too_few, too_many, or none. `longest_run` is long or none.
    patterns: dict[str, str]


class BoxPlotGroup(BaseModel):
    """One group's five numbers, its fences, its whisker ends, and the ids outside the fences."""

    model_config = ConfigDict(frozen=True)

    group: str
    n: int
    min: float
    q1: float
    median: float
    q3: float
    max: float
    fences: tuple[float, float]
    #: The smallest and largest values inside the fences, or the box ends when none is.
    whiskers: tuple[float, float]
    #: By value, then by id.
    outlier_ids: tuple[str, ...]


class BoxPlotResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    groups: tuple[BoxPlotGroup, ...]
    quantile_method: QuantileMethod
    fence_multiplier: float


class ConcentrationResult(BaseModel):
    """Defect counts per station and defect kind, with each cell's share of all defects.

    `counts` and `shares` have one entry per station, in the layout's order,
    and each entry has one value per defect kind.
    """

    model_config = ConfigDict(frozen=True)

    stations: tuple[str, ...]
    kinds: tuple[str, ...]
    counts: tuple[tuple[int, ...], ...]
    shares: tuple[tuple[float, ...], ...]
    total: int


class HoddowResult(BaseModel):
    """A series sorted into a calendar grid, one row of cells per row label.

    `counts`, `means`, and `dispersion` have one entry per row, and each entry
    has one value per column. A mean is None for an empty cell. A dispersion is
    the sample standard deviation on `n - 1`, and None for a cell of fewer than
    two values.
    """

    model_config = ConfigDict(frozen=True)

    kind: GridKind
    row_labels: tuple[str, ...]
    column_labels: tuple[str, ...]
    counts: tuple[tuple[int, ...], ...]
    means: tuple[tuple[float | None, ...], ...]
    dispersion: tuple[tuple[float | None, ...], ...]
    n: int


def _counts(counts: Mapping[str, int], what: str) -> list[tuple[str, int]]:
    if not isinstance(counts, Mapping):
        raise LssError(f"{what} takes a mapping of name to count")
    pairs = []
    for name, count in counts.items():
        if not isinstance(name, str):
            raise LssError(f"{what} takes names that are strings, got {name!r}")
        if isinstance(count, bool) or not isinstance(count, Integral) or count < 0:
            raise LssError(f"the count of {name!r} must be a whole number of 0 or more")
        pairs.append((name, int(count)))
    return pairs


def _values(sample: Sequence[float], what: str) -> list[Fraction]:
    values = []
    for value in sample:
        if isinstance(value, bool) or not isinstance(value, Real):
            raise LssError(f"{what} must hold numbers, got {value!r}")
        if not math.isfinite(value):
            raise LssError(f"{what} must hold finite numbers, got {value!r}")
        values.append(as_fraction(float(value)))
    return values


def _at(ordered: Sequence[Fraction], position: Fraction) -> Fraction:
    """The value at a 1-based position, the mean of its two neighbors at a half position."""
    low = math.floor(position)
    high = math.ceil(position)
    return (ordered[low - 1] + ordered[high - 1]) / 2


def _median(ordered: Sequence[Fraction]) -> Fraction:
    return _at(ordered, Fraction(len(ordered) + 1, 2))


def _quartiles(ordered: Sequence[Fraction], method: str) -> tuple[Fraction, Fraction]:
    n = len(ordered)
    if method == "tukey_hinges":
        depth = Fraction((n + 3) // 2, 2)
        return _at(ordered, depth), _at(ordered, n + 1 - depth)
    if method == "linear":
        found = []
        for quantile in (Fraction(1, 4), Fraction(3, 4)):
            position = (n - 1) * quantile
            low = math.floor(position)
            high = min(low + 1, n - 1)
            found.append(ordered[low] + (position - low) * (ordered[high] - ordered[low]))
        return found[0], found[1]
    raise LssError(f"quantile method {method!r} is not one of tukey_hinges, linear")


def pareto(counts: Mapping[str, int]) -> ParetoResult:
    """Sort categories by descending count, ties by name, and accumulate their shares."""
    pairs = sorted(_counts(counts, "pareto"), key=lambda pair: (-pair[1], pair[0]))
    total = sum(count for _, count in pairs)
    rows = []
    running = 0
    for category, count in pairs:
        running += count
        rows.append(
            ParetoRow(
                category=category,
                count=count,
                share=to_float(Fraction(count, total)) if total else 0.0,
                cumulative_share=to_float(Fraction(running, total)) if total else 0.0,
            )
        )
    return ParetoResult(rows=tuple(rows), total=total)


def pie(counts: Mapping[str, int], *, max_slices: int = 6) -> PieResult:
    """Each count as a share of the whole, refused past `max_slices` slices."""
    if isinstance(max_slices, bool) or not isinstance(max_slices, int) or max_slices < 1:
        raise LssError(f"max_slices must be a whole number of 1 or more, got {max_slices!r}")
    pairs = _counts(counts, "pie")
    if len(pairs) > max_slices:
        raise LssError(
            f"a pie of {len(pairs)} slices is past the limit of {max_slices}; use pareto, or "
            f"raise max_slices"
        )
    total = sum(count for _, count in pairs)
    return PieResult(
        labels=tuple(name for name, _ in pairs),
        counts=tuple(count for _, count in pairs),
        shares=tuple(to_float(Fraction(count, total)) if total else 0.0 for _, count in pairs),
        total=total,
    )


def _rule_width(
    rule: str, values: Sequence[Fraction], ordered: Sequence[Fraction], method: str
) -> float:
    n = len(values)
    if rule == "freedman_diaconis":
        low, high = _quartiles(ordered, method)
        width = 2.0 * to_float(high - low) * n ** (-1.0 / 3.0)
        if width == 0.0:
            raise LssError(
                "the interquartile range is zero, so the freedman_diaconis width is zero; use "
                "sturges"
            )
        return width
    # The caller bins a sample of one distinct value on its own, so two values differ here.
    spread = summarize([to_float(value) for value in values]).sd
    if not spread:
        raise LssError("the standard deviation is zero, so the scott width is zero")
    return _SCOTT * spread * n ** (-1.0 / 3.0)


def histogram(
    sample: Sequence[float],
    spec: SpecLimits | None = None,
    rule: HistogramRule = "sturges",
    *,
    quantile_method: QuantileMethod = "tukey_hinges",
) -> HistogramResult:
    """Bin a sample into equal bins whose count comes from `rule`.

    `spec` is carried into the result, with the count of values below its
    lower limit and above its upper limit. `quantile_method` sets how the
    interquartile range of `freedman_diaconis` is taken.
    """
    if rule not in ("sturges", "freedman_diaconis", "scott"):
        raise LssError(f"rule {rule!r} is not one of sturges, freedman_diaconis, scott")
    if quantile_method not in ("tukey_hinges", "linear"):
        raise LssError(f"quantile method {quantile_method!r} is not one of tukey_hinges, linear")
    values = _values(sample, "a histogram sample")
    n = len(values)
    if n == 0:
        raise InsufficientDataError("a histogram needs at least 1 value")
    ordered = sorted(values)
    low, high = ordered[0], ordered[-1]
    span = high - low

    rule_width: float | None = None
    if span == 0:
        bin_count = 1
        edges = [low - Fraction(1, 2), low + Fraction(1, 2)]
    else:
        if rule == "sturges":
            bin_count = math.ceil(math.log2(n)) + 1
        else:
            rule_width = _rule_width(rule, values, ordered, quantile_method)
            ratio = to_float(span) / rule_width
            bin_count = max(1, math.ceil(ratio * (1.0 - _WHOLE_TOLERANCE)))
        edges = [low + span * Fraction(i, bin_count) for i in range(bin_count)] + [high]

    counts = [0] * bin_count
    for value in values:
        index = 0 if span == 0 else math.floor((value - low) * bin_count / span)
        counts[min(index, bin_count - 1)] += 1

    return HistogramResult(
        rule=rule,
        n=n,
        bin_count=bin_count,
        bin_width=to_float(edges[1] - edges[0]),
        rule_width=rule_width,
        edges=tuple(to_float(edge) for edge in edges),
        counts=tuple(counts),
        quantile_method=quantile_method if rule == "freedman_diaconis" else None,
        spec=spec,
        below_lsl=(
            None
            if spec is None or spec.lsl is None
            else sum(value < as_fraction(spec.lsl) for value in values)
        ),
        above_usl=(
            None
            if spec is None or spec.usl is None
            else sum(value > as_fraction(spec.usl) for value in values)
        ),
    )


@lru_cache(maxsize=4096)
def _compositions(total: int, parts: int, longest: int) -> int:
    """How many ways `total` splits into `parts` ordered runs, each of 1 to `longest`."""
    if parts == 0:
        return 1 if total == 0 else 0
    if total < parts:
        return 0
    found = 0
    for dropped in range(parts + 1):
        rest = total - dropped * longest - 1
        if rest < parts - 1:
            break
        found += (-1) ** dropped * math.comb(parts, dropped) * math.comb(rest, parts - 1)
    return found


def _arrangements(n1: int, n2: int, longest: int) -> int:
    """Arrangements of `n1` and `n2` points with no run past `longest`.

    An arrangement of `a` runs of one kind has `a - 1`, `a`, or `a + 1` runs of
    the other, and when the two counts are equal either kind can come first.
    """
    found = 0
    for above in range(n1 + 1):
        ways = _compositions(n1, above, longest)
        if ways == 0:
            continue
        for below, orders in ((above - 1, 1), (above, 2), (above + 1, 1)):
            if below >= 0:
                found += orders * ways * _compositions(n2, below, longest)
    return found


def _splits(total: int, parts: int) -> int:
    """How many ways `total` splits into `parts` ordered runs of any length."""
    if parts == 0:
        return 1 if total == 0 else 0
    return math.comb(total - 1, parts - 1) if total >= parts else 0


def _with_runs(n1: int, n2: int, runs: int) -> int:
    """Arrangements of `n1` and `n2` points with exactly `runs` runs."""
    half, odd = divmod(runs, 2)
    if not odd:
        return 2 * _splits(n1, half) * _splits(n2, half)
    return _splits(n1, half + 1) * _splits(n2, half) + _splits(n1, half) * _splits(n2, half + 1)


def run_chart(series: Sequence[float], *, alpha: float = 0.05) -> RunChartResult:
    """Count the runs of a series about its median, and judge them against no pattern."""
    if not 0.0 < alpha < 1.0:
        raise LssError(f"alpha must lie strictly between 0 and 1, got {alpha}")
    values = _values(series, "a run chart series")
    if not values:
        raise InsufficientDataError("a run chart needs at least 1 point")
    median = _median(sorted(values))
    sides = [value > median for value in values if value != median]
    n1 = sum(sides)
    n2 = len(sides) - n1
    if not sides:
        raise LssError("every point sits on the median, so the series has no run")

    runs = 1
    longest = current = 1
    for before, after in pairwise(sides):
        if before == after:
            current += 1
        else:
            runs += 1
            current = 1
        longest = max(longest, current)

    every = math.comb(n1 + n2, n1)
    few = sum(_with_runs(n1, n2, count) for count in range(1, runs + 1))
    many = every - few + _with_runs(n1, n2, runs)
    shorter = _arrangements(n1, n2, longest - 1) if longest > 1 else 0
    runs_p_few = to_float(Fraction(few, every))
    runs_p_many = to_float(Fraction(many, every))
    longest_run_p = to_float(Fraction(every - shorter, every))

    verdict = "none"
    if runs_p_few <= alpha / 2.0:
        verdict = "too_few"
    elif runs_p_many <= alpha / 2.0:
        verdict = "too_many"
    return RunChartResult(
        n=len(values),
        median=to_float(median),
        n1=n1,
        n2=n2,
        on_median=len(values) - len(sides),
        runs_about_median=runs,
        expected_runs=to_float(1 + Fraction(2 * n1 * n2, n1 + n2)),
        longest_run=longest,
        runs_p_few=runs_p_few,
        runs_p_many=runs_p_many,
        longest_run_p=longest_run_p,
        alpha=alpha,
        patterns={
            "runs_about_median": verdict,
            "longest_run": "long" if longest_run_p <= alpha else "none",
        },
    )


def box_plot(
    samples: Mapping[str, Mapping[str, float] | Sequence[float]],
    *,
    quantile_method: QuantileMethod = "tukey_hinges",
    fence_multiplier: float = 1.5,
) -> BoxPlotResult:
    """The five-number summary of each group, with Tukey fences and the ids outside them.

    A group is a mapping of id to value, or a sequence, whose ids are then the
    positions "0", "1", and so on. Groups keep the order they are given in.
    """
    if quantile_method not in ("tukey_hinges", "linear"):
        raise LssError(f"quantile method {quantile_method!r} is not one of tukey_hinges, linear")
    if isinstance(fence_multiplier, bool) or not isinstance(fence_multiplier, Real):
        raise LssError(f"fence_multiplier must be a number, got {fence_multiplier!r}")
    if not math.isfinite(fence_multiplier) or fence_multiplier <= 0:
        raise LssError(f"fence_multiplier must be above zero, got {fence_multiplier}")
    if not isinstance(samples, Mapping):
        raise LssError("box_plot takes a mapping of group to values")
    reach = as_fraction(float(fence_multiplier))

    groups = []
    for name, members in samples.items():
        if isinstance(members, Mapping):
            ids = [str(key) for key in members]
            raw = list(members.values())
        else:
            raw = list(members)
            ids = [str(index) for index in range(len(raw))]
        values = _values(raw, f"group {name!r}")
        if not values:
            raise InsufficientDataError(f"group {name!r} holds no value")
        ordered = sorted(values)
        q1, q3 = _quartiles(ordered, quantile_method)
        lower = q1 - reach * (q3 - q1)
        upper = q3 + reach * (q3 - q1)
        inside = [value for value in ordered if lower <= value <= upper]
        outside = sorted(
            (value, member)
            for value, member in zip(values, ids, strict=True)
            if value < lower or value > upper
        )
        groups.append(
            BoxPlotGroup(
                group=str(name),
                n=len(values),
                min=to_float(ordered[0]),
                q1=to_float(q1),
                median=to_float(_median(ordered)),
                q3=to_float(q3),
                max=to_float(ordered[-1]),
                fences=(to_float(lower), to_float(upper)),
                whiskers=(
                    (to_float(inside[0]), to_float(inside[-1]))
                    if inside
                    else (to_float(q1), to_float(q3))
                ),
                outlier_ids=tuple(member for _, member in outside),
            )
        )
    return BoxPlotResult(
        groups=tuple(groups),
        quantile_method=quantile_method,
        fence_multiplier=float(fence_multiplier),
    )


def hoddow(series: Sequence[tuple[datetime, float]], *, kind: GridKind = "hoddow") -> HoddowResult:
    """Sort timestamped values into a calendar grid: counts, means, and spread per cell.

    `series` holds `(timestamp, value)` pairs in any order. `kind` is `hoddow`,
    the day of the week by the hour of the day, or `womsoy`, the season of the
    year by the week of the month. An empty series gives a grid of zero counts.
    """
    if kind == "hoddow":
        rows, columns = _DAYS, _HOURS
    elif kind == "womsoy":
        rows, columns = _SEASONS, _WEEKS
    else:
        raise LssError(f"grid kind {kind!r} is not one of hoddow, womsoy")
    if isinstance(series, (str, bytes)) or not isinstance(series, Sequence):
        raise LssError("hoddow takes a sequence of (timestamp, value) pairs")

    cells: list[list[list[Fraction]]] = [[[] for _ in columns] for _ in rows]
    for position, pair in enumerate(series):
        if isinstance(pair, (str, bytes)) or not isinstance(pair, Sequence) or len(pair) != 2:
            raise LssError(f"entry {position} of the series is not a (timestamp, value) pair")
        when, value = pair
        if not isinstance(when, datetime):
            raise LssError(f"entry {position} has {when!r} where a datetime is needed")
        (number,) = _values([value], f"entry {position} of the series")
        if kind == "hoddow":
            row, column = when.weekday(), when.hour
        else:
            row, column = (when.month % 12) // 3, (when.day - 1) // 7
        cells[row][column].append(number)

    means: list[tuple[float | None, ...]] = []
    spreads: list[tuple[float | None, ...]] = []
    for row_cells in cells:
        row_means: list[float | None] = []
        row_spreads: list[float | None] = []
        for values in row_cells:
            count = len(values)
            total = sum(values, Fraction(0))
            row_means.append(to_float(total / count) if count else None)
            if count < 2:
                row_spreads.append(None)
                continue
            squares = sum((value * value for value in values), Fraction(0))
            row_spreads.append(sqrt_fraction((squares - total * total / count) / (count - 1)))
        means.append(tuple(row_means))
        spreads.append(tuple(row_spreads))
    return HoddowResult(
        kind=kind,
        row_labels=rows,
        column_labels=columns,
        counts=tuple(tuple(len(values) for values in row_cells) for row_cells in cells),
        means=tuple(means),
        dispersion=tuple(spreads),
        n=len(series),
    )


def _names(values: Sequence[str], what: str) -> tuple[str, ...]:
    """A list of distinct non-empty names, kept in the order given."""
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise LssError(f"{what} is a list of names")
    seen: set[str] = set()
    for value in values:
        if not isinstance(value, str) or not value:
            raise LssError(f"{what} holds {value!r}, which is not a non-empty name")
        if value in seen:
            raise LssError(f"{what} names {value!r} more than once")
        seen.add(value)
    return tuple(values)


def concentration(
    events: Sequence[tuple[str, str]],
    layout: Sequence[str],
    *,
    kinds: Sequence[str] | None = None,
) -> ConcentrationResult:
    """Count defects into one cell per station and defect kind.

    `events` holds `(station_id, defect_kind)` pairs. `layout` is the stations
    in the order they are drawn. `kinds` declares the defect kinds and their
    order, and without it they are the kinds the events hold, sorted. No
    events give the layout with every count zero.
    """
    stations = _names(layout, "the layout")
    if not stations:
        raise LssError("the layout needs at least one station")
    if isinstance(events, (str, bytes)) or not isinstance(events, Sequence):
        raise LssError("concentration takes a sequence of (station_id, defect_kind) pairs")
    pairs: list[tuple[str, str]] = []
    for position, event in enumerate(events):
        if isinstance(event, (str, bytes)) or not isinstance(event, Sequence) or len(event) != 2:
            raise LssError(f"event {position} is not a (station_id, defect_kind) pair")
        station, kind = event
        if not isinstance(station, str) or not isinstance(kind, str) or not kind:
            raise LssError(f"event {position} is not a (station_id, defect_kind) pair of names")
        if station not in stations:
            raise LssError(f"event {position} is at station {station!r}, which the layout lacks")
        pairs.append((station, kind))
    if kinds is None:
        columns = tuple(sorted({kind for _, kind in pairs}))
    else:
        columns = _names(kinds, "kinds")
        for position, (_, kind) in enumerate(pairs):
            if kind not in columns:
                raise LssError(f"event {position} is of kind {kind!r}, which kinds does not list")

    row_of = {station: row for row, station in enumerate(stations)}
    column_of = {kind: column for column, kind in enumerate(columns)}
    counts = [[0] * len(columns) for _ in stations]
    for station, kind in pairs:
        counts[row_of[station]][column_of[kind]] += 1
    total = len(pairs)
    return ConcentrationResult(
        stations=stations,
        kinds=columns,
        counts=tuple(tuple(row) for row in counts),
        shares=tuple(
            tuple(to_float(Fraction(count, total)) if total else 0.0 for count in row)
            for row in counts
        ),
        total=total,
    )
