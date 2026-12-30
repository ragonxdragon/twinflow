---
title: twinflow-loadtest API
description: Every public symbol twinflow-loadtest owns, which boundary rule A1.4 requires each package to list.
topic_type: reference
audience: contributors
---

# twinflow-loadtest API

Boundary rule A1.4 gives every public symbol exactly one owning package. These
are the names this package owns. Gate `IMPORT-3` fails when `__all__` and this
package's declared ownership disagree.

## The curve

| Symbol            | Kind     | What it is                                                             |
| ----------------- | -------- | ---------------------------------------------------------------------- |
| `ScalingReport`   | class    | One curve: a machine, a topology, and samples in order of device count |
| `LoadSample`      | class    | One device count, with its rates, percentiles, and backpressure        |
| `HardwareProfile` | class    | The machine a curve belongs to                                         |
| `Knee`            | class    | The smallest device count at which a curve breaks one criterion        |
| `percentile`      | function | The nearest-rank percentile                                            |
| `scaling_chart`   | function | The chart of a curve as SVG text, in a light or a dark theme           |
| `CRITERIA`        | constant | The two limits a knee is read at                                       |
| `Criterion`       | type     | One of `CRITERIA`                                                      |
| `STAGES`          | constant | The five stages of a message, from the device to the store             |
| `Stage`           | type     | One of `STAGES`                                                        |
| `Source`          | type     | `measured` or `simulated`                                              |
| `LoadTestError`   | class    | A curve, a baseline, or a setting the harness cannot use               |

## Driving it

| Symbol            | Kind     | What it is                                                             |
| ----------------- | -------- | ---------------------------------------------------------------------- |
| `Harness`         | class    | Drives each device count of a profile and reports the curve            |
| `LoadProfile`     | class    | The device counts, the rate of each device, the duration, and the seed |
| `LoadDriver`      | protocol | The port load is driven through                                        |
| `Measurement`     | class    | What a driver saw at one device count                                  |
| `SimulatedDriver` | class    | A model of devices, a network delay, and one ingest worker             |
| `this_machine`    | function | The hardware profile of this machine, read from `/proc`                |
| `hardware_from`   | function | The hardware profile in the text of the `/proc` files                  |
| `ProcessProbe`    | class    | Reads the broker process by its id and name, from `/proc`              |
| `ProcessReading`  | class    | One look at a process: its start, its processor time, and its memory   |

`twinflow.loadtest.broker` is an import path of its own, behind the `broker`
extra. It has `BrokerDriver`, `MqttSession`, `historian_ingest`, and `processes`.

## The regression gate

| Symbol                | Kind     | What it is                                                         |
| --------------------- | -------- | ------------------------------------------------------------------ |
| `compare_to_baseline` | function | Hold each knee of a measured curve to the committed one            |
| `measure_spread`      | function | The run-to-run spread of ten or more measured curves               |
| `middle_baseline`     | function | The middle knee of ten or more measured curves                     |
| `write_benchmarks`    | function | Write both files from ten or more measured curves                  |
| `RegressionResult`    | class    | `pass`, `fail`, or `report` for one criterion, with the reason     |
| `Baseline`            | class    | The contents of `benchmarks/baseline.json`                         |
| `BaselineEntry`       | class    | The committed knees of one hardware profile and topology           |
| `Repeatability`       | class    | The contents of `benchmarks/repeatability.json`                    |
| `RepeatabilityEntry`  | class    | The spreads of one hardware profile and topology                   |
| `KneeSpread`          | class    | The mean and the standard deviation of one knee over repeated runs |
| `read_baseline`       | function | The committed baseline, or None when the file is absent            |
| `read_repeatability`  | function | The committed spreads, or None when the file is absent             |

## The published records

| Symbol            | Kind     | What it is                                                        |
| ----------------- | -------- | ----------------------------------------------------------------- |
| `sample_records`  | function | One `repo.loadtest.sample` payload for each device count          |
| `summary_records` | function | One `repo.loadtest.summary` payload for each criterion            |
| `write_records`   | function | Both as files of JSON lines, with each summary naming its samples |

## Packaging

| Symbol        | Kind     | What it is                                                             |
| ------------- | -------- | ---------------------------------------------------------------------- |
| `__version__` | constant | The distribution version, read by the build so the two cannot disagree |
