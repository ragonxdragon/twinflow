#!/usr/bin/env python3
"""Release ritual budget gate RELBUD-001.

    python scripts/checks/relbud-gate.py

Two assertions, both over files the ritual writes:

  1 The ritual has a recorded measurement: the newest
    artifacts/measured/release-ritual-*.json, which `tools/measure_release_ritual.py
    --out` writes and the release workflow uploads with the tag.
  2 That measurement's sum is inside `release.ceiling_s` in ci_budget.yaml. The
    ceiling was derived once, from the first measured ritual times the margin
    ratio the same file records, and every later tag is held to it.

The gate reads a measurement rather than taking one. The ritual runs the
phase-exit suite, and this gate is in that suite, so a gate that timed the
ritual would be one of the steps it was timing.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
BUDGET = REPO_ROOT / "ci_budget.yaml"
MEASURED = REPO_ROOT / "artifacts" / "measured"


def _version(path: Path) -> tuple[int, ...]:
    tag = path.stem.removeprefix("release-ritual-v")
    return tuple(int(part) for part in tag.split("."))


def latest_measurement(directory: Path = MEASURED) -> Path | None:
    """The measurement of the highest tag, compared as numbers rather than text."""
    found = sorted(directory.glob("release-ritual-v*.json"), key=_version)
    return found[-1] if found else None


def check(budget: dict, measurement: dict | None) -> list[str]:
    """Every reason the gate fails, empty when it passes."""
    if measurement is None:
        return ["no release ritual measurement under artifacts/measured/"]
    ceiling = budget.get("release", {}).get("ceiling_s")
    if ceiling is None:
        return ["ci_budget.yaml release.ceiling_s is null, so nothing can be held to it"]
    problems = []
    if measurement["measured_sum_s"] > ceiling:
        problems.append(f"the ritual took {measurement['measured_sum_s']} s, over {ceiling} s")
    return problems


def main() -> int:
    budget = yaml.safe_load(BUDGET.read_text(encoding="utf-8"))
    path = latest_measurement()
    measurement = json.loads(path.read_text(encoding="utf-8")) if path else None
    problems = check(budget, measurement)
    for problem in problems:
        print(f"[relbud] FAIL: {problem}")
    if problems or path is None or measurement is None:
        return 1
    print(
        f"[relbud] {path.name}: {measurement['measured_sum_s']} s inside the "
        f"{budget['release']['ceiling_s']} s ceiling"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
