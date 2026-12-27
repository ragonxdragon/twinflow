"""The command line: read the knees of a recorded curve, and hold them to a baseline.

    twinflow-loadtest knee artifacts/loadtest/report.json
    twinflow-loadtest gate artifacts/loadtest/report.json --benchmarks benchmarks

`gate` exits 1 when a knee is outside the measured band, and 0 when it passes
or only reports. Either command exits 2 on a file it cannot use.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from twinflow.loadtest.gate import compare_to_baseline, read_baseline, read_repeatability
from twinflow.loadtest.report import CRITERIA, ScalingReport


def build_parser() -> argparse.ArgumentParser:
    """The two commands and their arguments."""
    parser = argparse.ArgumentParser(prog="twinflow-loadtest", description="Read a scaling curve.")
    commands = parser.add_subparsers(dest="command", required=True)
    knee = commands.add_parser("knee", help="print the knee at each criterion")
    knee.add_argument("report", type=Path)
    gate = commands.add_parser("gate", help="compare the knees with the committed baseline")
    gate.add_argument("report", type=Path)
    gate.add_argument(
        "--benchmarks",
        type=Path,
        default=Path("benchmarks"),
        help="the directory of baseline.json and repeatability.json",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run one command and return its exit code."""
    args = build_parser().parse_args(argv)
    try:
        report = ScalingReport.from_json(args.report)
        if args.command == "knee":
            print(f"{report.source} on {report.hardware.id}, {report.topology}")
            for criterion in CRITERIA:
                found = report.knee(criterion)
                if found is None:
                    last = report.samples[-1].device_count
                    print(f"{criterion}: no knee up to {last} devices")
                else:
                    stage = found.binding_resource or "no stage recorded backpressure"
                    print(f"{criterion}: {found.evidence}; {stage}")
            return 0
        results = compare_to_baseline(
            report,
            read_baseline(args.benchmarks / "baseline.json"),
            read_repeatability(args.benchmarks / "repeatability.json"),
        )
    except (OSError, ValueError) as error:
        print(f"twinflow-loadtest: {error}", file=sys.stderr)
        return 2
    for result in results:
        print(f"{result.status.upper()} {result.criterion}: {result.detail}")
    return 1 if any(result.status == "fail" for result in results) else 0


if __name__ == "__main__":
    raise SystemExit(main())
