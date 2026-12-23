#!/usr/bin/env python3
"""Measure how many slots of a Gen2 inventory frame read a tag, against the frame size.

    uv run --no-sync python tools/measure_gen2_throughput.py
    uv run --no-sync python tools/measure_gen2_throughput.py --seed 20260813 --json

Behind `just measure-gen2-throughput`, and the producer of the artifact
`tools/check_measured_claims.py` resolves the metric marker through. VG-IOT-12
of docs/design/iot-fleet.md is the claim, and `tests/test_gen2_throughput.py`
runs it.

WHAT IS MEASURED
----------------
A frame is 2 ** Q slots. Every tag in the zone loads a slot at random, through
`twinflow.sensors.load_slots`, and a slot reads a tag when exactly one tag
picked it. The throughput of a frame is the share of its slots that read a tag.

The sweep draws 200 frames at every Q from 0 to 9, which is frames of 1 to 512
slots, and at every population from 1 to 512 tags. Three things come out of it.

The number this tool publishes is the best mean throughput at 512 tags, with
its standard error. Section 5.22 of the design document attributes to Schoute,
"Dynamic Frame Length ALOHA", 1983, a maximum of 1 / e, about 0.368, reached
when the frame matches the population. That paper is behind a paywall and was
not retrieved, so the figure is carried on the design document's attribution.

The same limit follows from counting. With T tags and L slots the expected
throughput is T / L * (1 - 1 / L) ** (T - 1), which tends to 1 / e when L is T
and both grow. Every point of the sweep is compared with that expression.

For every population, the frame that read best is recorded with its Q. The
claim is that it lies within one Q step of the population.

WHY THE PUBLISHED NUMBER IS THE ONE AT 512 TAGS
-----------------------------------------------
1 / e is a limit, not a ceiling. One tag in one slot is read every time, and
four tags in four slots read 0.42 of them. A frame is also a power of two, so
a population between two frame sizes reads below 1 / e at either. Both effects
are in the artifact: the matched frames row by row, and the lowest best
throughput with the population it falls at.

THE Q LOOP
----------
The reader does not know the population. It runs the adaptation loop of Annex
D of the Gen2 standard, `twinflow.sensors.run_inventory`, and the artifact
records what that costs in slots for each tag read at three populations.

EXIT CODES
----------
    0  measured; the artifact was written
    2  a bad argument
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import statistics
from pathlib import Path
from typing import Any

import numpy as np

from twinflow.rng import generator_for
from twinflow.sensors import (
    ANNEX_D_LOOP,
    expected_frame_throughput,
    load_slots,
    run_inventory,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
ARTIFACT_DIR = REPO_ROOT / "artifacts" / "measured"

METRIC = "gen2_frame_max_throughput"
TOOL = "tools/measure_gen2_throughput.py"

#: The measurement scenario. A fixed identifier, so two runs of this tool are
#: comparable and a run under a changed scenario is visibly not.
SCENARIO = "SCN-GEN2-FRAME-1"

#: Arbitrary, and fixed. Which value it is does not matter. That it never moves
#: without the artifact and the marker moving with it is the whole contract.
DEFAULT_SEED = 20260813

#: VG-IOT-12 names the sweep: Q from 0 to 9, 1 to 512 tags, 200 replications.
Q_VALUES = tuple(range(10))
MAX_TAGS = 512
REPLICATIONS = 200

#: The gate's tolerance on the maximum, and on the standard error it is
#: measured to. A noisier measurement fails its own precondition.
TOLERANCE = 0.010

#: How far a point of the sweep may sit from the counting expression: five
#: standard errors, plus five slots that read a tag over the whole point. The
#: second term is for a point where such a slot is so rare that 200 frames may
#: hold none, and the measured standard error is zero.
GAP_STANDARD_ERRORS = 5.0
GAP_SLOTS = 5

#: The populations the Q loop is run at, and how many inventories of each. Five
#: and forty are the two pallets section 5.22 compares.
LOOP_TAGS = (5, 40, 200)
LOOP_RUNS = 100


def frame_singles(rng: Any, q: int, tags: int, replications: int) -> Any:
    """How many slots read a tag in each of a count of frames, one entry a frame.

    The tags' slots are one call to `load_slots`, laid out a frame a row. Each
    frame's slots are then counted by how many tags picked them.
    """
    slots = 1 << q
    draws = np.asarray(load_slots(rng, q, replications * tags)).reshape(replications, tags)
    keyed = draws + (np.arange(replications) * slots)[:, None]
    occupancy = np.bincount(keyed.ravel(), minlength=replications * slots)
    return (occupancy.reshape(replications, slots) == 1).sum(axis=1)


def _point(singles: Any, q: int) -> tuple[float, float]:
    """The mean throughput of a point of the sweep and its standard error.

    Summed as whole numbers, so the two figures are the same on any machine.
    """
    counts = [int(count) for count in singles]
    frames = len(counts)
    slots = 1 << q
    total = sum(counts)
    squares = sum(count * count for count in counts)
    variance = max(0.0, (squares - total * total / frames) / (frames - 1))
    return total / (frames * slots), math.sqrt(variance / frames) / slots


def sweep(*, seed: int) -> dict[tuple[int, int], tuple[float, float]]:
    """Mean throughput and standard error at every Q and population of the gate."""
    points: dict[tuple[int, int], tuple[float, float]] = {}
    for q in Q_VALUES:
        rng = generator_for(f"rf.collision.sweep-q{q}.slot", base_seed=seed)
        for tags in range(1, MAX_TAGS + 1):
            points[(q, tags)] = _point(frame_singles(rng, q, tags, REPLICATIONS), q)
    return points


def within_one_q_step(tags: int, q: int) -> bool:
    """True when a frame of 2 ** q slots is within a factor of two of a population."""
    return 2 ** (q - 1) <= tags <= 2 ** (q + 1)


def _best_frames(points: dict[tuple[int, int], tuple[float, float]]) -> list[dict[str, Any]]:
    rows = []
    for tags in range(1, MAX_TAGS + 1):
        q = max(Q_VALUES, key=lambda candidate: (points[(candidate, tags)][0], -candidate))
        mean, error = points[(q, tags)]
        rows.append(
            {
                "tags": tags,
                "q": q,
                "throughput": round(mean, 6),
                "standard_error": round(error, 6),
                "within_one_q_step": within_one_q_step(tags, q),
            }
        )
    return rows


def _closed_form(points: dict[tuple[int, int], tuple[float, float]]) -> dict[str, Any]:
    outside = []
    for (q, tags), (mean, error) in sorted(points.items()):
        allowed = GAP_STANDARD_ERRORS * error + GAP_SLOTS / (REPLICATIONS * (1 << q))
        if abs(mean - expected_frame_throughput(tags, q)) > allowed:
            outside.append({"q": q, "tags": tags})
    return {
        "expression": "T / L * (1 - 1 / L) ** (T - 1)",
        "points": len(points),
        "allowed_standard_errors": GAP_STANDARD_ERRORS,
        "allowed_slots": GAP_SLOTS,
        "outside": outside,
    }


def _matched_frames(points: dict[tuple[int, int], tuple[float, float]]) -> list[dict[str, Any]]:
    rows = []
    for q in Q_VALUES:
        tags = 1 << q
        mean, error = points[(q, tags)]
        rows.append(
            {
                "q": q,
                "tags": tags,
                "throughput": round(mean, 6),
                "standard_error": round(error, 6),
                "expected": round(expected_frame_throughput(tags, q), 6),
            }
        )
    return rows


def q_loop(*, seed: int) -> dict[str, Any]:
    """What the Annex D loop spends to read a population it was not told the size of."""
    rows = []
    for tags in LOOP_TAGS:
        runs = [
            run_inventory(
                generator_for(f"rf.collision.loop-t{tags}.slot", base_seed=seed + index), tags
            )
            for index in range(LOOP_RUNS)
        ]
        rows.append(
            {
                "tags": tags,
                "complete": sum(run.complete for run in runs),
                "mean_slots": round(statistics.fmean(run.slots for run in runs), 3),
                "mean_slots_per_tag": round(statistics.fmean(run.slots_per_tag for run in runs), 3),
                "mean_throughput": round(statistics.fmean(run.throughput for run in runs), 4),
            }
        )
    return {
        "runs": LOOP_RUNS,
        "initial_qfp": ANNEX_D_LOOP.initial_qfp,
        "step_size": ANNEX_D_LOOP.step_size,
        "rows": rows,
    }


def run_id_for(*, seed: int) -> str:
    """A run id that is a function of the run's inputs, so one seed is one run."""
    canonical = json.dumps(
        {
            "scenario": SCENARIO,
            "seed": seed,
            "q_values": Q_VALUES,
            "max_tags": MAX_TAGS,
            "replications": REPLICATIONS,
            "loop_tags": LOOP_TAGS,
            "loop_runs": LOOP_RUNS,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    digest = hashlib.blake2b(canonical.encode("utf-8"), digest_size=6).hexdigest()
    return f"gen2-frame-{digest}"


def measure(*, seed: int = DEFAULT_SEED) -> dict:
    """The whole measurement, as the record the artifact carries."""
    points = sweep(seed=seed)
    best = _best_frames(points)
    largest = best[-1]
    lowest = min(best, key=lambda row: (row["throughput"], row["tags"]))
    return {
        "metric": METRIC,
        "value": round(largest["throughput"], 3),
        "unit": "slots that read a tag, per slot of the frame",
        "seed": seed,
        "run_id": run_id_for(seed=seed),
        "tool": TOOL,
        "scenario": SCENARIO,
        "method": (
            "200 frames at every Q from 0 to 9 and every population from 1 to 512 tags, each "
            "tag loading a slot at random; the value is the best mean share of a frame's slots "
            "that read exactly one tag, at 512 tags"
        ),
        "standard_error": largest["standard_error"],
        "at": {"tags": largest["tags"], "q": largest["q"]},
        "reference": {
            "limit": round(1.0 / math.e, 6),
            "tolerance": TOLERANCE,
            "attribution": (
                "Schoute, Dynamic Frame Length ALOHA, IEEE Transactions on Communications "
                "31(4), 1983, as docs/design/iot-fleet.md 5.22 attributes it; not retrieved"
            ),
        },
        "replications": REPLICATIONS,
        "q_values": list(Q_VALUES),
        "max_tags": MAX_TAGS,
        "matched_frames": _matched_frames(points),
        "best_frames": {
            "populations": len(best),
            "within_one_q_step": sum(row["within_one_q_step"] for row in best),
            "lowest": lowest,
        },
        "closed_form": _closed_form(points),
        "q_loop": q_loop(seed=seed),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument(
        "--out",
        type=Path,
        default=ARTIFACT_DIR / f"{METRIC}.json",
        help="where the measurement artifact is written",
    )
    parser.add_argument("--json", action="store_true", help="print the record as JSON")
    args = parser.parse_args(argv)
    if args.seed < 0:
        parser.error(f"--seed must not be negative, got {args.seed}")

    record = measure(seed=args.seed)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    if args.json:
        print(json.dumps(record, indent=2, sort_keys=True))
        return 0
    best = record["best_frames"]
    print(
        f"{record['metric']} = {record['value']} ({record['unit']}), "
        f"standard error {record['standard_error']}"
    )
    print(
        f"best frame within one Q step of the population at {best['within_one_q_step']} of "
        f"{best['populations']} populations; lowest best {best['lowest']['throughput']} at "
        f"{best['lowest']['tags']} tags"
    )
    print(
        f"{len(record['closed_form']['outside'])} of {record['closed_form']['points']} points "
        "outside the counting expression's tolerance"
    )
    for row in record["q_loop"]["rows"]:
        print(
            f"Q loop, {row['tags']} tags: {row['mean_slots_per_tag']} slots a tag, "
            f"{row['complete']} of {record['q_loop']['runs']} inventories complete"
        )
    print(f"run id {record['run_id']}")
    print(f"wrote {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
