#!/usr/bin/env python3
"""Measure the E1 replay metrics, or refuse and name what is missing.

    uv run python tools/measure_replay.py bundle-size
    uv run python tools/measure_replay.py first-frame --from first-frame.json
    uv run python tools/measure_replay.py query-parity
    uv run python tools/measure_replay.py grounding

The producer of the artifacts `tools/check_measured_claims.py` resolves the
section 5 markers of docs/prd/e1-hosted-replay-demo.md through. Each record
carries the value, the unit, the seed, the run id, the commit the figure was
taken from, and the method, or no record is written.

WHAT EACH SUBCOMMAND MEASURES
----------------------------
bundle-size    `replay_bundle_gz_bytes`. Records the scripted demo's shift with
               `twinflow.replay.record`, checks the written bundle, and reads
               `budget.bytes_gz` from its manifest: the gzipped bytes of every
               chunk, keyframe, findings file, cassette, and the manifest
               itself (`BG-BUNDLE-1`). The figure is a property of the build, so
               it is measured here, from a clean tree at a named commit.

first-frame    `replay_first_frame_seconds`. Reads the observation
               scripts/demo/first_frame.mjs wrote in the `first-frame` job of
               pages.yml, against the deployed Pages build under 4x CPU
               throttling (`BG-LOAD-1`), and records its median. An observation
               taken anywhere but the deployed site is refused, because a local
               server is not the measurement the PRD defines.

query-parity   `replay_query_parity_rate`. Refuses today, naming why: the rate
               is a share of governed metrics the browser evaluates, and no
               metric in the registry has an expression and no Parquet reaches
               the bundle, so the denominator is empty.

grounding      `replay_ungrounded_numeric_sentences`. Builds the site, reads the
               transcript file the bundle publishes, and counts the sentences
               of the answers that hold a numeral with no logged result id. The
               sentences and numerals are the grounding checker's own
               (`twinflow.accuracy.grounding.extract`). A numeral is logged
               when the turn cites it to a result id that one of the turn's
               tool calls returned. The record also counts what the checker's
               four allowances admitted, so a stricter reader can add them.
               Refuses when the bundle holds no agent turn or no cassette.

EXIT CODES
----------
    0  the record is written
    2  a bad argument or an observation that is not a measurement
    3  a precondition is absent, and nothing is written
"""

from __future__ import annotations

import argparse
import importlib
import json
import statistics
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
ARTIFACT_DIR = REPO_ROOT / "artifacts" / "measured"
DEMO_DIRECTORY = REPO_ROOT / "scripts" / "demo"
METRICS_REGISTRY = REPO_ROOT / "profiles" / "starter_dc.metrics.yaml"
TOOL = "tools/measure_replay.py"

#: The Pages origin the replay is deployed to. An observation of any other URL
#: is development, not the measurement.
DEPLOYED_PREFIX = "https://ragonxdragon.github.io/twinflow/replay/"

#: `BG-LOAD-1` names 4x CPU throttling, and its noise floor is the spread over
#: ten loads, so fewer than ten is not the gate's measurement.
THROTTLE = 4
MIN_LOADS = 10


def refuse(message: str) -> None:
    """Stop with exit code 2: what was handed in is not a measurement."""
    print(f"{TOOL}: {message}", file=sys.stderr)
    raise SystemExit(2)


class Unmeasurable(Exception):
    """A precondition of the metric's definition is absent."""

    def __init__(self, metric: str, missing: list[str]) -> None:
        super().__init__(f"{metric}: {'; '.join(missing)}")
        self.metric = metric
        self.missing = missing


def _git(*args: str) -> str:
    done = subprocess.run(  # noqa: S603
        ["git", *args],  # noqa: S607
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.strip()


def clean_commit() -> str:
    """HEAD, refused when the tree differs from it outside artifacts/measured.

    A figure attributed to a commit has to have been taken from that commit's
    code, and an uncommitted edit would make the attribution false.
    """
    dirty = [
        line[3:]
        for line in _git("status", "--porcelain", "--untracked-files=no").splitlines()
        if not line[3:].startswith("artifacts/measured/")
    ]
    if dirty:
        refuse(
            f"the tree differs from HEAD in {', '.join(dirty)}. Commit first, so the figure "
            f"names the code it was taken from"
        )
    return _git("rev-parse", "HEAD")


def _demo() -> Any:
    sys.path.insert(0, str(DEMO_DIRECTORY))
    return importlib.import_module("build_replay")


def write(name: str, record: dict[str, Any]) -> Path:
    ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)
    path = ARTIFACT_DIR / f"{name}.json"
    path.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


def bundle_size() -> dict[str, Any]:
    commit = clean_commit()
    build_replay = _demo()
    from twinflow.replay import check
    from twinflow.replay.bundle import SIDECARS

    with tempfile.TemporaryDirectory() as scratch:
        out = Path(scratch) / "replay"
        manifest = build_replay.build(out)
        report = check(out / "bundle")
        if not report.ok:
            refuse(f"the bundle failed its check: {report.problems}")
        if report.bytes_gz != manifest["budget"]["bytes_gz"]:
            refuse("the manifest's size and the files' size disagree")
        files = {
            path.relative_to(out / "bundle").as_posix(): path.stat().st_size
            for path in sorted((out / "bundle").rglob("*"))
            if path.is_file() and path.name not in SIDECARS
        }

    run = manifest["run"]
    return {
        "metric": "replay_bundle_gz_bytes",
        "value": manifest["budget"]["bytes_gz"],
        "unit": "byte",
        "seed": run["seed"],
        "run_id": run["run_id"],
        "log_hash": run["log_hash"],
        "profile": run["profile"],
        "sim_seconds": manifest["sim_time_range"],
        "commit": commit,
        "tool": TOOL,
        "method": (
            "budget.bytes_gz of the manifest twinflow.replay.record writes for the scripted "
            "demo's shift (scripts/demo/build_replay.py): chunks at their gzip size on disk, "
            "every other file the manifest names and the manifest itself at gzip level 9, "
            "confirmed by twinflow.replay.check reading the written files back (BG-BUNDLE-1)"
        ),
        "limit_bytes_gz": manifest["budget"]["limit_bytes_gz"],
        "counts": manifest["counts"],
        "files_on_disk_bytes": files,
    }


def first_frame(observation: Path) -> dict[str, Any]:
    seen = json.loads(observation.read_text(encoding="utf-8"))
    problems = []
    if not str(seen.get("url", "")).startswith(DEPLOYED_PREFIX):
        problems.append(f"it was taken at {seen.get('url')!r}, not the deployed {DEPLOYED_PREFIX}")
    if seen.get("cpu_throttling_rate") != THROTTLE:
        problems.append(f"it ran at {seen.get('cpu_throttling_rate')}x throttling, not {THROTTLE}x")
    samples = seen.get("samples_seconds") or []
    if len(samples) < MIN_LOADS:
        problems.append(f"it holds {len(samples)} loads, not at least {MIN_LOADS}")
    if not seen.get("commit") or not seen.get("ci_run_url"):
        problems.append("it names no commit and no workflow run")
    if problems:
        refuse(f"{observation} is not the BG-LOAD-1 measurement: " + "; ".join(problems))
    median = statistics.median(samples)
    return {
        "metric": "replay_first_frame_seconds",
        "value": round(median, 2),
        "unit": "second",
        "seed": seen["seed"],
        "run_id": seen["run_id"],
        "log_hash": seen["log_hash"],
        "commit": seen["commit"],
        "ci_run_url": seen["ci_run_url"],
        "tool": TOOL,
        "method": (
            "median over fresh-context loads of the deployed Pages build in Chromium under 4x "
            "CPU throttling, from navigation start to the page's tf-first-frame mark "
            "(scripts/demo/first_frame.mjs in the first-frame job of pages.yml, BG-LOAD-1)"
        ),
        "samples_seconds": samples,
        "spread_seconds": max(samples) - min(samples),
        "browser": seen.get("browser"),
        "url": seen["url"],
        "measured_at": seen.get("measured_at"),
    }


def _built_manifest() -> tuple[dict[str, Any], list[str]]:
    build_replay = _demo()
    with tempfile.TemporaryDirectory() as scratch:
        out = Path(scratch) / "replay"
        manifest = build_replay.build(out)
        names = [p.name for p in (out / "bundle").rglob("*") if p.is_file()]
    return manifest, names


def query_parity() -> dict[str, Any]:
    missing = []
    registry = yaml.safe_load(METRICS_REGISTRY.read_text(encoding="utf-8"))
    evaluable = [m["id"] for m in registry.get("metrics") or [] if m.get("expression")]
    if not evaluable:
        missing.append(
            f"no metric in {METRICS_REGISTRY.relative_to(REPO_ROOT)} declares an expression, so "
            f"no governed metric can be evaluated in Python or in the browser (E26b)"
        )
    _, names = _built_manifest()
    if not any(name.endswith(".parquet") for name in names):
        missing.append("the recorded bundle carries no Parquet aggregates for an engine to read")
    missing.append("no in-browser SQL engine is vendored into the published site (M-REPLAY-QUERY)")
    raise Unmeasurable("replay_query_parity_rate", missing)


def _built_transcript() -> tuple[dict[str, Any], dict[str, Any] | None]:
    """The manifest of a fresh build, and the transcript file as the bundle publishes it."""
    build_replay = _demo()
    with tempfile.TemporaryDirectory() as scratch:
        out = Path(scratch) / "replay"
        manifest = build_replay.build(out)
        entry = manifest.get("transcript")
        published = None
        if entry is not None:
            published = json.loads((out / "bundle" / entry["path"]).read_text(encoding="utf-8"))
    return manifest, published


def count_ungrounded(turns: list[dict[str, Any]]) -> dict[str, Any]:
    """Count the numeric sentences of a published transcript, and those with no logged result.

    Each numeral of an answer is paired with the turn's citation of the same
    text, in the order both are written. The numeral is

        logged      when the citation names at least one result id and every id
                    it names was returned by one of the turn's tool calls
        admitted    when the citation names no result id and names one of the
                    grounding checker's allowances
        ungrounded  otherwise, which includes a numeral with no citation

    A sentence is ungrounded when any numeral in it is. An abstained turn has
    no answer text and adds no sentence. The numerals of its `abstain_detail`,
    which the page does show, are counted apart.
    """
    from twinflow.accuracy.grounding import extract

    totals = {
        "sentences": 0,
        "numeric_sentences": 0,
        "ungrounded_sentences": 0,
        "sentences_resting_on_an_allowance": 0,
        "numerals": 0,
        "numerals_with_logged_result_id": 0,
        "numerals_admitted_by_allowance": 0,
        "numerals_ungrounded": 0,
        "citations_with_no_numeral": 0,
        "abstain_detail_numerals": 0,
    }
    per_turn = []
    ungrounded_texts = []
    for turn in turns:
        logged = {call["result_id"] for call in turn.get("tool_calls") or [] if call["result_id"]}
        citations = list(turn.get("numbers") or [])
        extraction = extract(turn.get("text") or "")
        states: dict[int, set[str]] = {}
        counts = {"logged": 0, "admitted": 0, "ungrounded": 0}
        at = 0
        cited_numerals = 0
        for numeral in extraction.numerals:
            found = next(
                (i for i in range(at, len(citations)) if citations[i]["text"] == numeral.text),
                None,
            )
            state = "ungrounded"
            if found is not None:
                at = found + 1
                cited_numerals += 1
                cited = citations[found]
                ids = cited.get("result_ids") or []
                if ids and set(ids) <= logged:
                    state = "logged"
                elif not ids and cited.get("allowance"):
                    state = "admitted"
            if state == "ungrounded":
                ungrounded_texts.append({"turn": turn["id"], "text": numeral.text})
            counts[state] += 1
            states.setdefault(numeral.sentence, set()).add(state)
        detail = extract(turn.get("abstain_detail") or "")
        row = {
            "id": turn["id"],
            "status": turn["status"],
            "sentences": len(extraction.sentences),
            "numeric_sentences": len(states),
            "ungrounded_sentences": sum("ungrounded" in found for found in states.values()),
            "sentences_resting_on_an_allowance": sum(
                "admitted" in found and "ungrounded" not in found for found in states.values()
            ),
            "numerals": len(extraction.numerals),
            "numerals_with_logged_result_id": counts["logged"],
            "numerals_admitted_by_allowance": counts["admitted"],
            "numerals_ungrounded": counts["ungrounded"],
            "citations_with_no_numeral": len(citations) - cited_numerals,
            "abstain_detail_numerals": len(detail.numerals),
        }
        for name in totals:
            totals[name] += row[name]
        per_turn.append(row)
    return {
        **totals,
        "turns": len(turns),
        "answered_turns": sum(turn["status"] == "answered" for turn in turns),
        "abstained_turns": sum(turn["status"] == "abstained" for turn in turns),
        "ungrounded_numerals": ungrounded_texts,
        "per_turn": per_turn,
    }


def grounding() -> dict[str, Any]:
    commit = clean_commit()
    manifest, published = _built_transcript()
    missing = []
    if manifest["counts"]["agent_turns"] == 0 or published is None:
        missing.append("the recorded bundle holds no agent turn, so there is no transcript")
    if "cassette" not in manifest:
        missing.append("the bundle carries no response cassette (dashboard-replay.md 5.10.1)")
    if missing or published is None:
        raise Unmeasurable("replay_ungrounded_numeric_sentences", missing)

    counted = count_ungrounded(published["turns"])
    run = manifest["run"]
    return {
        "metric": "replay_ungrounded_numeric_sentences",
        "value": counted.pop("ungrounded_sentences"),
        "unit": "sentence",
        "seed": run["seed"],
        "run_id": run["run_id"],
        "log_hash": run["log_hash"],
        "profile": run["profile"],
        "commit": commit,
        "tool": TOOL,
        "method": (
            "sentences of the answer texts in the transcript file the built bundle publishes "
            "(scripts/demo/build_replay.py) that hold a numeral with no logged result id. The "
            "sentences and numerals are those twinflow.accuracy.grounding.extract finds, so an "
            "id such as plt-0012 is a name and not a numeral. A numeral is logged when the "
            "turn's citation of it names a result id that one of the turn's tool calls "
            "returned. A numeral the checker admitted through an allowance is not counted in "
            "the value and is counted in numerals_admitted_by_allowance"
        ),
        "models": sorted({turn["model"] for turn in published["turns"]}),
        "cassette_sha256": manifest["cassette"]["sha256"],
        "transcript_sha256": manifest["transcript"]["sha256"],
        **counted,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("bundle-size")
    frame = sub.add_parser("first-frame")
    frame.add_argument("--from", dest="observation", type=Path, required=True)
    sub.add_parser("query-parity")
    sub.add_parser("grounding")
    args = parser.parse_args(argv)

    try:
        if args.command == "bundle-size":
            record = bundle_size()
        elif args.command == "first-frame":
            record = first_frame(args.observation)
        elif args.command == "query-parity":
            record = query_parity()
        else:
            record = grounding()
    except Unmeasurable as refusal:
        print(f"CANNOT MEASURE {refusal.metric}:", file=sys.stderr)
        for index, item in enumerate(refusal.missing, start=1):
            print(f"  {index}. {item}", file=sys.stderr)
        print("No value is written and the marker stays TBD.", file=sys.stderr)
        return 3

    path = write(record["metric"], record)
    print(f"{record['metric']} = {record['value']} {record['unit']}")
    print(f"seed {record['seed']}, run id {record['run_id']}, commit {record['commit']}")
    print(f"wrote {path.relative_to(REPO_ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
