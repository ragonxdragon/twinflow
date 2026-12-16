"""The agent tool surface, and the autonomy tier every call carries.

Every tool is schema-constrained, so a call that does not validate is refused
before it reaches the twin rather than after (E26d). Every change is attributed
to the authority it was made under, and a session never raises that authority on
its own (E5a).

Two modules, one each for the two halves:

    tools.py         the registry, the ToolSpec contract, the structured-output
                     seam, and query_metric, the first of the nine tools
    autonomy.py      the tier, the grant, the tool-permission gate, and the
                     governance events the dashboard renders
    local_model.py   the local model path: constrained decoding through Ollama
                     on the standard library alone (D10, ADR-0002)
    trace.py         the execution trace: every tool call and query with a
                     deterministic result id, and the ledger an answer cites
    cost.py          tokens and modeled cost per answered question, priced from
                     the versioned price book in configs/model_prices.yaml
    hosted.py        the hosted model path: the Anthropic Messages API behind
                     the same structured-output seam, on the standard library

P2 adds get_findings, run_whatif, run_capability_report, and explain_finding,
each grounded in an execution trace and checked by the grounding checker before
an answer is published.
"""

from __future__ import annotations

from twinflow.agent.autonomy import (
    CHANGE_ATTRIBUTED,
    ELEVATION_DECIDED,
    ELEVATION_EXPIRED,
    ELEVATION_REQUESTED,
    ActorId,
    AuditLog,
    AutonomyError,
    AutonomyGrant,
    AutonomySession,
    AutonomyTier,
    ChangeAttribution,
    ElevationDecided,
    ElevationExpired,
    ElevationRequested,
    SimClockPort,
    TierRefused,
)
from twinflow.agent.cost import (
    DEFAULT_PRICE_BOOK,
    CostMeter,
    CostRecord,
    PriceBasis,
    PriceBook,
    PriceBookError,
    PriceEntry,
    PriceUnknown,
    QuestionCost,
    TokenUsage,
    cost_per_answered_question,
)
from twinflow.agent.hosted import (
    ANTHROPIC_VERSION,
    DEFAULT_ANTHROPIC_BASE_URL,
    DEFAULT_API_KEY_ENV,
    DEFAULT_HOSTED_MODEL,
    AnthropicStructuredOutput,
    HostedConstraintNotHonored,
    HostedHttpTransport,
    HostedModelError,
    HostedModelRefused,
    HostedModelUnavailable,
    HostedOutputTruncated,
    MissingApiKey,
    SchemaNotExpressible,
    UrllibHttpsTransport,
    hosted_schema,
    usage_from_response,
)
from twinflow.agent.local_model import (
    DEFAULT_OLLAMA_BASE_URL,
    DEFAULT_OLLAMA_MODEL,
    ConstraintNotHonored,
    JsonHttpTransport,
    OllamaError,
    OllamaStructuredOutput,
    OllamaUnavailable,
    UrllibJsonTransport,
)
from twinflow.agent.tools import (
    QUERY_METRIC,
    QUERY_METRIC_SPEC,
    CostClass,
    MetricDefinitionEcho,
    MetricFilter,
    MetricQueryResult,
    MetricSelection,
    PydanticStructuredOutput,
    SideEffect,
    StructuredOutputAdapter,
    TimeWindow,
    ToolCall,
    ToolError,
    ToolRegistry,
    ToolResult,
    ToolSpec,
    ToolSpecError,
    build_default_registry,
    query_metric,
)
from twinflow.agent.trace import (
    EntryKind,
    ExecutionTrace,
    TracedResult,
    TraceEntry,
    TracingExecutor,
    UnknownResult,
    result_id_for,
)

#: Read by tool.hatch.version, so this is the only place the version is written.
__version__ = "0.1.0"

__all__ = [
    "ANTHROPIC_VERSION",
    "ActorId",
    "AnthropicStructuredOutput",
    "AuditLog",
    "AutonomyError",
    "AutonomyGrant",
    "AutonomySession",
    "AutonomyTier",
    "CHANGE_ATTRIBUTED",
    "ChangeAttribution",
    "ConstraintNotHonored",
    "CostClass",
    "CostMeter",
    "CostRecord",
    "DEFAULT_ANTHROPIC_BASE_URL",
    "DEFAULT_API_KEY_ENV",
    "DEFAULT_HOSTED_MODEL",
    "DEFAULT_OLLAMA_BASE_URL",
    "DEFAULT_OLLAMA_MODEL",
    "DEFAULT_PRICE_BOOK",
    "ELEVATION_DECIDED",
    "ELEVATION_EXPIRED",
    "ELEVATION_REQUESTED",
    "ElevationDecided",
    "ElevationExpired",
    "ElevationRequested",
    "EntryKind",
    "ExecutionTrace",
    "HostedConstraintNotHonored",
    "HostedHttpTransport",
    "HostedModelError",
    "HostedModelRefused",
    "HostedModelUnavailable",
    "HostedOutputTruncated",
    "JsonHttpTransport",
    "MetricDefinitionEcho",
    "MetricFilter",
    "MetricQueryResult",
    "MetricSelection",
    "MissingApiKey",
    "OllamaError",
    "OllamaStructuredOutput",
    "OllamaUnavailable",
    "PriceBasis",
    "PriceBook",
    "PriceBookError",
    "PriceEntry",
    "PriceUnknown",
    "PydanticStructuredOutput",
    "QUERY_METRIC",
    "QUERY_METRIC_SPEC",
    "QuestionCost",
    "SchemaNotExpressible",
    "SideEffect",
    "SimClockPort",
    "StructuredOutputAdapter",
    "TierRefused",
    "TimeWindow",
    "TokenUsage",
    "ToolCall",
    "ToolError",
    "ToolRegistry",
    "ToolResult",
    "ToolSpec",
    "ToolSpecError",
    "TraceEntry",
    "TracedResult",
    "TracingExecutor",
    "UnknownResult",
    "UrllibHttpsTransport",
    "UrllibJsonTransport",
    "__version__",
    "build_default_registry",
    "cost_per_answered_question",
    "hosted_schema",
    "query_metric",
    "result_id_for",
    "usage_from_response",
]
