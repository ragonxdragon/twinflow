"""The uniform findings stream, as the statistics in this package raise it.

Design section 4.2 of docs/design/lss-engine.md defines ``finding/v1``. The
design places the finding contract in a ``twinflow-findings`` brick of its own,
and that brick does not exist yet, so the model lives here until it lands.
Every name below keeps the design's spelling so the move is a re-export.

A ``Finding`` is immutable once raised. Its id is a content address,
``blake2b(kind, subject, rule_id, evidence start, run_id)`` truncated to 16 hex
characters, and carries no wall-clock component, so the same run seed raises the
same ids in the same order (doctrine D-01).
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

if TYPE_CHECKING:
    from twinflow.lss.capability import CapabilityResult
    from twinflow.lss.msa import GageRRResult
    from twinflow.lss.spc import Violation

__all__ = [
    "NEXT_TOOL_POLICY",
    "EvidenceWindow",
    "Finding",
    "FindingKind",
    "FindingState",
    "FindingSeverity",
    "SeverityMark",
    "SubjectRef",
    "ToolSuggestion",
    "capability_findings",
    "finding_id",
    "gage_rr_findings",
    "sort_findings",
    "violation_findings",
]

FINDING_SCHEMA_VERSION = "1.0.0"


class FindingSeverity(StrEnum):
    """FindingSeverity levels, each with the shape token and label C12 requires."""

    INFO = "INFO"
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"
    CRITICAL = "CRITICAL"

    @property
    def ordinal(self) -> int:
        return _SEVERITY_ORDER.index(self)

    @property
    def shape(self) -> str:
        return _SEVERITY_SHAPES[self]

    @property
    def label(self) -> str:
        return self.value.capitalize()

    def mark(self) -> SeverityMark:
        """The wire form: level, ordinal, shape, and label together."""
        return SeverityMark(level=self, ordinal=self.ordinal, shape=self.shape, label=self.label)


_SEVERITY_ORDER = (
    FindingSeverity.INFO,
    FindingSeverity.LOW,
    FindingSeverity.MEDIUM,
    FindingSeverity.HIGH,
    FindingSeverity.CRITICAL,
)
_SEVERITY_SHAPES = {
    FindingSeverity.INFO: "circle",
    FindingSeverity.LOW: "square",
    FindingSeverity.MEDIUM: "diamond",
    FindingSeverity.HIGH: "triangle",
    FindingSeverity.CRITICAL: "octagon",
}


class SeverityMark(BaseModel):
    """FindingSeverity as ``finding/v1`` carries it, so no consumer derives one channel."""

    model_config = ConfigDict(frozen=True)

    level: FindingSeverity
    ordinal: int
    shape: str
    label: str


class FindingKind(StrEnum):
    """The closed set of finding kinds in ``finding/v1``. Additions are additive."""

    SPC_RULE_VIOLATION = "SPC_RULE_VIOLATION"
    SPC_CHART_UNFITTABLE = "SPC_CHART_UNFITTABLE"
    CAPABILITY_SHORTFALL = "CAPABILITY_SHORTFALL"
    CAPABILITY_UNPROVEN = "CAPABILITY_UNPROVEN"
    CAPABILITY_ON_UNSTABLE_PROCESS = "CAPABILITY_ON_UNSTABLE_PROCESS"
    CAPABILITY_NONNORMAL_UNTRANSFORMABLE = "CAPABILITY_NONNORMAL_UNTRANSFORMABLE"
    MSA_UNACCEPTABLE = "MSA_UNACCEPTABLE"
    MSA_MARGINAL = "MSA_MARGINAL"
    MSA_NDC_INSUFFICIENT = "MSA_NDC_INSUFFICIENT"
    MSA_BIAS_SIGNIFICANT = "MSA_BIAS_SIGNIFICANT"
    MSA_LINEARITY_SIGNIFICANT = "MSA_LINEARITY_SIGNIFICANT"
    MSA_VARIANCE_CLOSURE_DEFECT = "MSA_VARIANCE_CLOSURE_DEFECT"
    HYPOTHESIS_NO_IMPROVEMENT = "HYPOTHESIS_NO_IMPROVEMENT"
    HYPOTHESIS_ASSUMPTION_VIOLATED = "HYPOTHESIS_ASSUMPTION_VIOLATED"
    HYPOTHESIS_UNDERPOWERED = "HYPOTHESIS_UNDERPOWERED"
    HYPOTHESIS_PAIRING_LOST = "HYPOTHESIS_PAIRING_LOST"
    CONFORMANCE_DEVIATION = "CONFORMANCE_DEVIATION"
    REWORK_LOOP = "REWORK_LOOP"
    VARIANT_DIVERGENCE = "VARIANT_DIVERGENCE"
    BOTTLENECK_DISAGREEMENT = "BOTTLENECK_DISAGREEMENT"
    VSM_NVA_EXCESS = "VSM_NVA_EXCESS"
    ALARM_FLOOD = "ALARM_FLOOD"
    ALARM_CHATTERING = "ALARM_CHATTERING"
    ALARM_STALE = "ALARM_STALE"
    SOP_VIOLATION = "SOP_VIOLATION"
    FLEET_HEALTH_DEGRADED = "FLEET_HEALTH_DEGRADED"
    TWIN_DIVERGENCE = "TWIN_DIVERGENCE"
    TWIN_CALIBRATION_DRIFT = "TWIN_CALIBRATION_DRIFT"
    FORECAST_BIAS_DRIFT = "FORECAST_BIAS_DRIFT"
    MODEL_DRIFT = "MODEL_DRIFT"


class FindingState(StrEnum):
    """Lifecycle state. A raised finding starts NEW; changes are separate events."""

    NEW = "NEW"
    ACTIVE = "ACTIVE"
    ACKNOWLEDGED = "ACKNOWLEDGED"
    SHELVED = "SHELVED"
    RESOLVED = "RESOLVED"


class SubjectRef(BaseModel):
    """What a finding is about."""

    model_config = ConfigDict(frozen=True)

    type: Literal["uns_path", "device_id", "station_id", "lot_id", "metric"]
    value: str


class EvidenceWindow(BaseModel):
    """The span of the series a finding rests on. No wall-clock field, by design."""

    model_config = ConfigDict(frozen=True)

    start_index: int
    end_index: int
    start_sim_time: float | None = None
    end_sim_time: float | None = None
    n_points: int
    query_result_id: str | None = None


class ToolSuggestion(BaseModel):
    """One step of the chain a Black Belt would run next."""

    model_config = ConfigDict(frozen=True)

    tool: str
    args: Mapping[str, str | int | float] = Field(default_factory=dict)
    reason: str


class Finding(BaseModel):
    """One ``finding/v1`` record."""

    model_config = ConfigDict(frozen=True)

    schema_version: str = FINDING_SCHEMA_VERSION
    finding_id: str
    run_id: str
    producer_id: str
    kind: FindingKind
    subject: SubjectRef
    detected_sim_time: float | None
    evidence_window: EvidenceWindow
    severity: SeverityMark
    confidence: float = 1.0
    rationalization_id: str | None = None
    evidence: Mapping[str, Any]
    suggested_next_tool: tuple[ToolSuggestion, ...] = ()
    state: FindingState = FindingState.NEW


def finding_id(
    kind: FindingKind, subject: SubjectRef, rule_id: str, evidence_start: float | int, run_id: str
) -> str:
    """The deterministic id of 3.6: blake2b over the identity fields, 16 hex chars."""
    payload = "\x1f".join(
        [kind.value, subject.type, subject.value, rule_id, repr(evidence_start), run_id]
    )
    return hashlib.blake2b(payload.encode("utf-8"), digest_size=8).hexdigest()


def _chain(*steps: tuple[str, str]) -> tuple[ToolSuggestion, ...]:
    return tuple(ToolSuggestion(tool=tool, reason=reason) for tool, reason in steps)


#: The default chaining policy of design section 5.9.3, as data. The key is the
#: finding kind, plus ``:device`` or ``:process`` for an SPC violation, whose
#: chain depends on whether the metric belongs to a device or to the process.
NEXT_TOOL_POLICY: Mapping[str, tuple[ToolSuggestion, ...]] = {
    "SPC_RULE_VIOLATION:device": _chain(
        ("run_gage_rr", "check the measurement system before acting on the process"),
        ("get_pdm_trend", "a monotone trend on a device metric is a degradation signature"),
        ("run_whatif", "size the effect of the change before committing to it"),
    ),
    "SPC_RULE_VIOLATION:process": _chain(
        ("get_variants", "see which process paths the out-of-control cases took"),
        ("run_conformance", "check whether the cases left the reference process"),
        ("get_bottleneck", "find where the change in the metric accumulates"),
    ),
    "CAPABILITY_SHORTFALL": _chain(
        ("run_spc", "confirm the process is stable before trusting the index"),
        ("run_gage_rr", "rule out the measurement system as the source of spread"),
        ("get_vsm", "find the step that contributes the variation"),
    ),
    "CAPABILITY_UNPROVEN": _chain(
        ("run_capability_report", "rerun at the prospective sample size the finding names"),
    ),
    "CAPABILITY_ON_UNSTABLE_PROCESS": _chain(
        ("run_spc", "capability questions are not answerable until the process is stable"),
    ),
    "MSA_UNACCEPTABLE": _chain(
        ("create_work_order", "calibrate the gauge; every statistic on this metric is suspect"),
    ),
    "HYPOTHESIS_PAIRING_LOST": _chain(
        ("get_crn_integrity", "find the stream whose draw counts diverged between the arms"),
        ("run_hypothesis_test", "rerun with the unpaired result marked"),
    ),
}


def _suggestions(kind: FindingKind, *, device_metric: bool = False) -> tuple[ToolSuggestion, ...]:
    if kind is FindingKind.SPC_RULE_VIOLATION:
        key = f"{kind.value}:{'device' if device_metric else 'process'}"
    else:
        key = kind.value
    return NEXT_TOOL_POLICY.get(key, ())


def _point_time(times: tuple[float, ...] | None, index: int) -> float | None:
    return None if times is None else times[index]


def violation_findings(
    violations: Iterable[Violation],
    *,
    run_id: str,
    subject: SubjectRef,
    metric: str,
    stream: Literal["observed", "predicted", "residual"] = "observed",
    device_metric: bool = False,
    producer_id: str = "lss.spc",
) -> list[Finding]:
    """One finding per violation, as design section 5.4 requires.

    A violation on the residual stream is a twin divergence (5.2), so it raises
    ``TWIN_DIVERGENCE``; the other two streams raise ``SPC_RULE_VIOLATION``.
    """
    kind = FindingKind.TWIN_DIVERGENCE if stream == "residual" else FindingKind.SPC_RULE_VIOLATION
    findings = []
    for violation in violations:
        window = violation.evidence_window
        start = window.start_sim_time if window.start_sim_time is not None else window.start_index
        evidence = {
            "kind": "spc_violation",
            "stream": stream,
            "rule_set": violation.rule_set,
            "rule_number": violation.rule_number,
            "rule_id": violation.rule_id,
            "metric": metric,
            "chart_id": violation.chart_id,
            "fit_id": violation.fit_id,
            "direction": violation.direction,
            "limits": dict(violation.limits_at_detection),
            "points": [list(point) for point in violation.points],
            "open": violation.open,
        }
        findings.append(
            Finding(
                finding_id=finding_id(kind, subject, violation.rule_id, start, run_id),
                run_id=run_id,
                producer_id=producer_id,
                kind=kind,
                subject=subject,
                detected_sim_time=window.end_sim_time,
                evidence_window=window,
                severity=violation.severity.mark(),
                evidence=evidence,
                suggested_next_tool=_suggestions(kind, device_metric=device_metric),
            )
        )
    return findings


def _whole_sample_window(n: int, sim_times: tuple[float, float] | None) -> EvidenceWindow:
    return EvidenceWindow(
        start_index=0,
        end_index=max(n - 1, 0),
        start_sim_time=None if sim_times is None else sim_times[0],
        end_sim_time=None if sim_times is None else sim_times[1],
        n_points=n,
    )


def capability_findings(
    result: CapabilityResult,
    *,
    run_id: str,
    subject: SubjectRef,
    sim_window: tuple[float, float] | None = None,
    producer_id: str = "lss.capability",
) -> list[Finding]:
    """The findings a capability result raises, per design section 5.5 step 7.

    An unstable process raises ``CAPABILITY_ON_UNSTABLE_PROCESS`` at HIGH, and
    no verdict finding, because its indices describe nothing. Otherwise the
    Cpk interval decides: its upper bound below target raises
    ``CAPABILITY_SHORTFALL`` at HIGH; a lower bound below target with the upper
    bound at or above it raises ``CAPABILITY_UNPROVEN`` at MEDIUM.
    """
    window = _whole_sample_window(result.n, sim_window)
    start = window.start_sim_time if window.start_sim_time is not None else 0
    evidence = {
        "kind": "capability",
        "metric": result.spec.metric,
        "cpk": result.cpk,
        "ppk": result.ppk,
        "cpk_ci": result.cpk_ci.model_dump() if result.cpk_ci else None,
        "cpk_target": result.cpk_target,
        "spec": result.spec.model_dump(),
        "stability": result.stability,
        "stability_violations": list(result.stability_violations),
    }
    raised: list[tuple[FindingKind, FindingSeverity]] = []
    if result.stability == "unstable":
        raised.append((FindingKind.CAPABILITY_ON_UNSTABLE_PROCESS, FindingSeverity.HIGH))
    elif result.verdict == "shortfall":
        raised.append((FindingKind.CAPABILITY_SHORTFALL, FindingSeverity.HIGH))
    elif result.verdict == "unproven":
        raised.append((FindingKind.CAPABILITY_UNPROVEN, FindingSeverity.MEDIUM))
    if result.normality is not None and result.normality.verdict == "reject":
        raised.append((FindingKind.CAPABILITY_NONNORMAL_UNTRANSFORMABLE, FindingSeverity.MEDIUM))
    return [
        Finding(
            finding_id=finding_id(kind, subject, kind.value, start, run_id),
            run_id=run_id,
            producer_id=producer_id,
            kind=kind,
            subject=subject,
            detected_sim_time=window.end_sim_time,
            evidence_window=window,
            severity=severity.mark(),
            evidence=evidence,
            suggested_next_tool=_suggestions(kind),
        )
        for kind, severity in raised
    ]


def gage_rr_findings(
    result: GageRRResult,
    *,
    run_id: str,
    subject: SubjectRef,
    producer_id: str = "lss.msa",
) -> list[Finding]:
    """The findings a gage study raises, per design section 5.6.1."""
    n = result.n_parts * result.n_operators * result.n_replicates
    window = _whole_sample_window(n, None)
    evidence = {
        "kind": "gage_rr",
        "error_term": result.error_term,
        "pct_study_var_grr": result.pct_study_var["grr"],
        "pct_tolerance_grr": result.pct_tolerance.get("grr"),
        "ndc": result.ndc,
        "verdict": result.verdict,
    }
    raised: list[tuple[FindingKind, FindingSeverity]] = []
    if result.verdict == "unacceptable":
        raised.append((FindingKind.MSA_UNACCEPTABLE, FindingSeverity.CRITICAL))
    elif result.verdict == "marginal":
        raised.append((FindingKind.MSA_MARGINAL, FindingSeverity.MEDIUM))
    if result.ndc < 5:
        raised.append((FindingKind.MSA_NDC_INSUFFICIENT, FindingSeverity.HIGH))
    return [
        Finding(
            finding_id=finding_id(kind, subject, kind.value, 0, run_id),
            run_id=run_id,
            producer_id=producer_id,
            kind=kind,
            subject=subject,
            detected_sim_time=None,
            evidence_window=window,
            severity=severity.mark(),
            evidence=evidence,
            suggested_next_tool=_suggestions(kind),
        )
        for kind, severity in raised
    ]


def sort_findings(findings: Iterable[Finding]) -> list[Finding]:
    """Total, stable order: severity descending, then detection time, then id."""

    def key(finding: Finding) -> tuple[int, float, int, str]:
        time = finding.detected_sim_time
        return (
            -finding.severity.ordinal,
            float("inf") if time is None else time,
            finding.evidence_window.start_index,
            finding.finding_id,
        )

    return sorted(findings, key=key)
