---
title: twinflow-fleet
description: The server side of a device fleet, installable alone, with a device registry, health scoring, time to detect, and predictive maintenance.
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
  interval, and `assess` runs them in order. `IsolationForestDetector` is the
  learned detector, and `bakeoff` scores every detector on the same labeled
  incidents.

## How it is checked

Gate `VAL-GATE-PDM-001` in `gates.yaml` names the tests. Three invariants are
property tests in `tests/test_pdm.py`. The fourth clause is the seeded bearing
scenario in the repository's `tests/test_bearing_trend.py`. It plays a motor
with `twinflow-sensors`, predicts with this package, and scores the prediction
against a crossing time computed from the fault's own parameters.

The health invariants INV-HS-1 to INV-HS-7 and INV-MTTD-1 of
[docs/design/iot-fleet.md](../../docs/design/iot-fleet.md) section 7.2 are
tests in `tests/test_health.py` and `tests/test_registry.py`.

## Limits

- The trend is a straight line. On a bearing fault that accelerates toward
  failure, the whole predicted interval falls after the true crossing, at
  every one of 20 seeds. The scenario test pins that as a fact. A curved
  trend model is not built.
- The interval covers the slope alone. On a straight ramp, the prediction
  that would raise a work order held the true crossing at 18 of 20 seeds,
  and `tests/test_bearing_trend.py` pins the count. The interval is built for
  95%.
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
