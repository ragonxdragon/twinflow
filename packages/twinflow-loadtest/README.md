---
title: twinflow-loadtest
description: The load harness, with latency percentiles, the knee of a scaling curve, and the gate that compares it with a measured baseline.
topic_type: concept
audience: contributors
---

# twinflow-loadtest

Reads a scaling curve: how latency and throughput change as devices are added,
where the curve breaks, and whether that point moved since the last release.

```bash
pip install twinflow-loadtest
```

It brings pydantic, numpy, and `twinflow-rng`, and opens no connection. A curve
that another harness recorded can be written as a `ScalingReport` and read here.
The `broker` extra adds the driver that sends load through a real MQTT broker into
the historian. The recorded curves are in
[benchmarks/](https://github.com/ragonxdragon/twinflow/tree/main/benchmarks), and
[performance.md](https://github.com/ragonxdragon/twinflow/blob/main/docs/performance.md)
reads them.

## Read a knee

```python
import numpy as np

from twinflow.loadtest import HardwareProfile, Harness, LoadProfile, SimulatedDriver

hardware = HardwareProfile(
    id="example", cpu_class="none", physical_cores=1, logical_cores=1, ram_gb=1,
    storage_class="none", os="none",
)
driver = SimulatedDriver(
    delay_ms=lambda draws, count: np.full(count, 5.0), service_ms=10.0, queue_max=20
)
profile = LoadProfile(device_counts=(50, 90, 110, 200), rate_hz=1.0, duration_s=60.0, seed=3)
report = Harness(profile, hardware, driver).run(topology="simulated")
knee = report.knee("achieved_eps<0.95*offered_eps")
print(knee.device_count, knee.binding_resource)
```

`SimulatedDriver` is a model that tests the harness. A curve it makes is marked
`simulated`, and the gate refuses it. This one prints `110 ingest_queue`. The model has one worker at 10 ms a message, so
100 devices at 1 Hz are the most it can serve.

A curve has two knees, and each is the smallest device count that breaks a limit:

- `p99_latency_ms>1000`: one message in a hundred takes over a second.
- `achieved_eps<0.95*offered_eps`: fewer than 95 percent of the messages arrive
  inside the window.

`knee()` answers `None` when no sample breaks the limit. That says the curve was
not driven far enough, and not that the system has no knee.

`binding_resource` is the stage that saturated first. When several stages show
backpressure in the same sample, it is the one nearest the store, because a full
stage backs up into the stages before it.

## What a sample refuses

| Invariant   | A sample is refused when                              |
| ----------- | ----------------------------------------------------- |
| `INV-LT-01` | More events are achieved than were offered            |
| `INV-LT-02` | The latency percentiles cross                         |
| `INV-LT-03` | A message was shed and no stage recorded backpressure |

A percentile is the nearest rank, so it is always a latency some message had.
Fifty seeded replicates of 100,000 messages measure its standard error against a
distribution whose quantiles are known in closed form. The errors are in
[tests/fixtures/calibration/loadtest_percentiles.json](tests/fixtures/calibration/loadtest_percentiles.json),
and a test holds one more run to three of them.

## Record a curve

From a clone, on Linux, with Docker:

```bash
sh deploy/garage/make-certs.sh
docker run --detach --name broker --network host \
  --volume "$PWD/deploy/garage/mosquitto/mosquitto.conf:/mosquitto/config/mosquitto.conf:ro" \
  --volume "$PWD/benchmarks/broker/acl:/mosquitto/config/acl:ro" \
  --volume "$PWD/deploy/garage/certs/broker:/mosquitto/config/certs:ro" \
  eclipse-mosquitto:2.0.22
uv run twinflow-loadtest run --devices 2000,4000,6000,8000,10000,12000 \
  --rate-hz 1 --duration-s 20 --payload-bytes 64 --stop-past-knees \
  --publisher-certs deploy/garage/certs/inbound-line-01 \
  --historian-certs deploy/garage/certs/historian \
  --facility profiles/micro_fulfillment.yaml \
  --topology mosquitto-one-host --out artifacts/loadtest/run.json
uv run twinflow-loadtest plot artifacts/loadtest/run.json --out artifacts/loadtest/scaling
```

`run` refuses a device count at which the result would not mean what it says:

- The generator sent late, by over 100 ms at the 99th percentile.
- Messages were still arriving when the drain time ended, so a lost one cannot be
  told from a late one.
- The store raised.

A message that never arrives once the system is quiet was dropped by the broker,
because Sparkplug sends data at quality of service 0. It counts as shed.

## The gate

```bash
twinflow-loadtest knee report.json
twinflow-loadtest gate report.json --benchmarks benchmarks
```

`gate` compares each knee with `baseline.json`, for the same hardware and
topology. The band is three standard deviations of the knee over ten or more
repeated runs, read from `repeatability.json`. It is measured, so the command
takes no tolerance. With no baseline or no band the gate prints `REPORT` and
exits 0. A knee outside the band fails in both directions: one that moved up
means the committed baseline no longer describes the system.

`twinflow-loadtest baseline run-*.json` writes both files from ten or more curves.
The committed knee is the middle one of the runs.

## Not built

- Broker CPU and memory, which a sample has fields for and no driver fills.
- A topology with the broker on a host of its own, or one ingest worker per area.
- The `repo.loadtest` event schemas of the design.
