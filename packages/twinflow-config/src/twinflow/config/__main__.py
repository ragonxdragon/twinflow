"""The process entry point for the facility file an author is writing.

    python -m twinflow.config facility init [--template micro] [--out facility.yaml]
    python -m twinflow.config validate facility.yaml [--strict]
    python -m twinflow.config facility doctor facility.yaml [--template micro]

`facility init` writes a template as the file to start from and leaves an
existing file alone. `validate` runs the loader and prints every diagnostic
with its line, column, and suggestion. `facility doctor` reads a file that
loads against the template it started from: which measured values are still
the template's, where the file has left the line the twin runs, and what it
describes that no run carries. docs/CONFIGURING.md walks all three in order.

Exit 0 means the file loads, whatever the doctor went on to report, because a
value still at its default is the author's decision and not a failure. Exit 1
means the file does not load, with the diagnostics on stderr. Exit 2 is a
request that cannot be carried out: a file that is not there, or an `init`
aimed at a file that is.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from twinflow.config._impl.doctor import DEFAULT_TEMPLATE, TEMPLATES, doctor, init_facility
from twinflow.config._impl.loader import ConfigError, load_facility

EXIT_OK = 0
EXIT_DOES_NOT_LOAD = 1
EXIT_REFUSED = 2


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m twinflow.config",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    commands = parser.add_subparsers(dest="command", required=True)

    validate = commands.add_parser("validate", help="load a facility file and print what it finds")
    validate.add_argument("path", type=Path)
    validate.add_argument(
        "--strict", action="store_true", help="treat a warning as a reason not to load"
    )

    facility = commands.add_parser("facility", help="start a facility file, or read one")
    actions = facility.add_subparsers(dest="action", required=True)

    init = actions.add_parser("init", help="write a template as the file to start from")
    init.add_argument("--template", choices=sorted(TEMPLATES), default=DEFAULT_TEMPLATE)
    init.add_argument("--out", type=Path, default=Path("facility.yaml"))

    read = actions.add_parser("doctor", help="report what is still the template's")
    read.add_argument("path", type=Path)
    read.add_argument("--template", choices=sorted(TEMPLATES), default=DEFAULT_TEMPLATE)
    return parser


def _validate(path: Path, *, strict: bool) -> int:
    _document, diagnostics = load_facility(path, strict=strict)
    lines = path.read_text(encoding="utf-8").splitlines()
    for diagnostic in diagnostics:
        print(diagnostic.render(lines))
        print()
    print(f"{path.as_posix()} loads, with {len(diagnostics)} warning(s)")
    return EXIT_OK


def _init(target: Path, *, template: str) -> int:
    try:
        init_facility(target, template=template)
    except FileExistsError:
        print(
            f"{target.as_posix()} is already there and was left as it is. "
            "Name another file with --out, or move this one first.",
            file=sys.stderr,
        )
        return EXIT_REFUSED
    print(f"wrote {target.as_posix()} from the {template} template")
    return EXIT_OK


def _doctor(path: Path, *, template: str) -> int:
    report = doctor(path, template=template)
    print(report.render(path.read_text(encoding="utf-8").splitlines()))
    return EXIT_OK


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "validate":
            return _validate(args.path, strict=args.strict)
        if args.action == "init":
            return _init(args.out, template=args.template)
        return _doctor(args.path, template=args.template)
    except ConfigError as error:
        print(error.rendered, file=sys.stderr)
        return EXIT_DOES_NOT_LOAD
    except FileNotFoundError as error:
        print(f"no such file: {Path(error.filename).as_posix()}", file=sys.stderr)
        return EXIT_REFUSED


if __name__ == "__main__":
    sys.exit(main())
