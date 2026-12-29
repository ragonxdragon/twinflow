"""Load every recorded run under a root into the event table.

    python -m twinflow.storage.export --historian-root PATH --table PATH_OR_URI

Each run directory is read back and verified first, so a run that fails its own
hash never reaches the table. A run that is in the table already is left alone,
which makes the command safe to run again after a stop. Credentials for an
object store come from the environment delta-rs reads, and never from a flag.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from twinflow.storage.adapters import ArchiveError, append_run, discover_runs

EXIT_REFUSED = 2


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="twinflow.storage.export", description="Load recorded runs into the event table."
    )
    parser.add_argument("--historian-root", required=True, help="the directory of run directories")
    parser.add_argument("--table", required=True, help="a path, or an object store URI")
    args = parser.parse_args(argv)
    root = Path(args.historian_root)
    if not root.is_dir():
        sys.stderr.write(f"{root} is not a directory\n")
        return EXIT_REFUSED
    try:
        for run_id, historian in discover_runs(root).items():
            written = append_run(args.table, historian)
            state = f"{len(historian)} events written" if written else "already in the table"
            sys.stdout.write(f"{run_id}: {state}\n")
    except ArchiveError as refused:
        sys.stderr.write(f"{refused}\n")
        return EXIT_REFUSED
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
