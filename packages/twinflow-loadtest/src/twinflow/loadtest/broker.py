"""Drive load through a real broker into the real historian.

    from twinflow.loadtest.broker import BrokerDriver, MqttSession, historian_ingest

An import path of its own, because it needs the `broker` extra: an MQTT client
and the historian. The package without the extra reads curves.

The publishers run in processes of their own, so they do not take turns with
the historian for one interpreter. Every message has a due time, drawn before
the run starts, and its latency runs from that time and not from the moment it
was sent. A system that slows its own load generator down cannot hide the
delay that way.

The generator is held to its schedule too. When it sends late by more than
`LAG_LIMIT_MS` at the 99th percentile, the sample would describe the generator,
and `drive` refuses it.

With a `usage` probe, `drive` also reads the broker process while the load runs.
The readings are taken on the thread that waits for the publishers.
"""

from __future__ import annotations

import multiprocessing
import struct
import time
from collections.abc import Callable, Sequence
from concurrent.futures import Executor, Future, ProcessPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
from numpy.typing import NDArray

from twinflow.kernel import Frame, Network, SimClock
from twinflow.kernel.mqtt import MqttNetwork, TlsFiles
from twinflow.loadtest.harness import LoadProfile, Measurement
from twinflow.loadtest.process import ProcessProbe, UsageWatch
from twinflow.loadtest.report import P99_LIMIT_MS, LoadTestError, Source, percentile
from twinflow.rng import generator_for
from twinflow.storage import Historian
from twinflow.storage.__main__ import Recorder, snapshot_for

#: How late the generator may send, at the 99th percentile: a tenth of the
#: latency the knee is read at. A choice, and not a measured figure.
LAG_LIMIT_MS = P99_LIMIT_MS / 10.0

#: How long the store is quiet before a run counts as drained.
QUIET_S = 0.5

#: How often the broker process is read while the load runs. A choice.
WATCH_S = 1.0

#: The Sparkplug group of the load, and the filter the historian hears it on.
TOPIC_ROOT = "spBv1.0/loadtest/DDATA"

#: The due time, at the head of every payload.
_DUE = struct.Struct(">q")

Ingest = Callable[[Frame], None]


@dataclass(frozen=True)
class MqttSession:
    """Opens an MQTT session under the certificate in `certs`. It crosses to another process."""

    host: str
    port: int
    certs: Path

    def __call__(self) -> Network:
        """A network that is not connected yet."""
        files = TlsFiles(
            ca_certs=self.certs / "ca.pem",
            certfile=self.certs / "cert.pem",
            keyfile=self.certs / "key.pem",
        )
        return MqttNetwork(host=self.host, port=self.port, tls=files)


def historian_ingest(facility: Path) -> Callable[[], Ingest]:
    """The ingest path of the historian service, with an empty log for each device count."""
    snapshot = snapshot_for(facility, run_id="loadtest")

    def fresh() -> Ingest:
        clock = SimClock()
        return Recorder(Historian(clock=clock, snapshot=snapshot), clock).record

    return fresh


def processes(count: int) -> Executor:
    """One process per publisher, started clean on every platform."""
    return ProcessPoolExecutor(count, mp_context=multiprocessing.get_context("spawn"))


@dataclass(frozen=True)
class _Share:
    """What one publisher sends: the topic of each message, and when it is due."""

    connect: Callable[[], Network]
    identity: str
    topics: tuple[str, ...]
    sender: NDArray[np.int64]
    due_ns: NDArray[np.int64]
    padding: int
    starts_ns: int
    holds_until_ns: int
    now_ns: Callable[[], int]
    sleep: Callable[[float], None]


def _publish(share: _Share) -> NDArray[np.float64]:
    """Send each message when it is due, and return how late each one went, in ms."""
    network = share.connect()
    network.connect(share.identity)
    try:
        if share.now_ns() > share.starts_ns:
            raise LoadTestError(
                f"{share.identity} was not connected when the load was due to start"
            )
        padding = bytes(share.padding)
        sent = np.empty(share.due_ns.size, dtype=np.int64)
        for index, (sender, due) in enumerate(
            zip(share.sender.tolist(), share.due_ns.tolist(), strict=True)
        ):
            # A sleep can end early where the clock ticks coarsely, and a message
            # sent before it is due would arrive with a latency below zero.
            while (now := share.now_ns()) < due:
                share.sleep((due - now) / 1e9)
            sent[index] = now
            network.publish(Frame(share.topics[sender], _DUE.pack(due) + padding))
        # The client sends from a queue of its own, and a disconnect drops it.
        remaining = share.holds_until_ns - share.now_ns()
        if remaining > 0:
            share.sleep(remaining / 1e9)
    finally:
        network.disconnect()
    return (sent - share.due_ns) / 1e6


class _Arrivals:
    """Passes each frame to the store, and notes when the store was done with it."""

    def __init__(self, ingest: Ingest, now_ns: Callable[[], int]) -> None:
        self._ingest = ingest
        self._now_ns = now_ns
        self.due_ns: list[int] = []
        self.done_ns: list[int] = []
        self.error: Exception | None = None

    def take(self, frame: Frame) -> None:
        # The client's thread calls this, and an exception there would end the
        # thread and look like a broker that lost every later message.
        if self.error is not None:
            return
        try:
            self._ingest(frame)
        except Exception as error:
            self.error = error
            return
        self.done_ns.append(self._now_ns())
        self.due_ns.append(_DUE.unpack_from(frame.payload)[0])


@dataclass(frozen=True)
class BrokerDriver:
    """Devices at a fixed rate, through a broker, into the store.

    `publisher` and `subscriber` open a session each. `ingest` makes the store
    for one device count and returns what takes a frame. `payload_bytes` is the
    size of a message. Quality of service is 0, which Sparkplug fixes for a data
    message, so a broker with a full queue drops one. A message that is missing
    once the system is quiet was dropped there, and counts as shed. `usage` reads
    the broker process, and without one its processor time and memory are None.
    """

    publisher: Callable[[], Network]
    subscriber: Callable[[], Network]
    ingest: Callable[[], Ingest]
    payload_bytes: int
    publishers: int = 1
    settle_s: float = 5.0
    drain_s: float = 5.0
    pool: Callable[[int], Executor] = field(default=processes)
    now_ns: Callable[[], int] = time.monotonic_ns
    sleep: Callable[[float], None] = time.sleep
    usage: ProcessProbe | None = None

    def __post_init__(self) -> None:
        if self.payload_bytes < _DUE.size:
            raise LoadTestError(f"a payload holds its due time, which is {_DUE.size} bytes")
        if self.publishers < 1:
            raise LoadTestError("at least one publisher sends the load")

    @property
    def source(self) -> Source:
        """A real system, always."""
        return "measured"

    def drive(self, device_count: int, profile: LoadProfile) -> Measurement:
        """Hold `device_count` devices for the length of the profile, then let the system drain."""
        arrivals = _Arrivals(self.ingest(), self.now_ns)
        listener = self.subscriber()
        listener.connect("load-historian")
        try:
            listener.subscribe(f"{TOPIC_ROOT}/#", arrivals.take)
            starts = self.now_ns() + round(self.settle_s * 1e9)
            ends = starts + round(profile.duration_s * 1e9)
            holds_until = ends + round(self.drain_s * 1e9)
            shares = self._shares(device_count, profile, starts, holds_until)
            with self.pool(len(shares)) as pool:
                running = [pool.submit(_publish, share) for share in shares]
                cpu_pct, rss_mb = self._watch(running, starts, ends)
                lag_ms = np.concatenate([each.result() for each in running])
        finally:
            listener.disconnect()

        if arrivals.error is not None:
            raise LoadTestError(f"the store refused a message: {arrivals.error}")
        late = percentile(lag_ms, 0.99)
        if late > LAG_LIMIT_MS:
            raise LoadTestError(
                f"at {device_count} devices the generator sent {late:.0f} ms late at the 99th "
                f"percentile, and the limit is {LAG_LIMIT_MS:.0f}; the sample would measure the "
                f"generator, so use more publishers or fewer devices"
            )
        done = np.array(arrivals.done_ns, dtype=np.int64)
        if done.size and done.max() > holds_until - round(QUIET_S * 1e9):
            raise LoadTestError(
                f"at {device_count} devices messages still arrived {self.drain_s:g} s after the "
                f"load stopped, so a lost one cannot be told from a late one; drain for longer"
            )
        latencies = (done - np.array(arrivals.due_ns, dtype=np.int64)) / 1e6
        shed = lag_ms.size - done.size
        return Measurement(
            offered=int(lag_ms.size),
            latencies_ms=latencies[done <= ends],
            shed=shed,
            backpressure={"broker_queue": shed} if shed else {},
            broker_cpu_pct=cpu_pct,
            broker_rss_mb=rss_mb,
        )

    def _watch(
        self, running: Sequence[Future[NDArray[np.float64]]], starts: int, ends: int
    ) -> tuple[float | None, float | None]:
        """Read the broker from the start of the load to its end.

        A publisher holds its session past the end, so one that is done before
        then has failed, and the caller is about to raise its error.
        """
        if self.usage is None:
            return None, None
        watch = UsageWatch(self.usage)
        next_look = starts
        while True:
            while (now := self.now_ns()) < next_look:
                if any(each.done() for each in running):
                    return None, None
                self.sleep(min((next_look - now) / 1e9, WATCH_S))
            if any(each.done() for each in running):
                return None, None
            watch.look(now)
            if now >= ends:
                return watch.usage()
            next_look = min(now + round(WATCH_S * 1e9), ends)

    def _shares(
        self, device_count: int, profile: LoadProfile, starts: int, holds_until: int
    ) -> list[_Share]:
        """Deal the devices out to the publishers, each device at a drawn phase."""
        draws = generator_for(f"loadtest.broker.devices_{device_count}", base_seed=profile.seed)
        period_s = 1.0 / profile.rate_hz
        steps = np.arange(int(np.ceil(profile.duration_s / period_s))) * period_s
        due_s = draws.random(device_count)[:, None] * period_s + steps[None, :]
        shares = []
        for index in range(min(self.publishers, device_count)):
            mine = due_s[index :: self.publishers]
            sender = np.broadcast_to(np.arange(mine.shape[0])[:, None], mine.shape)[
                mine < profile.duration_s
            ]
            flat = mine[mine < profile.duration_s]
            order = np.argsort(flat, kind="stable")
            shares.append(
                _Share(
                    connect=self.publisher,
                    identity=f"load-{index}",
                    topics=tuple(
                        f"{TOPIC_ROOT}/load-{index}/device-{device}"
                        for device in range(index, device_count, self.publishers)
                    ),
                    sender=sender[order],
                    due_ns=starts + np.rint(flat[order] * 1e9).astype(np.int64),
                    padding=self.payload_bytes - _DUE.size,
                    starts_ns=starts,
                    holds_until_ns=holds_until,
                    now_ns=self.now_ns,
                    sleep=self.sleep,
                )
            )
        return shares


__all__ = [
    "LAG_LIMIT_MS",
    "WATCH_S",
    "BrokerDriver",
    "Ingest",
    "MqttSession",
    "historian_ingest",
    "processes",
]
