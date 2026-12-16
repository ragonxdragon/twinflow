"""The `replay.manifest.v1` bundle: write it, read it, and check it.

docs/design/dashboard-replay.md section 4.4 is the contract. A bundle is a
directory holding `manifest.json`, the recorded envelopes in gzipped chunks of
canonical JSON, and the findings the run produced. Every numeric field in the
manifest is counted or measured from the files written beside it, so no number
in a shipped manifest is typed by a human.

What the manifest states and what it leaves out
-----------------------------------------------
The manifest describes the recording this release produces, not the recording
the design will eventually produce. Section 4.4 names view-model frames,
keyframes, and media. Nothing in this release records any of them, so
`counts.frames` is zero, `keyframes` is empty, and `media` is absent. A manifest
that carried a placeholder for each would describe a bundle that does not exist.

An agent transcript, the questions it answers, and the cassette of model
responses behind it are present when the caller hands them in. A bundle recorded
without them states zero agent turns.

The size budget (`BG-BUNDLE-1`)
-------------------------------
`budget.bytes_gz` is the gzipped size of every file the manifest names, plus
the gzipped size of the manifest itself. A file already written as gzip counts
at its size on disk; any other file counts at the size gzip at level 9 makes of
it, which is what a static host that compresses on the wire sends. The
manifest carries the total that includes its own compressed size, so the total
is found by iterating to a fixed point. Some manifests have none: stating one
total gives another and stating that gives the first. Newlines at the end of the
file change its compressed size and nothing it says, so they are added until a
total states itself.

`record` refuses a bundle over `limit_bytes_gz` and names every file's share,
because a budget breach is a build failure rather than a number to read later.
"""

from __future__ import annotations

import gzip
import hashlib
import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from twinflow.schemas import Envelope
from twinflow.schemas.log_invariants import canonical_bytes, in_total_order, log_hash, pretty_json

#: The schema id section 4.4 fixes for the on-disk contract.
MANIFEST_SCHEMA = "replay.manifest.v1"

#: The manifest's file name, at the root of a bundle.
MANIFEST_FILENAME = "manifest.json"

#: Where the envelope chunks live inside a bundle.
CHUNK_DIRECTORY = "events"

#: `BG-BUNDLE-1`: 25 MiB gzipped, the budget section 7.3.2 chooses for an
#: eight-hour mid-market shift. A configuration value, not a result.
DEFAULT_BUDGET_BYTES_GZ = 25 * 1024 * 1024

#: The gzip level every chunk is written at and every other file is counted at.
#: Fixed, because section 4.4.4 makes a fixed level part of byte reproducibility.
GZIP_LEVEL = 9

#: Files `publish` writes beside the manifest and outside it, so the manifest
#: stays deterministic (section 4.4.4). `check` knows them by name.
SIDECARS = frozenset({"dataset_card.md", "provenance.json"})

#: How many rounds the budget fixed point may take before a newline is added.
_BUDGET_ROUNDS = 8

#: How many newlines the manifest may end in before the build refuses.
_BUDGET_PADDING = 32


class ReplayError(RuntimeError):
    """A bundle that cannot be written, read, or published as asked."""


class BundleTooLarge(ReplayError):
    """`BG-BUNDLE-1`: the gzipped bundle is over its budget."""


class _Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)


class RunRecord(BaseModel):
    """The run a bundle records. Section 3.2 owns the identity fields.

    Open to further fields, because the identity a runner reports grows with
    the twin (a scenario id, a replication index) and the bundle carries
    whatever the run stated about itself rather than a subset chosen here.
    """

    model_config = ConfigDict(extra="allow", frozen=True)

    run_id: str
    seed: int
    log_hash: str
    tick_hz: int = Field(gt=0)
    sim_epoch: str
    twinflow_version: str
    synthetic: Literal["fully_synthetic", "hybrid_hil"]


class Counts(_Frozen):
    """Section 4.4.2. Every value is counted from the files written."""

    frames: int = Field(ge=0)
    envelopes: int = Field(ge=0)
    findings: int = Field(ge=0)
    devices: int = Field(ge=0)
    agent_turns: int = Field(ge=0)


class Chunk(_Frozen):
    """One gzipped chunk of newline-delimited canonical envelopes."""

    path: str
    #: Whole sim seconds, start inclusive and end exclusive.
    sim_time_range: tuple[int, int]
    #: Per producer, because `seq` is dense per (run, producer) (D-07).
    seq_ranges: dict[str, tuple[int, int]]
    envelopes: int = Field(ge=0)
    bytes: int = Field(ge=0)
    sha256: str


class Keyframe(_Frozen):
    """A seek target (section 4.4.4). No release records one yet."""

    path: str
    sim_time: float
    at_seq_by_producer: dict[str, int]
    sha256: str


class FileEntry(_Frozen):
    """A file the manifest names by size and hash."""

    path: str
    bytes: int = Field(ge=0)
    sha256: str


class Question(_Frozen):
    """A recorded question (section 5.10.2), and the transcript turns that answer it."""

    id: str
    sim_time: float
    text: str
    turn_ids: tuple[str, ...]


class Budget(_Frozen):
    """`BG-BUNDLE-1`, measured against its configured limit."""

    bytes_gz: int = Field(ge=0)
    limit_bytes_gz: int = Field(gt=0)


class BundleManifest(_Frozen):
    """`replay.manifest.v1`, the on-disk contract of section 4.4."""

    manifest_schema: Literal["replay.manifest.v1"] = Field(default=MANIFEST_SCHEMA, alias="schema")
    run: RunRecord
    tier: Literal["view_model", "full_tap"] = "view_model"
    #: Whole sim seconds, from the start of the run to its horizon, both inclusive.
    sim_time_range: tuple[int, int]
    producers: tuple[str, ...]
    counts: Counts
    chunks: tuple[Chunk, ...]
    keyframes: tuple[Keyframe, ...] = ()
    findings: FileEntry | None = None
    transcript: FileEntry | None = None
    cassette: FileEntry | None = None
    questions: tuple[Question, ...] = ()
    budget: Budget

    def to_json(self) -> bytes:
        """The bytes `manifest.json` holds: sorted, indented, newline-terminated."""
        payload = self.model_dump(mode="json", by_alias=True, exclude_none=True)
        return pretty_json(payload).encode("utf-8")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def gzip_bytes(data: bytes) -> bytes:
    """Gzip with `mtime=0` and no file name, so equal input gives equal output."""
    return gzip.compress(data, compresslevel=GZIP_LEVEL, mtime=0)


def gz_size(path: str, data: bytes) -> int:
    """What one file costs toward `BG-BUNDLE-1`."""
    return len(data) if path.endswith(".gz") else len(gzip_bytes(data))


@dataclass(frozen=True)
class Bundle:
    """A bundle in memory: its manifest and every file it names.

    `files` maps a path relative to the bundle root to its bytes, and includes
    `manifest.json` itself, so writing a bundle is writing `files` and nothing
    else.
    """

    manifest: BundleManifest
    files: Mapping[str, bytes] = field(repr=False)

    def write(self, root: Path) -> None:
        """Write every file under `root`, which must be absent or empty."""
        _require_empty(root)
        for name, data in sorted(self.files.items()):
            target = root / PurePosixPath(name)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)

    @classmethod
    def read(cls, root: Path) -> Bundle:
        """Read the manifest under `root` and every file it names."""
        manifest = read_manifest(root)
        files = {MANIFEST_FILENAME: (root / MANIFEST_FILENAME).read_bytes()}
        for name in named_files(manifest):
            path = root / PurePosixPath(name)
            if not path.is_file():
                raise ReplayError(f"{root} is missing {name}, which its manifest names")
            files[name] = path.read_bytes()
        return cls(manifest=manifest, files=files)


def _require_empty(root: Path) -> None:
    if root.exists() and any(root.iterdir()):
        raise FileExistsError(f"{root} is not empty; remove it or name another directory")


def _documents(manifest: BundleManifest) -> list[FileEntry]:
    entries = (manifest.findings, manifest.transcript, manifest.cassette)
    return [entry for entry in entries if entry is not None]


def named_files(manifest: BundleManifest) -> list[str]:
    """Every file the manifest names, apart from itself."""
    names = [chunk.path for chunk in manifest.chunks]
    names += [keyframe.path for keyframe in manifest.keyframes]
    names += [entry.path for entry in _documents(manifest)]
    return names


def read_manifest(root: Path) -> BundleManifest:
    path = root / MANIFEST_FILENAME
    try:
        return BundleManifest.model_validate_json(path.read_bytes())
    except FileNotFoundError as error:
        raise ReplayError(f"{root} holds no {MANIFEST_FILENAME}") from error
    except ValidationError as error:
        raise ReplayError(f"{path} is not a {MANIFEST_SCHEMA} manifest: {error}") from error


def _sim_seconds(event: Envelope, tick_hz: int) -> int:
    return int(event.twinflowsimts) // tick_hz


def _devices(events: Sequence[Envelope]) -> int:
    """Distinct device subjects: the topics telemetry was published on."""
    return len(
        {
            event.subject
            for event in events
            if event.type.startswith("twinflow.telemetry.") and event.subject is not None
        }
    )


def build_bundle(
    events: Iterable[Envelope],
    run: Mapping[str, Any],
    *,
    findings: Mapping[str, Any] | None = None,
    transcript: Mapping[str, Any] | None = None,
    cassette: Mapping[str, Any] | None = None,
    chunk_seconds: int = 3600,
    horizon_seconds: int | None = None,
    limit_bytes_gz: int = DEFAULT_BUDGET_BYTES_GZ,
    tier: Literal["view_model", "full_tap"] = "view_model",
) -> Bundle:
    """Lay one recorded run out as a bundle, and measure it.

    `run` is the identity the runner stated. `log_hash` is computed here from
    the events and, when `run` already states one, compared with it: a bundle
    whose events do not hash to the run's own hash is a different run.

    `findings` is the report the run's judge produced, with a `findings` list.
    `transcript` holds a `turns` list, each turn with an `id`, a `question`, and
    the `sim_time` it was asked at. `cassette` is the model responses the turns
    were resolved from, and a transcript without one is refused: a reader could
    not rebuild it.
    """
    if (transcript is None) != (cassette is None):
        raise ReplayError("a transcript and the cassette it was resolved from travel together")
    if chunk_seconds <= 0:
        raise ReplayError("chunk_seconds is a positive number of sim seconds")
    ordered = in_total_order(events)
    if not ordered:
        raise ReplayError("the runner produced no envelopes, so there is nothing to record")

    computed = log_hash(ordered)
    stated = run.get("log_hash")
    if stated is not None and stated != computed:
        raise ReplayError(
            f"the run states log hash {stated} and its envelopes hash to {computed}. "
            f"The recording is not the run it names"
        )
    record = RunRecord.model_validate({**run, "log_hash": computed})
    tick_hz = record.tick_hz

    by_chunk: dict[int, list[Envelope]] = {}
    for event in ordered:
        by_chunk.setdefault(_sim_seconds(event, tick_hz) // chunk_seconds, []).append(event)

    files: dict[str, bytes] = {}
    chunks: list[Chunk] = []
    for index, (slot, members) in enumerate(sorted(by_chunk.items())):
        lines = [
            canonical_bytes(event.model_dump(mode="json", exclude_none=True)) for event in members
        ]
        data = gzip_bytes(b"\n".join(lines) + b"\n")
        path = f"{CHUNK_DIRECTORY}/{index:04d}.ndjson.gz"
        files[path] = data
        seq: dict[str, list[int]] = {}
        for event in members:
            seq.setdefault(event.twinflowproducerid, []).append(int(event.twinflowseq))
        chunks.append(
            Chunk(
                path=path,
                sim_time_range=(slot * chunk_seconds, (slot + 1) * chunk_seconds),
                seq_ranges={p: (min(s), max(s)) for p, s in sorted(seq.items())},
                envelopes=len(lines),
                bytes=len(data),
                sha256=sha256_hex(data),
            )
        )

    entries: dict[str, FileEntry | None] = {}
    documents = {"findings": findings, "transcript": transcript, "cassette": cassette}
    for name, document in documents.items():
        entries[name] = None
        if document is None:
            continue
        path = f"{name}.json"
        data = pretty_json(dict(document)).encode("utf-8")
        files[path] = data
        entries[name] = FileEntry(path=path, bytes=len(data), sha256=sha256_hex(data))
    finding_count = len((findings or {}).get("findings") or [])
    turns = (transcript or {}).get("turns") or []

    last = _sim_seconds(ordered[-1], tick_hz)
    end = last if horizon_seconds is None else horizon_seconds
    if last > end:
        raise ReplayError(f"an envelope at sim second {last} is past the horizon {end}")
    base = {
        "run": record,
        "tier": tier,
        "sim_time_range": (0, end),
        "producers": tuple(sorted({event.twinflowproducerid for event in ordered})),
        "counts": Counts(
            frames=0,
            envelopes=len(ordered),
            findings=finding_count,
            devices=_devices(ordered),
            agent_turns=len(turns),
        ),
        "chunks": tuple(chunks),
        **entries,
        "questions": tuple(
            Question(
                id=turn["id"],
                sim_time=turn["sim_time"],
                text=turn["question"],
                turn_ids=(turn["id"],),
            )
            for turn in turns
        ),
    }

    others = sum(gz_size(name, data) for name, data in files.items())
    total = others
    for attempt in range(_BUDGET_ROUNDS * _BUDGET_PADDING):
        manifest = BundleManifest.model_validate(
            {**base, "budget": Budget(bytes_gz=total, limit_bytes_gz=limit_bytes_gz)}
        )
        encoded = manifest.to_json() + b"\n" * (attempt // _BUDGET_ROUNDS)
        measured = others + gz_size(MANIFEST_FILENAME, encoded)
        if measured == total:
            break
        total = measured
    else:
        raise ReplayError(
            f"the gzipped bundle size did not settle with {_BUDGET_PADDING - 1} newlines added, "
            f"so no budget figure can be written"
        )

    if total > limit_bytes_gz:
        shares = sorted(((gz_size(name, data), name) for name, data in files.items()), reverse=True)
        breakdown = "\n".join(f"  {size:>12}  {name}" for size, name in shares)
        raise BundleTooLarge(
            f"BG-BUNDLE-1: the bundle is {total} bytes gzipped and the budget is "
            f"{limit_bytes_gz}. Per file:\n{breakdown}"
        )

    files[MANIFEST_FILENAME] = encoded
    return Bundle(manifest=manifest, files=files)


class CheckReport(_Frozen):
    """What `check` found. `ok` is true only when `problems` is empty."""

    path: str
    problems: tuple[str, ...]
    warnings: tuple[str, ...]
    envelopes: int = Field(ge=0)
    bytes_gz: int | None = None

    @property
    def ok(self) -> bool:
        return not self.problems


def check(path: Path, *, strict: bool = True) -> CheckReport:
    """Check a bundle on disk against its manifest.

    Every chunk hash, size, and line count; the per-producer sequence ranges;
    the sim-time range each chunk claims; the counts; the log hash recomputed
    from the envelopes; and the size budget recomputed from the files. With
    `strict`, a file in the bundle directory that the manifest does not name is
    a problem rather than a warning, because a published bundle is exactly the
    files its manifest vouches for.
    """
    problems: list[str] = []
    warnings: list[str] = []
    try:
        manifest = read_manifest(path)
    except ReplayError as error:
        return CheckReport(path=str(path), problems=(str(error),), warnings=(), envelopes=0)

    tick_hz = manifest.run.tick_hz
    events: list[Envelope] = []
    named = set(named_files(manifest)) | {MANIFEST_FILENAME}
    gz_total = 0

    for chunk in manifest.chunks:
        data = _read(path, chunk.path, problems)
        if data is None:
            continue
        gz_total += gz_size(chunk.path, data)
        if len(data) != chunk.bytes:
            problems.append(
                f"{chunk.path} is {len(data)} bytes and the manifest says {chunk.bytes}"
            )
        if sha256_hex(data) != chunk.sha256:
            problems.append(f"{chunk.path} does not match its recorded sha256")
            continue
        try:
            lines = gzip.decompress(data).splitlines()
            members = [Envelope.model_validate_json(line) for line in lines if line]
        except (OSError, ValidationError) as error:
            problems.append(f"{chunk.path} does not read as gzipped envelopes: {error}")
            continue
        if len(members) != chunk.envelopes:
            problems.append(
                f"{chunk.path} holds {len(members)} envelopes and the manifest says "
                f"{chunk.envelopes}"
            )
        start, end = chunk.sim_time_range
        outside = [e.id for e in members if not start <= _sim_seconds(e, tick_hz) < end]
        if outside:
            problems.append(f"{chunk.path} holds {len(outside)} envelopes outside [{start}, {end})")
        seq: dict[str, list[int]] = {}
        for event in members:
            seq.setdefault(event.twinflowproducerid, []).append(int(event.twinflowseq))
        found = {p: (min(s), max(s)) for p, s in seq.items()}
        if found != dict(chunk.seq_ranges):
            problems.append(f"{chunk.path} covers sequence ranges {found}, not {chunk.seq_ranges}")
        events.extend(members)

    for entry in _documents(manifest):
        data = _read(path, entry.path, problems)
        if data is None:
            continue
        gz_total += gz_size(entry.path, data)
        if len(data) != entry.bytes or sha256_hex(data) != entry.sha256:
            problems.append(f"{entry.path} does not match its recorded size and sha256")
    for keyframe in manifest.keyframes:
        data = _read(path, keyframe.path, problems)
        if data is not None:
            gz_total += gz_size(keyframe.path, data)
            if sha256_hex(data) != keyframe.sha256:
                problems.append(f"{keyframe.path} does not match its recorded sha256")

    counts = manifest.counts
    if len(events) != counts.envelopes:
        problems.append(
            f"the chunks hold {len(events)} envelopes and counts say {counts.envelopes}"
        )
    if counts.envelopes <= counts.frames:
        problems.append("counts.envelopes does not exceed counts.frames (section 4.4.2)")
    if events and log_hash(events) != manifest.run.log_hash:
        problems.append("the envelopes do not hash to the run's log hash")
    for entry, key, counted in (
        (manifest.findings, "findings", counts.findings),
        (manifest.transcript, "turns", counts.agent_turns),
    ):
        data = None if entry is None else _read(path, entry.path, [])
        if entry is None or data is None:
            continue
        try:
            listed = len(json.loads(data).get(key) or [])
        except (ValueError, AttributeError):
            listed = -1
        if listed != counted:
            problems.append(f"{entry.path} lists {listed} {key} and counts say {counted}")

    manifest_bytes = _read(path, MANIFEST_FILENAME, problems) or b""
    gz_total += gz_size(MANIFEST_FILENAME, manifest_bytes)
    if gz_total != manifest.budget.bytes_gz:
        problems.append(
            f"the files measure {gz_total} bytes gzipped and budget.bytes_gz says "
            f"{manifest.budget.bytes_gz}"
        )
    if manifest.budget.bytes_gz > manifest.budget.limit_bytes_gz:
        problems.append(
            f"BG-BUNDLE-1: {manifest.budget.bytes_gz} bytes gzipped is over the "
            f"{manifest.budget.limit_bytes_gz} byte budget"
        )

    stray = sorted(
        p.relative_to(path).as_posix()
        for p in path.rglob("*")
        if p.is_file() and p.relative_to(path).as_posix() not in named | SIDECARS
    )
    for name in stray:
        (problems if strict else warnings).append(
            f"{name} is in the bundle and not in its manifest"
        )

    return CheckReport(
        path=str(path),
        problems=tuple(problems),
        warnings=tuple(warnings),
        envelopes=len(events),
        bytes_gz=gz_total,
    )


def _read(root: Path, name: str, problems: list[str]) -> bytes | None:
    try:
        return (root / PurePosixPath(name)).read_bytes()
    except OSError:
        problems.append(f"{name} is named in the manifest and is not in the bundle")
        return None
