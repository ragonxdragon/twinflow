"""The agent accuracy stack, installable with no agent and no model SDK (E26).

docs/design/ai-layer.md section 2 places layers (c) to (g) of the accuracy
stack here, and says this distribution depends on pydantic and nothing else, so
a team that already has an agent can take the grounding checker alone. Every
type it reads from outside arrives through a protocol it declares itself: the
ledger in ledger.py, the executor and the query in verify.py.

    ledger.py      LedgerNumeral, the ledger protocols, and an in-memory ledger
    numerals.py    sentence segmentation and numeral extraction
    grounding.py   the grounding checker (E26f) and its policy
    verify.py      the execution verification loop (E26c) and the retry rate
    abstention.py  calibrated abstention (E26g): the Wilson-bounded threshold
"""

from __future__ import annotations

from twinflow.accuracy.abstention import (
    COMBINATION_VERSION,
    DEFAULT_MIN_SUPPORT,
    DEFAULT_TARGET_CONDITIONAL_ACCURACY,
    WILSON_Z_95,
    AbstentionDecision,
    AbstentionPolicy,
    ConfidenceSignals,
    EvalResultRecord,
    RiskCoverageCurve,
    RiskCoveragePoint,
    answered_at,
    combined_confidence,
    min_support_for,
    sweep,
    wilson_lower_bound,
)
from twinflow.accuracy.grounding import (
    ALLOWANCE_FLAGS,
    CheckedNumeral,
    GroundingChecker,
    GroundingPolicy,
    GroundingRefused,
    GroundingStatus,
    GroundingVerdict,
    UnloggedName,
    grounding_pass_rate,
)
from twinflow.accuracy.ledger import (
    MAGNITUDE_CLASSES,
    CalendarWindow,
    IdentifierLedger,
    LedgerLike,
    LedgerNumeral,
    LedgerWindow,
    ResultId,
    SimTickWindow,
    StaticLedger,
    WindowedLedger,
)
from twinflow.accuracy.numerals import (
    Extraction,
    Numeral,
    NumeralKind,
    Sentence,
    Skipped,
    Unit,
    extract,
    lookup_unit,
    segment,
)
from twinflow.accuracy.verify import (
    DEFAULT_REPAIR_RETRIES,
    MAX_REPAIR_RETRIES,
    Attempt,
    ExecutorLike,
    FailureClass,
    Query,
    QueryGenerator,
    QueryLike,
    QueryPermissionDenied,
    QueryRefused,
    QuerySchemaViolation,
    QueryTimeout,
    QueryUnanswerable,
    RepairContext,
    RepairLoop,
    RepairMessage,
    ResultLike,
    ResultPlausibilityBand,
    RetryResolution,
    VerificationOutcome,
    VerificationStatus,
    retry_resolution_rate,
)

#: Read by tool.hatch.version, so this is the only place the version is written.
__version__ = "0.1.0"

__all__ = [
    "ALLOWANCE_FLAGS",
    "AbstentionDecision",
    "AbstentionPolicy",
    "Attempt",
    "COMBINATION_VERSION",
    "CalendarWindow",
    "CheckedNumeral",
    "ConfidenceSignals",
    "DEFAULT_MIN_SUPPORT",
    "DEFAULT_REPAIR_RETRIES",
    "DEFAULT_TARGET_CONDITIONAL_ACCURACY",
    "EvalResultRecord",
    "ExecutorLike",
    "Extraction",
    "FailureClass",
    "GroundingChecker",
    "GroundingPolicy",
    "GroundingRefused",
    "GroundingStatus",
    "GroundingVerdict",
    "IdentifierLedger",
    "LedgerLike",
    "LedgerNumeral",
    "LedgerWindow",
    "MAGNITUDE_CLASSES",
    "MAX_REPAIR_RETRIES",
    "Numeral",
    "NumeralKind",
    "Query",
    "QueryGenerator",
    "QueryLike",
    "QueryPermissionDenied",
    "QueryRefused",
    "QuerySchemaViolation",
    "QueryTimeout",
    "QueryUnanswerable",
    "RepairContext",
    "RepairLoop",
    "RepairMessage",
    "ResultId",
    "ResultLike",
    "ResultPlausibilityBand",
    "RetryResolution",
    "RiskCoverageCurve",
    "RiskCoveragePoint",
    "Sentence",
    "SimTickWindow",
    "Skipped",
    "StaticLedger",
    "Unit",
    "UnloggedName",
    "VerificationOutcome",
    "VerificationStatus",
    "WILSON_Z_95",
    "WindowedLedger",
    "__version__",
    "answered_at",
    "combined_confidence",
    "extract",
    "grounding_pass_rate",
    "lookup_unit",
    "min_support_for",
    "retry_resolution_rate",
    "segment",
    "sweep",
    "wilson_lower_bound",
]
