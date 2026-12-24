"""The agent eval harness (E27): ground truth from the simulation, and scoring.

docs/design/ai-layer.md section 5.14 places the eval suite here. A case's truth
is computed by running the twin and reading its tape, never by a model. The
harness asks an answerer it does not own, scores each answer against the truth,
fits the abstention policy that twinflow-accuracy owns, and computes the four
eval metrics from the scored records.

    cases.py      the case, its four truth shapes, the suite and its manifest
    generate.py   the generator: twin runs at fixed seeds, read into cases
    answer.py     the answerer protocol, the structured-output adapter, and the
                  live, record, and replay transports
    score.py      tolerance, Kendall tau, F1, and abstention scoring
    runner.py     the stratified fast subset and the scored record
    metrics.py    the four metrics and the companions that keep them honest
    gate.py       gate VAL-GATE-AGT-001 and the eval paragraph of the release notes
    cli.py        `twinflow-evals generate | manifest | run | ask | mcp | notes`

Two modules compose the agent as one answerer and are not imported here, so
the harness core loads no agent: `recorded.py` wires the agent's tool ports to
one run of the line, and `agent_answerer.py` is the `--answerer` factory and
the adapter from the agent's `Answer` to `EvalAnswer`.

`redteam.py` is not imported here either. It runs the red-team corpus,
configs/redteam/p3.yaml, through `twinflow.agent.redteam` and writes the
report page, the events, and the measured records.
"""

from __future__ import annotations

from twinflow.evals.answer import (
    PROMPT_PREAMBLE,
    Answerer,
    Cassette,
    CassetteAnswerer,
    CassetteMiss,
    EvalAnswer,
    EvalQuestion,
    RecordingAnswerer,
    StructuredOutputAnswerer,
    StructuredOutputLike,
    TransportMode,
    prompt_for,
)
from twinflow.evals.cases import (
    AbstainTruth,
    AwaitingSubsystem,
    CaseClass,
    EvalCase,
    GroundTruth,
    RankingTruth,
    RunRef,
    ScalarTruth,
    SetTruth,
    Split,
    Suite,
    SuiteManifest,
)
from twinflow.evals.gate import GATE_KEYS, gate_problems, release_notes
from twinflow.evals.generate import (
    GENERATOR,
    Intervention,
    SuiteSpec,
    Tolerances,
    Variant,
    generate_suite,
    line_for,
)
from twinflow.evals.metrics import Rate, compute_metrics
from twinflow.evals.runner import (
    RECORD_SCHEMA_VERSION,
    ScoredCase,
    fast_subset,
    run_cases,
    select,
    to_record,
)
from twinflow.evals.score import (
    CaseScore,
    Outcome,
    f1,
    kendall_tau,
    score_case,
    score_ranking,
    score_scalar,
    score_set,
    to_base,
)

#: Read by tool.hatch.version, so this is the only place the version is written.
__version__ = "0.1.0"

__all__ = [
    "AbstainTruth",
    "Answerer",
    "AwaitingSubsystem",
    "CaseClass",
    "CaseScore",
    "Cassette",
    "CassetteAnswerer",
    "CassetteMiss",
    "EvalAnswer",
    "EvalCase",
    "EvalQuestion",
    "GATE_KEYS",
    "GENERATOR",
    "GroundTruth",
    "Intervention",
    "Outcome",
    "PROMPT_PREAMBLE",
    "RECORD_SCHEMA_VERSION",
    "RankingTruth",
    "Rate",
    "RecordingAnswerer",
    "RunRef",
    "ScalarTruth",
    "ScoredCase",
    "SetTruth",
    "Split",
    "StructuredOutputAnswerer",
    "StructuredOutputLike",
    "Suite",
    "SuiteManifest",
    "SuiteSpec",
    "Tolerances",
    "TransportMode",
    "Variant",
    "__version__",
    "compute_metrics",
    "f1",
    "fast_subset",
    "gate_problems",
    "generate_suite",
    "kendall_tau",
    "line_for",
    "prompt_for",
    "release_notes",
    "run_cases",
    "score_case",
    "score_ranking",
    "score_scalar",
    "score_set",
    "select",
    "to_base",
    "to_record",
]
