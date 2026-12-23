"""Counterfactual replay: the recorded inputs, replayed through a changed config.

Section 5.13 of docs/design/twin-core.md gives replay three modes. This is the
first and the third. `replay --patch` answers "what would yesterday have looked
like with this change" by replaying what the world did verbatim and
re-simulating what the facility did. `replay --exact` is the same run with no
change, and it has to reproduce the recorded log hash.

The line between the two halves is the exogenous boundary. A stream on the
verbatim side is taken from the recorded log, event for event. Everything else
is re-simulated. Getting the line wrong does not fail: it produces a result
that reads like any other and means nothing. A patch that doubles the arrival
rate over arrivals replayed from the record changes no arrival, and the
comparison that follows credits the patch with nothing or with something else.
So the engine owns three checks and runs none of the simulation:

    Before the run, a patch that touches the config a verbatim stream is
    generated from is refused, naming the stream. The boundary has to be
    redeclared for that patch to mean anything.

    After the run, the log that came back is held to the record: the events
    of every verbatim stream are the recorded ones, at the recorded sim times,
    with the recorded data.

    With an empty patch, the log hash is the recorded one. That is
    INV-SCN-01, the null-patch identity, and the design's remark about it is
    that this single property catches almost every replay bug.

The simulation itself arrives through `Resimulate`, a port. This package sits
below the twin and may not import it, and the engine has no need to: whoever
owns the model applies the patch and runs it over the inputs it is handed.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from twinflow.schemas import Envelope
from twinflow.schemas.log_invariants import (
    check_log_invariants,
    compare_runs,
    in_total_order,
    log_hash,
)

#: A stream on this side of the boundary is replayed from the record. It is the
#: default, as section 5.13 has it: exogenous unless declared otherwise.
VERBATIM = "verbatim"

#: A stream on this side is produced again by the model, from the patched config.
RESIMULATED = "resimulated"

Mode = Literal["verbatim", "resimulated"]

#: One RFC 6902 operation, as the JSON object it is. The engine reads `path`
#: and `from` and leaves applying the operation to the re-simulator.
PatchOp = Mapping[str, Any]

#: The model. It is handed the patch and the recorded inputs, in canonical
#: order, and returns the log of the run it made from them.
Resimulate = Callable[[Sequence[PatchOp], tuple[Envelope, ...]], Iterable[Envelope]]


class CounterfactualError(ValueError):
    """A counterfactual the engine will not run, or will not accept the result of."""


class BoundaryConflict(CounterfactualError):
    """A patch that changes what the boundary says is replayed from the record."""

    def __init__(self, stream: str, path: str) -> None:
        super().__init__(
            f"the patch touches {path}, which generates the stream {stream!r}, and the "
            f"boundary replays {stream!r} from the record. Declare it {RESIMULATED!r} for the "
            f"patch to change it, or leave that path out"
        )
        self.stream = stream
        self.path = path


class BoundaryBroken(CounterfactualError):
    """A re-simulated log that does not replay the recorded inputs."""


class ReplayDiverged(CounterfactualError):
    """INV-SCN-01 failed: no change was made and the log is not the recorded one."""


@dataclass(frozen=True)
class ExogenousStream:
    """One input of a run that a counterfactual can replay from the record."""

    name: str
    #: The event types that are the stream, as the log records them.
    event_types: tuple[str, ...]
    #: JSON Pointers into the config that the stream is otherwise generated
    #: from. `*` stands for any one segment. A patch at, above, or below one of
    #: these changes the stream.
    config_paths: tuple[str, ...]


@dataclass(frozen=True)
class CounterfactualRun:
    """A counterfactual log beside the record it was replayed from."""

    patch: tuple[PatchOp, ...]
    #: The recorded inputs the run replayed, in canonical order.
    exogenous: tuple[Envelope, ...]
    events: tuple[Envelope, ...]
    source_hash: str
    hash: str
    #: Why the two logs differ, the first divergence named, or nothing.
    differences: tuple[str, ...]

    @property
    def identical(self) -> bool:
        return self.hash == self.source_hash


def _segments(pointer: str) -> list[str]:
    return [part.replace("~1", "/").replace("~0", "~") for part in pointer.split("/")[1:]]


def _overlaps(path: str, pattern: str) -> bool:
    """Whether a patch at `path` is at, above, or below a path `pattern` matches.

    Above counts because replacing a parent replaces the child. Below counts
    because a change inside a value is a change to it. So the two are compared
    over the length they share, and `-`, the end of a list, meets any segment.
    """
    return all(
        "*" in (ours, theirs) or ours == theirs or ours == "-"
        for ours, theirs in zip(_segments(path), _segments(pattern), strict=False)
    )


def _modes(
    boundary: Mapping[str, str] | None, streams: Sequence[ExogenousStream]
) -> dict[str, str]:
    """Each declared stream's side of the boundary, verbatim unless said otherwise."""
    declared = dict(boundary or {})
    known = {stream.name for stream in streams}
    unknown = sorted(set(declared) - known)
    if unknown:
        raise CounterfactualError(
            f"the boundary names {', '.join(unknown)}, and the streams of this run are "
            f"{', '.join(sorted(known)) or 'none'}"
        )
    for name in sorted(declared):
        if declared[name] not in (VERBATIM, RESIMULATED):
            raise CounterfactualError(
                f"the boundary puts {name} at {declared[name]!r}; a stream is "
                f"{VERBATIM!r} or {RESIMULATED!r}"
            )
    return {stream.name: declared.get(stream.name, VERBATIM) for stream in streams}


def check_boundary(
    patch: Sequence[PatchOp],
    streams: Sequence[ExogenousStream],
    boundary: Mapping[str, str] | None = None,
) -> None:
    """Refuse a patch that changes what the boundary replays from the record."""
    modes = _modes(boundary, streams)
    for op in patch:
        if not isinstance(op.get("path"), str):
            raise CounterfactualError(f"a patch operation carries no path: {dict(op)!r}")
        touched = [op["path"]] + ([op["from"]] if isinstance(op.get("from"), str) else [])
        for stream in streams:
            if modes[stream.name] != VERBATIM:
                continue
            for path in touched:
                if any(_overlaps(path, pattern) for pattern in stream.config_paths):
                    raise BoundaryConflict(stream.name, path)


def exogenous_events(
    source: Iterable[Envelope],
    streams: Sequence[ExogenousStream],
    boundary: Mapping[str, str] | None = None,
) -> tuple[Envelope, ...]:
    """The recorded events of every verbatim stream, in the canonical order."""
    modes = _modes(boundary, streams)
    replayed = {
        kind for stream in streams if modes[stream.name] == VERBATIM for kind in stream.event_types
    }
    return tuple(event for event in in_total_order(source) if event.type in replayed)


def _fact(event: Envelope) -> tuple[str, int, dict[str, Any]]:
    """What a recorded input says, without the bookkeeping a re-run renumbers.

    An event's id and sequence number depend on how many events its producer
    emitted before it, and a counterfactual changes that count. The type, the
    sim time, and the data are the input.
    """
    return (event.type, int(event.twinflowsimts), event.data)


def _hold_to_record(recorded: Sequence[Envelope], replayed: Sequence[Envelope]) -> None:
    if len(recorded) != len(replayed):
        raise BoundaryBroken(
            f"the run replays {len(recorded)} recorded inputs and its log holds "
            f"{len(replayed)} of them"
        )
    for position, (was, now) in enumerate(zip(recorded, replayed, strict=True)):
        if _fact(was) != _fact(now):
            raise BoundaryBroken(
                f"recorded input {position} is {was.type} at tick {was.twinflowsimts} with "
                f"{was.data!r}, and the run has {now.type} at tick {now.twinflowsimts} with "
                f"{now.data!r}"
            )


def replay_patch(
    source: Iterable[Envelope],
    patch: Sequence[PatchOp],
    *,
    streams: Sequence[ExogenousStream],
    resimulate: Resimulate,
    boundary: Mapping[str, str] | None = None,
) -> CounterfactualRun:
    """Replay a recorded run through a patched config, on a declared boundary."""
    recorded = in_total_order(source)
    check_boundary(patch, streams, boundary)
    inputs = exogenous_events(recorded, streams, boundary)

    events = tuple(in_total_order(resimulate(tuple(patch), inputs)))
    violations = check_log_invariants(events)
    if violations:
        raise CounterfactualError(
            "the re-simulated log is not a valid log: " + "; ".join(map(str, violations))
        )
    _hold_to_record(inputs, exogenous_events(events, streams, boundary))

    return CounterfactualRun(
        patch=tuple(patch),
        exogenous=inputs,
        events=events,
        source_hash=log_hash(recorded),
        hash=log_hash(events),
        differences=tuple(compare_runs(recorded, events)),
    )


def null_patch_identity(
    source: Iterable[Envelope],
    *,
    streams: Sequence[ExogenousStream],
    resimulate: Resimulate,
    boundary: Mapping[str, str] | None = None,
) -> CounterfactualRun:
    """INV-SCN-01, and `replay --exact`: no patch, so the recorded log hash exactly."""
    run = replay_patch(source, (), streams=streams, resimulate=resimulate, boundary=boundary)
    if not run.identical:
        raise ReplayDiverged(
            "the run was replayed with no change and its log is not the recorded one: "
            + "; ".join(run.differences)
        )
    return run
