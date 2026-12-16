"""The agent's ports read what twinflow-lss actually produces.

twinflow-agent may not import twinflow-lss (boundary rule A1.3), so its tools
declare the shapes they read: finding/v1 for `get_findings` and
`explain_finding`, and the capability result for `run_capability_report`. Each
package's own suite tests one side of that contract against a fixture. This test
is the one place both sides meet, so a field renamed in the statistics is caught
here rather than by the first agent answer that cannot read it.
"""

from __future__ import annotations

from pathlib import Path

from twinflow.agent.tools import (
    CapabilityRequest,
    DirectoryArtifactSink,
    FindingRef,
    FindingsQuery,
    SpecLimitsOverride,
    TimeWindow,
    explain_finding,
    get_findings,
    run_capability_report,
)
from twinflow.lss import (
    SpecLimits,
    SubjectRef,
    capability,
    capability_findings,
    sort_findings,
    violation_findings,
)
from twinflow.lss.spc import ChartSpec, ControlChart

REPO_ROOT = Path(__file__).resolve().parents[1]
METRICS = REPO_ROOT / "profiles" / "starter_dc.metrics.yaml"
METRIC = "twin.flow.cycle_time_seconds"
WINDOW = TimeWindow(start_sim_ticks=0, end_sim_ticks=1_000_000)
SUBJECT = SubjectRef(type="metric", value=METRIC)


def _sample(n: int = 200, mean: float = 10.0) -> list[float]:
    return [mean + (((i * 37) % 101) / 101 + ((i * 53) % 97) / 97 - 1.0) * 2.4 for i in range(n)]


def _lss_findings():
    chart = ControlChart(ChartSpec(chart_id="dock3", chart_type="i_mr", data_type="continuous"))
    fit = chart.from_standard(10.0, 1.0)
    series = [10.0, 14.0, 10.0, 12.5, 12.5, 10.0]
    violations = chart.evaluate(series, fit, sim_times=[float(t) for t in range(100, 106)])
    spc = violation_findings(violations, run_id="run-a", subject=SUBJECT, metric=METRIC)
    result = capability(_sample(), SpecLimits(metric=METRIC, lsl=8.5, usl=11.5))
    return spc + capability_findings(result, run_id="run-a", subject=SUBJECT)


class LssFindings:
    def __init__(self) -> None:
        self.findings_ = _lss_findings()

    def findings(self, window: TimeWindow | None) -> list[object]:
        return list(self.findings_)


def test_get_findings_reads_lss_findings_in_the_order_lss_sorts_them():
    source = LssFindings()
    page = get_findings(FindingsQuery(window=WINDOW, limit=500), source=source)
    assert [f.finding_id for f in page.findings] == [
        f.finding_id for f in sort_findings(source.findings_)
    ]
    assert page.total_matching == len(source.findings_) > 1


def test_explain_finding_reads_an_lss_spc_finding_down_to_its_chart():
    source = LssFindings()
    spc = next(f for f in source.findings_ if f.kind == "SPC_RULE_VIOLATION")
    out = explain_finding(FindingRef(finding_id=spc.finding_id), source=source)
    assert out.rule_id == spc.evidence["rule_id"]
    assert out.chart_state is not None and out.chart_state.chart_id == "dock3"
    assert out.memory_status == "awaiting_subsystem" and out.required_by == "E27"


class LssCapability:
    def capability(
        self, metric: str, window: TimeWindow, spec_limits: SpecLimitsOverride | None
    ) -> object:
        assert spec_limits is not None
        spec = SpecLimits(metric=metric, lsl=spec_limits.lsl, usl=spec_limits.usl)
        return capability(_sample(), spec)


def test_run_capability_report_reads_an_lss_capability_result(tmp_path):
    out = run_capability_report(
        CapabilityRequest(
            metric=METRIC, window=WINDOW, spec_limits=SpecLimitsOverride(lsl=6.0, usl=15.0)
        ),
        engine=LssCapability(),
        sink=DirectoryArtifactSink(tmp_path),
        metrics_path=METRICS,
    )
    direct = capability(_sample(), SpecLimits(metric=METRIC, lsl=6.0, usl=15.0))
    assert out.headline.cpk == direct.cpk
    assert out.headline.cpk_ci.lower == direct.cpk_ci.lower
    assert out.headline.verdict == direct.verdict
    assert Path(out.artifact_path).is_file()
