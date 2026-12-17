"""A recorded run answers a sliced metric with the rows the eval truth ranks.

`query_metric` returns one row per member of a dimension, highest value first.
Each check here slices one governed metric of a recorded run and compares the
rows with the truth the case generator computed off the same run by a
different path, so the slice and the truth can only agree by both being right.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest

from twinflow.agent import MetricQueryResult, MetricSelection, ToolError, query_metric
from twinflow.evals import Suite
from twinflow.evals.recorded import RUN_METRICS_REGISTRY, RecordedRun, RunMetrics

TICKS_PER_HOUR = 3_600_000_000
SHIFT = {"start_sim_ticks": 0, "end_sim_ticks": 8 * TICKS_PER_HOUR}
VARIANT, SEED = "overloaded", 27010001


@pytest.fixture(scope="module")
def suite(repo_root: Path) -> Suite:
    return Suite.load(repo_root / "configs" / "evals" / "core.cases.json")


@pytest.fixture(scope="module")
def recorded(repo_root: Path) -> RecordedRun:
    return RecordedRun.record(repo_root, variant=VARIANT, seed=SEED)


def truth(suite: Suite, slug: str):  # noqa: ANN201
    return next(c for c in suite.cases if c.case_id == f"core.{VARIANT}.{SEED}.{slug}").ground_truth


def ask(recorded: RecordedRun, metric: str, **more: object) -> MetricQueryResult:
    return query_metric(
        MetricSelection.model_validate({"metric": metric, "time_window": SHIFT, **more}),
        metrics_path=recorded.root / RUN_METRICS_REGISTRY,
        source=RunMetrics(recorded),
    )


def names(result: MetricQueryResult) -> list[str]:
    return [row.members[0] for row in result.rows]


def test_the_hours_come_back_in_the_order_the_ranking_truth_holds(suite, recorded):
    result = ask(recorded, "twin.throughput.units_put_away", dimensions=["hour"])

    assert names(result) == list(truth(suite, "rank-hours").order)
    assert float(result.rows[0].value) == truth(suite, "best-hour-units").value
    assert result.value is None


def test_the_skus_come_back_in_the_order_the_ranking_truth_holds(suite, recorded):
    result = ask(recorded, "twin.flow.flow_time_seconds", dimensions=["sku"])

    assert names(result) == list(truth(suite, "rank-skus").order)
    assert result.metric.unit == "second"


def test_the_busiest_station_heads_the_utilization_slice(suite, recorded):
    """The two hops of the bottleneck question, each read off one slice."""
    busiest = names(ask(recorded, "twin.station.utilization", dimensions=["station"]))[0]
    times = ask(recorded, "twin.station.processing_time_seconds", dimensions=["station"])
    of_busiest = next(row.value for row in times.rows if row.members == (busiest,))

    assert float(of_busiest) == pytest.approx(truth(suite, "bottleneck-processing-time").value)


def test_a_slice_of_one_station_is_the_value_the_filter_gives(recorded):
    rows = ask(recorded, "twin.station.utilization", dimensions=["station"]).rows
    for row in rows:
        alone = ask(
            recorded,
            "twin.station.utilization",
            filters=[{"dimension": "station", "op": "eq", "value": row.members[0]}],
        )
        assert alone.value == row.value


def test_a_member_the_metric_does_not_measure_is_left_out_of_the_slice(recorded):
    """Units are put away at one station. The other station has no row, and
    no zero stands in for it."""
    result = ask(recorded, "twin.throughput.units_put_away", dimensions=["station"])

    assert names(result) == [recorded.downstream]
    assert result.rows[0].value > Decimal(0)


def test_a_slice_the_run_cannot_give_is_refused_saying_what_to_ask(recorded):
    half_hour = {"start_sim_ticks": 0, "end_sim_ticks": TICKS_PER_HOUR // 2}
    with pytest.raises(ToolError, match="hour boundaries"):
        ask(recorded, "twin.throughput.units_put_away", dimensions=["hour"], time_window=half_hour)
    with pytest.raises(ToolError, match="cannot be sliced"):
        ask(recorded, "twin.station.utilization", dimensions=["sku"])
    with pytest.raises(ToolError, match="one dimension per call"):
        ask(recorded, "twin.flow.flow_time_seconds", dimensions=["hour", "sku"])
    with pytest.raises(ToolError, match="Drop the filter"):
        ask(
            recorded,
            "twin.station.utilization",
            dimensions=["station"],
            filters=[{"dimension": "station", "op": "eq", "value": recorded.downstream}],
        )
    with pytest.raises(ToolError, match="gives one row"):
        ask(recorded, "twin.throughput.units_put_away", dimensions=["shift"])
