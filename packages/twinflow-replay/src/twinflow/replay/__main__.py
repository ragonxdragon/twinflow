"""`twinflow-replay check|inspect|publish|record`, the section 2.2 command line.

    twinflow-replay check site/replay/bundle
    twinflow-replay inspect site/replay/bundle
    twinflow-replay publish BUNDLE_DIR OUT_DIR
    twinflow-replay record replay.json BUNDLE_DIR

Exit codes: 0 when the operation succeeded, 1 when a bundle failed its check, 2
when the operation could not run (a missing runner or viewer, a bad argument).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from twinflow.replay.bundle import Bundle, ReplayError, check, read_manifest
from twinflow.replay.publish import publish
from twinflow.replay.record import ReplayConfig, installed_runner, record


def _check(args: argparse.Namespace) -> int:
    report = check(args.path, strict=not args.lenient)
    if args.json:
        print(json.dumps(report.model_dump(mode="json") | {"ok": report.ok}, indent=2))
    else:
        for line in report.problems:
            print(f"FAIL {line}")
        for line in report.warnings:
            print(f"WARN {line}")
        verdict = "intact" if report.ok else "not intact"
        print(
            f"{args.path}: {verdict}, {report.envelopes} envelopes, {report.bytes_gz} bytes gzipped"
        )
    return 0 if report.ok else 1


def _inspect(args: argparse.Namespace) -> int:
    manifest = read_manifest(args.path)
    run = manifest.run
    print(f"run {run.run_id}, seed {run.seed}, log hash {run.log_hash}")
    start, end = manifest.sim_time_range
    print(f"tier {manifest.tier}, sim seconds {start} to {end}")
    print(f"counts {manifest.counts.model_dump()}")
    print(f"budget {manifest.budget.bytes_gz} of {manifest.budget.limit_bytes_gz} bytes gzipped")
    for chunk in manifest.chunks:
        print(f"  {chunk.path}  {chunk.envelopes} envelopes  {chunk.bytes} bytes")
    return 0


def _publish(args: argparse.Namespace) -> int:
    publish(Bundle.read(args.bundle), args.out, base_path=args.base_path)
    print(f"{args.out}: published")
    return 0


def _record(args: argparse.Namespace) -> int:
    config = ReplayConfig.model_validate_json(args.config.read_bytes())
    bundle = record(config, installed_runner(args.runner))
    bundle.write(args.out)
    print(f"{args.out}: {bundle.manifest.counts.envelopes} envelopes")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="twinflow-replay", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("check", help="check a bundle against its manifest")
    p.add_argument("path", type=Path)
    p.add_argument("--lenient", action="store_true", help="report unnamed files as warnings")
    p.add_argument("--json", action="store_true")
    p.set_defaults(handler=_check)

    p = sub.add_parser("inspect", help="print what a bundle's manifest states")
    p.add_argument("path", type=Path)
    p.set_defaults(handler=_inspect)

    p = sub.add_parser("publish", help="write a bundle and its viewer as a static site")
    p.add_argument("bundle", type=Path)
    p.add_argument("out", type=Path)
    p.add_argument("--base-path", default="/")
    p.set_defaults(handler=_publish)

    p = sub.add_parser("record", help="record a seeded run through an installed runner")
    p.add_argument("config", type=Path, help="a ReplayConfig as JSON")
    p.add_argument("out", type=Path)
    p.add_argument("--runner", default=None)
    p.set_defaults(handler=_record)

    args = parser.parse_args(argv)
    try:
        return args.handler(args)
    except (ReplayError, FileExistsError) as error:
        print(f"twinflow-replay: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
