"""The harness: step through the device counts and make one sample of each.

What drives the load is a port. `SimulatedDriver` is the one that ships: a
model of devices, a network delay, and one ingest queue. It exists to test
the harness against answers known in closed form. A curve it makes is marked
`simulated`, and the regression gate refuses it. The driver that publishes
through a broker is `twinflow.loadtest.broker`.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Protocol

import numpy as np
from numpy.typing import NDArray

from twinflow.loadtest.report import (
    CRITERIA,
    HardwareProfile,
    LoadSample,
    LoadTestError,
    ScalingReport,
    Source,
    Stage,
    breaks,
    percentile,
)
from twinflow.rng import generator_for


@dataclass(frozen=True)
class LoadProfile:
    """The curve to drive: the device counts, the rate of each device, and how long."""

    device_counts: tuple[int, ...]
    rate_hz: float
    duration_s: float
    seed: int

    def __post_init__(self) -> None:
        if not self.device_counts or list(self.device_counts) != sorted(set(self.device_counts)):
            raise LoadTestError(f"the device counts {self.device_counts} do not rise")
        if self.device_counts[0] < 1 or self.rate_hz <= 0 or self.duration_s <= 0:
            raise LoadTestError("a device count, the rate, and the duration are above zero")


@dataclass(frozen=True)
class Measurement:
    """What a driver saw at one device count.

    `latencies_ms` holds one value for each message that arrived inside the
    window, from the publish at the device to the commit in the store. A figure
    the driver has no way to measure stays None.
    """

    offered: int
    latencies_ms: NDArray[np.float64]
    ingest_queue_depth_max: int | None = None
    shed: int = 0
    buffer_bytes_max: int | None = None
    backpressure: Mapping[Stage, int] = field(default_factory=dict)
    broker_cpu_pct: float | None = None
    broker_rss_mb: float | None = None


class LoadDriver(Protocol):
    """The port load is driven through. `source` says whether it is a model."""

    @property
    def source(self) -> Source:
        """`measured` for a real system, `simulated` for a model."""
        ...

    def drive(self, device_count: int, profile: LoadProfile) -> Measurement:
        """Hold `device_count` devices for the length of the profile."""
        ...


class Harness:
    """Drives each device count of a profile and reports the curve."""

    def __init__(self, profile: LoadProfile, hardware: HardwareProfile, driver: LoadDriver) -> None:
        self._profile = profile
        self._hardware = hardware
        self._driver = driver

    def run(
        self,
        *,
        topology: str,
        manifest: Mapping[str, str] | None = None,
        on_sample: Callable[[LoadSample], None] | None = None,
        stop_past_knees: bool = False,
    ) -> ScalingReport:
        """One sample per device count, in rising order. `on_sample` hears each as it is made.

        With `stop_past_knees` the curve ends at the sample that has broken the
        last criterion. A knee is the first break, so no later sample moves one.
        """
        samples = []
        for count in self._profile.device_counts:
            samples.append(self._sample(count))
            if on_sample is not None:
                on_sample(samples[-1])
            if stop_past_knees and all(
                any(breaks(sample, criterion) for sample in samples) for criterion in CRITERIA
            ):
                break
        return ScalingReport(
            source=self._driver.source,
            hardware=self._hardware,
            topology=topology,
            manifest=dict(manifest or {}),
            samples=tuple(samples),
        )

    def _sample(self, device_count: int) -> LoadSample:
        seen = self._driver.drive(device_count, self._profile)
        if seen.latencies_ms.size == 0:
            raise LoadTestError(f"no message arrived at {device_count} devices")
        p50, p95, p99, p999 = (
            percentile(seen.latencies_ms, quantile) for quantile in (0.5, 0.95, 0.99, 0.999)
        )
        return LoadSample(
            device_count=device_count,
            offered_eps=seen.offered / self._profile.duration_s,
            achieved_eps=seen.latencies_ms.size / self._profile.duration_s,
            e2e_latency_ms_p50=p50,
            e2e_latency_ms_p95=p95,
            e2e_latency_ms_p99=p99,
            e2e_latency_ms_p999=p999,
            broker_cpu_pct=seen.broker_cpu_pct,
            broker_rss_mb=seen.broker_rss_mb,
            ingest_queue_depth_max=seen.ingest_queue_depth_max,
            shed_total=seen.shed,
            buffer_bytes_max=seen.buffer_bytes_max,
            backpressure=dict(seen.backpressure),
            duration_s=self._profile.duration_s,
            seed=self._profile.seed,
        )


@dataclass(frozen=True)
class SimulatedDriver:
    """Devices at a fixed rate, a drawn network delay, and one ingest worker.

    Each device publishes every `1 / rate_hz` seconds from a drawn phase.
    `delay_ms` draws the network delay of each message. The worker takes
    `service_ms` for each one, in order of arrival, behind a queue of
    `queue_max`. A message that meets a full queue is shed.
    """

    delay_ms: Callable[[np.random.Generator, int], NDArray[np.float64]]
    service_ms: float = 0.0
    queue_max: int = 10_000
    replication_index: int = 0

    @property
    def source(self) -> Source:
        """A model, always."""
        return "simulated"

    def drive(self, device_count: int, profile: LoadProfile) -> Measurement:
        """Hold `device_count` modeled devices for the length of the profile."""
        draws = generator_for(
            f"loadtest.simulated.devices_{device_count}",
            base_seed=profile.seed,
            replication_index=self.replication_index,
        )
        window_ms = profile.duration_s * 1000.0
        period_ms = 1000.0 / profile.rate_hz
        steps = np.arange(int(np.ceil(window_ms / period_ms))) * period_ms
        published = (draws.random(device_count)[:, None] * period_ms + steps[None, :]).ravel()
        published = published[published < window_ms]
        arrived = published + self.delay_ms(draws, published.size)
        if self.service_ms <= 0.0:
            done, depth, shed = arrived, 0, 0
        else:
            order = np.argsort(arrived, kind="stable")
            published, arrived = published[order], arrived[order]
            done, depth, shed = _one_worker(arrived.tolist(), self.service_ms, self.queue_max)
        # A message still in flight when the window closes did not arrive in it.
        inside = done <= window_ms
        return Measurement(
            offered=int(published.size),
            latencies_ms=(done - published)[inside],
            ingest_queue_depth_max=depth,
            shed=shed,
            backpressure={"ingest_queue": shed} if shed else {},
        )


def _one_worker(
    arrived: Sequence[float], service_ms: float, queue_max: int
) -> tuple[NDArray[np.float64], int, int]:
    """The commit time of each message, infinite for a shed one, with the depth and the count."""
    waiting: deque[float] = deque()
    done: list[float] = []
    free_at, depth, shed = 0.0, 0, 0
    for at in arrived:
        while waiting and waiting[0] <= at:
            waiting.popleft()
        if len(waiting) >= queue_max:
            shed += 1
            done.append(float("inf"))
            continue
        starts = max(at, free_at)
        free_at = starts + service_ms
        if starts > at:
            waiting.append(starts)
            depth = max(depth, len(waiting))
        done.append(free_at)
    return np.array(done), depth, shed


__all__ = ["Harness", "LoadDriver", "LoadProfile", "Measurement", "SimulatedDriver"]
