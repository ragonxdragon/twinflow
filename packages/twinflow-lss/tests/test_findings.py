"""Behavior of the findings model: identity, kinds, severity channels, and order."""

from __future__ import annotations

from twinflow.lss.findings import (
    FindingKind,
    FindingSeverity,
    SubjectRef,
    finding_id,
    sort_findings,
    violation_findings,
)
from twinflow.lss.spc import ChartSpec, ControlChart, Stream

SUBJECT = SubjectRef(type="uns_path", value="twinflow/site-a/receiving/line-1/portal-3")


def _violations(stream: Stream = "observed"):
    spec = ChartSpec(chart_id="dock3", chart_type="i_mr", data_type="continuous", stream=stream)
    chart = ControlChart(spec)
    fit = chart.from_standard(10.0, 1.0)
    series = [10.0, 14.0, 10.0, 12.5, 12.5, 10.0]
    return chart.evaluate(series, fit, sim_times=[float(t) for t in range(100, 106)])


def test_every_violation_becomes_exactly_one_finding() -> None:
    violations = _violations()
    findings = violation_findings(violations, run_id="run-a", subject=SUBJECT, metric="m")
    assert len(findings) == len(violations) > 0
    assert {f.kind for f in findings} == {FindingKind.SPC_RULE_VIOLATION}
    assert all(f.evidence["rule_id"] for f in findings)
    assert findings[0].suggested_next_tool[0].tool == "get_variants"


def test_a_residual_stream_violation_is_a_twin_divergence() -> None:
    findings = violation_findings(
        _violations("residual"), run_id="run-a", subject=SUBJECT, metric="m", stream="residual"
    )
    assert {f.kind for f in findings} == {FindingKind.TWIN_DIVERGENCE}


def test_ids_are_stable_for_a_run_and_change_with_the_run() -> None:
    first = violation_findings(_violations(), run_id="run-a", subject=SUBJECT, metric="m")
    again = violation_findings(_violations(), run_id="run-a", subject=SUBJECT, metric="m")
    other = violation_findings(_violations(), run_id="run-b", subject=SUBJECT, metric="m")
    assert [f.finding_id for f in first] == [f.finding_id for f in again]
    assert {f.finding_id for f in first}.isdisjoint({f.finding_id for f in other})
    assert len(finding_id(FindingKind.SPC_RULE_VIOLATION, SUBJECT, "we.1", 1.0, "r")) == 16


def test_severity_carries_shape_and_label() -> None:
    marks = [level.mark() for level in FindingSeverity]
    assert [m.ordinal for m in marks] == [0, 1, 2, 3, 4]
    assert len({m.shape for m in marks}) == 5
    assert FindingSeverity.HIGH.mark().label == "High"


def test_sorting_is_total_and_severity_first() -> None:
    findings = violation_findings(_violations(), run_id="run-a", subject=SUBJECT, metric="m")
    ordered = sort_findings(reversed(findings))
    assert ordered == sort_findings(findings)
    ordinals = [f.severity.ordinal for f in ordered]
    assert ordinals == sorted(ordinals, reverse=True)


def test_a_finding_serializes_to_json() -> None:
    (finding, *_) = violation_findings(_violations(), run_id="run-a", subject=SUBJECT, metric="m")
    payload = finding.model_dump(mode="json")
    assert payload["schema_version"] == "1.0.0"
    assert payload["severity"]["shape"]
    assert "wall" not in str(sorted(payload))
