"""The curve: percentiles, the three invariants, and the knee on curves built by hand."""

from __future__ import annotations

import csv
import math
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError

from twinflow.loadtest import (
    STAGES,
    HardwareProfile,
    LoadSample,
    LoadTestError,
    ScalingReport,
    percentile,
)

HARDWARE = HardwareProfile(
    id="ref-test",
    cpu_class="none",
    physical_cores=1,
    logical_cores=1,
    ram_gb=1,
    storage_class="none",
    os="none",
)


def sample(device_count: int, **changes: Any) -> LoadSample:
    return LoadSample.model_validate(
        {
            "device_count": device_count,
            "offered_eps": 10.0 * device_count,
            "achieved_eps": 10.0 * device_count,
            "e2e_latency_ms_p50": 10.0,
            "e2e_latency_ms_p95": 20.0,
            "e2e_latency_ms_p99": 30.0,
            "e2e_latency_ms_p999": 40.0,
            "ingest_queue_depth_max": 0,
            "shed_total": 0,
            "buffer_bytes_max": 0,
            "duration_s": 60.0,
            "seed": 1,
            **changes,
        }
    )


def slow(device_count: int, p99: float, **changes: Any) -> LoadSample:
    return sample(device_count, e2e_latency_ms_p99=p99, e2e_latency_ms_p999=2 * p99, **changes)


def report(*samples: LoadSample) -> ScalingReport:
    return ScalingReport(source="measured", hardware=HARDWARE, topology="garage", samples=samples)


@given(
    st.lists(st.floats(min_value=0, max_value=1e6), min_size=1, max_size=200),
    st.sampled_from((0.01, 0.5, 0.95, 0.99, 0.999, 1.0)),
)
def test_a_percentile_is_the_smallest_value_with_that_share_at_or_below(
    values: list[float], quantile: float
) -> None:
    array = np.array(values)
    found = percentile(array, quantile)
    assert found in values
    assert np.count_nonzero(array <= found) >= quantile * array.size - 1e-9
    assert np.count_nonzero(array < found) < quantile * array.size


def test_the_percentiles_of_one_to_a_hundred_are_their_own_ranks() -> None:
    values = np.arange(100.0, 0.0, -1.0)
    assert [percentile(values, q) for q in (0.5, 0.95, 0.99, 1.0)] == [50.0, 95.0, 99.0, 100.0]
    with pytest.raises(LoadTestError, match="no values"):
        percentile(np.array([]), 0.5)
    for quantile in (0.0, 1.01, math.nan):
        with pytest.raises(LoadTestError, match="outside"):
            percentile(values, quantile)


@pytest.mark.parametrize(
    ("changes", "invariant"),
    [
        ({"achieved_eps": 10.1}, "INV-LT-01"),
        ({"e2e_latency_ms_p95": 31.0}, "INV-LT-02"),
        ({"e2e_latency_ms_p999": 29.0}, "INV-LT-02"),
        ({"shed_total": 1}, "INV-LT-03"),
        ({"shed_total": 1, "backpressure": {"ingest_queue": 0}}, "INV-LT-03"),
    ],
)
def test_a_sample_that_breaks_an_invariant_is_refused(
    changes: dict[str, Any], invariant: str
) -> None:
    with pytest.raises(ValidationError, match=invariant):
        sample(1, **changes)
    assert sample(1, shed_total=1, backpressure={"ingest_queue": 1}).shed_total == 1


def test_the_knee_is_the_first_device_count_past_each_limit() -> None:
    curve = report(
        slow(10, 900.0),
        slow(20, 1000.0),
        slow(40, 1000.1),
        slow(80, 5000.0, achieved_eps=760.0),
        slow(160, 9000.0, achieved_eps=1519.0),
    )
    latency = curve.knee()
    tracking = curve.knee("achieved_eps<0.95*offered_eps")
    assert latency is not None and tracking is not None
    # 1000 ms is not over the limit, and 760 of 800 is exactly 95 percent.
    assert (latency.device_count, tracking.device_count) == (40, 160)
    assert tracking.achieved_eps == 1519.0
    assert "40 devices" in latency.evidence


def test_a_curve_that_never_breaks_a_limit_has_no_knee() -> None:
    assert report(sample(1), sample(2)).knee() is None


def test_the_binding_stage_is_the_first_to_saturate_and_then_the_nearest_to_the_store() -> None:
    late = {"device_buffer": 9, "inflight_window": 9}
    first = {"inflight_window": 5, "ingest_queue": 1}
    curve = report(sample(1), sample(2, backpressure=first), slow(4, 2000.0, backpressure=late))
    knee = curve.knee()
    assert knee is not None
    assert knee.binding_resource == "ingest_queue"
    bare = report(slow(4, 2000.0)).knee()
    assert bare is not None
    assert bare.binding_resource is None
    # Pressure past the knee says nothing about what bound at it.
    after = report(slow(4, 2000.0), slow(8, 3000.0, backpressure=first)).knee()
    assert after is not None
    assert after.binding_resource is None


def test_the_device_counts_rise() -> None:
    for counts in ((2, 1), (1, 1)):
        with pytest.raises(ValidationError, match="do not rise"):
            report(*(sample(count) for count in counts))


def test_a_curve_survives_json_and_reads_as_csv(tmp_path: Path) -> None:
    curve = report(sample(1), sample(2, shed_total=3, backpressure={"broker_queue": 3}))
    curve.to_json(tmp_path / "curve.json")
    assert ScalingReport.from_json(tmp_path / "curve.json") == curve

    curve.to_csv(tmp_path / "curve.csv")
    with (tmp_path / "curve.csv").open(encoding="utf-8", newline="") as file:
        rows = list(csv.DictReader(file))
    assert [row["device_count"] for row in rows] == ["1", "2"]
    assert [row["broker_queue"] for row in rows] == ["0", "3"]
    assert rows[0]["broker_cpu_pct"] == ""
    assert set(STAGES) <= set(rows[0])
