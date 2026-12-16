"""Record one seeded shift into a bundle (docs/design/dashboard-replay.md 5.10).

`record` does not know how to run a simulation. It takes a `SimRunner`, which
yields the run's envelopes, and lays them out. That separation is what lets
this package install alone: `check` needs no simulator and no viewer, and only
`record` needs a runner. The command line finds runners on the
`twinflow.runners` entry-point group and fails with a named error when none is
installed.

What is recorded today
----------------------
The envelopes, in chunks, and what the caller hands in: the findings report, and
an agent transcript with the cassette of model responses it was resolved from.
The design's view-model frames and keyframes are recorded by nothing in this
release, and the manifest says so with zero counts rather than with placeholders
(see `twinflow.replay.bundle`).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

from twinflow.replay.bundle import DEFAULT_BUDGET_BYTES_GZ, Bundle, ReplayError, build_bundle
from twinflow.schemas import Envelope

#: The entry-point group a simulator registers its runner on (section 2.2).
RUNNER_GROUP = "twinflow.runners"

#: Asserted verbatim by `T-A1-4` (section 2.5).
NO_RUNNER = "no runner installed"


class SimRunner(Protocol):
    """Discovered via the 'twinflow.runners' entry point group."""

    def run(self, *, seed: int, config: Path, until_sim_seconds: float) -> AsyncIterator[Envelope]:
        """Yield every envelope of one seeded run, up to `until_sim_seconds`."""


class ReplayConfig(BaseModel):
    """`replay.yaml` (section 6.3), the part this release reads."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    seed: int
    config: Path
    until_sim_seconds: float = Field(gt=0)
    #: The run identity the runner states: run id, seed, config hash, tick
    #: rate, sim epoch, version, and the synthetic declaration (section 3.2).
    run: dict[str, Any]
    chunk_seconds: int = Field(default=3600, gt=0)
    budget_bytes_gz: int = Field(default=DEFAULT_BUDGET_BYTES_GZ, gt=0)
    tier: Literal["view_model", "full_tap"] = "view_model"


async def _collect(stream: AsyncIterator[Envelope]) -> list[Envelope]:
    return [event async for event in stream]


def record(
    config: ReplayConfig,
    runner: SimRunner,
    *,
    findings: Mapping[str, Any] | None = None,
    transcript: Mapping[str, Any] | None = None,
    cassette: Mapping[str, Any] | None = None,
) -> Bundle:
    """Run one seeded shift through `runner` and return it as a bundle.

    The run's stated seed has to be the configured seed. A runner that answered
    with a different run would produce a bundle labeled with a seed nobody can
    reproduce it from.
    """
    stated = config.run.get("seed")
    if stated is not None and int(stated) != config.seed:
        raise ReplayError(
            f"the run states seed {stated} and the configuration asks for {config.seed}"
        )
    events = asyncio.run(
        _collect(
            runner.run(
                seed=config.seed, config=config.config, until_sim_seconds=config.until_sim_seconds
            )
        )
    )
    tick_hz = int(config.run["tick_hz"])
    late = [e.id for e in events if int(e.twinflowsimts) > config.until_sim_seconds * tick_hz]
    if late:
        raise ReplayError(
            f"the runner yielded {len(late)} envelopes past {config.until_sim_seconds} sim seconds"
        )
    return build_bundle(
        events,
        {**config.run, "seed": config.seed},
        findings=findings,
        transcript=transcript,
        cassette=cassette,
        chunk_seconds=config.chunk_seconds,
        horizon_seconds=int(config.until_sim_seconds),
        limit_bytes_gz=config.budget_bytes_gz,
        tier=config.tier,
    )


def installed_runner(name: str | None = None) -> SimRunner:
    """The runner registered under `name`, or the only one installed."""
    found = {point.name: point for point in entry_points(group=RUNNER_GROUP)}
    if not found:
        raise ReplayError(f"{NO_RUNNER}: no distribution registers the {RUNNER_GROUP} entry point")
    if name is None:
        if len(found) > 1:
            raise ReplayError(f"several runners are installed, name one of {sorted(found)}")
        name = next(iter(found))
    if name not in found:
        raise ReplayError(f"{NO_RUNNER} under the name {name!r}; installed: {sorted(found)}")
    return found[name].load()()
