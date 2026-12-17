"""The process entry point for the agent's tool surface and its answer pipeline.

    python -m twinflow.agent tools
    python -m twinflow.agent schema query_metric
    python -m twinflow.agent call query_metric '{"metric": "...", "time_window": {...}}'
    python -m twinflow.agent ask "What was throughput in the first hour?" [--model local|hosted]
    python -m twinflow.agent routes [--write]

`tools`, `schema`, and `call` are the part every caller shares: list the
registered tools, print the JSON Schema a model is constrained to, and run one
validated call at a held tier. `ask` runs one question through the answer
pipeline in answer.py: plan, execute with repair, compose, verify, ground, and
ship or abstain. It prints the `Answer` as JSON, answered or abstained. `ask`
sorts the question into a route of the context folder first (routing.py), and
`--no-routing` plans over every registered tool. `routes` prints the routing
table the playbooks generate, and `--write` puts it into `CONTEXT.md`.

`ask` registers the tools whose producers exist in this workspace without
crossing a package boundary, which today is `query_metric` alone. The findings,
capability, and what-if tools read producers in twinflow-lss and a scenario
runner that this package may not import, so they stay unregistered here and a
question that needs one abstains with `tool_unavailable`, naming the producer
that is missing. `twinflow-evals ask`, in the apps layer, asks the same
pipeline about a recorded run with every producer wired. The local model path
(`--model local`, the default) needs the Ollama daemon and the named model
pulled; the hosted path needs $TWINFLOW_LLM_API_KEY. Neither is reached by the
tests.

The output is JSON on stdout and nothing else, so a shell, a test, or a later
MCP bridge reads the same bytes. An argument that fails validation exits 2 with
the validation error on stderr; a tier refusal of `call` exits 3. Neither
prints a partial result. For `ask`, an answer exits 0 and an abstention exits 5,
both with the Answer on stdout; a model that cannot be reached exits 4 with the
reason on stderr.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from pydantic import ValidationError

from twinflow.agent.answer import AnswerPipeline, UsageRelay
from twinflow.agent.autonomy import AutonomyTier, TierRefused
from twinflow.agent.cost import DEFAULT_PRICE_BOOK, PriceBook
from twinflow.agent.hosted import (
    DEFAULT_ANTHROPIC_BASE_URL,
    DEFAULT_HOSTED_MODEL,
    AnthropicStructuredOutput,
    HostedModelError,
)
from twinflow.agent.local_model import (
    DEFAULT_OLLAMA_BASE_URL,
    DEFAULT_OLLAMA_MODEL,
    OllamaError,
    OllamaStructuredOutput,
)
from twinflow.agent.routing import AgentContext, context_page, routing_table, with_table
from twinflow.agent.tools import StructuredOutputAdapter, ToolRegistry, build_default_registry
from twinflow.schemas import canonical_json

DEFAULT_METRICS = "profiles/starter_dc.metrics.yaml"

EXIT_INVALID = 2
EXIT_REFUSED = 3
EXIT_MODEL_UNAVAILABLE = 4
EXIT_ABSTAINED = 5

#: Exit statuses whose text is a result on stdout rather than an error on stderr.
_STDOUT_STATUSES = frozenset({0, EXIT_ABSTAINED})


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
    ask = commands.add_parser("ask", help="answer one question through the pipeline")
    ask.add_argument("question")
    ask.add_argument(
        "--model",
        default="local",
        choices=["local", "hosted"],
        help="local: Ollama on loopback, no key; hosted: the Anthropic Messages API",
    )
    ask.add_argument(
        "--model-name",
        default=None,
        help=f"defaults to {DEFAULT_OLLAMA_MODEL} (local) or {DEFAULT_HOSTED_MODEL} (hosted)",
    )
    ask.add_argument("--ollama-url", default=DEFAULT_OLLAMA_BASE_URL)
    ask.add_argument("--hosted-url", default=DEFAULT_ANTHROPIC_BASE_URL)
    ask.add_argument(
        "--tier",
        default=AutonomyTier.L1.value,
        choices=[tier.value for tier in AutonomyTier],
        help="the autonomy tier the session holds",
    )
    ask.add_argument(
        "--max-repair-retries",
        type=int,
        default=2,
        choices=range(4),
        help="repair retries per tool call (section 6.1, 0 to 3)",
    )
    ask.add_argument(
        "--price-book",
        default=os.environ.get("TWINFLOW_PRICE_BOOK", str(_repo_root() / DEFAULT_PRICE_BOOK)),
        help="the versioned price book the cost meter reads",
    )
    ask.add_argument(
        "--no-routing",
        action="store_true",
        help="plan over every registered tool, without sorting the question into a route",
    )
    routes = commands.add_parser("routes", help="the routing table the playbooks generate")
    routes.add_argument(
        "--write", action="store_true", help="put the table into the shipped CONTEXT.md"
    )
    return parser


def build_adapter(
    args: argparse.Namespace, relay: UsageRelay
) -> tuple[StructuredOutputAdapter, str]:
    """The model adapter `ask` asked for, and the label its answers carry."""
    if args.model == "hosted":
        name = args.model_name or DEFAULT_HOSTED_MODEL
        adapter = AnthropicStructuredOutput(
            model_name=name, base_url=args.hosted_url, on_usage=relay
        )
        return adapter, f"hosted:{name}"
    name = args.model_name or DEFAULT_OLLAMA_MODEL
    return OllamaStructuredOutput(model_name=name, base_url=args.ollama_url), f"local:{name}"


def ask(
    args: argparse.Namespace,
    registry: ToolRegistry,
    adapter: StructuredOutputAdapter | None,
) -> tuple[int, str]:
    relay = UsageRelay()
    label = "injected"
    if adapter is None:
        adapter, label = build_adapter(args, relay)
    pipeline = AnswerPipeline(
        registry=registry,
        adapter=adapter,
        tier=AutonomyTier(args.tier),
        model_label=label,
        max_repair_retries=args.max_repair_retries,
        price_book=PriceBook.load(args.price_book),
        usage=relay,
        context=None if args.no_routing else AgentContext.load(),
    )
    try:
        answer = pipeline(args.question)
    except (OllamaError, HostedModelError) as error:
        return EXIT_MODEL_UNAVAILABLE, f"{type(error).__name__}: {error}"
    status = EXIT_ABSTAINED if answer.abstained else 0
    return status, canonical_json(answer.model_dump(mode="json"))


def routes(args: argparse.Namespace) -> tuple[int, str]:
    """The routing table, and with `--write` the shipped page brought up to it."""
    table = routing_table(AgentContext.load())
    if args.write:
        page = Path(str(context_page()))
        text = with_table(page.read_text(encoding="utf-8"), table)
        page.write_text(text, encoding="utf-8", newline="\n")
    return 0, table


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


def run(
    argv: list[str] | None,
    registry: ToolRegistry | None = None,
    adapter: StructuredOutputAdapter | None = None,
) -> tuple[int, str]:
    """The exit status and the output text, without touching either stream.

    `adapter` replaces the model adapter `ask` would build, which is how a test
    drives the pipeline without a model.
    """
    args = build_parser().parse_args(argv)
    if args.command == "routes":
        return routes(args)
    if registry is None:
        registry = build_default_registry(metrics_path=args.metrics)
    if args.command == "ask":
        return ask(args, registry, adapter)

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
    (sys.stdout if status in _STDOUT_STATUSES else sys.stderr).write(text + "\n")
    return status


if __name__ == "__main__":
    raise SystemExit(main())
