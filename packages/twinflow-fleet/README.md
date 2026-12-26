---
title: twinflow-fleet
description: The server side of a device fleet, installable alone, with a device registry, health scoring, time to detect, predictive maintenance, a model registry, and an alarm manager.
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
  the mean. It gives that mean from the instant a fault can be seen, and again
  from the start of its effect as `mttd_from_onset_mean_s`. A second detection of a fault that is found already is a false
  positive, as `docs/design/variability-and-faults.md` F.5 has it. With
  `MttdConfig(repeat_is_false_positive=False)` it is a `repeat`, which names
  the fault and is not counted, so a reader can sort the false positives by
  cause. A detection and a fault that both name a channel pair only when it is
  the same channel.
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
- `twinflow.fleet.alarms`: `AlarmManager` takes findings one at a time. It
  folds repeats, flags a key that chatters, meters the rate for each role,
  groups a role's rows while it floods, and keeps the shelf with an audit
  trail.
- `twinflow.fleet.forensics`: `CrashLoopDetector` reads the boot events of a
  fleet in order and raises one `CrashLoopSignal` when a device enters a
  crash loop. The rule is the one `docs/design/iot-fleet.md` 5.9 gives: at
  least five boots with a fault reset reason inside 600 s, unless a
  `CrashLoopConfig` says otherwise. A signal carries the mode `crash_loop`
  and the severity floor 8 of that section. `DuplicateClientDetector` reads
  the boot events and the NBIRTH messages of a fleet and raises one
  `DuplicateClientSignal` for an edge node that opens a session with no boot
  before it, which 5.9 calls `bdseq_without_boot`, once `out_of_step` of
  those sessions also carry a `bdSeq` that is not the one before plus one.
  The default is 1, and 0 reads no `bdSeq`. A signal carries the mode
  `duplicate_client_id`. `HeapExhaustionDetector` reads the boot events
  whose reason is `panic` and raises a `HeapExhaustionSignal` when the
  `free_heap_min_bytes` of a device falls across its last ten panic boots,
  by the Mann-Kendall test of `twinflow.fleet.pdm` at a level of 0.05. A
  detector given a `confirm` waits until the test has found the fall at
  that many panic boots in a row. A
  signal carries the mode `heap_leak`. A `DeviceBooted` event carries
  `free_heap_min_bytes` and `uptime_before_reset_s` when its producer gives
  them. Each of the three signals has a `detected_record`, the payload
  `schemas/fleet/fault_detected/v1.json` publishes for
  `fleet.fault.detected.v1`, under the detector ids `crash_loop_rule`,
  `duplicate_client_rule`, and `heap_exhaustion_rule`.
- `MttdAccountant.score` says how good the alarms were: precision, recall,
  F1, and false alarms per 1,000 operating hours, for each fault class and
  over all of them. It takes the hours each device ran and the fault class of
  each mode a detector guesses. A fault on a stream no detector reads is left
  out of recall, and `DetectionReport.excluded` names it with the reason.
  `tests/test_scheduled_fleet_scoring.py`, at the root of the repository,
  scores one day of two edge nodes: all five faults are found, and 13 of the
  18 alarms are false. With a window of seven arrivals on the timestamp-delta
  chart, 3 of 8 are.
- Scoring reads the published payloads. `DetectedFault.from_record` takes a
  payload of `fleet.fault.detected.v1` and an event id, and reads a null
  confidence as 1. `InjectedFault.from_record` takes a payload of
  `iot.fault.injected.v1` and the instant the fault clears.
  `tests/test_fault_event_schemas.py`, at the root of the repository,
  scores one day of a fleet through the two payloads alone.
- `twinflow.fleet.report`: `FleetHealthHistory` holds the device events and
  the fault events of one run and reports the fleet over any window of it.
  A report has each device's last score inside the window, its lifecycle state
  at the end of the window, and the time to detect the faults the window
  injected. It is the payload the `get_fleet_health` tool of `twinflow-agent`
  reads.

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

The alarm manager has no gate. `tests/test_alarms.py` holds the four `T-ALARM`
tests of the design. One property test asserts `P-FINDING-CONSERVATION` and
`P-SHELF-EXPIRY` over 100 generated sequences of findings, clears, shelf
actions, and clock moves.

The report has no gate. `tests/test_report.py` compares each device's state
with a registry replayed to the same instant, and compares the time to detect
with the accountant's own summary. The repository's
`tests/test_fleet_health_agent.py` hands a history to the agent's tool and
reads the result back through the MCP server.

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

## The alarm manager

`AlarmManager` follows
[docs/design/dashboard-replay.md](../../docs/design/dashboard-replay.md)
sections 2.3 and 5.6.2. It takes one finding at a time and returns the state an
operator reads.

```python
from twinflow.fleet import AlarmFinding, AlarmManager

manager = AlarmManager()
finding = AlarmFinding(
    finding_id="f-001",
    kind="spc_violation",
    severity="high",
    rule_id="nelson_2",
    entity_kind="station",
    entity_id="ST-1",
)
manager.ingest(finding, sim_time=100.0)
state = manager.ingest(finding.model_copy(update={"finding_id": "f-002"}), sim_time=110.0)
print(len(state.rows), state.rows[0].count, state.totals.ingested)
print(manager.rate_per_10min(sim_time=110.0, role="controls"))

state = manager.shelve(
    finding.key, until_sim_time=400.0, reason="sensor swap", actor="operator-1"
)
print(state.rows[0].display_state)
state = manager.advance(sim_time=400.0)
print(state.rows[0].display_state, state.rows[0].returned_from_shelf)
```

It prints:

```text
1 2 2
2.0
shelved
visible True
```

| Step    | What it does                                                                    | Default                   |
| ------- | ------------------------------------------------------------------------------- | ------------------------- |
| Key     | Names one rule on one entity: `(rule_id, entity kind, entity id)`.              | none                      |
| Dedupe  | A repeat of a key inside the window folds into its row and raises `count`.      | 30 s                      |
| Chatter | A key that flips between active and clear more often than the limit is flagged. | more than 3 flips in 60 s |
| Rate    | Counts the findings of the last 10 minutes of sim time for each role.           | target 1, flood line 10   |
| Flood   | A role above the flood line has its rows grouped.                               | by entity, kind, and rule |
| Shelf   | An operator hides a key for a bounded time and gives a reason.                  | at most 28,800 s          |

The target of 1 and the flood line of 10 are the two figures the design
attributes to the UK Health and Safety Executive sheet Better alarm handling
(Chemicals Sheet No 6, March 2000), which quotes EEMUA Publication 191 (1999).
The design records reading that sheet. EEMUA Publication 191 and ANSI/ISA-18.2
are unread, and the design ships both figures at confidence tier C. The other
defaults are the design's own.

A shelf that reaches its expiry returns its rows with a marker, and the audit
trail records the shelving, the expiry, and any earlier unshelving with the
actor and the reason.

Every state holds two laws when it is built. The `count` values of the rows
sum to the findings taken in, so a repeat is folded and never dropped. Each row
has one placement: `visible`, `grouped`, or `shelved`. A state that breaks
either law raises an error and is not returned.

A finding under a rule listed in `suppressed_rules` makes no row. The state
lists each such rule with its reason and the number of findings it held back.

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
- `CrashLoopDetector` raises a loop only when five crashes fit inside its
  window. A device that crashes every 600 s for six hours raises none, where
  a chart of births per hour finds it. `tests/test_crash_loop_forensics.py`,
  at the root of the repository, measures both. One signal of 5.9 is not
  built: the brownout correlation. Nothing applies the severity floor of a
  signal to a health score, and no signal is published.
- `HeapExhaustionDetector` runs its test again at every panic boot, with no
  correction for that, and 5.9 names no test. A panic loop whose heap
  figure is flat is a code defect by 5.9, and the rule calls some of them a
  leak. `tests/test_heap_exhaustion_forensics.py`, at the root of the
  repository, runs 200 flat loops of 36 crashes with a uniform scatter:
  81 raise the signal at the default level, 22 at a level of 0.01, and 31
  with a window of all 36 boots. Of 200 leaks that fall a fifth of that
  scatter at each crash, all are raised, half by the ninth boot and the
  last at the eighteenth, and they raise 667 signals, since a window of ten
  boots does not hold the fall at every boot. Of 200 leaks that fall a
  twentieth of it, 164 are raised. The rule can not find a fall on fewer
  than five panic boots. A `confirm` lowers the count of flat loops, and it
  is off unless the caller gives one. With a `confirm` of 3, 15 flat loops
  of the 200 raise the signal, and so do 151 of 200 leaks that fall a tenth
  of the scatter, where 197 do with no wait. With a window of 20 boots and
  a `confirm` of 5, no flat loop does, every leak of a tenth of the scatter
  and of a fifth does, and the leaks of a fifth raise one signal each, half
  by the fourteenth boot. That setting raises 140 of the 200 leaks that
  fall a twentieth. On the day of that test the rule names a leak 805.567 s
  after the crash loop rule raises the loop. The heap figures are
  parameters of the fault modes of `twinflow.sensors`, and no allocator is
  modeled.
- `DuplicateClientDetector(out_of_step=0)`, the rule as
  `docs/design/iot-fleet.md` 5.9 words it, raises an edge node whose link
  dropped and came back, since that node opens a session with no reboot as two clients on one
  id do. `tests/test_duplicate_client_forensics.py`, at the root of the
  repository, runs a day with a link that flaps: the rule raises the node
  805 s after the link drops, the state change built from the signal
  quarantines it in the registry, and the accountant scores the detection a
  false positive. A threshold of N sessions delays the signal and does not
  tell the two cases apart. The detector counts the births whose `bdSeq` is
  not the one before plus one, which is 0 for the node of the flapping link
  and 4 of 7 for two clients that take the session from each other. The
  default, an `out_of_step` of 1, reads that count: the node of the
  flapping link is not raised and not quarantined, and the two clients are
  raised at the same birth as with no wait. A second client that opens in
  step with the first is raised one takeover later. A listener that missed a
  birth counts a step that is not one, and one such birth raises a node with
  one client, as it does with no wait. No broker is in the test, so the takeover
  of a session is two sessions of this repository's model opened in turn.
- `FleetHealthHistory` keeps no checkpoint. Each report applies every event
  before the end of its window to a new registry, so the work of one report
  grows with the length of the run.
- No run in this repository writes the events a history reads. A caller
  builds them, as the tests do.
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
  and provisioning are not built. Two of the subjects this package defines
  have a published JSON Schema file, `iot.device.boot.v1` and
  `fleet.fault.detected.v1`, and the others have none.
- The alarm manager reads its own `AlarmFinding`, because this package may not
  import the finding of `twinflow-lss`. No code in the repository maps one to
  the other or calls the manager. `alarm.state.v1` is not published.
- A key clears when a caller says so through `clear`. No producer in the
  repository reports a clear.
- The operator states `acknowledged` and `resolved` are not built. The class
  rank that sorts a safety finding first is in `twinflow-dashboard` and not in
  the manager's row order.
- A flood has no hysteresis. A role leaves it as soon as its rate is back at
  the flood line.
- Every call rebuilds the whole state and no row is retired, so a call costs
  more as the rows grow.
- The design names a separate `twinflow-alarms` package that depends on
  pydantic alone. The manager is a module of this package, which also brings
  numpy.
