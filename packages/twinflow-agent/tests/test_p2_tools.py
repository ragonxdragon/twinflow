"""The four Phase 2 tools, each held to its contract in ai-layer section 5.2.

get_findings, explain_finding, run_capability_report, and run_whatif, for
requirement 7.

Each tool reads its producer through a port, so every test here drives a fake
producer that hands over exactly the shape the real one does. The claims under
test are the tool's own: the order and paging it imposes, the refusals it makes,
the declared emptiness it reports, and the result model it validates against.
None of them is a statistic, because the tool computes none.
"""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from twinflow.agent.autonomy import AutonomyTier
from twinflow.agent.tools import (
    EXPLAIN_FINDING,
    GET_FINDINGS,
    INCIDENT_MEMORY_REQUIREMENT,
    QUERY_METRIC,
    RUN_CAPABILITY_REPORT,
    RUN_WHATIF,
    TOP_SUBJECTS,
    WHATIF_KPI_TABLE,
    ArtifactSink,
    CapabilityEngine,
    CapabilityReport,
    CapabilityRequest,
    DirectoryArtifactSink,
    FindingExplanation,
    FindingRecord,
    FindingRef,
    FindingsPage,
    FindingsQuery,
    FindingsSource,
    IncidentMemory,
    JsonPatchOp,
    KpiDelta,
    SideEffect,
    SpecLimitsOverride,
    TimeWindow,
    ToolError,
    ToolResult,
    ToolSpecError,
    WhatIfRequest,
    WhatIfResult,
    WhatIfRunner,
    build_default_registry,
    explain_finding,
    get_findings,
    run_capability_report,
    run_whatif,
)
from twinflow.agent.trace import ExecutionTrace

METRICS = "profiles/starter_dc.metrics.yaml"
WINDOW = TimeWindow(start_sim_ticks=0, end_sim_ticks=3_600_000_000)
SEVERITY = {
    "INFO": (0, "circle"),
    "LOW": (1, "square"),
    "MEDIUM": (2, "diamond"),
    "HIGH": (3, "triangle"),
    "CRITICAL": (4, "octagon"),
}


def finding(
    finding_id: str,
    *,
    kind: str = "SPC_RULE_VIOLATION",
    level: str = "HIGH",
    producer_id: str = "lss.spc",
    detected: float | None = 10.0,
    start_index: int = 0,
    evidence: dict[str, Any] | None = None,
    next_tools: tuple[str, ...] = ("run_gage_rr",),
) -> dict[str, Any]:
    """One finding/v1 record, as `twinflow.lss.Finding.model_dump` spells it."""
    ordinal, shape = SEVERITY[level]
    return {
        "schema_version": "1.0.0",
        "finding_id": finding_id,
        "run_id": "run-0",
        "producer_id": producer_id,
        "kind": kind,
        "subject": {"type": "metric", "value": "twin.flow.cycle_time_seconds"},
        "detected_sim_time": detected,
        "evidence_window": {
            "start_index": start_index,
            "end_index": start_index + 7,
            "start_sim_time": None,
            "end_sim_time": detected,
            "n_points": 8,
            "query_result_id": "r0001-abcdef012345",
        },
        "severity": {"level": level, "ordinal": ordinal, "shape": shape, "label": level.title()},
        "confidence": 1.0,
        "rationalization_id": None,
        "evidence": evidence
        if evidence is not None
        else {
            "kind": "spc_violation",
            "stream": "observed",
            "rule_id": "we.1",
            "chart_id": "chart-imr-1",
            "fit_id": "fit-1",
            "direction": "up",
            "limits": {"ucl": 12.5, "cl": 10.0, "lcl": 7.5},
            "points": [[3, 10.0, 13.1, 3.4]],
            "open": False,
        },
        "suggested_next_tool": [{"tool": t, "args": {}, "reason": "next"} for t in next_tools],
        "state": "NEW",
    }


class FakeFindings:
    """A findings source holding one run's records, recording what it was asked."""

    def __init__(self, records: list[dict[str, Any]]) -> None:
        self.records = records
        self.windows: list[TimeWindow | None] = []

    def findings(self, window: TimeWindow | None) -> list[dict[str, Any]]:
        self.windows.append(window)
        return list(self.records)


RECORDS = [
    finding("000000000000000a", level="LOW", detected=5.0),
    finding("000000000000000b", level="CRITICAL", detected=50.0, producer_id="vision.cv"),
    finding("000000000000000c", level="HIGH", detected=20.0),
    finding("000000000000000d", level="HIGH", detected=20.0, start_index=3),
    finding(
        "000000000000000e",
        kind="CAPABILITY_SHORTFALL",
        level="HIGH",
        producer_id="lss.capability",
        detected=None,
        evidence={"kind": "capability", "metric": "twin.flow.cycle_time_seconds", "cpk": 0.8},
        next_tools=("run_spc",),
    ),
]


def query(**overrides: object) -> FindingsQuery:
    kwargs: dict[str, object] = {"window": WINDOW}
    kwargs.update(overrides)
    return FindingsQuery.model_validate(kwargs)


# --------------------------------------------------------------------------
# get_findings
# --------------------------------------------------------------------------


def test_get_findings_orders_by_severity_then_time_then_evidence_start_then_id():
    """The order twinflow.lss.sort_findings uses, applied here so two sources
    holding the same findings in different orders answer identically (D-03)."""
    forward = get_findings(query(), source=FakeFindings(RECORDS))
    backward = get_findings(query(), source=FakeFindings(list(reversed(RECORDS))))
    ids = [f.finding_id for f in forward.findings]
    assert ids == [
        "000000000000000b",
        "000000000000000c",
        "000000000000000d",
        "000000000000000e",
        "000000000000000a",
    ]
    assert forward == backward
    assert forward.total_matching == 5
    assert forward.next_cursor is None


def test_get_findings_passes_the_window_to_the_source():
    source = FakeFindings(RECORDS)
    get_findings(query(), source=source)
    assert source.windows == [WINDOW]


def test_get_findings_filters_by_kind_severity_and_subsystem():
    source = FakeFindings(RECORDS)
    by_kind = get_findings(query(type="CAPABILITY_SHORTFALL"), source=source)
    assert [f.finding_id for f in by_kind.findings] == ["000000000000000e"]

    by_floor = get_findings(query(severity_min="HIGH"), source=source)
    assert {f.severity for f in by_floor.findings} == {"HIGH", "CRITICAL"}
    assert by_floor.total_matching == 4

    by_subsystem = get_findings(query(subsystem="vision"), source=source)
    assert [f.finding_id for f in by_subsystem.findings] == ["000000000000000b"]


def test_get_findings_pages_with_a_cursor_that_names_a_finding():
    source = FakeFindings(RECORDS)
    first = get_findings(query(limit=2), source=source)
    assert [f.finding_id for f in first.findings] == ["000000000000000b", "000000000000000c"]
    assert first.next_cursor == "000000000000000c"

    second = get_findings(query(limit=2, cursor=first.next_cursor), source=source)
    assert [f.finding_id for f in second.findings] == ["000000000000000d", "000000000000000e"]

    third = get_findings(query(limit=2, cursor=second.next_cursor), source=source)
    assert [f.finding_id for f in third.findings] == ["000000000000000a"]
    assert third.next_cursor is None
    assert {first.total_matching, second.total_matching, third.total_matching} == {5}


def test_get_findings_carries_evidence_refs_and_the_suggested_next_tool():
    page = get_findings(query(type="SPC_RULE_VIOLATION", limit=1), source=FakeFindings(RECORDS))
    row = page.findings[0]
    assert [(r.kind, r.id) for r in row.evidence_refs] == [
        ("query_result", "r0001-abcdef012345"),
        ("chart", "chart-imr-1"),
        ("fit", "fit-1"),
    ]
    assert [t.tool for t in row.suggested_next_tool] == ["run_gage_rr"]


def _at(finding_id: str, station: str, level: str) -> dict[str, Any]:
    record = finding(finding_id, level=level)
    record["subject"] = {"type": "station_id", "value": station}
    return record


def test_get_findings_counts_every_match_and_not_the_page():
    """A count the tool does not return is a count the answer may not state, and
    a count of the page would be wrong the moment there is a second one."""
    records = [
        _at("000000000000000a", "putaway-01", "MEDIUM"),
        _at("000000000000000b", "inbound-line-01", "MEDIUM"),
        _at("000000000000000c", "inbound-line-01", "LOW"),
    ]
    page = get_findings(query(limit=1), source=FakeFindings(records))

    assert len(page.findings) == 1
    assert page.counts_by_severity == {"MEDIUM": 2, "LOW": 1}
    assert list(page.counts_by_severity) == ["MEDIUM", "LOW"]
    assert [(s.subject.value, s.findings) for s in page.top_subjects] == [
        ("inbound-line-01", 2),
        ("putaway-01", 1),
    ]
    assert page.distinct_subjects == 2


def test_get_findings_counts_only_what_the_filter_keeps():
    page = get_findings(query(severity_min="HIGH"), source=FakeFindings(RECORDS))
    assert page.counts_by_severity == {"CRITICAL": 1, "HIGH": 3}


def test_get_findings_bounds_the_subjects_it_lists_and_says_how_many_there_are():
    records = [_at(f"{n:016x}", f"station-{n:02d}", "LOW") for n in range(TOP_SUBJECTS + 2)]
    page = get_findings(query(), source=FakeFindings(list(reversed(records))))
    assert [s.subject.value for s in page.top_subjects] == [
        f"station-{n:02d}" for n in range(TOP_SUBJECTS)
    ]
    assert page.distinct_subjects == TOP_SUBJECTS + 2


def test_a_findings_page_whose_counts_miss_its_total_is_refused():
    page = get_findings(query(), source=FakeFindings(RECORDS))
    with pytest.raises(ValidationError, match="severity counts"):
        FindingsPage.model_validate({**page.model_dump(), "counts_by_severity": {"LOW": 1}})


def test_a_digest_names_the_rule_and_the_cases_behind_the_finding():
    evidence = {
        "kind": "spc_violation",
        "rule_id": "we.4",
        "rule_statement": "eight points in a row on one side of the center line",
        "direction": "up",
        "case_ids": ["PLT-0007", "PLT-0008"],
    }
    source = FakeFindings([finding("000000000000000a", evidence=evidence)])
    row = get_findings(query(), source=source).findings[0]
    assert row.rule_id == "we.4"
    assert row.rule_statement == evidence["rule_statement"]
    assert row.direction == "up"
    assert row.case_ids == ("PLT-0007", "PLT-0008")


def test_a_digest_of_a_finding_no_rule_raised_leaves_the_rule_absent():
    page = get_findings(query(type="CAPABILITY_SHORTFALL"), source=FakeFindings(RECORDS))
    row = page.findings[0]
    assert (row.rule_id, row.rule_statement, row.direction, row.case_ids) == (None, None, None, ())


def test_get_findings_refuses_a_cursor_from_another_query():
    with pytest.raises(ToolError, match="cursor"):
        get_findings(query(cursor="ffffffffffffffff"), source=FakeFindings(RECORDS))


def test_get_findings_refuses_two_records_under_one_id():
    duplicated = [*RECORDS, finding("000000000000000a", level="HIGH")]
    with pytest.raises(ToolError, match="more than once"):
        get_findings(query(), source=FakeFindings(duplicated))


def test_get_findings_refuses_a_record_outside_finding_v1():
    wrong_major = finding("000000000000000a")
    wrong_major["schema_version"] = "2.0.0"
    with pytest.raises(ValidationError):
        get_findings(query(), source=FakeFindings([wrong_major]))

    lying_severity = finding("000000000000000a")
    lying_severity["severity"]["ordinal"] = 0
    with pytest.raises(ValidationError):
        get_findings(query(), source=FakeFindings([lying_severity]))


@pytest.mark.parametrize(
    "bad",
    [
        {"limit": 0},
        {"limit": 501},
        {"type": "spc_rule_violation"},
        {"severity_min": "SEVERE"},
        {"cursor": "not-a-finding-id"},
        {"subsytem": "lss"},
    ],
)
def test_get_findings_args_refuse_a_malformed_call(bad):
    with pytest.raises(ValidationError):
        query(**bad)


# --------------------------------------------------------------------------
# explain_finding
# --------------------------------------------------------------------------


def test_explain_finding_returns_the_rule_the_chart_and_the_next_tool():
    out = explain_finding(FindingRef(finding_id="000000000000000c"), source=FakeFindings(RECORDS))
    assert out.rule_id == "we.1"
    assert out.chart_state is not None
    assert out.chart_state.chart_id == "chart-imr-1"
    assert out.chart_state.limits == {"cl": 10.0, "lcl": 7.5, "ucl": 12.5}
    assert out.evidence_window.n_points == 8
    assert out.recommended_next_tool is not None
    assert out.recommended_next_tool.tool == "run_gage_rr"
    assert out.sop_clause is None


def test_explain_finding_before_incident_memory_declares_its_emptiness():
    """Section 5.2: present, empty, awaiting_subsystem, required_by E27."""
    out = explain_finding(FindingRef(finding_id="000000000000000e"), source=FakeFindings(RECORDS))
    assert out.similar_cases == ()
    assert out.memory_status == "awaiting_subsystem"
    assert out.required_by == INCIDENT_MEMORY_REQUIREMENT == "E27"
    assert out.chart_state is None
    assert out.rule_id == "CAPABILITY_SHORTFALL"


class FakeMemory:
    def __init__(self, cases: list[dict[str, Any]]) -> None:
        self.cases = cases

    def similar(self, finding: FindingRecord) -> list[dict[str, Any]]:
        return list(self.cases)


def test_explain_finding_with_memory_changes_the_status_and_never_the_shape():
    ref = FindingRef(finding_id="000000000000000c")
    cases = [
        {"case_id": "case-2", "finding_kind": "SPC_RULE_VIOLATION", "similarity": 0.6,
         "resolution": "recalibrated the scale"},
        {"case_id": "case-1", "finding_kind": "SPC_RULE_VIOLATION", "similarity": 0.9,
         "resolution": "replaced the belt"},
    ]  # fmt: skip
    populated = explain_finding(ref, source=FakeFindings(RECORDS), memory=FakeMemory(cases))
    empty = explain_finding(ref, source=FakeFindings(RECORDS), memory=FakeMemory([]))
    absent = explain_finding(ref, source=FakeFindings(RECORDS))

    assert populated.memory_status == "populated"
    assert [c.case_id for c in populated.similar_cases] == ["case-1", "case-2"]
    assert empty.memory_status == "empty" and empty.required_by is None
    assert set(populated.model_dump()) == set(empty.model_dump()) == set(absent.model_dump())


def test_explain_finding_reads_the_sop_clause_when_one_applies():
    sop = finding(
        "00000000000000ff",
        kind="SOP_VIOLATION",
        evidence={"kind": "sop", "rule_id": "sop.dock.4", "sop_clause": "SOP-12 section 3.1"},
    )
    out = explain_finding(FindingRef(finding_id="00000000000000ff"), source=FakeFindings([sop]))
    assert out.sop_clause == "SOP-12 section 3.1"
    assert out.rule_id == "sop.dock.4"


def test_explain_finding_refuses_an_id_the_run_never_raised_and_names_the_nearest():
    with pytest.raises(ToolError) as excinfo:
        explain_finding(FindingRef(finding_id="000000000000000f"), source=FakeFindings(RECORDS))
    assert "000000000000000" in str(excinfo.value)


def test_explain_finding_args_refuse_a_malformed_id():
    with pytest.raises(ValidationError):
        FindingRef.model_validate({"finding_id": "F-1"})
    with pytest.raises(ValidationError):
        FindingRef.model_validate({"finding_id": "000000000000000a", "verbose": True})


def test_an_explanation_cannot_claim_memory_it_does_not_have():
    base = explain_finding(
        FindingRef(finding_id="000000000000000c"), source=FakeFindings(RECORDS)
    ).model_dump()
    case = {"case_id": "c", "finding_kind": "SPC_RULE_VIOLATION", "similarity": 1.0,
            "resolution": "r"}  # fmt: skip
    for bad in (
        {"memory_status": "awaiting_subsystem", "required_by": None},
        {"memory_status": "awaiting_subsystem", "similar_cases": [case]},
        {"memory_status": "populated", "required_by": None, "similar_cases": []},
        {"memory_status": "empty", "required_by": "E27"},
    ):
        with pytest.raises(ValidationError):
            FindingExplanation.model_validate({**base, **bad})


# --------------------------------------------------------------------------
# run_capability_report
# --------------------------------------------------------------------------


def capability_payload(**overrides: Any) -> dict[str, Any]:
    """The fields of `twinflow.lss.CapabilityResult` the headline quotes, plus
    some it does not, which the tool drops."""
    payload: dict[str, Any] = {
        "spec": {"metric": "twin.flow.cycle_time_seconds", "lsl": 8.0, "usl": 20.0,
                 "target": None, "unit": "s", "derivation": "facility.yaml"},
        "n": 50,
        "mean": 16.0,
        "sigma_within": 2.0,
        "sigma_within_method": "mr_d2",
        "sigma_overall": 2.1,
        "cp": 1.0,
        "cpk": 0.6667,
        "cpu": 0.6667,
        "cpl": 1.3333,
        "pp": 0.9524,
        "ppk": 0.6349,
        "ppm": {
            "observed": {"below_lsl": 0.0, "above_usl": 20000.0, "total": 20000.0},
            "expected_within": {"below_lsl": 32.0, "above_usl": 22750.0, "total": 22782.0},
            "expected_overall": {"below_lsl": 70.0, "above_usl": 28717.0, "total": 28787.0},
        },
        "cpk_ci": {"lower": 0.52, "upper": 0.81, "level": 0.95, "method": "bissell_1990"},
        "cpk_target": 1.33,
        "sigma_level_shifted": 3.5,
        "n_required": None,
        "stability": "stable",
        "verdict": "shortfall",
    }  # fmt: skip
    payload.update(overrides)
    return payload


class FakeCapability:
    def __init__(self, payload: dict[str, Any] | None = None) -> None:
        self.payload = payload or capability_payload()
        self.asked: list[tuple[str, TimeWindow, SpecLimitsOverride | None]] = []

    def capability(
        self, metric: str, window: TimeWindow, spec_limits: SpecLimitsOverride | None
    ) -> dict[str, Any]:
        self.asked.append((metric, window, spec_limits))
        return self.payload


def capability_request(**overrides: object) -> CapabilityRequest:
    kwargs: dict[str, object] = {"metric": "twin.flow.cycle_time_seconds", "window": WINDOW}
    kwargs.update(overrides)
    return CapabilityRequest.model_validate(kwargs)


def test_run_capability_report_writes_the_artifact_and_returns_the_headline(repo_root, tmp_path):
    engine = FakeCapability()
    out = run_capability_report(
        capability_request(),
        engine=engine,
        sink=DirectoryArtifactSink(tmp_path),
        metrics_path=repo_root / METRICS,
    )
    assert out.metric.id == "twin.flow.cycle_time_seconds"
    assert out.headline.cpk == 0.6667
    assert out.headline.cpk_ci.upper == 0.81
    assert out.headline.ppm_observed_total == 20000.0
    assert out.headline.verdict == "shortfall"
    assert (out.headline.lsl, out.headline.usl) == (8.0, 20.0)

    artifact = Path(out.artifact_path)
    assert artifact.is_file() and artifact.is_relative_to(tmp_path)
    body = json.loads(artifact.read_text(encoding="utf-8"))
    assert body["headline"]["cpk"] == 0.6667
    assert engine.asked == [("twin.flow.cycle_time_seconds", WINDOW, None)]


def test_run_capability_report_is_a_function_of_its_inputs(repo_root, tmp_path):
    """The artifact name is its digest, so a re-run writes the same bytes to the
    same path, and the markdown form differs from the json form."""
    sink = DirectoryArtifactSink(tmp_path)
    engine = FakeCapability()

    def report(request: CapabilityRequest) -> CapabilityReport:
        return run_capability_report(
            request, engine=engine, sink=sink, metrics_path=repo_root / METRICS
        )

    a = report(capability_request())
    b = report(capability_request())
    md = report(capability_request(format="markdown"))
    assert a == b
    assert md.artifact_path.endswith(".md") and md.artifact_sha256 != a.artifact_sha256
    assert "| cpk | 0.6667 |" in Path(md.artifact_path).read_text(encoding="utf-8")


def test_run_capability_report_passes_spec_limits_and_holds_the_engine_to_them(repo_root, tmp_path):
    limits = {"lsl": 8.0, "usl": 20.0}
    engine = FakeCapability()
    run_capability_report(
        capability_request(spec_limits=limits),
        engine=engine,
        sink=DirectoryArtifactSink(tmp_path),
        metrics_path=repo_root / METRICS,
    )
    assert engine.asked[0][2] == SpecLimitsOverride(lsl=8.0, usl=20.0)

    with pytest.raises(ToolError, match="limits"):
        run_capability_report(
            capability_request(spec_limits={"lsl": 9.0, "usl": 20.0}),
            engine=engine,
            sink=DirectoryArtifactSink(tmp_path),
            metrics_path=repo_root / METRICS,
        )


def test_run_capability_report_refuses_a_metric_the_registry_does_not_declare(repo_root, tmp_path):
    engine = FakeCapability()
    with pytest.raises(ToolError) as excinfo:
        run_capability_report(
            capability_request(metric="twin.flow.cycle_time_secs"),
            engine=engine,
            sink=DirectoryArtifactSink(tmp_path),
            metrics_path=repo_root / METRICS,
        )
    assert "twin.flow.cycle_time_seconds" in str(excinfo.value)
    assert engine.asked == []


def test_run_capability_report_refuses_an_answer_about_another_metric(repo_root, tmp_path):
    other = capability_payload(spec={"metric": "twin.flow.work_in_process", "usl": 9.0})
    with pytest.raises(ToolError, match="answered for"):
        run_capability_report(
            capability_request(),
            engine=FakeCapability(other),
            sink=DirectoryArtifactSink(tmp_path),
            metrics_path=repo_root / METRICS,
        )


def test_run_capability_report_refuses_an_engine_payload_missing_a_headline_number(
    repo_root, tmp_path
):
    payload = capability_payload()
    del payload["cpk_ci"]
    with pytest.raises(ValidationError):
        run_capability_report(
            capability_request(),
            engine=FakeCapability(payload),
            sink=DirectoryArtifactSink(tmp_path),
            metrics_path=repo_root / METRICS,
        )


@pytest.mark.parametrize(
    "bad",
    [
        {"spec_limits": {"target": 3.0}},
        {"spec_limits": {"lsl": 20.0, "usl": 8.0}},
        {"spec_limits": {"lsl": 8.0, "usl": 20.0, "target": 25.0}},
        {"format": "pdf"},
        {"metric": "CycleTime"},
    ],
)
def test_run_capability_report_args_refuse_a_malformed_call(bad):
    with pytest.raises(ValidationError):
        capability_request(**bad)


def test_the_directory_sink_refuses_a_path_that_leaves_it(tmp_path):
    with pytest.raises(ToolError):
        DirectoryArtifactSink(tmp_path).write("../escape.json", b"{}")


# --------------------------------------------------------------------------
# run_whatif
# --------------------------------------------------------------------------

PATCH = [{"op": "replace", "path": "/stations/dock_3/portals", "value": 2}]


def whatif_request(**overrides: object) -> WhatIfRequest:
    kwargs: dict[str, object] = {
        "config_change": PATCH,
        "horizon": 86_400_000_000,
        "replications": 10,
        "seed": 7,
    }
    kwargs.update(overrides)
    return WhatIfRequest.model_validate(kwargs)


def whatif_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "kpi_deltas": [
            {
                "metric": "twin.throughput.units_per_hour",
                "status": "measured",
                "value": "41.5",
                "interval": {"lower": "30.2", "upper": "52.8", "level": "0.95"},
                "required_by": None,
            }
        ],
        "test": {
            "test": "paired_t",
            "paired": True,
            "test_choice_reason": "R-PAIRED-T: every shared stream's draw counts match",
            "statistic": 7.91,
            "p_value": 0.00002,
            "alpha": 0.05,
            "effect_size_name": "hedges_g",
            "effect_size": 2.4,
            "estimate_ci": {"lower": "30.2", "upper": "52.8", "level": "0.95"},
            "decision": "reject",
            "verdict_sentence": "The variant raises throughput.",
        },
        "replications": 10,
        "seed": 7,
        "surrogate_status": "not_requested",
    }
    payload.update(overrides)
    return payload


class FakeRunner:
    def __init__(self, payload: dict[str, Any] | None = None) -> None:
        self.payload = payload or whatif_payload()
        self.requests: list[WhatIfRequest] = []

    def run(self, request: WhatIfRequest) -> dict[str, Any]:
        self.requests.append(request)
        return self.payload


def test_run_whatif_reports_the_engine_verdict_and_completes_the_kpi_table():
    runner = FakeRunner()
    out = run_whatif(whatif_request(), runner=runner)
    assert out.test is not None
    assert out.test.test == "paired_t" and out.test.decision == "reject"
    assert out.test.p_value == 0.00002
    by_metric = {d.metric: d for d in out.kpi_deltas}
    assert by_metric["twin.throughput.units_per_hour"].value == Decimal("41.5")
    assert [d.metric for d in out.kpi_deltas] == sorted(by_metric)
    assert runner.requests[0].config_change[0].as_rfc6902() == PATCH[0]


def test_kpi_delta_coverage():
    """Section 5.2: every metric in the KPI table resolves to a record in one of
    the two states, never to a missing key and never to a zero."""
    out = run_whatif(whatif_request(), runner=FakeRunner())
    by_metric = {d.metric: d for d in out.kpi_deltas}
    assert set(WHATIF_KPI_TABLE) <= set(by_metric)
    for metric, required_by in WHATIF_KPI_TABLE.items():
        delta = by_metric[metric]
        if delta.status == "awaiting_subsystem":
            assert delta.value is None and delta.interval is None
            assert delta.required_by == required_by
        else:
            assert delta.value is not None
    assert by_metric["twin.operator.utilization"].required_by == "E6"
    assert by_metric["twin.energy.kwh_per_pallet"].required_by == "E7"


LEVELS = {
    "baseline_mean": "1950.05",
    "variant_mean": "1991.55",
    "baseline_at_seed": "1948",
    "variant_at_seed": "1990",
}


def measured_delta(**overrides: Any) -> dict[str, Any]:
    delta = {**whatif_payload()["kpi_deltas"][0], **LEVELS}
    delta.update(overrides)
    return delta


def test_run_whatif_reports_the_level_before_and_after_beside_the_change():
    """Section 5.2 asks for before and after. A question about what the KPI
    would be is answered from these, never by adding the change to a number
    read from another call."""
    out = run_whatif(
        whatif_request(), runner=FakeRunner(whatif_payload(kpi_deltas=[measured_delta()]))
    )

    delta = next(d for d in out.kpi_deltas if d.status == "measured")
    assert (delta.baseline_mean, delta.variant_mean) == (Decimal("1950.05"), Decimal("1991.55"))
    assert (delta.baseline_at_seed, delta.variant_at_seed) == (Decimal("1948"), Decimal("1990"))
    assert all(level is None for d in out.kpi_deltas if d is not delta for level in d.levels)


def test_a_delta_reports_all_four_levels_or_none():
    with pytest.raises(ValidationError, match="all four"):
        KpiDelta.model_validate(measured_delta(variant_at_seed=None))
    with pytest.raises(ValidationError, match="finite number"):
        KpiDelta.model_validate(measured_delta(variant_mean="NaN"))
    with pytest.raises(ValidationError, match="reports no level"):
        KpiDelta.model_validate(
            {
                "metric": "twin.operator.utilization",
                "status": "awaiting_subsystem",
                "value": None,
                "interval": None,
                "required_by": "E6",
                **LEVELS,
            }
        )


def unchanged_payload(**overrides: Any) -> dict[str, Any]:
    same = {"baseline_mean": "560", "variant_mean": "560"}
    same |= {"baseline_at_seed": "560", "variant_at_seed": "560"}
    payload = whatif_payload(
        kpi_deltas=[measured_delta(value="0", interval=None, **same)],
        test=None,
        test_note="throughput was the same in both arms of all 10 replications",
    )
    payload.update(overrides)
    return payload


def test_a_change_that_moved_nothing_is_a_measured_zero_with_no_test():
    """Identical arms leave the engine no variance to test. The result says
    that, and still answers what the KPI would be: the same."""
    out = run_whatif(whatif_request(), runner=FakeRunner(unchanged_payload()))

    delta = next(d for d in out.kpi_deltas if d.status == "measured")
    assert out.test is None and "same in both arms" in (out.test_note or "")
    assert delta.value == Decimal(0) and delta.interval is None
    assert delta.variant_at_seed == Decimal("560")


def test_run_whatif_gives_a_measured_kpi_the_governed_unit():
    """A level with no unit is a bare number: an answer that quoted it said
    560.0 and not 560.0 per hour."""
    units = {"twin.throughput.units_per_hour": "1/hour", "twin.operator.utilization": "ratio"}
    out = run_whatif(whatif_request(), runner=FakeRunner(), units=units)
    by_metric = {d.metric: d for d in out.kpi_deltas}
    assert by_metric["twin.throughput.units_per_hour"].unit == "1/hour"
    assert by_metric["twin.operator.utilization"].unit is None

    own = FakeRunner(whatif_payload(kpi_deltas=[measured_delta(unit="pallet/h")]))
    declared = run_whatif(whatif_request(), runner=own, units=units)
    assert next(d for d in declared.kpi_deltas if d.status == "measured").unit == "pallet/h"

    plain = run_whatif(whatif_request(), runner=FakeRunner())
    assert all(d.unit is None for d in plain.kpi_deltas)


def test_the_trace_holds_each_what_if_level_in_the_kpi_unit(repo_root):
    registry = build_default_registry(
        metrics_path=repo_root / METRICS,
        whatif=FakeRunner(whatif_payload(kpi_deltas=[measured_delta()])),
    )
    args = {"config_change": PATCH, "horizon": 86_400_000_000, "replications": 10, "seed": 7}
    trace = ExecutionTrace()
    trace.record_tool(registry.invoke(registry.bind(RUN_WHATIF, args), tier=AutonomyTier.L1))

    units = {n.path: n.unit for n in trace.numerals()}
    kpi = "kpi_deltas[2]"
    for part in ("value", "interval.lower", "baseline_mean", "variant_mean", "variant_at_seed"):
        assert units[f"{kpi}.{part}"] == "1/hour", part
    assert units["replications"] is None and units["seed"] is None


def rank_test(**overrides: Any) -> dict[str, Any]:
    """A verdict from a test that reports no interval and no effect size."""
    verdict = {
        **whatif_payload()["test"],
        "test": "mann_whitney",
        "effect_size_name": None,
        "effect_size": None,
        "estimate_ci": None,
        "not_reported": ["effect_size", "estimate_ci"],
    }
    verdict.update(overrides)
    return verdict


def test_a_verdict_names_each_part_its_test_did_not_report():
    """A rank test reports no interval on the estimate. The levels are measured
    all the same, so the result carries them and the verdict says what is
    missing, in place of a refusal of the whole what-if."""
    payload = whatif_payload(kpi_deltas=[measured_delta(interval=None)], test=rank_test())
    out = run_whatif(whatif_request(), runner=FakeRunner(payload))

    assert out.test is not None
    assert out.test.not_reported == ("effect_size", "estimate_ci")
    assert out.test.estimate_ci is None and out.test.effect_size is None
    delta = next(d for d in out.kpi_deltas if d.status == "measured")
    assert delta.variant_at_seed == Decimal("1990") and delta.interval is None


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"not_reported": ["effect_size"]}, "estimate_ci is reported, or it is named"),
        ({"not_reported": []}, "is reported, or it is named"),
        ({"effect_size": 0.4}, "an effect size carries its name"),
        (
            {"not_reported": ["estimate_ci", "estimate_ci", "effect_size"]},
            "names a part twice",
        ),
    ],
)
def test_a_part_of_the_verdict_is_reported_or_named_absent(overrides, message):
    with pytest.raises(ValidationError, match=message):
        WhatIfResult.model_validate(whatif_payload(test=rank_test(**overrides)))
    named_and_present = {**whatif_payload()["test"], "not_reported": ["estimate_ci"]}
    with pytest.raises(ValidationError, match="estimate_ci is reported, or it is named"):
        WhatIfResult.model_validate(whatif_payload(test=named_and_present))


def test_a_what_if_reports_its_verdict_or_says_why_no_test_ran():
    with pytest.raises(ValidationError, match="says why no test ran"):
        WhatIfResult.model_validate(unchanged_payload(test_note=None))
    with pytest.raises(ValidationError, match="says why no test ran"):
        WhatIfResult.model_validate(whatif_payload(test_note="a note beside a verdict"))
    with pytest.raises(ValidationError, match="reports no change"):
        WhatIfResult.model_validate(
            unchanged_payload(kpi_deltas=[measured_delta(value="41.5", interval=None)])
        )


def test_a_kpi_awaiting_its_subsystem_cannot_carry_a_zero():
    with pytest.raises(ValidationError):
        KpiDelta(
            metric="twin.operator.utilization",
            status="awaiting_subsystem",
            value=Decimal(0),
            interval=None,
            required_by="E6",
        )


def test_run_whatif_refuses_a_runner_that_left_out_a_kpi_the_sim_produces():
    with pytest.raises(ToolError, match="left out"):
        run_whatif(whatif_request(), runner=FakeRunner(whatif_payload(kpi_deltas=[])))


def test_run_whatif_refuses_an_answer_to_a_different_question():
    with pytest.raises(ToolError, match="seed"):
        run_whatif(whatif_request(seed=8), runner=FakeRunner())


def test_run_whatif_never_ignores_use_surrogate():
    """Section 5.2: with no surrogate registered the tool says unavailable with
    required_by E28; it does not quietly run as if the flag were off."""
    with pytest.raises(ToolError, match="use_surrogate"):
        run_whatif(whatif_request(use_surrogate=True), runner=FakeRunner())

    unavailable = whatif_payload(surrogate_status="unavailable", surrogate_required_by="E28")
    out = run_whatif(whatif_request(use_surrogate=True), runner=FakeRunner(unavailable))
    assert out.surrogate_status == "unavailable" and out.surrogate_required_by == "E28"

    with pytest.raises(ValidationError):
        WhatIfResult.model_validate(whatif_payload(surrogate_status="confirmed"))


@pytest.mark.parametrize(
    "bad",
    [
        {"config_change": []},
        {"config_change": [{"op": "replace", "path": "/a"}]},
        {"config_change": [{"op": "remove", "path": "/a", "value": 1}]},
        {"config_change": [{"op": "move", "path": "/a"}]},
        {"config_change": [{"op": "merge", "path": "/a", "value": 1}]},
        {"config_change": [{"op": "add", "path": "a", "value": 1}]},
        {"replications": 1},
        {"horizon": 0},
        {"seed": -1},
        {"use_surogate": True},
    ],
)
def test_run_whatif_args_refuse_a_malformed_call(bad):
    with pytest.raises(ValidationError):
        whatif_request(**bad)


def test_a_json_patch_null_value_is_a_value():
    op = JsonPatchOp.model_validate({"op": "add", "path": "/a", "value": None})
    assert op.as_rfc6902() == {"op": "add", "path": "/a", "value": None}
    move = JsonPatchOp.model_validate({"op": "move", "path": "/b", "from": "/a"})
    assert move.as_rfc6902() == {"op": "move", "path": "/b", "from": "/a"}


# --------------------------------------------------------------------------
# The registry
# --------------------------------------------------------------------------


@pytest.fixture
def full_registry(repo_root, tmp_path):
    return build_default_registry(
        metrics_path=repo_root / METRICS,
        findings=FakeFindings(RECORDS),
        capability=FakeCapability(),
        artifacts=DirectoryArtifactSink(tmp_path),
        whatif=FakeRunner(),
    )


def test_the_fakes_satisfy_the_ports(tmp_path):
    assert isinstance(FakeFindings([]), FindingsSource)
    assert isinstance(FakeMemory([]), IncidentMemory)
    assert isinstance(FakeCapability(), CapabilityEngine)
    assert isinstance(DirectoryArtifactSink(tmp_path), ArtifactSink)
    assert isinstance(FakeRunner(), WhatIfRunner)


def test_each_tool_is_registered_with_its_producer_and_not_without_it(repo_root, full_registry):
    bare = build_default_registry(metrics_path=repo_root / METRICS)
    assert bare.names() == (QUERY_METRIC,)
    assert full_registry.names() == tuple(
        sorted([QUERY_METRIC, GET_FINDINGS, EXPLAIN_FINDING, RUN_CAPABILITY_REPORT, RUN_WHATIF])
    )
    assert full_registry.allowed(AutonomyTier.L1) == full_registry.names()


def test_a_producer_without_what_it_needs_is_refused_at_build(repo_root):
    with pytest.raises(ToolSpecError, match="artifact sink"):
        build_default_registry(metrics_path=repo_root / METRICS, capability=FakeCapability())
    with pytest.raises(ToolSpecError, match="findings source"):
        build_default_registry(metrics_path=repo_root / METRICS, incident_memory=FakeMemory([]))


def test_run_whatif_is_a_budgeted_l1_simulation_and_the_others_are_side_effect_free(
    full_registry,
):
    """Section 5.2's table: the simulate tool is L1 with sim_budget per_whatif."""
    whatif = full_registry.spec(RUN_WHATIF)
    assert (whatif.tier, whatif.side_effects, whatif.sim_budget) == (
        AutonomyTier.L1,
        SideEffect.SIMULATE,
        "per_whatif",
    )
    for name in (GET_FINDINGS, EXPLAIN_FINDING, RUN_CAPABILITY_REPORT):
        spec = full_registry.spec(name)
        assert (spec.tier, spec.side_effects, spec.sim_budget) == (
            AutonomyTier.L1,
            SideEffect.NONE,
            None,
        )


def test_every_new_tool_publishes_a_closed_args_schema_and_a_citable_result(full_registry):
    schemas = full_registry.json_schemas()
    for name in (GET_FINDINGS, EXPLAIN_FINDING, RUN_CAPABILITY_REPORT, RUN_WHATIF):
        assert schemas[name]["args"]["additionalProperties"] is False
        assert "result_ids" in schemas[name]["result"]["properties"]
    explanation = schemas[EXPLAIN_FINDING]["result"]["properties"]
    assert {"similar_cases", "memory_status", "required_by"} <= set(explanation)


@pytest.mark.parametrize(
    ("name", "args", "model"),
    [
        (GET_FINDINGS, {"window": WINDOW.model_dump(), "limit": 2}, FindingsPage),
        (EXPLAIN_FINDING, {"finding_id": "000000000000000c"}, FindingExplanation),
        (
            RUN_CAPABILITY_REPORT,
            {"metric": "twin.flow.cycle_time_seconds", "window": WINDOW.model_dump()},
            CapabilityReport,
        ),
        (
            RUN_WHATIF,
            {"config_change": PATCH, "horizon": 10, "replications": 10, "seed": 7},
            WhatIfResult,
        ),
    ],
)
def test_each_tool_runs_through_the_registry_to_a_validated_result(
    full_registry, name, args, model
):
    result = full_registry.invoke(full_registry.bind(name, args), tier=AutonomyTier.L1)
    assert isinstance(result, ToolResult)
    assert isinstance(result.value, model)
    assert result.result_ids == ()


def test_a_tool_refusal_reaches_the_caller_through_the_registry(full_registry):
    call = full_registry.bind(EXPLAIN_FINDING, {"finding_id": "ffffffffffffffff"})
    with pytest.raises(ToolError):
        full_registry.invoke(call, tier=AutonomyTier.L1)
