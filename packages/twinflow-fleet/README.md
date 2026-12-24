---
title: twinflow-fleet
description: The server side of a device fleet, installable alone, with a device registry, health scoring, time to detect, predictive maintenance, and a registry of the models it trains.
topic_type: concept
audience: contributors
---

# twinflow-fleet

What the fleet knows about each device, how healthy each one is, and when one
will need work. The registry is a projection of events. The health score is a
product over the failure modes active on a device. The prediction is a trend
on a corrected signal, reported as an interval.

## Install

```bash
pip install twinflow-fleet
```

Installing it brings pydantic, numpy, and `twinflow-rng`. It imports no other
twinflow domain package.

## Use

```python
from twinflow.fleet import DutyCycleRegression, assess

# Fit what the twin state explains on a span known to be healthy.
fit = DutyCycleRegression.fit(reference_readings, {"motor": reference_states})
residual = fit.residuals(readings, {"motor": states})

found = assess(
    baseline_residual,
    times,
    residual,
    limit=alarm_limit - fit.expected({"motor": "running"}),
    device_id="conv-02-motor",
    channel_id="vibration_rms",
)
if found.prediction is not None:
    interval = found.prediction.time_to_threshold
    print(interval.status, interval.lower_s, interval.upper_s)
```

`interval.status` is `bounded`, `unbounded`, `receding`, or `crossed`. An
`unbounded` interval has no upper end and no point estimate: the data also
supports a trend that never reaches the limit.

## What it covers

- `twinflow.fleet.registry`: `DeviceRegistry` applies device and fleet events
  in the order `(sim_ts, producer_id, seq)` and keeps one `DeviceRecord` per
  device. The lifecycle moves between `healthy` and `degraded` across a
  hysteresis band and a dwell time, and a checkpoint restores to the same
  records a full replay gives.
- `twinflow.fleet.health`: `HealthScorer` rates each active failure mode for
  severity, occurrence, and detection, and multiplies the modes in `mode_id`
  order. A device with no history is scored from priors, with its confidence
  cut and the priors named. `MttdAccountant` pairs injected faults with
  detections and reports the detection rate and the undetected count beside
  the mean.
- `twinflow.fleet.pdm`: the duty-cycle correction, window features, bearing
  defect frequencies, and band energies. The trend side has Mann-Kendall,
  Theil-Sen, least squares, an EWMA change detector, and the time-to-threshold
  interval, and `assess` runs them in order. `PowerRamp` fits a ramp that may
  speed up, with its own onset, and `assess_ramp` runs it behind the same
  alarm. `IsolationForestDetector` is the learned detector, and `bakeoff`
  scores every detector on the same labeled incidents.
- `twinflow.fleet.model_registry`: `ModelRegistry` keeps one `ModelRecord` per
  model version. The record pins the dataset card, the feature spec, the code
  commit, the seed, and the SHA-256 of the artifact. `lineage` reads forward
  from a model to its deployments and prediction batches, and `why` reads back
  from a prediction batch to the data that trained the model. A reference
  names a version, as in `pdm-iforest@1.2.0`, and a reference with no version
  is refused.

## How it is checked

Gate `VAL-GATE-PDM-001` in `gates.yaml` names the tests. Three invariants are
property tests in `tests/test_pdm.py`. The fourth clause is the seeded bearing
scenario in the repository's `tests/test_bearing_trend.py`. It plays a motor
with `twinflow-sensors`, predicts with this package, and scores the prediction
against a crossing time computed from the fault's own parameters.

The model registry has no gate. `tests/test_model_registry.py` trains an
isolation forest, registers it, trains it again from the recorded seed, and
compares the two artifact digests. It also replays the same events in a
shuffled order and compares the two registries.

## Two trend models

`assess` fits a straight line from the change the alarm points back to, which
is step 4 of the design as written. `assess_ramp` fits

```text
level(t) = center + scale * (t - onset) ** exponent    after the onset
level(t) = center                                      before it
```

to the whole watched series. For each onset and exponent it tries, the best
scale has a closed form, so the fit is a search over a fixed grid of 64 onsets
and 36 exponents from 0.5 to 4.0. It uses no iterative solver and gives the
same answer for the same input.

The interval is a profile region. A curve is supported when its sum of squares
is at most the best one times `1 + z**2 / (n - 3)`, with `z` the normal
quantile of the confidence level. The interval runs from the earliest crossing
of a supported curve to the latest. It has no upper bound when a supported
curve never rises toward the limit.

On the bearing scenario, with the interval built for 95%:

| Fault shape                     | Straight line, held of 20 seeds | Ramp, held of 20 seeds |
| ------------------------------- | ------------------------------- | ---------------------- |
| Straight ramp, exponent 1.0     | 18                              | 19                     |
| Accelerating ramp, exponent 2.1 | 0                               | 19                     |

At the standing seed the accelerating fault reaches the limit on day 13.80.
The ramp prediction that would raise a work order is made on day 8.3, and its
interval is day 11.60 to day 37.06. `tests/test_bearing_trend.py` pins every
figure in this section.

The health invariants INV-HS-1 to INV-HS-7 and INV-MTTD-1 of
[docs/design/iot-fleet.md](../../docs/design/iot-fleet.md) section 7.2 are
tests in `tests/test_health.py` and `tests/test_registry.py`.

## Limits

- The straight line of `assess` is late on a bearing fault that accelerates
  toward failure. Its whole predicted interval falls after the true crossing,
  at every one of 20 seeds. `assess_ramp` is the model for that shape.
- The straight-line interval covers the slope alone. On a straight ramp, the
  prediction that would raise a work order held the true crossing at 18 of 20
  seeds. The interval is built for 95%.
- The ramp interval rests on two assumptions. The wear follows a power law
  from one onset, which is the shape the `F-MECH-BEARING` fault declares, and
  the scenario's fault is played from that same shape. The noise has one
  spread and no memory from reading to reading. Wear of another shape, or
  noise that drifts, is not tested.
- The ramp interval is wide. At the standing seed it spans 25 days around a
  crossing 5.5 days out. It is as fine as its grid, and it is cut at exponent
  0.5 and at exponent 4.0. A fit reports `exponent_at_edge` when a supported
  curve sits at either end.
- No caller picks between the two models. A work order raised from either is
  not published, because `maintenance.workorder.requested.v1` is not built.
- The model registry records models and does nothing else with them. Drift
  monitors, shadow scoring, promotion, rollback, and retraining triggers are
  not built, so every record has status `candidate`. No code in this package
  registers a model on its own. A caller builds the events.
- The registry holds a digest and never the artifact. It cannot tell that a
  file on disk is the model a record names until a caller hashes the file.
  `IsolationForestDetector.artifact` is the one model in the package that
  gives bytes to hash.
- Two of the registry's three event subjects, `mlops.model.deployed.v1` and
  `mlops.prediction.batch.v1`, are defined here and are not in the design's
  event inventory.
- The default rating tables are defined by this repository. They come from no
  published table, and an adopting organization replaces them.
- The Action Priority rating method is not built, and `HealthConfig` refuses
  it by name.
- The trend statistics are held to values worked by hand in the tests. The
  published reference checks the design lists as VG-IOT-07 to VG-IOT-09 are
  not run.
- `bakeoff` reports detection rate, false alarms, time to detect, and
  prognostic horizon. It does not compute PR-AUC.
- The registry reads eleven event subjects and one operator action. The
  desired-versus-reported twin, the compliance audit, runbooks, OTA campaigns,
  and provisioning are not built. No JSON Schema file is published for the
  subjects this package defines.
