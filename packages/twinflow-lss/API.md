---
title: twinflow-lss API
description: Every public symbol twinflow-lss owns, listed as boundary rule A1.4 asks, so each name has exactly one owning package.
topic_type: reference
audience: contributors
---

# twinflow-lss API

Boundary rule A1.4 gives every public symbol exactly one owning package. These
are the names this package owns, by module.

| Symbol                         | Module         | Kind     | What it is                                                                         |
| ------------------------------ | -------------- | -------- | ---------------------------------------------------------------------------------- |
| `summarize`                    | `core`         | function | Count, mean, variance, standard deviation, and lag-1 autocorrelation               |
| `least_squares`                | `core`         | function | A linear fit by Householder QR with refinement against exact residuals             |
| `polynomial_fit`               | `core`         | function | A polynomial fit on centered and scaled abscissae                                  |
| `log_relative_error`           | `core`         | function | The number of significant digits two values share, capped at 15                    |
| `Summary`                      | `core`         | class    | The result of `summarize`                                                          |
| `LeastSquaresFit`              | `core`         | class    | Coefficients, standard errors, residual standard deviation, and R squared          |
| `nonlinear_least_squares`      | `nonlinear`    | function | A nonlinear fit by Levenberg-Marquardt from a start value                          |
| `NonlinearFit`                 | `nonlinear`    | class    | Parameters, standard errors, the residual sum of squares, and how the run stopped  |
| `fit_trend`                    | `trend`        | function | A linear, exponential, or Weibull hazard trend fit                                 |
| `time_to_threshold`            | `trend`        | function | When a fitted line reaches a threshold, with an interval                           |
| `TrendFit`                     | `trend`        | class    | The fitted line or the Weibull shape and scale, with what an interval needs        |
| `ThresholdTime`                | `trend`        | class    | The point estimate, the two ends, and whether the interval is bounded              |
| `TrendModel`                   | `trend`        | type     | The three model names                                                              |
| `pareto`                       | `charts`       | function | Categories by descending count, with cumulative shares                             |
| `histogram`                    | `charts`       | function | Equal bins by the Sturges, Freedman-Diaconis, or Scott rule                        |
| `run_chart`                    | `charts`       | function | Runs about the median, judged against every arrangement                            |
| `box_plot`                     | `charts`       | function | The five-number summary, fences, and outliers of each group                        |
| `pie`                          | `charts`       | function | Shares of a whole, for a few slices                                                |
| `ParetoResult`                 | `charts`       | class    | The sorted rows and the total                                                      |
| `ParetoRow`                    | `charts`       | class    | One category with its count, share, and cumulative share                           |
| `HistogramResult`              | `charts`       | class    | Edges, counts, the rule, and what falls outside a spec                             |
| `RunChartResult`               | `charts`       | class    | Run counts, three probabilities, and a verdict per rule                            |
| `BoxPlotResult`                | `charts`       | class    | The groups and the quantile method they share                                      |
| `BoxPlotGroup`                 | `charts`       | class    | One group's five numbers, fences, whisker ends, and outlier ids                    |
| `PieResult`                    | `charts`       | class    | Labels, counts, and shares in the order given                                      |
| `HistogramRule`                | `charts`       | type     | The three rule names                                                               |
| `QuantileMethod`               | `charts`       | type     | The two quartile methods                                                           |
| `hoddow`                       | `charts`       | function | Counts, means, and standard deviations over a calendar grid                        |
| `HoddowResult`                 | `charts`       | class    | The grid's labels and one count, mean, and standard deviation per cell             |
| `GridKind`                     | `charts`       | type     | The two grid names                                                                 |
| `concentration`                | `charts`       | function | Defect counts and shares per station and defect kind                               |
| `ConcentrationResult`          | `charts`       | class    | The stations, the kinds, and one count and share per cell                          |
| `cpm`                          | `schedule`     | function | Both passes, slack, critical paths, and PERT estimates of a plan                   |
| `plan_from_mapping`            | `schedule`     | function | A checked plan from a parsed mapping of the declared shape                         |
| `ImprovementPlan`              | `schedule`     | class    | The ordered tasks of one improvement plan                                          |
| `PlanTask`                     | `schedule`     | class    | One task: its id, three durations in seconds, and what it depends on               |
| `CpmResult`                    | `schedule`     | class    | Every task's schedule, the duration, and the critical paths                        |
| `TaskSchedule`                 | `schedule`     | class    | One task's estimate, earliest and latest times, and slack                          |
| `PathEstimate`                 | `schedule`     | class    | One critical path with its mean and variance                                       |
| `rank_whatifs`                 | `ranking`      | function | Pugh scores, net scores, stoplight classes, and the order of the what-ifs          |
| `RankingConfig`                | `ranking`      | class    | The criteria, the stoplight matrix, and the family adjustment                      |
| `RankingCriterion`             | `ranking`      | class    | One metric and which way is better                                                 |
| `StoplightRule`                | `ranking`      | class    | One cell of the stoplight matrix                                                   |
| `WhatIfCandidate`              | `ranking`      | class    | One what-if: its cost class and its test result per criterion                      |
| `WhatIfRanking`                | `ranking`      | class    | The Pugh table and the ranked ids                                                  |
| `WhatIfRow`                    | `ranking`      | class    | One what-if's scores, net score, impact band, and stoplight class                  |
| `CriterionDirection`           | `ranking`      | type     | The two directions a criterion can improve in                                      |
| `ImpactBand`                   | `ranking`      | type     | The three signs of a net score                                                     |
| `WhatIfCost`                   | `ranking`      | type     | The three cost classes                                                             |
| `Stoplight`                    | `ranking`      | type     | The three stoplight classes                                                        |
| `select_chart`                 | `spc`          | function | The chart a data type and subgroup size call for                                   |
| `evaluate_rules`               | `spc`          | function | Western Electric and Nelson rule windows over sigma units                          |
| `ChartSpec`                    | `spc`          | class    | Which chart, over what data, with which rule sets                                  |
| `ControlChart`                 | `spc`          | class    | Fits frozen limits, computes points, and evaluates rules                           |
| `ChartFit`                     | `spc`          | class    | Center line, sigma estimate, and limits from a baseline                            |
| `ChartPoints`                  | `spc`          | class    | Plotted statistics and their positions in sigma units                              |
| `Violation`                    | `spc`          | class    | One rule violation and the window of points behind it                              |
| `LimitPolicy`                  | `spc`          | class    | Minimum baseline sizes and the sigma multiplier                                    |
| `Constants`                    | `spc`          | class    | Control chart factors computed from the normal range distribution                  |
| `CONSTANTS`                    | `spc`          | value    | The default `Constants`                                                            |
| `RULE_SETS`                    | `spc`          | value    | The Western Electric and Nelson rule sets                                          |
| `fit_t2_subgroups`             | `multivariate` | function | A Hotelling T-squared baseline on subgroups, each tested against the Phase I limit |
| `fit_t2_individuals`           | `multivariate` | function | A Hotelling T-squared baseline on single observations, with both Phase I limits    |
| `t2_ucl_subgroups_phase1`      | `multivariate` | function | The limit a baseline subgroup is tested against                                    |
| `t2_ucl_subgroups_phase2`      | `multivariate` | function | The limit a later subgroup is tested against                                       |
| `t2_limits_individuals_phase1` | `multivariate` | function | The lower and upper limits of a baseline observation                               |
| `t2_ucl_individuals_phase2`    | `multivariate` | function | The limit a later observation is tested against                                    |
| `T2Fit`                        | `multivariate` | class    | The baseline mean and covariance, each plotted value, the limits, and `monitor`    |
| `T2Monitoring`                 | `multivariate` | class    | Later points, their plotted values, the Phase II limit, and the signals            |
| `T2Kind`                       | `multivariate` | type     | The two baseline shapes: subgroups and individuals                                 |
| `CycleTimeStandard`            | `cycle_time`   | class    | The median and log-scale sigma one station is declared to run at                   |
| `LoggedEvent`                  | `cycle_time`   | protocol | The three event fields a cycle-time chart reads                                    |
| `cycle_time_findings`          | `cycle_time`   | function | Western Electric findings on cycle times read off an event log                     |
| `capability`                   | `capability`   | function | A full capability study of one sample against one spec                             |
| `capability_indices`           | `capability`   | function | Cp, Cpk, Cpu, Cpl, and Cpm from a mean and a sigma                                 |
| `dpmo`                         | `capability`   | function | Defects per million at a benchmark Z                                               |
| `sigma_level`                  | `capability`   | function | The short-term sigma level of a DPMO                                               |
| `SpecLimits`                   | `capability`   | class    | Lower and upper spec limits, target, and unit                                      |
| `CapabilityConfig`             | `capability`   | class    | Within-sigma estimator, Cpk target, and confidence                                 |
| `CapabilityResult`             | `capability`   | class    | Indices, PPM table, Cpk interval, stability, and verdict                           |
| `gage_rr`                      | `msa`          | function | The crossed Gage R and R ANOVA with variance component intervals                   |
| `GageStudy`                    | `msa`          | class    | A balanced crossed study of parts, operators, and replicates                       |
| `MsaConfig`                    | `msa`          | class    | Error term, interaction pooling, and acceptance thresholds                         |
| `GageRRResult`                 | `msa`          | class    | ANOVA table, variance components, percent study variation, and ndc                 |
| `bias_study`                   | `msa`          | function | The bias of repeated readings of one reference part, with its t test               |
| `linearity_study`              | `msa`          | function | The line of bias against reference value, with its tests and band                  |
| `BiasResult`                   | `msa`          | class    | Bias, standard error, t test, interval, and percent of process variation           |
| `LinearityResult`              | `msa`          | class    | Slope, intercept, their tests, linearity, and the fitted band                      |
| `LinearityPoint`               | `msa`          | class    | One reference value with its mean bias, fitted bias, and band                      |
| `stability_study`              | `msa`          | function | An X-bar and R chart of a master part over time, with a verdict                    |
| `StabilityResult`              | `msa`          | class    | The chart fit, its violations, the range signals, the verdict, and the bias        |
| `compare`                      | `hypothesis`   | function | A two-sample test chosen by the assumption checker                                 |
| `check_assumptions`            | `hypothesis`   | function | Normality, equal variance, and independence checks                                 |
| `equivalence`                  | `hypothesis`   | function | Two one-sided tests against a margin                                               |
| `one_way_anova`                | `hypothesis`   | function | A one-way ANOVA table in exact arithmetic                                          |
| `compare_many`                 | `hypothesis`   | function | Every pairwise comparison across several groups                                    |
| `compare_many_multivariate`    | `hypothesis`   | function | Wilks' lambda across several groups on several variables                           |
| `adjust`                       | `hypothesis`   | function | Benjamini-Hochberg or Bonferroni adjustment                                        |
| `correlate`                    | `hypothesis`   | function | A Pearson or Spearman correlation with a Fisher interval                           |
| `CorrelationMethod`            | `hypothesis`   | type     | The two correlation methods                                                        |
| `anderson_darling`             | `hypothesis`   | function | The Anderson-Darling normality statistic and p-value                               |
| `HypothesisConfig`             | `hypothesis`   | class    | Significance levels, autocorrelation threshold, and preferences                    |
| `TestResult`                   | `hypothesis`   | class    | Statistic, p-value, interval, effect size, and the assumption report               |
| `Finding`                      | `findings`     | class    | One typed finding with its subject, severity, and evidence window                  |
| `EvidenceWindow`               | `findings`     | class    | The span of points a finding rests on                                              |
| `FindingKind`                  | `findings`     | enum     | Every kind of finding                                                              |
| `FindingSeverity`              | `findings`     | enum     | Five severities, each with a shape so color is never the only cue                  |
| `violation_findings`           | `findings`     | function | Rule violations as findings                                                        |
| `capability_findings`          | `findings`     | function | A capability shortfall or instability as findings                                  |
| `gage_rr_findings`             | `findings`     | function | An unacceptable gage as a finding                                                  |
| `finding_id`                   | `findings`     | function | A stable id over kind, subject, rule, evidence start, and run                      |
| `sort_findings`                | `findings`     | function | Findings ordered by severity, then time                                            |
| `gage_study_generator`         | `testing`      | function | A simulated gage study with known variance components                              |
| `LssError`                     | `errors`       | class    | The base of every input error this package raises                                  |
| `SingularCovarianceError`      | `errors`       | class    | A covariance with no inverse, raised by a T-squared fit                            |
