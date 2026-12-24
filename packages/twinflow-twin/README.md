---
title: twinflow-twin
description: The discrete-event process twin of receiving and putaway, built on SimPy and driven by an injected clock and named random streams.
topic_type: concept
audience: contributors
---

# twinflow-twin

A warehouse line as a discrete-event model. Pallets arrive on a declared trace,
claim a receiving server, wait in a bounded staging buffer, claim a putaway
server, and reach storage. Every state change of every pallet and every station
lands on an event tape, and nothing else in this package reads the model's
internals.

## Install

```bash
pip install twinflow-twin
```

## Use

```python
from datetime import UTC, datetime

from twinflow.twin import (
    DistributionSpec,
    PalletArrival,
    StationLineSpec,
    StationSpec,
    run_station_line,
)

line = StationLineSpec(
    line_id="micro-fulfillment",
    tick_hz=1_000,
    epoch=datetime(2026, 1, 1, tzinfo=UTC),
    receiving=StationSpec(
        station_id="recv-01",
        kind="receiving",
        zone_id="dock-a",
        capacity=2,
        service_time=DistributionSpec(family="lognormal", scale_s=210.0, shape=0.4),
    ),
    putaway=StationSpec(
        station_id="put-01",
        kind="putaway",
        zone_id="storage-a",
        capacity=3,
        service_time=DistributionSpec(family="gamma", scale_s=95.0, shape=2.0),
    ),
    staging_capacity=12,
    arrivals=(
        PalletArrival(pallet_id="plt-0001", sku_id="sku-0001", qty_units=48, release_tick=0),
        PalletArrival(pallet_id="plt-0002", sku_id="sku-0002", qty_units=36, release_tick=90_000),
    ),
)

run = run_station_line(line, seed=42)
print(run.end_tick, run.ledger.is_balanced, len(run.events))
```

## Why SimPy

Decision D1 in `ARCHITECTURE.md` pins SimPy as the discrete-event framework: a
process-based simulation library over standard Python, whose processes are
Python generator functions. One pallet's journey reads as one function, which
is why the blocking rule below is four lines rather than a state machine
nobody wants to review.

The second half of that decision matters more. SimPy's core is a virtual clock
over a deterministic event queue, so the same scheduler that runs the modeled
factory also runs the software under test. The deterministic simulation testing
of `ARCHITECTURE.md` section 2 arrives as a property of a dependency this
project needed anyway.

## Determinism

Nothing here reads a wall clock or builds a bit generator. Time comes from the
injected clock port in `twinflow-kernel`, and randomness comes from
`twinflow-rng` by stream name. This package draws from two streams and declares
both, so a reader can find every source of randomness in one place:

| Stream                              | Quantity                |
| ----------------------------------- | ----------------------- |
| `twin.receiving.unload_duration`    | Unload time per pallet  |
| `twin.station.{station_id}.service` | Putaway time per pallet |

A generator is taken once per stream when the model is built, never once per
draw. The registry derives a generator from the stream name on every handout,
so a model that called it per draw would restart the stream and hand every
pallet the same number. That model reproduces byte for byte and simulates a
line with no variability at all, so the determinism gate cannot see it.
`test_each_pallet_draws_its_own_service_time` is the assertion that can.

Service times are sampled as floats and rounded once, at the point of
scheduling, half to even. Rounding in one place is what lets the resource state
trace close its window exactly in integer arithmetic.

## No clamping

Every distribution family offered here already has the support a duration has,
which is strictly positive and right-skewed. So there is no sigma cap, no tail
clipping, and no clamp of a sampled value back into range, per
`ARCHITECTURE.md` section 3. A four-hour unload is a real event in a real
building and this model produces it at its real rate.

Physical impossibilities are caught by property tests rather than prevented by
runtime guards. Material conservation, a monotone event clock, non-negative
queues, and exact state-trace closure each have a Hypothesis test in
`tests/test_station_invariants.py`. A clamp would hide a wrong distribution
behind plausible output, and an assertion names it.

## Outages

A run takes a list of outages, and each one stops a whole station for a
declared span:

```python
from twinflow.twin import StationOutage, run_station_line

outage = StationOutage(
    station_id="put-01", start_tick=600_000, duration_ticks=1_800_000, failure_mode="bearing"
)
healthy = run_station_line(line, seed=42)
failed = run_station_line(line, seed=42, outages=[outage])
```

The two runs are a matched pair. The outage is injected into the run and is no
part of the line, so both carry one facility hash and write the same tape up
to the tick the outage starts. Neither the stop nor the repair takes a draw,
so both runs read the same values from both streams, and a pallet stopped in
service takes exactly the service time it was dealt. What differs between the
two is the outage and what follows from it.

While a station is down it starts no pallet, and a down putaway station takes
nothing out of staging, so the buffer fills and receiving blocks behind it.
The spell is recorded as `DOWN_UNPLANNED`. `window_metrics` counts it against
OEE availability. The active-period bottleneck detector counts it as active,
following the rule this package already states: a station is inactive only
while it waits, for work or for room downstream.

What an outage leaves out:

- The caller declares when a station fails. No failure is sampled from a mean
  time between failures.
- An outage takes the whole station. One server of several cannot fail alone.
- The repair needs no operator and no part, and `telemetry_signature_ref` on
  the failure event is always null.
- A pallet due to finish on the tick an outage starts finishes at the repair.
- A run with no horizon lasts until the last repair, even after the last
  pallet is stored.

## The ERP stub

`twinflow.twin.erp_stub` issues an advance ship notice and checks what arrived
against it. The notice is a hierarchy of pallets, cartons, and items, so a
shortage is reported against the pallet it was expected on. Each expected line
is compared with two counts, one from the RFID portal and one from the vision
channel, and gets exactly one of ten classes. The first row that holds decides:

| Class                | Counts, with E expected, r by RFID, c by vision | What follows                                        |
| -------------------- | ----------------------------------------------- | --------------------------------------------------- |
| `match`              | r = E and c = E                                 | The receipt is posted                               |
| `not_arrived_yet`    | r = 0 and c = 0, window open                    | The partial-arrival timer runs                      |
| `missing`            | r = 0 and c = 0, window closed                  | The line is escalated                               |
| `read_failure`       | r < E and c = E                                 | A read-zone finding, and no supplier report         |
| `genuine_short`      | r < E and c = r                                 | A supplier nonconformance report                    |
| `cv_count_failure`   | r = E and c differs                             | A vision finding, and no supplier report            |
| `overship`           | r > E and c = r                                 | A minor supplier report and an inventory adjustment |
| `cross_read`         | r > E and c = E                                 | A cross-read finding at the next portal             |
| `unexpected_receipt` | The notice does not list the line               | An exception on the notice                          |
| `channels_disagree`  | Anything else                                   | A portal finding and a vision finding               |

```python
from twinflow.twin import ChannelReliability, classify_receipt_line

reliability = ChannelReliability(rfid=0.9, cv=0.95)
variance, confidence = classify_receipt_line(40, 38, 40, reliability=reliability)
print(variance, round(confidence, 2))  # read_failure 0.68
```

`simulate_receipt` plays a shipment with named faults, so the cause of each
discrepancy is known. A receipt with one fault on a line is given that fault's
class every time, and `tests/test_erp_stub.py` holds that for seven kinds of
fault. `BookLedger` posts only what a reconciliation accepted. A notice
reconciled again after a late pallet arrives posts the difference.

The module makes choices the design does not state:

- Confidence comes from two numbers a caller supplies, the probability that
  each channel counted a line correctly. The channels are taken to err
  independently, and competing explanations start at even odds.
- With no vision count, a short line is a `read_failure` when the portal is at
  most as likely right as wrong, and a `genuine_short` otherwise.
- A line classed `unexpected_receipt` or `channels_disagree` is held for a
  count by hand, and nothing of it reaches the book.

What the stub leaves out:

- No code reads a control chart to set the portal's reliability.
- The notice is never wrong about what was ordered. The error rates of
  `erp.asn_accuracy` and the lead time of `erp.asn_lead_time_s` are not built.
- Two faults on one line are tested once, and they land in the residual class.
  No confusion matrix over pairs of faults is published.
- The vision count comes from the simulator. No vision channel exists yet.
- The records are returned to the caller. Nothing publishes them, and no JSON
  Schema file describes them.

## The maintenance queue

`twinflow.twin.cmms` turns a maintenance finding into a work order. The order
carries a priority with every weighted term recorded, and a curve of what each
day of deferral is expected to cost.

The cost of a failure is measured on the twin. `station_outage_replicator`
runs the line twice per seed, once with an outage and once without, and
`estimate_unplanned_cost` takes the difference:

```python
from twinflow.twin import (
    LognormalFailureTime,
    deferral_cost_curve,
    estimate_unplanned_cost,
    flow_time_cost,
    station_outage_replicator,
)

replicate = station_outage_replicator(
    line, outage, cost=lambda run: flow_time_cost(run, cost_per_pallet_hour=12.0)
)
unplanned = estimate_unplanned_cost(replicate, seeds=range(3141, 3171))
curve = deferral_cost_curve(
    "wo-000001",
    LognormalFailureTime.from_interval(11.6, 37.06),
    unplanned,
    planned_cost=lambda day: 20.0,
)
print(curve.recommended_window, curve.method)
```

The two runs of a pair share their random numbers, so their difference is the
outage and what follows from it. Before the paired estimator is used, the
draws each run took from each stream are compared. When a pair differs, the
unpaired estimator runs, and the record names the seed and says why.

The test scenario is 20 pallets a minute apart, a 30 minute outage of putaway,
waiting charged at 12 per pallet hour, and 30 seeds. There the outage costs
90.94. The 95% interval is 2.79 either side with paired runs and 3.44 either
side with unrelated runs, a ratio of 0.81. The ratio belongs to this scenario,
and another line or another outage gives another one.

The module makes choices the design does not state:

- A prediction interval becomes a lognormal time to failure whose two tail
  quantiles are the ends of the interval. `WeibullFailureTime` is there for a
  hazard that only rises.
- The band of the curve moves only the unplanned cost. The failure probability
  and the planned cost are taken as known.
- The risk priority number is divided by 1000. A deferral slope x scores
  x / (x + scale), and a slope at or below zero scores nothing.
- Mean time between failures is the mean gap between the completions of
  consecutive orders of one asset.

What the queue leaves out:

- The cost is waiting time. Overtime, expedited freight, scrap, and service
  penalties are not modeled.
- The caller supplies the cost of the planned intervention and the days the
  work may be done. No scheduler prices a window, and parts and skills are
  not checked.
- `twinflow-fleet` publishes no work order request. A caller carries the
  prediction interval from one package to the other.
- A repeat failure is flagged on the order and escalated nowhere.
- The records are returned to the caller. Nothing publishes them, and no JSON
  Schema file describes them.

## What this package does not do yet

The metric engine, the bottleneck detector, and the value-stream summary of
`docs/design/twin-core.md` read the tape this package writes and land with
their own work packages. Dock doors, scan points, conveyance, and sortation sit
between staging and putaway in the full model, and the pallet state machine
here joins those two states directly until they arrive.

The public symbols are listed in [API.md](API.md).
