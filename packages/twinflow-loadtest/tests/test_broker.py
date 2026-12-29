"""The broker driver over the in-memory bus, on a clock the test turns.

The bus delivers inside `publish`, so the publisher, the bus, and the store are
one server that takes a known time for each message. That gives every latency a
closed form. A run through Mosquitto is `.github/workflows/loadtest.yml`.
"""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import Executor, Future
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from twinflow.kernel import Frame, InMemoryBus
from twinflow.loadtest import HardwareProfile, Harness, LoadProfile, LoadTestError
from twinflow.loadtest.broker import BrokerDriver, historian_ingest, processes

FACILITY = Path(__file__).resolve().parents[3] / "profiles" / "micro_fulfillment.yaml"
PROFILE = LoadProfile(device_counts=(5, 10), rate_hz=1.0, duration_s=20.0, seed=11)


class Inline(Executor):
    """Runs each call where it is made."""

    def submit(self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Future[Any]:
        future: Future[Any] = Future()
        try:
            future.set_result(fn(*args, **kwargs))
        except Exception as error:
            future.set_exception(error)
        return future


@dataclass
class Bench:
    """A clock, a bus, and a store that takes `service_ms` for each frame."""

    service_ms: float = 2.0
    now: int = 10**12
    bus: InMemoryBus = field(default_factory=InMemoryBus)
    taken: list[Frame] = field(default_factory=list)

    def sleep(self, seconds: float) -> None:
        self.now += round(seconds * 1e9)

    def store(self) -> Callable[[Frame], None]:
        def take(frame: Frame) -> None:
            self.taken.append(frame)
            self.sleep(self.service_ms / 1e3)

        return take

    def driver(self, **changes: Any) -> BrokerDriver:
        driver = BrokerDriver(
            publisher=self.bus.client,
            subscriber=self.bus.client,
            ingest=self.store,
            payload_bytes=32,
            pool=lambda count: Inline(),
            now_ns=lambda: self.now,
            sleep=self.sleep,
        )
        return replace(driver, **changes)


def test_a_message_on_its_own_takes_the_time_of_the_store():
    """One device at 1 Hz never waits, so each latency is the service time."""
    seen = Bench(service_ms=3.0).driver().drive(1, PROFILE)

    assert seen.offered == 20
    assert seen.latencies_ms == pytest.approx(np.full(20, 3.0), abs=1e-3)
    assert (seen.shed, dict(seen.backpressure)) == (0, {})


def test_the_latency_runs_from_the_due_time_and_not_from_the_send():
    """The store holds the sender for 30 ms a message, and 20 devices send one a second.

    Each wait follows from the due times: a message starts when the one before it
    is done. A latency timed from the send would read 30 ms for every one. The load
    settles for 5 s and runs for 20, and what is done later is outside the window.
    """
    bench = Bench(service_ms=30.0)
    seen = bench.driver().drive(20, PROFILE)

    closes = 10**12 + 25 * 10**9
    due = np.sort([int.from_bytes(frame.payload[:8], "big") for frame in bench.taken])
    free, expected = 0, []
    for at in due:
        free = max(at, free) + 30_000_000
        if free <= closes:
            expected.append((free - at) / 1e6)
    assert seen.latencies_ms == pytest.approx(expected, abs=1e-3)
    assert max(expected) > 30.0, "no message waited, so this drives nothing"


def test_a_sleep_that_ends_early_does_not_send_early():
    bench = Bench(service_ms=3.0)

    def short(seconds: float) -> None:
        bench.sleep(max(seconds * 0.9, 1e-6))

    seen = bench.driver(sleep=short).drive(1, PROFILE)

    assert seen.latencies_ms.min() >= 3.0
    assert seen.latencies_ms == pytest.approx(np.full(20, 3.0), abs=2e-3)


def test_every_device_sends_at_its_rate_on_a_topic_of_its_own():
    bench = Bench()
    bench.driver().drive(7, PROFILE)

    counts: dict[str, int] = {}
    for frame in bench.taken:
        counts[frame.topic] = counts.get(frame.topic, 0) + 1
        assert (len(frame.payload), frame.qos, frame.retain) == (32, 0, False)
    assert len(counts) == 7
    assert set(counts.values()) == {20}
    assert {topic.split("/")[-1] for topic in counts} == {f"device-{n}" for n in range(7)}


def test_a_message_that_never_arrives_is_shed_at_the_broker():
    bench = Bench()
    bus = bench.bus
    deliver, sent = bus._deliver, []

    def lossy(frame: Frame) -> None:
        sent.append(frame)
        if len(sent) % 4:
            deliver(frame)

    bus._deliver = lossy
    seen = bench.driver().drive(10, PROFILE)

    assert (seen.offered, seen.latencies_ms.size, seen.shed) == (200, 150, 50)
    assert dict(seen.backpressure) == {"broker_queue": 50}


def test_a_generator_that_falls_behind_is_refused():
    """20 devices at 60 ms each ask for 1.2 s of work a second."""
    with pytest.raises(LoadTestError, match="would measure the generator"):
        Bench(service_ms=60.0).driver().drive(20, PROFILE)


def test_a_publisher_that_starts_late_is_refused():
    bench = Bench()

    def slow() -> Any:
        bench.sleep(9.0)
        return bench.bus.client()

    with pytest.raises(LoadTestError, match="load-0 was not connected"):
        bench.driver(publisher=slow).drive(1, PROFILE)
    assert bench.bus.connected == ()


def test_a_system_that_has_not_drained_is_refused():
    with pytest.raises(LoadTestError, match="drain for longer"):
        Bench().driver(drain_s=0.0).drive(5, PROFILE)


def test_an_error_in_the_store_reaches_the_caller():
    def broken() -> Callable[[Frame], None]:
        def take(frame: Frame) -> None:
            raise ValueError("the disk is full")

        return take

    with pytest.raises(LoadTestError, match="the store refused a message: the disk is full"):
        Bench().driver(ingest=broken).drive(1, PROFILE)


def test_the_pool_is_called_with_the_number_of_publishers():
    """As a plain function, with no driver in front, and never more than the devices."""
    asked: list[int] = []

    def pool(count: int) -> Executor:
        asked.append(count)
        return Inline()

    Bench().driver(publishers=4, pool=pool).drive(1, PROFILE)
    assert asked == [1]
    assert Bench().driver(pool=processes).pool is processes


@pytest.mark.parametrize("change", [{"payload_bytes": 7}, {"publishers": 0}])
def test_a_driver_that_cannot_work_is_refused(change: dict[str, int]):
    with pytest.raises(LoadTestError):
        Bench().driver(**change)


def test_a_curve_through_the_historian_is_marked_measured():
    """The real recorder and two publishers, each on the same stretch of the bench's clock."""
    bench = Bench()
    bus, opened = bench.bus, bench.now

    class Abreast(Inline):
        """Runs the publishers in turn, and gives each one the time the first had."""

        def submit(self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Future[Any]:
            bench.now = opened
            return super().submit(fn, *args, **kwargs)

    topics: list[str] = []
    listener = bus.client()
    listener.connect("listener")
    listener.subscribe("#", lambda frame: topics.append(frame.topic))
    driver = bench.driver(
        ingest=historian_ingest(FACILITY), publishers=2, pool=lambda count: Abreast()
    )
    hardware = HardwareProfile(
        id="test", cpu_class="any", physical_cores=1, logical_cores=1, ram_gb=1,
        storage_class="none", os="any",
    )  # fmt: skip
    profile = LoadProfile(device_counts=(2, 8), rate_hz=20.0, duration_s=0.5, seed=5)

    report = Harness(profile, hardware, driver).run(topology="in-memory")

    assert report.source == "measured"
    assert [sample.offered_eps for sample in report.samples] == [40.0, 160.0]
    assert [sample.shed_total for sample in report.samples] == [0, 0]
    assert {topic.split("/", 3)[3] for topic in topics} == {
        f"load-{device % 2}/device-{device}" for device in range(8)
    }
