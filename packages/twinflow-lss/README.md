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
  from a start value. A run that does not converge returns a fit marked so,
  and so does a run that stops where a parameter no longer changes the model.
  It is checked against an independent solver, against the linear core, and
  against the 14 NIST nonlinear datasets that gate `VAL-GATE-NIST-004` names.

## How it is validated

Each validation gate in `gates.yaml` names a test in `tests/` and the reference
it reproduces. The NIST StRD datasets cover summary statistics, ANOVA, linear
regression, and nonlinear regression. The NIST/SEMATECH e-Handbook worked examples cover chart
constants, limits, and capability. A simulated gage study with known variance
components covers interval coverage. The source and checksum of every reference
file is in [tests/fixtures/README.md](tests/fixtures/README.md).

Least squares never forms the normal equations. It solves by Householder QR and
then refines against residuals computed exactly, which is what lets the higher
difficulty StRD problems, `Filip` and `Wampler5`, agree to the certified
digits.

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
