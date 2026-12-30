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
broker_pid="$(docker inspect --format '{{.State.Pid}}' broker)"
uv run twinflow-loadtest run --devices 2000,4000,6000,8000,10000,12000 \
  --rate-hz 1 --duration-s 20 --payload-bytes 64 --stop-past-knees \
  --publisher-certs deploy/garage/certs/inbound-line-01 \
  --historian-certs deploy/garage/certs/historian \
  --facility profiles/micro_fulfillment.yaml \
  --topology mosquitto-one-host --broker-pid "$broker_pid" \
  --out artifacts/loadtest/run.json
uv run twinflow-loadtest plot artifacts/loadtest/run.json --out artifacts/loadtest/scaling
```

`run` refuses a device count at which the result would not mean what it says:

- The generator sent late, by over 100 ms at the 99th percentile.
- Messages were still arriving when the drain time ended, so a lost one cannot be
  told from a late one.
- The store raised.

A message that never arrives once the system is quiet was dropped by the broker,
because Sparkplug sends data at quality of service 0. It counts as shed.

### The broker process

With `--broker-pid`, `run` reads the processor time and the memory of the broker
from `/proc` while the load runs. A container on a Linux host is a process of
that host, and `docker inspect` prints its id.

- `broker_cpu_pct` covers the load window, and 100 is one processor kept busy.
- `broker_rss_mb` is the largest resident memory of readings about a second
  apart, in units of 10^6 bytes.

Both are null when the process was not read for the whole window. That is so on a
system with no `/proc`, without `--broker-pid`, for a process that is not named
`mosquitto` (`--broker-process` changes the name), and for a broker that restarted.
Docker Desktop runs containers in a virtual machine, so the id it prints is not
one of the host.

The reader is tested on the text of the `/proc` files. It has not read a broker on
a hosted runner yet, and the committed curves have no broker figures.

## The published records

```bash
uv run twinflow-loadtest records artifacts/loadtest/run.json \
  --run-id my-run --out artifacts/loadtest/records
```

This writes two files of JSON lines from a measured curve:

| File                             | One line for each | Schema                                                                                                            |
| -------------------------------- | ----------------- | ----------------------------------------------------------------------------------------------------------------- |
| `repo.loadtest.sample.v1.jsonl`  | Device count      | [repo/loadtest_sample](https://github.com/ragonxdragon/twinflow/blob/main/schemas/repo/loadtest_sample/v1.json)   |
| `repo.loadtest.summary.v1.jsonl` | Knee criterion    | [repo/loadtest_summary](https://github.com/ragonxdragon/twinflow/blob/main/schemas/repo/loadtest_summary/v1.json) |

They are artifact records and not bus events. They hold wall-clock figures, so
they have no envelope and never enter a run's tape.

A figure nobody measured is null. The broker driver measures no ingest queue,
because the recorder has none, and no device buffer. A curve file of format 1 holds
0 for those two, and its records have null. A curve file of format 2 has null
itself.

`regression_pct` is how far the rate at the knee fell below the committed one, and
it is negative when the rate rose. It does not compare the device counts, so a knee
that came earlier can still have a negative one. The gate holds both.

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

- An ingest queue depth and a device buffer size from the broker driver.
- A topology with the broker on a host of its own, or one ingest worker per area.
- A reader of the published records. The historian and the control charts do not
  take them yet.
