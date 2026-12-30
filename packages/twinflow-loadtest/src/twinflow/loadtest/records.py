"""The two published records of a curve: `repo.loadtest.sample` and `repo.loadtest.summary`.

docs/design/repo-craft.md section 4 gives the fields, and
`schemas/repo/loadtest_sample/v1.json` and `schemas/repo/loadtest_summary/v1.json`
publish them. `sample_records` makes one record for each device count, and
`summary_records` makes one for each criterion. `write_records` writes both as
JSON lines.

They are artifact records and not bus events. They hold wall-clock latencies, so
they have no envelope and no place on the simulation tape.

A figure nobody measured is null. Curves of format 1 hold 0 for the ingest queue
depth and the device buffer when nobody looked, so a 0 there is null here too.

ASSUMPTIONS of this module, where the design gives a name and no more:

- A record is keyed by the `run_id` its caller gives, so a sample carries it too.
- `hardware_profile` is the whole profile and not its id.
- `broker` is the manifest entry of that name, and `container_digests` holds each
  manifest entry that ends in an image digest.
- The design has one knee in a summary and two criteria, so a curve has two
  summaries. A criterion that was never broken keeps its name, and the rest of
  the knee is null.
- `regression_pct` is the fall in the rate at the knee, in percent of the
  committed rate, and negative when the rate rose. It does not compare the device
  counts, which the gate holds as well.

Not here: a consumer. The historian and the control charts the design names do
not read these records yet.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from pathlib import Path

from twinflow.loadtest.gate import Baseline, entry_for
from twinflow.loadtest.report import CRITERIA, LoadTestError, ScalingReport

#: The files `write_records` makes.
SAMPLE_FILE = "repo.loadtest.sample.v1.jsonl"
SUMMARY_FILE = "repo.loadtest.summary.v1.jsonl"

_DIGEST = re.compile(r"@(sha256:[0-9a-f]{64})$")

#: What a curve of format 1 holds 0 for when nobody measured it.
_ZERO_WHEN_UNSEEN = ("ingest_queue_depth_max", "buffer_bytes_max")


def _check(report: ScalingReport, run_id: str) -> None:
    if not run_id:
        raise LoadTestError("the run id is empty")
    if report.source != "measured":
        raise LoadTestError("a simulated curve is no evidence about a system, so it has no record")


def sample_records(report: ScalingReport, *, run_id: str) -> tuple[dict[str, object], ...]:
    """One `repo.loadtest.sample` payload for each device count, in rising order."""
    _check(report, run_id)
    digests = {
        name: found[1]
        for name, value in sorted(report.manifest.items())
        if (found := _DIGEST.search(value))
    }
    records: list[dict[str, object]] = []
    for sample in report.samples:
        figures = sample.model_dump(mode="json")
        if report.format == 1:
            for name in _ZERO_WHEN_UNSEEN:
                figures[name] = figures[name] or None
        records.append(
            {
                "run_id": run_id,
                "hardware_profile": report.hardware.model_dump(mode="json"),
                "topology": report.topology,
                "broker": report.manifest.get("broker"),
                "container_digests": digests,
                **figures,
            }
        )
    return tuple(records)


def summary_records(
    report: ScalingReport,
    *,
    run_id: str,
    samples_ref: str,
    baseline: Baseline | None = None,
    baseline_ref: str | None = None,
) -> tuple[dict[str, object], ...]:
    """One `repo.loadtest.summary` payload for each criterion.

    `baseline_ref` names the file `baseline` was read from. A record carries it
    only when that baseline has a knee for the same hardware, topology, and
    criterion.
    """
    _check(report, run_id)
    if not samples_ref:
        raise LoadTestError("the reference to the samples is empty")
    if baseline is not None and not baseline_ref:
        raise LoadTestError("a baseline is given and the reference to it is not")
    entry = None if baseline is None else entry_for(baseline.entries, report)
    records: list[dict[str, object]] = []
    for criterion in CRITERIA:
        knee = report.knee(criterion)
        before = None if entry is None else entry.knees.get(criterion)
        regression = None
        if knee is not None and before is not None and before.achieved_eps > 0:
            regression = 100.0 * (before.achieved_eps - knee.achieved_eps) / before.achieved_eps
        records.append(
            {
                "run_id": run_id,
                "hardware_profile": report.hardware.model_dump(mode="json"),
                "topology": report.topology,
                "samples_ref": samples_ref,
                "knee": {
                    "criterion": criterion,
                    "device_count": None if knee is None else knee.device_count,
                    "achieved_eps": None if knee is None else knee.achieved_eps,
                    "binding_resource": None if knee is None else knee.binding_resource,
                },
                "baseline_ref": None if before is None else baseline_ref,
                "regression_pct": regression,
            }
        )
    return tuple(records)


def write_records(
    report: ScalingReport,
    directory: Path,
    *,
    run_id: str,
    baseline: Baseline | None = None,
    baseline_ref: str | None = None,
) -> None:
    """Write both files under `directory`. A summary names the sample file beside it."""
    samples = sample_records(report, run_id=run_id)
    summaries = summary_records(
        report,
        run_id=run_id,
        samples_ref=SAMPLE_FILE,
        baseline=baseline,
        baseline_ref=baseline_ref,
    )
    directory.mkdir(parents=True, exist_ok=True)
    for name, records in ((SAMPLE_FILE, samples), (SUMMARY_FILE, summaries)):
        (directory / name).write_text(_lines(records), encoding="utf-8", newline="\n")


def _lines(records: Iterable[Mapping[str, object]]) -> str:
    return "".join(json.dumps(record, allow_nan=False) + "\n" for record in records)


__all__ = [
    "SAMPLE_FILE",
    "SUMMARY_FILE",
    "sample_records",
    "summary_records",
    "write_records",
]
