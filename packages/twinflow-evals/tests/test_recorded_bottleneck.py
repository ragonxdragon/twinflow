"""A recorded run answers `get_bottleneck` with the twin's own detectors.

The tool reads the run through `RunBottleneck`. Each check compares what it
returns with the twin's report, or with the utilization slice `query_metric`
reads by another path, so the two can only agree by both being right.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from twinflow.agent import (
    GET_BOTTLENECK,
    BottleneckQuery,
    BottleneckResult,
    DirectoryArtifactSink,
    MetricSelection,
    ToolError,
    get_bottleneck,
    query_metric,
)
from twinflow.evals.recorded import (
    RUN_METRICS_REGISTRY,
    RecordedRun,
    RunBottleneck,
    RunMetrics,
    recorded_registry,
)

TICKS_PER_HOUR = 3_600_000_000
SHIFT = {"start_sim_ticks": 0, "end_sim_ticks": 8 * TICKS_PER_HOUR}


@pytest.fixture(scope="module", params=["light", "saturated"])
def recorded(request: pytest.FixtureRequest, repo_root: Path) -> RecordedRun:
    return RecordedRun.record(repo_root, variant=request.param, seed=27010001)


def ask(recorded: RecordedRun, window: dict[str, int]) -> BottleneckResult:
    query = BottleneckQuery.model_validate({"window": window})
    return get_bottleneck(query, source=RunBottleneck(recorded))


def test_the_bottleneck_and_the_agreement_are_the_twins(recorded):
    out = ask(recorded, SHIFT)
    report = recorded.metrics((0, 8 * TICKS_PER_HOUR)).bottleneck

    assert out.bottleneck == report.headline_resource[1]
    assert out.detectors_agree == report.agreement
    assert out.rationale == report.headline_rationale
    assert {row.station for row in out.stations} == {recorded.upstream, recorded.downstream}


def test_each_station_holds_the_utilization_the_metric_slice_reads(recorded):
    out = ask(recorded, SHIFT)
    sliced = query_metric(
        MetricSelection.model_validate(
            {"metric": "twin.station.utilization", "time_window": SHIFT, "dimensions": ["station"]}
        ),
        metrics_path=recorded.root / RUN_METRICS_REGISTRY,
        source=RunMetrics(recorded),
    )

    assert {row.station: row.utilization for row in out.stations} == {
        row.members[0]: row.value for row in sliced.rows
    }
    by_utilization = next(leader for leader in out.leaders if leader.detector == "utilization")
    assert by_utilization.station == sliced.rows[0].members[0]


def test_a_window_reads_its_own_hours(recorded):
    first_hour = ask(recorded, {"start_sim_ticks": 0, "end_sim_ticks": TICKS_PER_HOUR})

    assert first_hour.window.end_sim_ticks == TICKS_PER_HOUR
    assert first_hour.stations != ask(recorded, SHIFT).stations


def test_a_window_past_the_end_of_the_run_is_refused(recorded):
    with pytest.raises(ToolError, match="ends after the run does"):
        ask(recorded, {"start_sim_ticks": 0, "end_sim_ticks": 9 * TICKS_PER_HOUR})


def test_the_registry_of_a_recorded_run_offers_the_tool(recorded, tmp_path):
    registry = recorded_registry(recorded, artifacts=DirectoryArtifactSink(tmp_path))

    assert GET_BOTTLENECK in registry.names()
