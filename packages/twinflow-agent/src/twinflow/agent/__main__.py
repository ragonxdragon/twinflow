"""The process entry point for the agent's tool surface.

    python -m twinflow.agent tools
    python -m twinflow.agent schema query_metric
    python -m twinflow.agent call query_metric '{"metric": "...", "time_window": {...}}'

No conversation loop runs here. A loop that plans over the tools needs the
findings stream of P2 to plan over, and a container running one now would be a
chat surface with one tool and nothing to judge. What this process does is the
part every later caller shares: list the registered tools, print the JSON
Schema a model is constrained to, and run one validated call at a held tier.

The output is JSON on stdout and nothing else, so a shell, a test, or a later
MCP bridge reads the same bytes. An argument that fails validation exits 2 with
the validation error on stderr; a tier refusal exits 3. Neither prints a
partial result.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from pydantic import ValidationError

from twinflow.agent.autonomy import AutonomyTier, TierRefused
from twinflow.agent.tools import ToolRegistry, build_default_registry
from twinflow.schemas import canonical_json

DEFAULT_METRICS = "profiles/starter_dc.metrics.yaml"

EXIT_INVALID = 2
EXIT_REFUSED = 3


def _repo_root() -> Path:
    # packages/twinflow-agent/src/twinflow/agent/__main__.py -> repo root
    return Path(__file__).resolve().parents[5]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="twinflow.agent", description="List, describe, and call the agent's tools."
    )
    parser.add_argument(
        "--metrics",
        default=os.environ.get("TWINFLOW_METRICS", str(_repo_root() / DEFAULT_METRICS)),
        help="the governed metrics registry the tools read",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("tools", help="the registered tools and the tier each needs")
    schema = commands.add_parser("schema", help="the JSON Schema of one tool's arguments")
    schema.add_argument("tool")
    call = commands.add_parser("call", help="run one validated call")
    call.add_argument("tool")
    call.add_argument("args", help="the arguments as one JSON object")
    call.add_argument(
        "--tier",
        default=AutonomyTier.L1.value,
        choices=[tier.value for tier in AutonomyTier],
        help="the autonomy tier the caller holds",
    )
    return parser


def list_tools(registry: ToolRegistry) -> list[dict[str, str]]:
    return [
        {
            "name": name,
            "tier": registry.spec(name).tier.value,
            "side_effects": registry.spec(name).side_effects.value,
            "description": registry.spec(name).description,
        }
        for name in registry.names()
    ]


def run(argv: list[str] | None, registry: ToolRegistry | None = None) -> tuple[int, str]:
    """The exit status and the stdout text, without touching either stream."""
    args = build_parser().parse_args(argv)
    if registry is None:
        registry = build_default_registry(metrics_path=args.metrics)

    if args.command == "tools":
        return 0, canonical_json(list_tools(registry))
    if args.command == "schema":
        return 0, canonical_json(registry.json_schemas()[args.tool])

    try:
        call = registry.bind(args.tool, json.loads(args.args))
    except (ValidationError, json.JSONDecodeError) as error:
        return EXIT_INVALID, str(error)
    try:
        result = registry.invoke(call, tier=AutonomyTier(args.tier))
    except TierRefused as error:
        return EXIT_REFUSED, str(error)
    return 0, canonical_json(
        {
            "tool": call.tool,
            "args_sha256": call.args_sha256,
            "result_ids": list(result.result_ids),
            "value": result.value.model_dump(mode="json"),
        }
    )


def main(argv: list[str] | None = None) -> int:
    status, text = run(argv)
    (sys.stdout if status == 0 else sys.stderr).write(text + "\n")
    return status


if __name__ == "__main__":
    raise SystemExit(main())
