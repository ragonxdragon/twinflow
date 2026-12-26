---
title: twinflow-lss
description: The Lean Six Sigma statistics, control charts, capability, gage studies, and hypothesis tests, each checked against a published reference.
topic_type: concept
audience: contributors
---

# twinflow-lss

The statistical core behind every finding the agent reports. A control chart,
a capability study, a gage study, or a two-sample test either agrees with the
published reference for that method or the build fails.

## Install

```bash
pip install twinflow-lss
```

## Use

```python
from twinflow.lss import ControlChart, SpecLimits, capability, select_chart

chart = ControlChart(select_chart("continuous", subgroup_size=5))
fit = chart.fit(baseline_subgroups)
violations = chart.evaluate(new_subgroups, fit)

study = capability(values, SpecLimits(lsl=9.4, usl=10.6))
print(study.cpk, study.verdict)
```

`violation_findings`, `capability_findings`, and `gage_rr_findings` turn those
results into `Finding` records, each with an evidence window pointing at the
points that triggered it. Those records are what the agent's `get_findings`
and `run_capability_report` tools read.

## What it covers

- `twinflow.lss.spc`: individuals and moving range, X-bar and R, X-bar and S,
  p, np, c, u, and EWMA charts, frozen Phase I limits, and the Western Electric
  and Nelson rules.
- `twinflow.lss.multivariate`: Hotelling T-squared charts for a group of
  correlated variables, on subgroups or on single observations, with the
  Phase I and Phase II limits.
- `twinflow.lss.cycle_time`: findings read straight off an event log. Each
  station's cycle times are charted on the log scale against the median and sigma
  it is declared to run at, so a short run needs no baseline.
- `twinflow.lss.capability`: Cp, Cpk, Pp, Ppk, Cpm, the Bissell interval on
  Cpk, observed and expected PPM, and a capable, unproven, or shortfall verdict.
- `twinflow.lss.msa`: the crossed Gage R and R ANOVA with modified large sample
  confidence intervals on each variance component, a bias study of one
  reference part, a linearity study across five or more, and a stability
  study of a master part over time.
- `twinflow.lss.hypothesis`: an assumption checker that picks Welch, pooled,
  paired, or rank tests, plus TOST equivalence, one-way ANOVA, multiple
  comparison adjustment, a Pearson or Spearman correlation with its
  interval, and Wilks' lambda for several variables across groups.
- `twinflow.lss.core`: summary statistics and least squares, both computed in
  exact rational arithmetic and rounded once.
- `twinflow.lss.nonlinear`: nonlinear least squares by Levenberg-Marquardt
  from a start value. A run that does not converge returns a fit marked so,
  and so does a run that stops where a parameter no longer changes the model.
  It is checked against an independent solver, against the linear core, and
  against the 14 NIST nonlinear datasets that gate `VAL-GATE-NIST-004` names.
- `twinflow.lss.trend`: linear and exponential trend fits on the least squares
  core, a Weibull hazard fit by maximum likelihood, and the time at which a
  fitted trend reaches a threshold, with an interval.
- `twinflow.lss.charts`: the numbers behind a Pareto chart, a histogram, a run
  chart, a box plot, a pie, a calendar grid, and a concentration diagram.
- `twinflow.lss.schedule`: the critical path, the slack of each task, and the
  PERT estimates of an improvement plan.
- `twinflow.lss.ranking`: a Pugh matrix of what-ifs against the current state,
  with a stoplight class per what-if.

## Trends and time to threshold

`fit_trend` fits one of three models, and `time_to_threshold` says when a
fitted line reaches a level.

| Model            | Input               | What is fitted                                |
| ---------------- | ------------------- | --------------------------------------------- |
| `linear`         | (time, level) pairs | `level = a + b * time` by least squares       |
| `exponential`    | (time, level) pairs | `ln(level) = a + b * time` by least squares   |
| `weibull_hazard` | failure times       | Weibull shape and scale by maximum likelihood |

```python
from twinflow.lss import fit_trend, time_to_threshold

# (day, bearing temperature)
readings = [(0, 61.2), (1, 61.9), (2, 62.1), (3, 63.0), (4, 63.2), (5, 64.1), (6, 64.3), (7, 65.2)]
fit = fit_trend(readings)
due = time_to_threshold(fit, 75.0, level=0.90)
print(round(fit.slope, 2), due.status)
print(round(due.point, 1), round(due.lower, 1), round(due.upper, 1))
```

```text
0.55 bounded
25.1 23.0 27.7
```

The line rises 0.55 a day and reaches 75.0 on day 25.1. The interval, day 23.0
to day 27.7, holds every day whose 90% prediction interval for a new reading
contains 75.0. When the slope does not differ from zero at that level, the
data also support a trend that never reaches the threshold. The result is then
`unbounded` and carries no ends.

```python
# hours to failure
lives = [9800, 14200, 17500, 19900, 22400, 24100, 26800, 29500, 33000, 38700]
wear = fit_trend(lives, "weibull_hazard")
print(round(wear.shape, 2), round(wear.scale))
print(round(wear.shape_interval.lower, 2), round(wear.shape_interval.upper, 2))
```

```text
3.14 26418
1.8 4.87
```

A shape above 1 is a failure rate that rises with age. The interval is a 95%
profile likelihood interval, and here it lies above 1. `wear.hazard(t)` is the
fitted failure rate at age `t`.

The module has four limits:

- A Weibull fit has no time to threshold.
- Every failure time is a failure. Censored times are not handled.
- The interval for a time assumes independent normal errors of one variance
  about the line. On the `exponential` model that assumption is on the
  logarithm of the level.
- Nothing else in the workspace calls this module. `twinflow.fleet.pdm`
  computes its own time to threshold from a slope interval.

## Chart statistics

`twinflow.lss.charts` returns the numbers a chart draws. It draws nothing.

```python
from datetime import datetime

from twinflow.lss import box_plot, histogram, hoddow, pareto, run_chart

reasons = pareto({"damaged": 12, "late": 30, "wrong_item": 12, "other": 6})
print([(row.category, row.cumulative_share) for row in reasons.rows])

chart = run_chart([1, 2, 3, 4, 5, 6, 7, 8, 9, 10])
print(chart.runs_about_median, chart.expected_runs, chart.patterns)

bins = histogram(list(range(1, 17)), rule="sturges")
print(bins.bin_count, bins.edges, bins.counts)

weights = {f"p{i}": value for i, value in enumerate([2, 3, 4, 5, 6, 7, 8, 9, 10, 30])}
box = box_plot({"line-1": weights}).groups[0]
print(box.q1, box.median, box.q3, box.fences, box.outlier_ids)

picks = [
    (datetime(2026, 1, 5, 8, 15), 10),
    (datetime(2026, 1, 5, 8, 45), 14),
    (datetime(2026, 1, 12, 8, 0), 12),
    (datetime(2026, 1, 6, 8, 30), 7),
]
grid = hoddow(picks)
monday, eight = grid.row_labels.index("mon"), grid.column_labels.index("08")
print(grid.counts[monday][eight], grid.means[monday][eight], grid.dispersion[monday][eight])
```

```text
[('late', 0.5), ('damaged', 0.7), ('wrong_item', 0.9), ('other', 1.0)]
2 6.0 {'runs_about_median': 'too_few', 'longest_run': 'long'}
5 (1.0, 4.0, 7.0, 10.0, 13.0, 16.0) (3, 3, 3, 3, 4)
4.0 6.5 9.0 (-3.5, 16.5) ('p9',)
3 12.0 2.0
```

| Call            | What it returns                                                                    |
| --------------- | ---------------------------------------------------------------------------------- |
| `pareto`        | categories by descending count, ties by name, each with its cumulative share       |
| `histogram`     | equal bins whose count comes from `sturges`, `freedman_diaconis`, or `scott`       |
| `run_chart`     | runs about the median, the expected count, the longest run, and two verdicts       |
| `box_plot`      | each group's five numbers, Tukey fences, whisker ends, and the ids outside them    |
| `pie`           | each count as a share of the whole, refused past six slices unless the limit moves |
| `hoddow`        | counts, means, and standard deviations over a day-by-hour or season-by-week grid   |
| `concentration` | defect counts and shares, one cell per station and defect kind                     |

A run chart's two verdicts are exact. Under no pattern, every arrangement of
the points above and below the median is equally likely. The series above has
two runs, and 2 of the 252 arrangements of five and five have two or fewer, so
the count of runs is `too_few` at the default `alpha` of 0.05. 10 of the 252
have a run of five or more, so the longest run is `long`. A point on the median
is in no run and ends none.

A quartile follows a named method, `tukey_hinges` by default or `linear`, and
the result says which. Shares and quartiles are computed in exact rational
arithmetic and rounded once.

`hoddow` sorts timestamped values into a grid and gives each cell its count,
its mean, and its sample standard deviation on `n - 1`. The default grid is the
day of the week by the hour of the day, 7 rows by 24 columns. With
`kind="womsoy"` it is the season of the year by the week of the month, 4 rows
by 5 columns. A season is a block of three months named by its months,
`dec_feb`, `mar_may`, `jun_aug`, or `sep_nov`, and the week of the month counts
by sevens from day 1, so days 29 to 31 are week 5. The 5th and the 12th of
January 2026 are Mondays, so the example's Monday 08 cell holds three values.
A cell with no value has no mean, and a cell with one value has no standard
deviation. The grid reads each timestamp's own calendar fields and converts no
time zone.

`concentration` counts defects into one cell per station and defect kind, and
gives each cell its share of all defects. The stations come from a layout, in
its order, so a station with no defect keeps its row of zeros:
`concentration([("pack", "torn"), ("pick", "wrong_item")], ["receive", "pick", "pack"])`
has the counts `((0, 0), (0, 1), (1, 0))` under the kinds `torn` and
`wrong_item`. It refuses a defect at a station the layout lacks.

The module has five limits:

- It does not draw. No SVG and no text table comes out of it.
- The X-Y map of the design is not built.
- `box_plot` takes groups that are already split.
- A total of zero has no shares, so `pareto` and `pie` return each count with
  a share of 0.0.
- Nothing else in the workspace calls this module.

## Critical path and PERT

`twinflow.lss.schedule` schedules an improvement plan: tasks, the tasks each
one depends on, and three durations per task in seconds, optimistic `a_s`,
most likely `m_s`, and pessimistic `b_s`.

```python
from twinflow.lss import cpm, plan_from_mapping

HOUR = 3600
rows = [
    ("measure_baseline", 2, 4, 6, []),
    ("order_labels", 3, 5, 13, []),
    ("draft_standard_work", 4, 5, 6, ["measure_baseline"]),
    ("brief_shift_leads", 1, 2, 9, ["measure_baseline"]),
    ("set_up_station", 2, 5, 8, ["order_labels", "draft_standard_work"]),
    ("train_pickers", 3, 3, 3, ["brief_shift_leads"]),
    ("run_pilot", 1, 4, 7, ["set_up_station", "train_pickers"]),
]
plan = plan_from_mapping(
    {
        "tasks": [
            {"task_id": name, "a_s": a * HOUR, "m_s": m * HOUR, "b_s": b * HOUR, "depends_on": needs}
            for name, a, m, b, needs in rows
        ]
    }
)

result = cpm(plan)
print(result.duration_s / HOUR, result.critical_path)
print({task.task_id: task.slack_s / HOUR for task in result.tasks if task.slack_s})
path = result.critical_paths[0]
print(path.mean_s / HOUR, round(path.variance_s2**0.5 / HOUR, 2))
```

```text
18.0 ('measure_baseline', 'draft_standard_work', 'set_up_station', 'run_pilot')
{'order_labels': 3.0, 'brief_shift_leads': 4.0, 'train_pickers': 4.0}
18.0 1.6
```

Each task's expected duration is `(a + 4 m + b) / 6` and its variance is
`((b - a) / 6)^2`. A task starts when every task it depends on has finished.
The forward pass gives each task its earliest start and finish, the backward
pass its latest, and slack is the gap between the two starts. A task with no
slack is on a critical path. A critical path's mean is the plan's duration,
and its variance is the sum of its tasks' variances, which treats the task
durations as independent. That is a modeling assumption.

Every figure is computed in exact rational arithmetic and rounded once, so a
critical task's slack is exactly `0.0`, and two routes of equal length are
both critical whatever their decimals. A plan with several critical paths
reports the count of all of them and lists the first 16, or as many as
`max_paths` asks for.

`cpm` refuses a plan with a dependency cycle and names the cycle. It also
refuses a dependency on a task the plan lacks, a repeated task id, and
durations that are negative or not in the order `a_s <= m_s <= b_s`.
`plan_from_mapping` refuses a key it does not read, so a misspelled
`depends_on` is an error.

The module has four limits:

- It returns no interval and no probability of finishing by a date. Either
  needs a distribution for the sum along a path.
- Dependencies are finish-to-start with no lag. A task has no calendar, no
  resource limit, and no fixed date.
- It reads no file. `plan_from_mapping` takes a mapping that is already
  parsed, and the plan shape has no published JSON schema.
- Nothing else in the workspace calls this module.

## What-if ranking

`twinflow.lss.ranking` ranks competing changes against the current state. Each
what-if brings one test result per criterion, the outcome of comparing it with
the current state on that metric, and the ranking reads a score off each
result. It runs no test of its own.

```python
from twinflow.lss import (
    HypothesisConfig,
    RankingConfig,
    RankingCriterion,
    StoplightRule,
    WhatIfCandidate,
    compare,
    rank_whatifs,
)

margin = HypothesisConfig(min_meaningful_difference=5.0)
current = [100.0, 101.0, 99.0, 100.5, 99.5, 100.2, 99.8, 100.1, 100.4, 99.6]
add_lane = [value + 20.0 for value in current]
relabel = [value + 0.1 for value in current[::-1]]

lights = {
    "positive": ("green", "green", "yellow"),
    "zero": ("yellow", "red", "red"),
    "negative": ("red", "red", "red"),
}
cfg = RankingConfig(
    criteria=[RankingCriterion(metric_id="throughput", direction="higher_is_better")],
    stoplight=[
        StoplightRule(impact_band=band, cost_class=cost, stoplight=light)
        for band, row in lights.items()
        for cost, light in zip(("low", "medium", "high"), row, strict=True)
    ],
)
table = rank_whatifs(
    [
        WhatIfCandidate(
            whatif_id="relabel",
            cost_class="low",
            results={"throughput": compare(relabel, current, margin)},
        ),
        WhatIfCandidate(
            whatif_id="add_lane",
            cost_class="medium",
            results={"throughput": compare(add_lane, current, margin)},
        ),
    ],
    cfg,
)
print(table.order)
print([(row.whatif_id, row.scores, row.net_score, row.stoplight) for row in table.rows])
```

```text
('add_lane', 'relabel')
[('relabel', (0,), 0, 'yellow'), ('add_lane', (1,), 1, 'green')]
```

| Score | When                                                                                  |
| ----- | ------------------------------------------------------------------------------------- |
| `+1`  | the change is statistically and practically significant, and it improves the metric   |
| `-1`  | the change meets the same two bars, and it worsens the metric                         |
| `0`   | anything else: not significant, below the margin, an equivalence result, or no result |

Statistically significant is judged after the p-values of every result in the
call are adjusted as one family, by Benjamini-Hochberg unless the config says
Bonferroni. Practically significant is the result's own verdict, which
`compare` gives when it is run with a margin. The estimate of a result is the
what-if minus the current state, so the example calls
`compare(add_lane, current, margin)`.

The net score is the sum of the scores, with no weights. Its sign picks the
impact band, and the configured matrix of impact band by cost class gives the
stoplight class. The matrix must hold each of its nine cells exactly once. A
what-if with no score of `+1` is never `green`: where the matrix says `green`
for it, the class is `yellow`. `order` lists the ids by net score, highest
first, and ties go by id.

The module has four limits:

- A criterion compared by a rank test cannot score, because a rank test
  result carries no practical verdict.
- It takes results that are already computed. It reads no what-if record, no
  criteria file, and no metric registry.
- The cost class is declared per what-if. Nothing here measures cost.
- Nothing else in the workspace calls this module.

## Bias and linearity

`bias_study` takes repeated readings of one part whose reference value is
known. `linearity_study` takes five or more such parts and fits the line of
bias against reference value.

```python
from twinflow.lss import bias_study, linearity_study

bias = bias_study([10.1, 10.3, 9.9, 10.2, 10.0], 10.0, process_variation=2.0)
print(bias.bias, bias.pct_bias, bias.significant)
# 0.1 5.0 False

line = linearity_study(
    [(1, [1.3]), (2, [2.2]), (3, [3.0]), (4, [3.9]), (5, [4.6])],
    process_variation=6.0,
)
print(line.slope, line.intercept, round(line.slope_p, 4), line.significant)
# -0.17 0.51 0.003 True
print(line.pct_linearity, line.linearity)
# 17.0 1.02
```

A bias is `significant` when its interval excludes zero, and a line is
`significant` when its slope's p-value is below one minus the level of the
config. `line.points` carries, for each reference value, the mean bias, the
fitted bias, and the band for the mean bias there.

The two studies have four limits:

- The caller supplies each reference value and the process variation. Nothing
  here derives either.
- The tests treat the readings as independent normal draws of one variance.
- Neither study builds a finding. The attribute agreement analysis of the
  same design section is not built.
- Nothing else in the workspace calls either function.

## Stability

`stability_study` takes repeated readings of one master part, one subgroup
per occasion in time order. It fits an X-bar and R chart on those subgroups
and reads the same subgroups against it.

```python
from twinflow.lss import stability_study

steady = [[9.9, 10.1], [10.1, 9.9]] * 12
result = stability_study([*steady, [12.0, 12.2]], reference=10.0)
print(result.verdict, result.stability_violations)
# unstable ('nelson.1', 'nelson.2', 'we.1')
print(round(result.bias, 3), result.range_signals)
# 0.084 ()
```

The last occasion's mean is beyond the upper limit, which fires `we.1` and
`nelson.1`. It also lifts the center line above the 24 means before it, and
that run on one side fires `nelson.2`. The verdict is `unstable` when one of
the rules in `stability_rules` fires or a range is outside the range chart's
limits, and `result.violations` carries every violation whichever rules
decide.

The study has four limits:

- The limits come from the subgroups they judge. Of 250 seeded studies with
  nothing injected, the study calls 62 unstable, so one unstable verdict is
  weak evidence that a device drifts.
- Under the chart's default policy it refuses fewer than 25 occasions.
- Every occasion has the same number of readings, two or more.
- It builds no finding, and nothing else in the workspace calls it.

## Correlation

`correlate` takes two series of the same length, paired by position, and
returns the `TestResult` the other tests return. Its `statistic` and its
`estimate` are the coefficient, and `estimate_ci` is the Fisher interval for
it.

```python
from twinflow.lss import correlate

queue_m = [1, 2, 3, 4, 5]
late_orders = [2, 4, 5, 4, 5]

line = correlate(queue_m, late_orders, method="pearson")
print(line.test, round(line.estimate, 4), line.decision, round(line.p_value, 3))
# pearson 0.7746 fail_to_reject 0.124

curve = correlate(queue_m, [1, 8, 27, 64, 125], method="spearman")
print(curve.estimate, curve.p_value)
# 1.0 0.0
```

With no `method`, the checker picks Pearson when both series pass the
normality test and Spearman otherwise. The result's `selection_rule` names the
choice, and `why_selected` holds the checks behind it.

The function has four limits:

- It needs at least four pairs, and it refuses a series that is constant.
- The p-value and the interval treat the pairs as independent draws. Two
  series that both trend correlate whether or not one drives the other, and
  the result reports each series' lag-1 autocorrelation without adjusting for
  it.
- The Spearman interval uses the width of the Pearson one. The validation
  section gives its measured coverage.
- A correlation has no practical margin, so `practically_significant` is
  None and `rank_whatifs` scores it 0.

## Multivariate control

`twinflow.lss.multivariate` charts a group of variables that move together,
such as the temperature and the vibration of one motor. A Hotelling T-squared
chart plots one value for each point: its distance from the baseline mean,
measured against the baseline covariance. A point can sit inside the usual
range of every variable and still be far from the baseline, when the
variables stop moving together.

```python
from twinflow.lss.multivariate import fit_t2_individuals

# Bearing temperature in C and vibration in mm/s on one motor.
baseline = [
    [61.2, 2.31], [60.4, 2.18], [62.9, 2.52], [61.8, 2.40], [59.7, 2.09],
    [63.4, 2.61], [60.9, 2.27], [62.1, 2.43], [61.5, 2.33], [60.1, 2.15],
    [62.6, 2.49], [61.0, 2.29], [63.0, 2.55], [59.9, 2.12], [61.7, 2.37],
    [62.3, 2.46], [60.6, 2.21], [61.4, 2.35], [62.8, 2.50], [60.3, 2.19],
]
fit = fit_t2_individuals(baseline, alpha=0.01)
print(fit.signals, round(fit.lower_limit, 3), round(fit.upper_limit, 2))
# () 0.011 8.37

watched = fit.monitor([[62.5, 2.47], [62.5, 2.15]])
print([round(value, 1) for value in watched.statistics], round(watched.upper_limit, 2))
# [1.6, 843.6] 13.33
print(watched.signals)
# (1,)
```

Both later readings are inside the range each variable covered in the
baseline. The second pairs a warm bearing with low vibration, which the
baseline never did, and it is the one the chart flags.

`fit_t2_subgroups` takes subgroups of equal size and plots one value for each
subgroup mean. `fit_t2_individuals` takes single observations. Each fit tests
its own points against the Phase I limit, and `monitor` tests later points
against the Phase II limit. The four limits are the ones the NIST/SEMATECH
e-Handbook prints in sections 6.5.4.3.1 to 6.5.4.3.4, and the module
docstring writes them out. `alpha` has no default.

What the chart does not do:

- It says which point is unusual and not which variable moved.
- The limits assume the variables are jointly normal and the points
  independent. No check of either runs.
- A baseline whose variables are linearly dependent has no inverse covariance,
  and the fit refuses it with `SingularCovarianceError`. No PCA reduction is
  built.
- Subgroups of unequal size are refused.
- A point removed from the baseline after its cause was found means a second
  fit on the rows that remain. The module keeps no record of what was removed.

## Several variables across groups

`compare_many_multivariate` compares the mean vectors of two or more groups
on several variables at once. It is the multivariate analysis of variance:
the statistic is Wilks' lambda, the share of the total spread that lies
within the groups, and its p-value comes from an F approximation.

```python
from twinflow.lss import compare_many_multivariate

# Cycle time in s and scrap in % on one station, eight runs under each setting.
baseline = [[40.4, 1.8], [40.9, 2.0], [41.8, 2.3], [40.6, 1.9],
            [41.1, 2.1], [41.2, 2.1], [41.5, 2.2], [42.0, 2.4]]
faster = [[40.0, 2.7], [40.1, 2.7], [39.5, 2.5], [39.8, 2.6],
          [39.9, 2.9], [40.3, 2.8], [40.4, 2.8], [39.6, 2.4]]
tuned = [[39.6, 1.7], [39.9, 1.6], [40.0, 1.8], [40.5, 2.1],
         [39.7, 1.7], [40.2, 1.9], [40.3, 1.9], [40.6, 2.0]]

result = compare_many_multivariate([baseline, faster, tuned])
print(result.verdict_sentence)
# manova_wilks: the group mean vectors differ (Wilks' lambda 0.01229, F(4, 40) = 80.22, p = 1.47e-18).
print(round(result.statistic, 4), result.df, round(result.effect_size.value, 3))
# 0.0123 (4.0, 40.0) 0.889
```

The result is the `TestResult` the other tests return. Its `statistic` is
lambda, its `df` is the two degrees of freedom of the F approximation, and
its `effect_size` is `1 - lambda^(1/t)`, with `t` as the function's docstring
defines it. `why_selected` holds the assumption checks: serial correlation in
each group, normality of each variable in each group, and equal variance of
each variable across the groups.

What the function does not do:

- It offers no other test. When a check fails the test is still Wilks'
  lambda, and the sentence ends by saying a check failed.
- It checks normality one variable at a time. Joint normality requires that
  and is not shown by it.
- It does not compare the covariances between variables across the groups.
- It says the mean vectors differ and not which groups or which variables
  differ. No follow-up comparison is built.
- The F distribution is exact for one or two variables and for two or three
  groups. Beyond both it is an approximation.

## How it is validated

Each validation gate in `gates.yaml` names a test in `tests/` and the reference
it reproduces. The NIST StRD datasets cover summary statistics, ANOVA, linear
regression, and nonlinear regression. The NIST/SEMATECH e-Handbook worked examples cover chart
constants, limits, and capability. A simulated gage study with known variance
components covers interval coverage. One million seeded samples of a process in
control cover the false alarms of an individuals chart: 2,748 alarms, or one in
363.9 samples, against the 370.4 that three-sigma limits give a normal process.
The 95 percent interval around that reference is 356.7 to 384.7. The source and checksum of every reference
file is in [tests/fixtures/README.md](tests/fixtures/README.md).

Least squares never forms the normal equations. It solves by Householder QR and
then refines against residuals computed exactly, which is what lets the higher
difficulty StRD problems, `Filip` and `Wampler5`, agree to the certified
digits.

`tests/test_trend.py` runs the three trend checks that section 7.5.6 of
[the engine design](../../docs/design/lss-engine.md) names:

- VG-TRD-01. A `linear` fit of the NIST dataset `Norris` agrees with the
  certified estimates, standard errors, residual standard deviation, and R
  squared to at least 10 digits. An `exponential` fit of the same data, with
  each level replaced by `exp(level / 1000)`, agrees with the certified line
  divided by 1,000 to at least 10 digits.
- VG-TRD-02. Over 200 seeded samples of 60 failure times from a Weibull of
  shape 2.1 and scale 26,000, the 95% interval holds the shape in 0.950 of
  the samples and the scale in 0.930. The standard error of a coverage at
  0.95 over 200 samples is 0.0154.
- VG-TRD-03. Over 20,000 seeded samples, the 90% interval for the time to a
  threshold holds the true time in 0.9025 of them. The design's band is 0.885
  to 0.915. The samples run through the same algebra written on arrays, and a
  test holds that form to `time_to_threshold` on the first 200 samples.

`tests/test_multivariate.py` runs check VG-SPC-10 of the same design on the
T-squared limits, and holds the plotted value to exact arithmetic:

- Each of the four limits equals the formula the e-Handbook prints, to a
  relative error under 1e-9, over six subgroup shapes, five individual shapes,
  and four values of `alpha`. The reference constant is exact rational
  arithmetic on the printed form. The reference F quantile is a bisection on
  the F tail probability, which does not call the quantile function the
  module calls.
- The e-Handbook's F table, section 1.3.6.7.3, is not in the tree. Gate
  `VAL-GATE-EHB-003` also holds the quantile to that table, so the gate stays
  `specified`.
- On a baseline of 24 rows whose pooled covariance has a condition number near
  150,000, each plotted value agrees with exact rational arithmetic to at
  least 11.7 digits.
- The baseline values of an individuals chart sum to `(m - 1) p`, and a
  change of units or of axes leaves every value where it was.
- Over 3,000 seeded in-control baselines at `alpha` 0.10, a baseline subgroup
  exceeds the Phase I limit at a rate of 0.089 and a later subgroup exceeds
  the Phase II limit at 0.095. A baseline observation is above the upper
  limit at 0.049 and below the lower limit at 0.052, against 0.05 for each,
  and a later observation is above its limit at 0.101. The standard error of
  a rate at 0.10 over 3,000 baselines is 0.0055, and at 0.05 it is 0.0040.

`tests/test_manova.py` runs check VG-HYP-25 of the same design on
`compare_many_multivariate`, and three checks beside it:

- VG-HYP-25. For two groups, lambda equals `1 / (1 + T2 / (n - 2))`, with
  `T2` Hotelling's two-sample statistic worked in exact rational arithmetic,
  to a relative error under 1e-12. The test file gives the derivation.
- With one variable, lambda, the degrees of freedom, and the p-value are those
  of `one_way_anova` on the same groups.
- A change of units or of axes leaves lambda where it was.
- Over 20,000 seeded samples with no difference between the groups, the test
  rejects at a rate of 0.0517 at `alpha` 0.05 for two variables in four
  groups, 0.0505 for three variables in three groups, and 0.0507 for three
  variables in five groups, the one shape of the three where the F
  distribution is an approximation. The standard error of a rate at 0.05 over
  20,000 samples is 0.0015. The samples run through the same algebra written
  on arrays, and a test holds that form to the function on the first 100
  samples of each shape.

The design records in open question 19 that no published worked example for
three or more groups has been retrieved, so no test compares the function
with printed values.

`tests/test_charts.py` runs seven chart checks that sections 7.5.6 and 7.5.9
of the same design name, VG-CHT-01 to VG-CHT-07. Each expected value is worked
by hand in the test, counted over every arrangement, taken from numpy's
histogram estimators, or injected by the test:

- The counts behind a run chart's probabilities equal what listing every
  arrangement gives, for sides of up to six and six points. The three
  probabilities of five series equal the tail shares of the listed
  arrangements.
- The Sturges and Freedman-Diaconis bins equal the edges and counts numpy
  returns for the same sample. The Scott width equals numpy's times the square
  root of `n / (n - 1)`, because numpy takes the standard deviation on `n` and
  this module on `n - 1`.
- On 1,001 evenly spaced normal quantiles the Freedman-Diaconis width stands
  to the Scott width within half a percent of 0.7729, the ratio the two
  formulas give for a normal.
- A day-by-hour grid of seven values and a season-by-week grid of thirteen
  match hand-worked counts, means, and standard deviations. Random series are
  held to a second sorting of the same timestamps.
- Defects injected at known stations and of known kinds, on three seeds and
  in shuffled order, come back with every cell equal to its injected count.

The three papers the design names for the histogram rules were not read. The
design marks them unread.

`tests/test_schedule.py` runs the schedule check that section 7.5.9 of the
same design names, VG-CPM-01. Two networks carry their derivation in the test
file, and every expected mean, variance, start, finish, slack, and critical
path is worked by hand and matched exactly. A second set of tests draws small
plans at random, lists every chain of tasks from a start to an end, and holds
the duration, each slack, and the critical paths to that listing. The paper
PERT comes from was not read.

`tests/test_ranking.py` runs the three ranking checks that section 7.5.9 of
the same design names:

- VG-RNK-01. Three what-ifs on three criteria, eight results in all, with the
  family adjustment, every score, every net score, and the order worked by
  hand in the test file. Under Bonferroni the same results tie two what-ifs,
  and the tie goes by id.
- VG-RNK-02. A what-if on each side of each band boundary, at each cost
  class, takes the class the matrix declares.
- VG-RNK-03. Under a matrix that says `green` in every cell, a what-if with no
  score of `+1` is `yellow` at every cost class.

A further test draws matrices and score tables at random and holds all three
checks on each.

`tests/test_correlate.py` checks `correlate`, for which the design names no
gate:

- A five-pair example is worked by hand: the coefficient, the t value, and
  both ends of the Fisher interval.
- The Pearson coefficient, p-value, and interval agree with scipy's on seeded
  samples, and so do the Spearman coefficient and p-value on samples with
  ties.
- A perfect line gives exactly 1 or -1, and any rising curve gives a Spearman
  of exactly 1.
- Over 600 seeded samples of 40 pairs from a bivariate normal of correlation
  0.6, the 95% interval holds the true value in 568 of them for Pearson and
  566 for Spearman, which is 0.9467 and 0.9433. The standard error of a
  coverage at 0.95 over 600 samples is 0.0089.

The p-value and the interval treat the pairs as independent draws. A series
that trends has its lag-1 autocorrelation reported in the result's trace, and
nothing is adjusted for it.

`tests/test_msa_bias.py` checks `bias_study` and `linearity_study`. The
design's gate for them names an example in the AIAG manual, which is sold and
was not read, so that gate stays open and the checks are these:

- One bias example and one linearity example are worked by hand.
- The bias, its t value, its p-value, and its interval agree with scipy's
  one-sample t test at three levels. The line agrees with scipy's and with
  this package's `least_squares`.
- NIST's Norris dataset certifies a line of y on x. With x as the reference
  value and y as the reading, the line of bias has the same intercept and
  errors and a slope of one less, and the study agrees with the certified
  values to 10 digits or more.
- A line that fits every reading exactly, and readings that all agree, give
  the stated p-values of 0 or 1 with no division by zero.
- The false alarm and detection counts are measured over 1000 seeded studies
  of five reference values with four readings each. With no bias, the
  linearity study flags 59 and the bias study flags 64, against a nominal 50
  with a standard error of 6.9. With a slope of 0.05 the linearity study
  flags 854. With an offset of 0.3 the bias study flags 549, and the
  linearity study flags the same 59 as with no bias.

`tests/test_msa_stability.py` checks `stability_study`, for which the design
names no gate. Its limits and rules are the control chart's, which the chart
gates above cover. These checks cover what the study adds:

- A study of four occasions is worked by hand: the center line, the limits
  on the means and on the range, and the bias.
- The result equals the X-bar and R chart fitted and read on the same
  subgroups.
- A range outside its limits makes a study unstable with no rule firing on
  the means.
- The counts are measured over 250 seeded studies of 30 occasions with five
  readings each and a reading noise of 0.2. With nothing injected the study
  calls 62 unstable, 37 by a rule on the means and 29 by a range. With a step
  of 0.3 after occasion 20 it calls all 250 unstable, and with a drift of 0.4
  across the study it calls all 250 unstable. With one occasion at four
  times the spread it calls 240 unstable, 229 of them by a range.

### Nonlinear regression, dataset by dataset

Gate `VAL-GATE-NIST-004` runs 14 NIST nonlinear regression datasets from both
of the start values each file prints. The solver runs as a caller gets it with
no options: a central-difference Jacobian, the default tolerances, and at most
1,000 trial steps.

A digit count is the log relative error against the certified value. It is
capped at 11, because a certified value is printed to 11 digits. The parameter
column is the smallest count over the dataset's parameters, the residual
column is the count for the residual sum of squares, and `none` means under
one digit. A stop is `converged`, or the label the solver gives a failure.

| Dataset    | NIST difficulty | Start 1 stop     | Start 1 parameter digits | Start 1 residual digits | Start 2 stop | Start 2 parameter digits | Start 2 residual digits |
| ---------- | --------------- | ---------------- | ------------------------ | ----------------------- | ------------ | ------------------------ | ----------------------- |
| `Misra1a`  | lower           | `converged`      | 10.9                     | 10.5                    | `converged`  | 11.0                     | 10.5                    |
| `Chwirut1` | lower           | `converged`      | 10.1                     | 11.0                    | `converged`  | 10.3                     | 11.0                    |
| `Chwirut2` | lower           | `converged`      | 10.3                     | 11.0                    | `converged`  | 10.6                     | 11.0                    |
| `Gauss1`   | lower           | `converged`      | 10.6                     | 11.0                    | `converged`  | 10.6                     | 11.0                    |
| `Gauss2`   | lower           | `converged`      | 10.3                     | 10.6                    | `converged`  | 10.3                     | 10.6                    |
| `Gauss3`   | average         | `converged`      | 10.5                     | 11.0                    | `converged`  | 10.5                     | 11.0                    |
| `Thurber`  | higher          | `converged`      | 9.8                      | 11.0                    | `converged`  | 8.9                      | 11.0                    |
| `BoxBOD`   | higher          | `rank_deficient` | none                     | none                    | `converged`  | 11.0                     | 10.4                    |
| `Rat42`    | higher          | `converged`      | 11.0                     | 11.0                    | `converged`  | 11.0                     | 11.0                    |
| `Rat43`    | higher          | `converged`      | 9.3                      | 11.0                    | `converged`  | 9.3                      | 11.0                    |
| `MGH09`    | higher          | `converged`      | 10.0                     | 11.0                    | `converged`  | 9.3                      | 11.0                    |
| `MGH10`    | higher          | `max_iterations` | none                     | none                    | `converged`  | 9.6                      | 11.0                    |
| `Bennett5` | higher          | `converged`      | 8.1                      | 11.0                    | `converged`  | 7.6                      | 11.0                    |
| `Eckerle4` | higher          | `converged`      | 9.8                      | 10.7                    | `converged`  | 9.8                      | 10.7                    |

From start 2 every dataset reaches its certified parameters, and the gate's
floor of 4 digits holds on each. `Bennett5` has the smallest count.

From start 1 two datasets miss:

- `BoxBOD` stops with `rank_deficient`. The run pushes `b2` out to where the
  model no longer changes with it, and the curve it stops on is the flat line
  at the mean of the data. The fit is marked not converged and carries no
  standard errors.
- `MGH10` uses all 1,000 trial steps and is marked not converged.

Design gate VG-NUM-04 in
[the engine design](../../docs/design/lss-engine.md) names all 27 NIST
nonlinear datasets and sets stricter floors than `VAL-GATE-NIST-004`: 7 digits
from start 2 and 4 from start 1. On these 14 datasets the start-2 floor holds
and the start-1 floor does not hold on `BoxBOD` and `MGH10`. The other 13
datasets are not vendored and not run. Open question OQ-11 of that document
asks whether a published shortfall counts as validated, and it is open.

The table was measured on 2026-12-24 on Windows 11 with Python 3.12,
numpy 2.5.2, and scipy 1.18.1. The last digits of a converged estimate move
with the linear algebra library underneath. `tests/test_validation_strd_nonlinear.py`
runs all 28 fits again, holds each stop exactly, and holds each digit count to
within two digits. `Misra1a` from start 1 measured 10.9 digits on Windows and
9.4 on the Linux runner under Python 3.12.

The public symbols are listed in [API.md](API.md).
