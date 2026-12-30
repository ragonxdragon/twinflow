"""The harness against answers known in closed form.

docs/design/repo-craft.md 7.8. The network delay is exponential, whose
quantile at `q` is `-mean * ln(1 - q)`. Fifty seeded replicates of 100,000
messages measure the standard error of each reported percentile. The errors
are committed in `fixtures/calibration/loadtest_percentiles.json`, and one more
run is held to three of them.
"""

from __future__ import annotations

import json
import math
import statistics
from collections.abc import Callable
from pathlib import Path

import numpy as np
import pytest
from numpy.typing import NDArray

from twinflow.loadtest import (
    CRITERIA,
    Harness,
    LoadProfile,
    LoadSample,
    LoadTestError,
    Measurement,
    SimulatedDriver,
    Source,
)

from .test_report import HARDWARE

CALIBRATION = Path(__file__).parent / "fixtures" / "calibration" / "loadtest_percentiles.json"
MEAN_MS = 40.0
QUANTILES = {"p50": 0.5, "p95": 0.95, "p99": 0.99}
REPLICATES = 50
MESSAGES = 100_000


def exponential(draws: np.random.Generator, count: int) -> NDArray[np.float64]:
    return draws.exponential(MEAN_MS, count)


def fixed(delay_ms: float) -> Callable[[np.random.Generator, int], NDArray[np.float64]]:
    return lambda _, count: np.full(count, delay_ms)


def replicate(index: int) -> LoadSample:
    """100 devices at 1 Hz for 1,000 s, which is 100,000 messages."""
    profile = LoadProfile(device_counts=(100,), rate_hz=1.0, duration_s=1000.0, seed=7)
    driver = SimulatedDriver(exponential, replication_index=index)
    (sample,) = Harness(profile, HARDWARE, driver).run(topology="simulated").samples
    assert sample.offered_eps * sample.duration_s == MESSAGES
    return sample


def test_the_committed_standard_errors_are_the_ones_fifty_replicates_give() -> None:
    samples = [replicate(index) for index in range(1, REPLICATES + 1)]
    committed = json.loads(CALIBRATION.read_text(encoding="utf-8"))
    assert (committed["replicates"], committed["messages"]) == (REPLICATES, MESSAGES)
    for name, quantile in QUANTILES.items():
        found = [getattr(sample, f"e2e_latency_ms_{name}") for sample in samples]
        assert statistics.stdev(found) == pytest.approx(
            committed["standard_error_ms"][name], rel=1e-6
        )
        # The estimator is not off to one side by more than the replicates can show.
        population = -MEAN_MS * math.log(1.0 - quantile)
        standard_error = committed["standard_error_ms"][name]
        off = abs(statistics.fmean(found) - population)
        assert off <= 3.0 * standard_error / math.sqrt(REPLICATES), name


@pytest.mark.parametrize("name", QUANTILES)
def test_a_run_reports_each_percentile_inside_three_standard_errors(name: str) -> None:
    standard_error = json.loads(CALIBRATION.read_text(encoding="utf-8"))["standard_error_ms"][name]
    population = -MEAN_MS * math.log(1.0 - QUANTILES[name])
    sample = replicate(0)
    assert abs(getattr(sample, f"e2e_latency_ms_{name}") - population) <= 3.0 * standard_error
    # The band can tell the percentile from the one half a point below it.
    beside = -MEAN_MS * math.log(1.0 - (QUANTILES[name] - 0.005))
    assert abs(population - beside) > 3.0 * standard_error


def queue_curve(seed: int = 3, **options: int) -> tuple[LoadSample, ...]:
    """One worker at 10 ms a message takes 100 messages a second."""
    profile = LoadProfile(device_counts=(50, 90, 110, 200), rate_hz=1.0, duration_s=60.0, seed=seed)
    driver = SimulatedDriver(fixed(5.0), service_ms=10.0, **options)
    return Harness(profile, HARDWARE, driver).run(topology="simulated").samples


def test_the_modeled_worker_saturates_at_its_own_rate() -> None:
    under, near, over, far = queue_curve()
    assert under.e2e_latency_ms_p50 >= 15.0
    for sample in (under, near):
        assert sample.achieved_eps == pytest.approx(sample.offered_eps, rel=0.02)
    for sample in (over, far):
        assert sample.achieved_eps == pytest.approx(100.0, rel=0.01)
        assert sample.offered_eps == sample.device_count


def test_a_full_queue_sheds_and_every_shed_message_is_backpressure() -> None:
    samples = queue_curve(queue_max=20)
    assert [sample.shed_total > 0 for sample in samples] == [False, False, True, True]
    for sample in samples:
        assert sample.backpressure.get("ingest_queue", 0) == sample.shed_total
        assert sample.ingest_queue_depth_max is not None
        assert sample.ingest_queue_depth_max <= 20
        assert (sample.buffer_bytes_max, sample.broker_cpu_pct) == (None, None)
        # A bounded queue bounds the wait: twenty ahead of it, itself, and the network.
        assert sample.e2e_latency_ms_p999 <= 5.0 + 22 * 10.0


def test_the_harness_finds_the_knee_of_the_model() -> None:
    profile = LoadProfile(device_counts=(50, 90, 110, 200), rate_hz=1.0, duration_s=60.0, seed=3)
    driver = SimulatedDriver(fixed(5.0), service_ms=10.0, queue_max=20)
    report = Harness(profile, HARDWARE, driver).run(topology="simulated")
    knee = report.knee("achieved_eps<0.95*offered_eps")
    assert knee is not None
    assert (knee.device_count, knee.binding_resource) == (110, "ingest_queue")
    # Twenty places are 200 ms of waiting, so this curve never reaches a second.
    assert report.knee() is None
    assert report.source == "simulated"


def test_one_seed_gives_one_curve() -> None:
    assert queue_curve(seed=3) == queue_curve(seed=3)
    assert queue_curve(seed=3) != queue_curve(seed=4)


def test_a_device_count_where_nothing_arrives_is_an_error_and_not_a_sample() -> None:
    class Silent:
        @property
        def source(self) -> Source:
            return "measured"

        def drive(self, device_count: int, profile: LoadProfile) -> Measurement:
            return Measurement(offered=10, latencies_ms=np.array([]))

    profile = LoadProfile(device_counts=(1,), rate_hz=1.0, duration_s=1.0, seed=0)
    with pytest.raises(LoadTestError, match="no message arrived at 1 devices"):
        Harness(profile, HARDWARE, Silent()).run(topology="garage")


@pytest.mark.parametrize(
    ("counts", "rate_hz", "duration_s"),
    [((), 1.0, 1.0), ((2, 1), 1.0, 1.0), ((0, 1), 1.0, 1.0), ((1,), 0.0, 1.0), ((1,), 1.0, 0.0)],
)
def test_a_profile_that_drives_nothing_is_refused(
    counts: tuple[int, ...], rate_hz: float, duration_s: float
) -> None:
    with pytest.raises(LoadTestError):
        LoadProfile(device_counts=counts, rate_hz=rate_hz, duration_s=duration_s, seed=0)


def test_a_curve_can_end_once_both_limits_are_broken() -> None:
    """One worker at 10 ms serves 100 a second, so 120 devices lose events and 90 do not.

    With no bound on the queue the wait grows by 0.2 s each second at 120 devices,
    and past a second at the 99th percentile well inside the 60 s run.
    """
    profile = LoadProfile(device_counts=(50, 90, 120, 150, 200), rate_hz=1.0, duration_s=60, seed=3)
    harness = Harness(profile, HARDWARE, SimulatedDriver(fixed(5.0), service_ms=10.0))
    whole = harness.run(topology="simulated")
    short = harness.run(topology="simulated", stop_past_knees=True)

    assert [sample.device_count for sample in short.samples] == [50, 90, 120]
    assert [short.knee(name) for name in CRITERIA] == [whole.knee(name) for name in CRITERIA]
