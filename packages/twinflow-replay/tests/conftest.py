"""A small recorded run, built from the envelope schema alone.

The fixtures stand in for a simulator, which this package never imports: a
runner is anything that yields envelopes, and that is what `FakeRunner` is.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from twinflow.replay import ReplayConfig
from twinflow.schemas import Envelope, ProducerId

TICK_HZ = 1_000_000
RUN_ID = "fixture-run"
EPOCH = datetime(2026, 1, 1, tzinfo=UTC)


def envelope(
    seconds: int, seq: int, kind: str, subject: str, producer: ProducerId = "sim"
) -> Envelope:
    return Envelope(
        specversion="1.0",
        id=f"{RUN_ID}-{producer}-{seq}",
        source="/twinflow/twin/station",
        type=f"twinflow.{kind}",
        time=EPOCH + timedelta(seconds=seconds),
        datacontenttype="application/json",
        subject=subject,
        dataschema="twinflow:schemas/envelope/v1.json",
        twinflowsimts=str(seconds * TICK_HZ),
        twinflowrunid=RUN_ID,
        twinflowproducerid=producer,
        twinflowseq=str(seq),
        data={"at": seconds},
    )


def events() -> list[Envelope]:
    """Two hours of a line: pallets from the twin, readings from two devices."""
    found = []
    for index, seconds in enumerate(range(0, 7200, 300)):
        found.append(envelope(seconds, index, "twin.pallet_created", f"plt-{index:04d}"))
    for index, seconds in enumerate(range(150, 7200, 600)):
        device = f"twinflow/dc-01/line/portal-0{index % 2}/read_rate"
        found.append(envelope(seconds, index, "telemetry.sensor_reading", device, "device-agent"))
    return found


RUN = {
    "run_id": RUN_ID,
    "seed": 7,
    "tick_hz": TICK_HZ,
    "sim_epoch": EPOCH.isoformat(),
    "twinflow_version": "0.1.0",
    "synthetic": "fully_synthetic",
    "profile": "fixture",
}

REPORT = {"context": "fixture", "findings": [{"finding_id": "f1"}, {"finding_id": "f2"}]}


class FakeRunner:
    def __init__(self, recorded: list[Envelope] | None = None) -> None:
        self.recorded = events() if recorded is None else recorded
        self.asked: dict[str, object] = {}

    def run(self, *, seed: int, config: Path, until_sim_seconds: float) -> AsyncIterator[Envelope]:
        self.asked = {"seed": seed, "config": config, "until": until_sim_seconds}

        async def stream() -> AsyncIterator[Envelope]:
            for event in self.recorded:
                yield event

        return stream()


@pytest.fixture
def fx() -> SimpleNamespace:
    """The fixture run's parts. A namespace rather than imports, because the
    test tier runs under --import-mode=importlib and cannot import conftest."""
    return SimpleNamespace(
        envelope=envelope, events=events, RUN=RUN, REPORT=REPORT, FakeRunner=FakeRunner
    )


@pytest.fixture
def config() -> ReplayConfig:
    return ReplayConfig(seed=7, config=Path("fixture.yaml"), until_sim_seconds=7200, run=RUN)
