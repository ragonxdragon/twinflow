#!/usr/bin/env python3
"""The quickstart behind gate VAL-GATE-QS-001, run the way a new reader runs it.

    just quickstart
    uv run python scripts/demo/quickstart.py --runs 5 --json quickstart.json

WHAT THIS TIMES
---------------
The published instructions, from a tree that holds nothing but the commit:

    1. `git archive HEAD` into an empty directory, so no virtual environment,
       no build output, and no untracked file of this checkout is reachable.
    2. `uv sync --frozen --all-packages` there, into a fresh environment.
    3. The scripted demo there, which starts the API and the dashboard over a
       recorded run and ends with beat 9 asserting the dashboard serves a page
       whose provenance badge and controls are rendered: a live dashboard
       serving non-empty state, which is the clause the gate names.

The budget is 300 seconds for all three together. The uv package cache is the
one thing carried in from outside, and it stands for the pinned image the gate
allows: a container built from that image has its wheels already, and nothing
here reaches a cloud account or a model API.

WHY THE CLOCK IS A WALL CLOCK
-----------------------------
The quantity under measurement is how long a person waits. `time.perf_counter`
is read twice per run, in `measure`, and nowhere else.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

#: VAL-GATE-QS-001's budget, in seconds.
BUDGET_S = 300.0

#: The steps, in the order the README gives them, each run inside the export.
STEPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("install", ("uv", "sync", "--frozen", "--all-packages", "--quiet")),
    ("demo", ("uv", "run", "--frozen", "python", "scripts/demo/ten_minute_demo.py")),
)


class QuickstartFailed(RuntimeError):
    """A step exited non-zero, so the run measured nothing."""


def export_head(destination: Path) -> None:
    """The committed tree and nothing else, written under `destination`."""
    archive = subprocess.run(  # noqa: S603 - fixed argv
        ("git", "archive", "--format=tar", "HEAD"),
        cwd=REPO_ROOT,
        capture_output=True,
        check=True,
    )
    subprocess.run(  # noqa: S603 - fixed argv
        ("tar", "-x", "-C", str(destination)), input=archive.stdout, check=True
    )


def clean_environment() -> dict[str, str]:
    """This process's environment, without anything that points at this checkout."""
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in {"VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT", "PYTHONPATH"}
    }
    env["UV_NO_PROGRESS"] = "1"
    return env


def run_once(workdir: Path) -> dict[str, float]:
    """Export, install, and run the demo once; seconds per step."""
    env = clean_environment()
    seconds: dict[str, float] = {}
    started = time.perf_counter()
    export_head(workdir)
    seconds["export"] = time.perf_counter() - started
    for name, command in STEPS:
        started = time.perf_counter()
        result = subprocess.run(  # noqa: S603 - fixed argv
            command, cwd=workdir, env=env, capture_output=True, text=True
        )
        seconds[name] = time.perf_counter() - started
        if result.returncode != 0:
            raise QuickstartFailed(
                f"{name} exited {result.returncode}\n{result.stdout[-2000:]}{result.stderr[-2000:]}"
            )
    return seconds


def verdict(totals: list[float], budget: float = BUDGET_S) -> tuple[bool, str]:
    """Whether every run cleared the budget, and the line that says so."""
    worst = max(totals)
    spread = (
        f"stdev {statistics.stdev(totals):.1f} s"
        if len(totals) > 1
        else "stdev not measured: one run has no run-to-run deviation"
    )
    line = (
        f"runs {len(totals)}, mean {statistics.fmean(totals):.1f} s, "
        f"worst {worst:.1f} s, {spread}, budget {budget:.0f} s"
    )
    return worst < budget, line


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=1)
    parser.add_argument("--json", type=Path, help="write the per-step seconds here")
    args = parser.parse_args(argv)

    records: list[dict[str, float]] = []
    for index in range(args.runs):
        with tempfile.TemporaryDirectory(prefix="twinflow-quickstart-") as tmp:
            try:
                steps = run_once(Path(tmp))
            except QuickstartFailed as failure:
                print(f"[quickstart] FAIL run {index + 1}: {failure}")
                return 1
        total = sum(steps.values())
        records.append({**steps, "total": total})
        parts = ", ".join(f"{name} {value:.1f} s" for name, value in steps.items())
        print(f"[quickstart] run {index + 1}: {parts}, total {total:.1f} s")

    passed, line = verdict([record["total"] for record in records])
    print(f"[quickstart] {line}")
    if args.json:
        args.json.write_text(json.dumps(records, indent=2) + "\n", encoding="utf-8")
    print("[quickstart] PASS" if passed else "[quickstart] FAIL: over budget")
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
