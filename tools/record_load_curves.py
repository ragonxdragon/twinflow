#!/usr/bin/env python3
"""Turn recorded load runs into the evidence the docs publish.

    gh run download <run> --name loadtest --dir <directory>
    uv run --no-sync python tools/record_load_curves.py <directory>... \\
        --run-id <run> --commit <sha> --headline <hardware id>

Each directory holds the curves of one manual run of `.github/workflows/loadtest.yml`
with ten repeats or more. Curves of one processor are read together, whichever
run they came from. For each processor this writes

    benchmarks/baseline.json            the middle knee
    benchmarks/repeatability.json       the spread of the knee
    benchmarks/curves/<hardware>.json   the curve the middle knee is on
    benchmarks/curves/<hardware>.csv    the same curve, one row per device count

and for the headline processor the two charts under `docs/assets/` and the two
records under `artifacts/measured/` that the README figures resolve to.
"""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from pathlib import Path

from twinflow.loadtest import (
    CRITERIA,
    LoadTestError,
    ScalingReport,
    measure_spread,
    middle_baseline,
    scaling_chart,
    write_benchmarks,
)
from twinflow.loadtest.chart import THEMES

REPO_ROOT = Path(__file__).resolve().parents[1]
LATENCY = CRITERIA[0]
METHOD = (
    "devices at 1 Hz with a 64-byte payload, through Mosquitto with mutual TLS into the "
    "historian's recorder, all on one hosted runner; the knee is the first device count whose "
    "p99 latency from due to stored is over 1000 ms, over {runs} curves"
)


def typical_curve(reports: list[ScalingReport]) -> ScalingReport:
    """The curve whose knee is the committed one."""
    knee = middle_baseline(reports).knees.get(LATENCY)
    if knee is None:
        return reports[0]
    return next(report for report in reports if report.knee(LATENCY) == knee)


def record(directories: list[Path], root: Path, *, run_id: str, commit: str, headline: str) -> None:
    """Write every file for the curves under `directories`."""
    by_hardware: dict[str, list[ScalingReport]] = defaultdict(list)
    for directory in directories:
        for path in sorted(directory.rglob("run-*.json")):
            report = ScalingReport.from_json(path)
            by_hardware[report.hardware.id].append(report)
    if headline not in by_hardware:
        raise LoadTestError(f"no curve is from {headline}; there are {sorted(by_hardware)}")

    curves = root / "benchmarks" / "curves"
    curves.mkdir(parents=True, exist_ok=True)
    for hardware, reports in sorted(by_hardware.items()):
        write_benchmarks(reports, root / "benchmarks")
        curve = typical_curve(reports)
        curve.to_json(curves / f"{hardware}.json")
        curve.to_csv(curves / f"{hardware}.csv")

    reports = by_hardware[headline]
    for theme in THEMES:
        chart = scaling_chart(typical_curve(reports), theme=theme)
        target = root / "docs" / "assets" / f"scaling-{theme}.svg"
        target.write_text(chart, encoding="utf-8", newline="\n")

    spread = measure_spread(reports).spreads[LATENCY]
    for name, unit, value in (
        ("loadtest_knee_devices", "device", round(spread.device_count_mean)),
        ("loadtest_knee_rate", "message/s", round(spread.achieved_eps_mean)),
    ):
        document = {
            "metric": name,
            "value": value,
            "unit": unit,
            "seed": reports[0].samples[0].seed,
            "run_id": run_id,
            "commit": commit,
            "tool": "tools/record_load_curves.py",
            "method": METHOD.format(runs=len(reports)),
            "hardware": headline,
            "spread": spread.model_dump(mode="json"),
        }
        target = root / "artifacts" / "measured" / f"{name}.json"
        text = json.dumps(document, indent=2, sort_keys=True) + "\n"
        target.write_text(text, encoding="utf-8", newline="\n")


def main() -> int:
    """Read the arguments and write the files."""
    parser = argparse.ArgumentParser(description="Record load curves as published evidence.")
    parser.add_argument("directories", type=Path, nargs="+")
    parser.add_argument("--run-id", required=True, help="the workflow runs the curves came from")
    parser.add_argument("--commit", required=True, help="the commit the curves were recorded at")
    parser.add_argument("--headline", required=True, help="the hardware id the README states")
    args = parser.parse_args()
    record(
        args.directories, REPO_ROOT,
        run_id=args.run_id, commit=args.commit, headline=args.headline,
    )  # fmt: skip
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
