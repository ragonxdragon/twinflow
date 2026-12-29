"""`twinflow-evals`: generate the suite, and run it against an answerer.

    twinflow-evals generate [--check]
    twinflow-evals manifest
    twinflow-evals run --answerer MODULE:FACTORY [--transport live|record] [--cassette PATH]
    twinflow-evals run --cassette PATH            (replay)
    twinflow-evals ask --variant VARIANT [--seed SEED] [--model local|hosted] QUESTION
    twinflow-evals mcp [--variant VARIANT] [--seed SEED] [--no-simulate]
                       [--http PORT --token-file PATH]
    twinflow-evals notes [--latest PATH]

`ask` asks the agent one question about one run of the suite's line: the
arrival-rate variant and the seed name the run, exactly as a case's `run`
names it. It prints the agent's `Answer` as JSON on stdout. An answer exits 0,
an abstention exits 5, and a model that cannot be reached exits 4.

`mcp` serves the same run's tools over the Model Context Protocol on stdio,
with every producer `ask` has, to a client that brings its own model. It
records the run, then answers one JSON-RPC message per line until stdin ends.
With `--http` it listens on that loopback port in place of stdio, and a client
sends the bearer token `--token-file` holds.
The variant and the seed default to the first of each the suite spec names.

`notes` prints the eval paragraph of a tag's release notes from the published
run, which is how gate VAL-GATE-AGT-001 gets its figures into every release.

`run` with no answerer and no cassette exits 2 and writes nothing. The four
metrics are measurements of an answerer, so a run with none has nothing to
measure, and a file of numbers produced without one would be a fabrication.
"""

from __future__ import annotations

import argparse
import importlib
import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import jsonschema

from twinflow.accuracy import AbstentionPolicy
from twinflow.evals.answer import (
    Answerer,
    Cassette,
    CassetteAnswerer,
    RecordingAnswerer,
    TransportMode,
)
from twinflow.evals.cases import Suite
from twinflow.evals.gate import release_notes
from twinflow.evals.generate import SuiteSpec, generate_suite
from twinflow.evals.metrics import compute_metrics, split
from twinflow.evals.runner import run_cases, select, to_record

SPEC = Path("configs/evals/core.yaml")
CASES = Path("configs/evals/core.cases.json")
RECORD_SCHEMA = Path("schemas/agent/eval_result/v1.json")
LATEST = Path("docs/eval/latest.json")
RECORDS = Path("docs/eval/records.jsonl")
POLICY = Path("configs/abstention_policy.json")

#: Read when --answerer is not passed, so a CI job can name one without a flag.
ANSWERER_ENV = "TWINFLOW_EVAL_ANSWERER"

EXIT_NO_RUN = 1
EXIT_NO_ANSWERER = 2
EXIT_MODEL_UNAVAILABLE = 4
EXIT_ABSTAINED = 5

NO_ANSWERER = (
    "no answerer configured. The eval metrics measure an answerer, so there is nothing "
    "to run. Pass --answerer MODULE:FACTORY (or set {env}) for a live or record run, or "
    "--cassette PATH for a replay. Nothing was written, and every eval metric stays "
    "unmeasured."
)


class ConfigurationError(Exception):
    pass


def load_answerer(target: str) -> Answerer:
    """`module:factory`, where calling the factory returns an answerer."""
    module_name, _, attribute = target.partition(":")
    if not module_name or not attribute:
        raise ConfigurationError(f"an answerer is named MODULE:FACTORY, got {target!r}")
    factory = getattr(importlib.import_module(module_name), attribute)
    answerer = factory()
    if not isinstance(answerer, Answerer):
        raise ConfigurationError(f"{target} returned {type(answerer).__name__}, not an Answerer")
    return answerer


def _today() -> str:
    """The calendar date of a real run or recording, a label outside sim state."""
    return datetime.now(UTC).date().isoformat()  # nondeterminism-ok: provenance date label


def _commit(root: Path) -> str | None:
    try:
        out = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=root,
            capture_output=True,
            text=True,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    return out.stdout.strip() or None


def _cmd_generate(args: argparse.Namespace) -> int:
    root = Path(args.root)
    spec = SuiteSpec.load(root / args.spec)
    rendered = generate_suite(spec, root).dumps()
    target = root / args.out
    if args.check:
        if not target.is_file() or target.read_text(encoding="utf-8") != rendered:
            print(
                f"{target} differs from a fresh generation. Run: twinflow-evals generate",
                file=sys.stderr,
            )
            return 1
        print(f"{target} matches a fresh generation")
        return 0
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(rendered, encoding="utf-8")
    print(f"wrote {target}")
    return 0


def _cmd_manifest(args: argparse.Namespace) -> int:
    suite = Suite.load(Path(args.root) / args.cases)
    print(json.dumps(suite.manifest.model_dump(mode="json"), indent=2, sort_keys=True))
    return 0


def _resolve(args: argparse.Namespace) -> tuple[Answerer, TransportMode, Cassette | None]:
    target = args.answerer or os.environ.get(ANSWERER_ENV) or None
    mode = TransportMode(args.transport) if args.transport else None
    if mode is None:
        mode = TransportMode.LIVE if target else TransportMode.REPLAY
    if mode is TransportMode.REPLAY:
        if not args.cassette:
            raise LookupError(NO_ANSWERER.format(env=ANSWERER_ENV))
        cassette = Cassette.load(Path(args.cassette))
        return CassetteAnswerer(cassette), mode, cassette
    if not target:
        raise LookupError(NO_ANSWERER.format(env=ANSWERER_ENV))
    inner = load_answerer(target)
    if mode is TransportMode.RECORD:
        if not args.cassette:
            raise ConfigurationError("a record run names the cassette to write with --cassette")
        cassette = Cassette(
            recorded_on=_today(),
            model_id=args.model_id,
            suite_version="",
        )
        return RecordingAnswerer(inner, cassette), mode, cassette
    return inner, mode, None


def _journal(
    recorder: RecordingAnswerer,
    path: Path,
    *,
    resume: bool,
    suite_version: str,
    commit: str | None,
) -> None:
    """Start the cassette file a record run appends to, or pick one up.

    The file holds the header from the first answer on, and each answer is
    appended as it arrives. With `resume`, a file a stopped run left is read
    first and its answers are kept, provided it names the same model, suite
    version, and commit. A recording from other code is refused, because the
    finished cassette would hold answers from two answerers under one label.
    """
    cassette = recorder.cassette
    cassette.suite_version = suite_version
    cassette.commit = commit
    if resume and path.is_file():
        held = Cassette.load(path, partial=True)
        differs = [
            name
            for name in ("model_id", "suite_version", "commit")
            if getattr(held, name) != getattr(cassette, name)
        ]
        if differs:
            raise ConfigurationError(
                f"{path} was recorded with another {', '.join(differs)}, so a resumed run "
                f"would mix answers. Record without --resume to start over"
            )
        cassette.recorded_on = held.recorded_on
        cassette.answers.update(held.answers)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(cassette.dumps(), encoding="utf-8", newline="\n")
    recorder.journal = path


def _cmd_run(args: argparse.Namespace) -> int:
    root = Path(args.root)
    try:
        answerer, mode, cassette = _resolve(args)
    except LookupError as error:
        print(f"twinflow-evals: {error}", file=sys.stderr)
        return EXIT_NO_ANSWERER
    except ConfigurationError as error:
        print(f"twinflow-evals: {error}", file=sys.stderr)
        return EXIT_NO_ANSWERER

    spec = SuiteSpec.load(root / args.spec)
    suite = Suite.load(root / args.cases)
    seed = args.seed if args.seed is not None else spec.run_seed
    size = args.size if args.size is not None else spec.fast_subset_size
    cases = select(suite, fast=args.fast, size=size, seed=seed)
    commit = args.commit or _commit(root)
    if isinstance(answerer, RecordingAnswerer):
        try:
            _journal(
                answerer,
                Path(args.cassette),
                resume=args.resume,
                suite_version=suite.manifest.suite_version,
                commit=commit,
            )
        except (ConfigurationError, ValueError) as error:
            print(f"twinflow-evals: {error}", file=sys.stderr)
            return EXIT_NO_ANSWERER
    scored = run_cases(cases, answerer)

    records = [
        to_record(s, suite_version=suite.manifest.suite_version, transport_mode=mode, run_seed=seed)
        for s in scored
    ]
    schema = json.loads((root / RECORD_SCHEMA).read_text(encoding="utf-8"))
    for record in records:
        jsonschema.validate(record, schema)

    policy = AbstentionPolicy.calibrate(
        split(records, "calibration"),
        target=spec.target_conditional_accuracy,
    )
    model_ids = sorted({str(r["model_id"]) for r in records if r["model_id"] is not None})
    metrics = compute_metrics(records, policy)
    document: dict[str, Any] = {
        "event": "eval.run.completed",
        "event_version": "v1",
        "suite": suite.manifest.suite,
        "suite_version": suite.manifest.suite_version,
        "n_cases": len(records),
        "accuracy": metrics["agent_eval_accuracy"]["value"],
        "abstention_rate": metrics["calibrated_abstention_rate"]["value"],
        "grounding_pass_rate": metrics["grounding_pass_rate"]["value"],
        "cost_usd": metrics["cost_usd"],
        "p50_sim_latency_us": metrics["p50_sim_latency_us"],
        "transport_mode": mode.value,
        "cassette_recorded_on": cassette.recorded_on if cassette else None,
        "commit": commit,
        "seed": seed,
        "selection": "fast" if args.fast else "full",
        "model_ids": model_ids,
        "run_date": _today(),
        "metrics": metrics,
        "awaiting": [a.model_dump(mode="json") for a in suite.manifest.awaiting],
        "policy": policy.to_document(
            suite_version=suite.manifest.suite_version, commit=commit or "unknown"
        ),
    }

    out = root / args.out
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    records_out = root / args.records_out
    records_out.write_text(
        "".join(json.dumps(r, sort_keys=True) + "\n" for r in records), encoding="utf-8"
    )
    if args.policy_out:
        policy_out = root / args.policy_out
        policy_out.write_text(
            json.dumps(document["policy"], indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
    if cassette is not None and mode is TransportMode.RECORD:
        Path(args.cassette).write_text(cassette.dumps(), encoding="utf-8", newline="\n")
    print(f"wrote {out} ({len(records)} cases, transport {mode.value})")
    if isinstance(answerer, RecordingAnswerer) and answerer.reused:
        print(f"asked {answerer.asked} and kept {answerer.reused} from the earlier recording")
    return 0


def _cmd_ask(args: argparse.Namespace) -> int:
    # Imported here so `generate`, `manifest`, and `run` load no agent.
    from twinflow.evals.agent_answerer import ask_recorded_run

    root = Path(args.root)
    seed = args.seed if args.seed is not None else SuiteSpec.load(root / args.spec).seeds[0]
    status, text = ask_recorded_run(
        root,
        variant=args.variant,
        seed=seed,
        question=args.question,
        model=args.model,
        model_name=args.model_name,
        ollama_url=args.ollama_url,
        artifacts_dir=args.artifacts,
    )
    (sys.stdout if status in (0, EXIT_ABSTAINED) else sys.stderr).write(text + "\n")
    return status


def _cmd_notes(args: argparse.Namespace) -> int:
    latest = Path(args.root) / args.latest
    if not latest.is_file():
        print(f"twinflow-evals: no run document at {latest}", file=sys.stderr)
        return EXIT_NO_RUN
    sys.stdout.write(release_notes(json.loads(latest.read_text(encoding="utf-8"))))
    return 0


def _cmd_mcp(args: argparse.Namespace) -> int:
    # Imported here so `generate`, `manifest`, and `run` load no agent.
    from twinflow.evals.mcp_run import serve_recorded_run

    return serve_recorded_run(
        args.root,
        spec_path=args.spec,
        variant=args.variant,
        seed=args.seed,
        artifacts_dir=args.artifacts,
        policy_args=args,
        http_port=args.http,
        token_file=args.token_file,
        allowed_hosts=args.allow_host,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="twinflow-evals", description=__doc__.split("\n\n")[0])
    parser.add_argument("--root", default=".", help="the repository root (default: .)")
    commands = parser.add_subparsers(dest="command", required=True)

    gen = commands.add_parser("generate", help="regenerate the case file from the suite spec")
    gen.add_argument("--spec", default=str(SPEC))
    gen.add_argument("--out", default=str(CASES))
    gen.add_argument("--check", action="store_true", help="fail when the committed file differs")
    gen.set_defaults(func=_cmd_generate)

    man = commands.add_parser("manifest", help="print what the suite holds and what it awaits")
    man.add_argument("--cases", default=str(CASES))
    man.set_defaults(func=_cmd_manifest)

    run = commands.add_parser("run", help="run the suite against an answerer")
    run.add_argument("--spec", default=str(SPEC))
    run.add_argument("--cases", default=str(CASES))
    run.add_argument(
        "--answerer", help=f"MODULE:FACTORY returning an Answerer; or set {ANSWERER_ENV}"
    )
    run.add_argument("--transport", choices=[m.value for m in TransportMode])
    run.add_argument("--cassette", help="the cassette to replay, or to write in record mode")
    run.add_argument("--model-id", help="the model id a record run labels its cassette with")
    run.add_argument(
        "--resume",
        action="store_true",
        help="in record mode, keep the answers the named cassette already holds",
    )
    run.add_argument("--fast", action="store_true", help="the stratified fast subset only")
    run.add_argument("--size", type=int, help="fast subset size (default: the spec's)")
    run.add_argument("--seed", type=int, help="run seed (default: the spec's)")
    run.add_argument("--commit", help="the commit to label the run with (default: git HEAD)")
    run.add_argument("--out", default=str(LATEST))
    run.add_argument("--records-out", default=str(RECORDS))
    run.add_argument(
        "--policy-out",
        default=str(POLICY),
        help="where the fitted abstention policy is written; empty to skip",
    )
    run.set_defaults(func=_cmd_run)

    ask = commands.add_parser("ask", help="ask the agent one question about one recorded run")
    ask.add_argument("question")
    ask.add_argument("--spec", default=str(SPEC))
    ask.add_argument("--variant", required=True, help="the arrival-rate variant of the suite spec")
    ask.add_argument("--seed", type=int, help="the run's seed (default: the spec's first)")
    ask.add_argument("--model", default="local", choices=["local", "hosted"])
    ask.add_argument("--model-name", help="llama3.1 for local by default")
    ask.add_argument("--ollama-url", help="http://localhost:11434 by default")
    ask.add_argument("--artifacts", help="where reports are written (default: a temp dir)")
    ask.set_defaults(func=_cmd_ask)

    notes = commands.add_parser("notes", help="print the eval paragraph of the release notes")
    notes.add_argument("--latest", default=str(LATEST), help="the run document to read")
    notes.set_defaults(func=_cmd_notes)

    served = commands.add_parser("mcp", help="serve one recorded run's tools over MCP")
    served.add_argument("--spec", default=str(SPEC))
    served.add_argument("--variant", help="the arrival-rate variant (default: the spec's first)")
    served.add_argument("--seed", type=int, help="the run's seed (default: the spec's first)")
    served.add_argument("--artifacts", help="where reports are written (default: a temp dir)")
    # The flags `policy_from` of the agent's MCP module reads, declared here
    # and not imported, so building the parser for another command loads no
    # agent. A test holds the two declarations to one meaning.
    served.add_argument("--tier", default="L1", choices=["L1", "L2", "L3"])
    served.add_argument("--no-simulate", action="store_true", help="withhold run_whatif")
    served.add_argument("--allow-write", action="store_true", help="needs --tier L3")
    served.add_argument("--sim-budget", action="append", default=[], metavar="KEY=CALLS")
    served.add_argument("--max-tool-calls", type=int, default=400)
    served.add_argument("--http", type=int, metavar="PORT", help="listen on this loopback port")
    served.add_argument("--token-file", help="the bearer token a client sends; --http needs it")
    served.add_argument("--allow-host", action="append", default=[], metavar="NAME")
    served.set_defaults(func=_cmd_mcp)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
