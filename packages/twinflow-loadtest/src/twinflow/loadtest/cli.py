"""The command line: record a curve, read its knees, and hold them to a baseline.

    twinflow-loadtest run --devices 500,1000,2000 ... --out report.json
    twinflow-loadtest knee artifacts/loadtest/report.json
    twinflow-loadtest gate artifacts/loadtest/report.json --benchmarks benchmarks
    twinflow-loadtest plot artifacts/loadtest/report.json --out docs/assets/scaling
    twinflow-loadtest baseline artifacts/loadtest/run-*.json --benchmarks benchmarks
    twinflow-loadtest records artifacts/loadtest/report.json --run-id ID --out DIR

`run` drives a broker, and needs the `broker` extra. `baseline` writes the two
files `gate` reads, from ten or more runs of one curve. `records` writes a curve
as the published `repo.loadtest` records.

`gate` exits 1 when a knee is outside the measured band, and 0 when it passes
or only reports. Either command exits 2 on a file it cannot use.
"""

from __future__ import annotations

import argparse
import platform
import sys
from pathlib import Path

from twinflow.loadtest.chart import THEMES, scaling_chart
from twinflow.loadtest.gate import (
    compare_to_baseline,
    read_baseline,
    read_repeatability,
    write_benchmarks,
)
from twinflow.loadtest.harness import Harness, LoadProfile
from twinflow.loadtest.machine import this_machine
from twinflow.loadtest.process import ProcessProbe
from twinflow.loadtest.records import write_records
from twinflow.loadtest.report import CRITERIA, LoadSample, LoadTestError, ScalingReport


def _counts(text: str) -> tuple[int, ...]:
    return tuple(int(part) for part in text.split(","))


def _component(text: str) -> tuple[str, str]:
    name, equals, value = text.partition("=")
    if not (name and equals and value):
        raise argparse.ArgumentTypeError(f"{text!r} is not name=value")
    return name, value


def build_parser() -> argparse.ArgumentParser:
    """The six commands and their arguments."""
    parser = argparse.ArgumentParser(
        prog="twinflow-loadtest", description="Record and read a scaling curve."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="record one curve through a broker")
    run.add_argument("--devices", type=_counts, required=True, help="rising counts: 500,1000,2000")
    run.add_argument("--rate-hz", type=float, required=True, help="messages a second per device")
    run.add_argument("--duration-s", type=float, required=True, help="the length of each count")
    run.add_argument("--payload-bytes", type=int, required=True)
    run.add_argument("--publishers", type=int, default=1, help="processes that send the load")
    run.add_argument(
        "--stop-past-knees",
        action="store_true",
        help="end the curve once each limit is broken",
    )
    run.add_argument("--seed", type=int, default=0)
    run.add_argument("--host", default="localhost")
    run.add_argument("--port", type=int, default=8883)
    run.add_argument("--publisher-certs", type=Path, required=True)
    run.add_argument("--historian-certs", type=Path, required=True)
    run.add_argument("--facility", type=Path, required=True, help="the profile of the historian")
    run.add_argument("--topology", required=True, help="a name for what the load passes through")
    run.add_argument("--hardware-prefix", default="ref", help="the head of the hardware id")
    run.add_argument(
        "--component",
        type=_component,
        action="append",
        default=[],
        help="name=value for the manifest, such as broker=<image digest>",
    )
    run.add_argument(
        "--broker-pid",
        type=int,
        help="the broker's process id on this host, to read its processor time and memory",
    )
    run.add_argument(
        "--broker-process", default="mosquitto", help="the name the process of that id has"
    )
    run.add_argument("--out", type=Path, required=True)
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
    plot = commands.add_parser("plot", help="draw the curve, in a light and a dark file")
    plot.add_argument("report", type=Path)
    plot.add_argument(
        "--out", type=Path, required=True, help="writes OUT-light.svg and OUT-dark.svg"
    )
    baseline = commands.add_parser("baseline", help="write the baseline and its band")
    baseline.add_argument("reports", type=Path, nargs="+", help="ten or more runs of one curve")
    baseline.add_argument("--benchmarks", type=Path, default=Path("benchmarks"))
    records = commands.add_parser("records", help="write the curve as repo.loadtest records")
    records.add_argument("report", type=Path)
    records.add_argument("--run-id", required=True, help="the id the records are keyed by")
    records.add_argument("--benchmarks", type=Path, default=Path("benchmarks"))
    records.add_argument("--out", type=Path, required=True, help="the directory of the two files")
    return parser


def _show(sample: LoadSample) -> None:
    if sample.broker_cpu_pct is None or sample.broker_rss_mb is None:
        broker = "broker process not read"
    else:
        broker = f"broker {sample.broker_cpu_pct:.0f}% CPU and {sample.broker_rss_mb:.1f} MB"
    print(
        f"{sample.device_count} devices: {sample.achieved_eps:.0f} of "
        f"{sample.offered_eps:.0f} events/s, p50 {sample.e2e_latency_ms_p50:.2f} ms, "
        f"p99 {sample.e2e_latency_ms_p99:.2f} ms, {sample.shed_total} shed, {broker}",
        flush=True,
    )


def _run(args: argparse.Namespace) -> None:
    """Record one curve and write it."""
    try:
        from twinflow.kernel import NetworkError
        from twinflow.loadtest.broker import BrokerDriver, MqttSession, historian_ingest
    except ImportError as error:
        raise LoadTestError(
            f"{error}; install twinflow-loadtest[broker] to drive a broker"
        ) from error
    driver = BrokerDriver(
        publisher=MqttSession(args.host, args.port, args.publisher_certs),
        subscriber=MqttSession(args.host, args.port, args.historian_certs),
        ingest=historian_ingest(args.facility),
        payload_bytes=args.payload_bytes,
        publishers=args.publishers,
        usage=(
            None if args.broker_pid is None else ProcessProbe(args.broker_pid, args.broker_process)
        ),
    )
    profile = LoadProfile(args.devices, args.rate_hz, args.duration_s, args.seed)
    manifest = {
        "rate_hz": f"{args.rate_hz:g}",
        "duration_s": f"{args.duration_s:g}",
        "payload_bytes": str(args.payload_bytes),
        "publishers": str(args.publishers),
        "python": platform.python_version(),
        **dict(args.component),
    }
    try:
        report = Harness(profile, this_machine(args.hardware_prefix), driver).run(
            topology=args.topology,
            manifest=manifest,
            on_sample=_show,
            stop_past_knees=args.stop_past_knees,
        )
    except NetworkError as error:
        raise LoadTestError(f"the broker: {error}") from error
    args.out.parent.mkdir(parents=True, exist_ok=True)
    report.to_json(args.out)
    report.to_csv(args.out.with_suffix(".csv"))


def main(argv: list[str] | None = None) -> int:
    """Run one command and return its exit code."""
    args = build_parser().parse_args(argv)
    try:
        if args.command == "run":
            _run(args)
            return 0
        if args.command == "baseline":
            write_benchmarks(
                [ScalingReport.from_json(path) for path in args.reports], args.benchmarks
            )
            return 0
        report = ScalingReport.from_json(args.report)
        if args.command == "records":
            path = args.benchmarks / "baseline.json"
            write_records(
                report,
                args.out,
                run_id=args.run_id,
                baseline=read_baseline(path),
                baseline_ref=path.as_posix(),
            )
            return 0
        if args.command == "plot":
            for theme in THEMES:
                path = args.out.with_name(f"{args.out.name}-{theme}.svg")
                path.write_text(scaling_chart(report, theme=theme), encoding="utf-8", newline="\n")
            return 0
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
