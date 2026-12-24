"""The Lean Six Sigma toolkit as code.

Statistical process control with Western Electric and Nelson rules, process
capability, crossed Gage R and R, and hypothesis testing with an assumption
checker, each validated against a published reference (see the gates named in
each module's docstring). Rule violations, capability shortfalls, and gage
failures become uniform ``Finding`` records, the stream the agent tools read.
Trend fits and the time at which a trend reaches a threshold are in
``twinflow.lss.trend``, the numbers behind a Pareto chart, a histogram, a run
chart, a box plot, a pie, a calendar grid, and a concentration diagram are in
``twinflow.lss.charts``,
the critical path and PERT estimates of an improvement plan are in
``twinflow.lss.schedule``, the ranking of what-ifs against the current
state is in ``twinflow.lss.ranking``, and the Hotelling T-squared chart for a
group of correlated variables is in ``twinflow.lss.multivariate``. Each of
those five docstrings names its own checks.

The modules are the API; this package re-exports the names a caller reaches
for first.
"""

from __future__ import annotations

from twinflow.lss.capability import (
    CapabilityConfig,
    CapabilityResult,
    SpecLimits,
    capability,
    capability_indices,
    dpmo,
    sigma_level,
)
from twinflow.lss.charts import (
    BoxPlotGroup,
    BoxPlotResult,
    ConcentrationResult,
    GridKind,
    HistogramResult,
    HistogramRule,
    HoddowResult,
    ParetoResult,
    ParetoRow,
    PieResult,
    QuantileMethod,
    RunChartResult,
    box_plot,
    concentration,
    histogram,
    hoddow,
    pareto,
    pie,
    run_chart,
)
from twinflow.lss.core import least_squares, polynomial_fit, summarize
from twinflow.lss.cycle_time import CycleTimeStandard, cycle_time_findings
from twinflow.lss.findings import (
    EvidenceWindow,
    Finding,
    FindingKind,
    FindingSeverity,
    SubjectRef,
    capability_findings,
    gage_rr_findings,
    sort_findings,
    violation_findings,
)
from twinflow.lss.hypothesis import (
    CorrelationMethod,
    HypothesisConfig,
    TestResult,
    adjust,
    check_assumptions,
    compare,
    compare_many,
    compare_many_multivariate,
    correlate,
    equivalence,
    one_way_anova,
)
from twinflow.lss.msa import (
    BiasResult,
    GageRRResult,
    GageStudy,
    LinearityPoint,
    LinearityResult,
    MsaConfig,
    StabilityResult,
    bias_study,
    gage_rr,
    linearity_study,
    stability_study,
)
from twinflow.lss.multivariate import T2Fit, T2Monitoring, fit_t2_individuals, fit_t2_subgroups
from twinflow.lss.nonlinear import NonlinearFit, nonlinear_least_squares
from twinflow.lss.ranking import (
    CriterionDirection,
    ImpactBand,
    RankingConfig,
    RankingCriterion,
    Stoplight,
    StoplightRule,
    WhatIfCandidate,
    WhatIfCost,
    WhatIfRanking,
    WhatIfRow,
    rank_whatifs,
)
from twinflow.lss.schedule import (
    CpmResult,
    ImprovementPlan,
    PathEstimate,
    PlanTask,
    TaskSchedule,
    cpm,
    plan_from_mapping,
)
from twinflow.lss.spc import (
    CONSTANTS,
    RULE_SETS,
    ChartFit,
    ChartSpec,
    ControlChart,
    LimitPolicy,
    Violation,
    select_chart,
)
from twinflow.lss.trend import ThresholdTime, TrendFit, TrendModel, fit_trend, time_to_threshold

#: Read by tool.hatch.version, so this is the only place the version is written.
__version__ = "0.1.0"

__all__ = [
    "BiasResult",
    "BoxPlotGroup",
    "BoxPlotResult",
    "CONSTANTS",
    "CapabilityConfig",
    "CapabilityResult",
    "ChartFit",
    "ChartSpec",
    "ConcentrationResult",
    "ControlChart",
    "CorrelationMethod",
    "CpmResult",
    "CriterionDirection",
    "CycleTimeStandard",
    "EvidenceWindow",
    "Finding",
    "FindingKind",
    "FindingSeverity",
    "GageRRResult",
    "GageStudy",
    "GridKind",
    "HistogramResult",
    "HistogramRule",
    "HoddowResult",
    "HypothesisConfig",
    "ImpactBand",
    "ImprovementPlan",
    "LimitPolicy",
    "LinearityPoint",
    "LinearityResult",
    "MsaConfig",
    "NonlinearFit",
    "ParetoResult",
    "ParetoRow",
    "PathEstimate",
    "PieResult",
    "PlanTask",
    "QuantileMethod",
    "RULE_SETS",
    "RankingConfig",
    "RankingCriterion",
    "RunChartResult",
    "SpecLimits",
    "StabilityResult",
    "Stoplight",
    "StoplightRule",
    "SubjectRef",
    "T2Fit",
    "T2Monitoring",
    "TaskSchedule",
    "TestResult",
    "ThresholdTime",
    "TrendFit",
    "TrendModel",
    "Violation",
    "WhatIfCandidate",
    "WhatIfCost",
    "WhatIfRanking",
    "WhatIfRow",
    "__version__",
    "adjust",
    "bias_study",
    "box_plot",
    "capability",
    "capability_findings",
    "capability_indices",
    "check_assumptions",
    "compare",
    "compare_many",
    "compare_many_multivariate",
    "concentration",
    "correlate",
    "cpm",
    "cycle_time_findings",
    "dpmo",
    "equivalence",
    "fit_t2_individuals",
    "fit_t2_subgroups",
    "fit_trend",
    "gage_rr",
    "gage_rr_findings",
    "histogram",
    "hoddow",
    "least_squares",
    "linearity_study",
    "nonlinear_least_squares",
    "one_way_anova",
    "pareto",
    "pie",
    "plan_from_mapping",
    "polynomial_fit",
    "rank_whatifs",
    "run_chart",
    "select_chart",
    "sigma_level",
    "sort_findings",
    "stability_study",
    "summarize",
    "time_to_threshold",
    "violation_findings",
]
