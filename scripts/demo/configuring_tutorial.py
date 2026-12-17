#!/usr/bin/env python3
"""The tutorial behind gate VAL-GATE-CONFTUT-001, run from the page itself.

    just configuring
    uv run python scripts/demo/configuring_tutorial.py --runs 5 --json tutorial.json

WHAT THIS RUNS
--------------
docs/CONFIGURING.md, and nothing typed a second time here. Three things are
read out of the page, in the order the page gives them:

    1. Every line of every `sh` block, which is a command the reader runs.
    2. Every line of a `text` block, which is a line the page says the command
       above it prints. A command that does not print it has made the page wrong.
    3. Every row of the table whose header starts Key, Template value, Worked
       example. That row is one edit the reader makes. The template value is
       checked against the fresh file before the worked example replaces it,
       so the table cannot keep describing a template that has moved.

The gate is falsified by "a tutorial step whose output does not load, a demo
that fails against the configuration the tutorial produced, or a demo run over
the 600-second budget". So a run ends by loading the file strictly, the page
must run the demo on the file after its last edit, and the whole walk is held
to the demo's budget, which is the stricter reading because the demo is one
step of it.

WHERE THE FILE GOES
-------------------
The page writes `facility.yaml` at the root of the repository, which is where
its reader stands. A scripted run must not leave a file there, so that one
name is replaced in each command by a path in a temporary directory and put
back in the output before it is compared. Nothing else in a command is touched.

WHY THE CLOCK IS A WALL CLOCK
-----------------------------
The quantity under measurement is how long a person waits. `time.perf_counter`
is read in `run_once` and nowhere else.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import statistics
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from twinflow.config import ConfigError, load_facility, parse

REPO_ROOT = Path(__file__).resolve().parents[2]

TUTORIAL = REPO_ROOT / "docs" / "CONFIGURING.md"

#: The file name the page uses, and the one token a scripted run relocates.
FILE_NAME = "facility.yaml"

#: The script the page runs last. A tutorial that never reaches it has not
#: shown its reader a running twin, and the gate is about nothing else.
DEMO_SCRIPT = "scripts/demo/ten_minute_demo.py"

#: The demo budget of section 7.5 of docs/design/roadmap.md, in seconds.
BUDGET_S = 600.0

#: The first three header cells of the table of edits.
EDIT_HEADER = ("Key", "Template value", "Worked example")

#: Runs one command and returns its exit code and everything it printed.
Execute = Callable[[tuple[str, ...]], tuple[int, str]]


class TutorialFailed(RuntimeError):
    """The page and the software disagree, so the run measured nothing."""


@dataclass(frozen=True)
class Command:
    """One line of an `sh` block, and the lines the page prints under it."""

    argv: tuple[str, ...]
    expects: tuple[str, ...]
    line: int

    @property
    def runs_the_demo(self) -> bool:
        return DEMO_SCRIPT in self.argv


@dataclass(frozen=True)
class Edit:
    """One row of the table: a key, what the template holds, and what replaces it."""

    key: str
    template_value: str
    value: str
    line: int


# ----------------------------------------------------------- reading the page


def _cells(row: str) -> list[str]:
    return [cell.strip() for cell in row.strip().strip("|").split("|")]


def _bare(cell: str) -> str:
    return cell.strip().strip("`")


def read_tutorial(text: str) -> tuple[Command | Edit, ...]:
    """The commands and edits of a tutorial page, in document order."""
    steps: list[Command | Edit] = []
    expects: dict[int, list[str]] = {}
    fence: str | None = None
    in_edits = False
    last_command: int | None = None

    for number, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if line.startswith("```"):
            fence = None if fence is not None else line[3:].strip()
            continue
        if fence == "sh" and line:
            steps.append(Command(argv=tuple(shlex.split(line)), expects=(), line=number))
            last_command = len(steps) - 1
        elif fence == "text" and line:
            if last_command is None:
                raise TutorialFailed(f"line {number}: output is printed before any command")
            expects.setdefault(last_command, []).append(line)
        elif fence is None and line.startswith("|"):
            cells = _cells(line)
            if tuple(cells[:3]) == EDIT_HEADER:
                in_edits = True
            elif in_edits and not set(cells[0]) <= set("-: "):
                steps.append(
                    Edit(
                        key=_bare(cells[0]),
                        template_value=_bare(cells[1]),
                        value=_bare(cells[2]),
                        line=number,
                    )
                )
                last_command = None
        elif fence is None:
            in_edits = False

    return tuple(
        Command(argv=step.argv, expects=tuple(expects.get(index, ())), line=step.line)
        if isinstance(step, Command)
        else step
        for index, step in enumerate(steps)
    )


def check_shape(steps: tuple[Command | Edit, ...]) -> None:
    """Refuse a page that never runs the demo on the file its reader made."""
    edits = [index for index, step in enumerate(steps) if isinstance(step, Edit)]
    demos = [
        index
        for index, step in enumerate(steps)
        if isinstance(step, Command) and step.runs_the_demo and FILE_NAME in step.argv
    ]
    if not edits:
        raise TutorialFailed("the page has no table of edits, so its reader measures nothing")
    if not demos or demos[-1] < edits[-1]:
        raise TutorialFailed(
            f"the page never runs {DEMO_SCRIPT} on {FILE_NAME} after its last edit, so it "
            "never shows the configuration it produced running"
        )


# ---------------------------------------------------------- making one edit


def _locate(document: Any, key: str, line: int) -> tuple[Any, str]:
    """The mapping that holds a dotted key, and the last name of that key.

    `layout.stations[putaway-01].capacity` reads as: the entry of
    layout.stations whose id is putaway-01, then its capacity.
    """
    *parents, leaf = key.split(".")
    node = document
    try:
        for part in parents:
            name, _, selector = part.partition("[")
            node = node[name]
            if selector:
                wanted = selector.rstrip("]")
                node = next(entry for entry in node if entry["id"] == wanted)
        node[leaf]
    except (KeyError, TypeError, StopIteration):
        raise TutorialFailed(f"line {line}: the file has no key {key}") from None
    return node, leaf


def apply_edit(path: Path, edit: Edit) -> None:
    """Replace one value in the file, on the line its key is written on."""
    text = path.read_text(encoding="utf-8")
    document, diagnostics = parse(text, path.as_posix())
    if document is None:
        raise TutorialFailed(f"{path.name} no longer parses: {diagnostics[0].message}")
    node, leaf = _locate(document, edit.key, edit.line)
    if str(node[leaf]) != edit.template_value:
        raise TutorialFailed(
            f"line {edit.line}: the page gives the template value of {edit.key} as "
            f"{edit.template_value!r} and the fresh file holds {str(node[leaf])!r}"
        )
    row, _column = node.lc.key(leaf)
    lines = text.split("\n")
    head, marker, _old = lines[row].partition(f"{leaf}:")
    lines[row] = f"{head}{marker} {edit.value}"
    path.write_text("\n".join(lines), encoding="utf-8", newline="\n")


# ------------------------------------------------------------- running it


def clean_environment() -> dict[str, str]:
    """This process's environment, without what would select another interpreter."""
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in {"VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT", "PYTHONPATH"}
    }
    env["UV_NO_PROGRESS"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def in_a_shell(argv: tuple[str, ...]) -> tuple[int, str]:
    """Run one command of the page as its reader does, from the repository root."""
    result = subprocess.run(  # noqa: S603 - argv is a line of docs/CONFIGURING.md
        argv,
        cwd=REPO_ROOT,
        env=clean_environment(),
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return result.returncode, result.stdout + result.stderr


def run_once(
    workdir: Path, steps: tuple[Command | Edit, ...], execute: Execute = in_a_shell
) -> dict[str, float]:
    """Walk the page once over a fresh file under `workdir`; seconds waited."""
    check_shape(steps)
    target = workdir / FILE_NAME
    seconds = {"demo": 0.0, "total": 0.0}

    for step in steps:
        if isinstance(step, Edit):
            apply_edit(target, step)
            continue
        argv = tuple(str(target) if part == FILE_NAME else part for part in step.argv)
        written = " ".join(step.argv)
        started = time.perf_counter()
        code, output = execute(argv)
        elapsed = time.perf_counter() - started
        seconds["total"] += elapsed
        if step.runs_the_demo:
            seconds["demo"] += elapsed
        shown = output.replace(target.as_posix(), FILE_NAME).replace(str(target), FILE_NAME)
        if code != 0:
            raise TutorialFailed(f"line {step.line}: `{written}` exited {code}\n{shown[-2000:]}")
        for expected in step.expects:
            if expected not in shown:
                raise TutorialFailed(
                    f"line {step.line}: the page prints {expected!r} under `{written}`, "
                    f"and the command printed\n{shown[-2000:]}"
                )

    try:
        load_facility(target, strict=True)
    except ConfigError as error:
        raise TutorialFailed(
            f"the file the page produced does not load\n{error.rendered}"
        ) from error
    return seconds


def verdict(totals: list[float], budget: float = BUDGET_S) -> tuple[bool, str]:
    """Whether every run cleared the budget, and the line that says so."""
    worst = max(totals)
    spread = (
        f"stdev {statistics.stdev(totals):.2f} s"
        if len(totals) > 1
        else "stdev not measured: one run has no run-to-run deviation"
    )
    line = (
        f"runs {len(totals)}, mean {statistics.fmean(totals):.2f} s, "
        f"worst {worst:.2f} s, {spread}, budget {budget:.0f} s"
    )
    return worst < budget, line


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--runs",
        type=int,
        default=1,
        help="walks to time. Five on the reference runner is what the gate asks for",
    )
    parser.add_argument("--json", type=Path, help="write the seconds of each run here")
    args = parser.parse_args(argv)

    steps = read_tutorial(TUTORIAL.read_text(encoding="utf-8"))
    records: list[dict[str, float]] = []
    for index in range(args.runs):
        with tempfile.TemporaryDirectory(prefix="twinflow-configuring-") as tmp:
            try:
                seconds = run_once(Path(tmp), steps)
            except TutorialFailed as failure:
                print(f"[configuring] FAIL run {index + 1}: {failure}")
                return 1
        records.append(seconds)
        print(
            f"[configuring] run {index + 1}: demo {seconds['demo']:.2f} s, "
            f"whole page {seconds['total']:.2f} s"
        )

    passed, line = verdict([record["total"] for record in records])
    print(f"[configuring] whole page: {line}")
    print(f"[configuring] demo step:  {verdict([record['demo'] for record in records])[1]}")
    if args.json:
        args.json.write_text(json.dumps(records, indent=2) + "\n", encoding="utf-8")
    print("[configuring] PASS" if passed else "[configuring] FAIL: over budget")
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
