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
- `twinflow.lss.cycle_time`: findings read straight off an event log. Each
  station's cycle times are charted on the log scale against the median and sigma
  it is declared to run at, so a short run needs no baseline.
- `twinflow.lss.capability`: Cp, Cpk, Pp, Ppk, Cpm, the Bissell interval on
  Cpk, observed and expected PPM, and a capable, unproven, or shortfall verdict.
- `twinflow.lss.msa`: the crossed Gage R and R ANOVA with modified large sample
  confidence intervals on each variance component.
- `twinflow.lss.hypothesis`: an assumption checker that picks Welch, pooled,
  paired, or rank tests, plus TOST equivalence, one-way ANOVA, and multiple
  comparison adjustment.
- `twinflow.lss.core`: summary statistics and least squares, both computed in
  exact rational arithmetic and rounded once.
- `twinflow.lss.nonlinear`: nonlinear least squares by Levenberg-Marquardt
  from a start value. A run that does not converge returns a fit marked so.
  It is checked against an independent solver and against the linear core.
  It is not yet held to the NIST nonlinear datasets that gate
  `VAL-GATE-NIST-004` names.

## How it is validated

Each validation gate in `gates.yaml` names a test in `tests/` and the reference
it reproduces. The NIST StRD datasets cover summary statistics, ANOVA, and
linear regression. The NIST/SEMATECH e-Handbook worked examples cover chart
constants, limits, and capability. A simulated gage study with known variance
components covers interval coverage. The source and checksum of every reference
file is in [tests/fixtures/README.md](tests/fixtures/README.md).

Least squares never forms the normal equations. It solves by Householder QR and
then refines against residuals computed exactly, which is what lets the higher
difficulty StRD problems, `Filip` and `Wampler5`, agree to the certified
digits.

The public symbols are listed in [API.md](API.md).
