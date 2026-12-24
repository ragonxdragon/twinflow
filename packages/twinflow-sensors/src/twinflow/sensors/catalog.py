"""The sensor catalog: what a sensor type is, read from YAML and checked at load.

WP-P3-03, docs/design/iot-fleet.md 3.1, 3.2, and 3.9. A sensor type is one
entry in `catalog/sensors/{category}.yaml`. An entry names the channels the
type publishes, the signal model of each channel, the ways the type fails,
and the capabilities it unlocks. `catalog/capabilities.yaml` lists every
capability an entry may name, with the code that realizes it and the test
that proves it.

`load_sensor_catalog` reads both and returns a `SensorCatalog`, or raises
`twinflow.config.ConfigError` carrying every finding at once, each with the
line and column of the YAML it is about. The load has two stages:

    shape   each file against its published schema, `config/sensor_catalog`
            or `config/sensor_capabilities`. An unknown key is an error.
    rules   what a schema cannot say, because it spans two keys, two entries,
            or two files. These carry the codes TF-C501 to TF-C516.

The rules, with the invariant of section 3.1 each one holds:

    TF-C501  an entry lives in the file of its own category
    TF-C502  `type_id` is unique across every category file
    TF-C503  a channel id, a mode id, and a capability id are unique in scope
    TF-C504  every `capability_unlocks` id resolves in the registry (INV-CAT-4)
    TF-C505  every capability names `realised_by` or `proven_by` (INV-CAT-4)
    TF-C506  a drift of `kind: none` carries a `why` (INV-CAT-1)
    TF-C507  an `msa` block declares both sigmas, or carries an `msa_note`
    TF-C508  `(attaches_to, uns_parameter)` is unique across the catalog
    TF-C509  `warn_limit < alarm_limit < trip_limit`, all inside `range`
    TF-C510  an entry with a numeric limit carries a `limit_source`
    TF-C511  an entry has a failure mode or a device fault
    TF-C512  a failure mode targets a channel of its own entry
    TF-C513  a `catalog_id` is an id of the fault catalog
    TF-C514  `status: planned` loads only when the caller allows it
    TF-C515  `phase` is one of the phases the caller passes
    TF-C516  a periodic publish policy has an interval, and an event policy has none

What the load does not check, each for a stated reason:

- A unit is checked for presence. The UCUM code list is not in the tree, so
  gate VG-IOT-05 is not met by this module.
- A signal-model kind is one of the twelve of section 3.2 (INV-CAT-3), and
  its parameters are carried unread. They belong to the model of the kind,
  which checks them when `twinflow.sensors.signal_models` binds the channel.
- The `kind` of a failure mode is a name, and its parameters are carried
  unread. A `FaultInjector` of `twinflow.sensors.faults` resolves
  the kind and checks the parameters when it is built. No load walks every
  declared mode through an injector, which is INV-CAT-2.
- `attaches_to` is checked against the selector grammar. Whether it selects
  a resource of a facility profile is INV-CAT-5, and nothing here reads a
  profile.
- TF-C508 compares the selector text. Two different selectors that select
  the same resource are not found.

Nothing the loader builds is a set (D-03). Entries are ordered by category in
the order of `SENSOR_CATEGORIES`, then by `type_id`. Channels, failure modes,
`capability_unlocks`, and `device_faults` keep their YAML order. Every
collection derived from a mapping is sorted by key.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from twinflow.config import ConfigError, Diagnostic, nearest, parse, validate_schema

__all__ = [
    "FAULT_CATALOG_IDS",
    "SENSOR_CAPABILITIES_SCHEMA",
    "SENSOR_CATALOG_SCHEMA",
    "SENSOR_CATEGORIES",
    "SIGNAL_MODEL_KINDS",
    "CatalogBlock",
    "CatalogCapability",
    "CatalogChannel",
    "CatalogDegradation",
    "CatalogEntry",
    "CatalogFailureMode",
    "CatalogMsa",
    "ResourceSelector",
    "SelectorError",
    "SensorCatalog",
    "load_sensor_catalog",
]

#: The two published schemas, as paths below the schemas root.
SENSOR_CATALOG_SCHEMA = "config/sensor_catalog/v1.json"
SENSOR_CAPABILITIES_SCHEMA = "config/sensor_capabilities/v1.json"

#: The eight categories, in the order of the table in section 3.2. A category
#: file is named for one of them, and `SensorCatalog.entries` follows this order.
SENSOR_CATEGORIES: tuple[str, ...] = (
    "industrial_equipment",
    "environmental_facility",
    "warehouse_logistics",
    "transportation_fleet",
    "electrical_power",
    "safety_compliance",
    "process_chemical",
    "structural",
)

#: The twelve signal-model kinds of section 3.2, in the order it lists them.
SIGNAL_MODEL_KINDS: tuple[str, ...] = (
    "steady_state",
    "first_order_lag",
    "duty_cycled",
    "rotating_machine_vibration",
    "counter",
    "event_stream",
    "rf_read_zone",
    "positional",
    "binary_state",
    "electrochemical",
    "level_gauge",
    "load_bridge",
)

#: Every id of the fault catalog, docs/design/variability-and-faults.md C.4
#: then C.5, in table order. tests/test_sensor_catalog.py reads both tables
#: and fails when this tuple and the document disagree.
FAULT_CATALOG_IDS: tuple[str, ...] = (
    "F-DEV-DROP",
    "F-DEV-CLOCKDRIFT",
    "F-DEV-DUPREAD",
    "F-DEV-GHOST",
    "F-DEV-CRASHLOOP",
    "F-DEV-READRATE",
    "F-DEV-DRIFT",
    "F-DEV-STUCK",
    "F-DEV-CALIB",
    "F-DEV-NOISEUP",
    "F-DEV-FIRMWARE",
    "F-DEV-CERTEXPIRE",
    "F-DEV-PROVISION",
    "F-NET-BROKER",
    "F-NET-BUFOVERFLOW",
    "F-NET-LATENCY",
    "F-NET-REORDER",
    "F-NET-REDELIVER",
    "F-SEC-SPOOF",
    "F-SEC-RANSOM",
    "F-IT-CHANGE",
    "F-CV-OCCLUSION",
    "F-MECH-BEARING",
    "F-MECH-CURRENT",
    "F-MECH-BELTSLIP",
    "F-CONV-JAM",
    "F-SORT-MISDIVERT",
    "F-ASRS-CRANE",
    "F-AMR-DEADLOCK",
    "F-AMR-CONGEST",
    "F-AMR-BATTERY",
    "F-DOCK-CONGEST",
    "F-DOCK-DOOROOS",
    "F-SUP-BADLOT",
    "F-SUP-OUTAGE",
    "F-SUP-LEADTIME",
    "F-PROC-CHANGEOVER",
    "F-PROC-STARVE",
    "F-QUAL-DRIFT",
    "F-SLOT-DECAY",
    "F-DEM-SHOCK",
    "F-EXO-WEATHER",
    "F-LAB-SHORT",
    "F-LAB-TURNOVER",
    "F-COLD-EXCURSION",
    "F-TRANS-DISRUPT",
)

_SEGMENT = re.compile(r"\A[a-z0-9][a-z0-9_-]{0,31}\Z")
_LIMITS = ("warn_limit", "alarm_limit", "trip_limit")


class SelectorError(ValueError):
    """A selector or a resource path that is outside the grammar of section 3.9."""


@dataclass(frozen=True, slots=True)
class ResourceSelector:
    """A selector over the twin's resource tree.

    The grammar is section 3.9's: dot-delimited segments, where a segment is
    a name, `*` for exactly one level, or `**` for one or more levels. A
    wildcard is a whole segment and never part of a name.
    """

    text: str

    def __post_init__(self) -> None:
        for segment in self.text.split("."):
            if segment not in ("*", "**") and not _SEGMENT.match(segment):
                raise SelectorError(
                    f"{self.text!r} is not a selector: the segment {segment!r} is not "
                    "a name, '*', or '**'"
                )

    @property
    def segments(self) -> tuple[str, ...]:
        return tuple(self.text.split("."))

    def matches(self, resource: str) -> bool:
        """Whether this selector selects one resource path, such as `receiving.dock.3.portal`."""
        levels = tuple(resource.split("."))
        for level in levels:
            if not _SEGMENT.match(level):
                raise SelectorError(
                    f"{resource!r} is not a resource path: the level {level!r} is not a name"
                )
        segments = self.segments
        # reachable[j] says the segments read so far can consume the first j levels.
        reachable = [True] + [False] * len(levels)
        for segment in segments:
            following = [False] * (len(levels) + 1)
            if segment == "**":
                seen = False
                for j in range(len(levels)):
                    seen = seen or reachable[j]
                    following[j + 1] = seen
            else:
                for j, level in enumerate(levels):
                    following[j + 1] = reachable[j] and segment in ("*", level)
            reachable = following
        return reachable[len(levels)]


@dataclass(frozen=True, slots=True)
class CatalogBlock:
    """A block tagged by `kind`, with the parameters of that kind sorted by name.

    A nested mapping is a tuple of `(key, value)` pairs sorted by key, and a
    list is a tuple, so a block holds nothing that can be changed after load.
    """

    kind: str
    params: tuple[tuple[str, Any], ...] = ()

    def get(self, name: str, default: Any = None) -> Any:
        for key, value in self.params:
            if key == name:
                return value
        return default


@dataclass(frozen=True, slots=True)
class CatalogMsa:
    """The measurement-system declaration of one channel.

    Either both variance components are declared, or `note` says why the
    channel takes no part in a gauge study.
    """

    repeatability_sigma: float | None = None
    reproducibility_sigma: float | None = None
    note: str | None = None
    source: str | None = None

    @property
    def declared(self) -> bool:
        """Whether both variance components are present."""
        return self.repeatability_sigma is not None and self.reproducibility_sigma is not None


@dataclass(frozen=True, slots=True)
class CatalogDegradation:
    """How a channel degrades, and the limits it is judged against."""

    kind: str
    rate_per_day: float | None = None
    warn_limit: float | None = None
    alarm_limit: float | None = None
    trip_limit: float | None = None

    def limits(self) -> tuple[tuple[str, float], ...]:
        """The limits that are present, from the first reached to the last."""
        present = ((name, getattr(self, name)) for name in _LIMITS)
        return tuple((name, value) for name, value in present if value is not None)


@dataclass(frozen=True, slots=True)
class CatalogChannel:
    """One channel of a sensor type: what it measures and how its signal behaves."""

    channel_id: str
    measurand: str
    unit: str
    datatype: str
    uns_parameter: str
    publish_policy: CatalogBlock
    signal_kind: str
    signal_params: tuple[tuple[str, Any], ...]
    baseline: CatalogBlock
    noise: CatalogBlock
    drift: CatalogBlock
    msa: CatalogMsa
    degradation: CatalogDegradation | None = None
    #: `(min, max)` of the measuring range.
    range: tuple[float, float] | None = None
    resolution: float | None = None
    accuracy: CatalogBlock | None = None
    #: The standard deviation of the offset one device carries for its whole
    #: life, in the channel's unit. None when the channel declares none.
    unit_offset_sigma: float | None = None


@dataclass(frozen=True, slots=True)
class CatalogFailureMode:
    """One way a channel fails, tied to an id of the fault catalog."""

    mode_id: str
    catalog_id: str
    kind: str
    target_channel: str
    detection_signature: str
    hazard: CatalogBlock | None = None
    params: tuple[tuple[str, Any], ...] = ()
    severity: int | None = None
    pf_interval_hours: float | None = None


@dataclass(frozen=True, slots=True)
class CatalogEntry:
    """One sensor type."""

    type_id: str
    display_name: str
    category: str
    status: str
    phase: str
    attaches_to: ResourceSelector
    edge_tier_default: int
    capability_unlocks: tuple[str, ...]
    channels: tuple[CatalogChannel, ...]
    failure_modes: tuple[CatalogFailureMode, ...] = ()
    device_faults: tuple[str, ...] = ()
    physics_note: str | None = None
    limit_source: str | None = None

    def channel(self, channel_id: str) -> CatalogChannel:
        for channel in self.channels:
            if channel.channel_id == channel_id:
                return channel
        raise KeyError(f"{self.type_id} has no channel {channel_id!r}")


@dataclass(frozen=True, slots=True)
class CatalogCapability:
    """One capability a sensor type may unlock, and what stands behind it."""

    id: str
    #: The dotted path of the function or class that realizes the capability.
    realised_by: str | None = None
    #: The test that proves it: a repository path and a test name joined by `::`.
    proven_by: str | None = None


@dataclass(frozen=True, slots=True)
class SensorCatalog:
    """Every sensor type that loaded, and the capability registry they resolve in."""

    #: Ordered by category in the order of `SENSOR_CATEGORIES`, then by `type_id`.
    entries: tuple[CatalogEntry, ...]
    #: Sorted by id.
    capabilities: tuple[CatalogCapability, ...]

    def entry(self, type_id: str) -> CatalogEntry:
        for entry in self.entries:
            if entry.type_id == type_id:
                return entry
        raise KeyError(f"the catalog has no sensor type {type_id!r}")

    def capability(self, capability_id: str) -> CatalogCapability:
        for capability in self.capabilities:
            if capability.id == capability_id:
                return capability
        raise KeyError(f"the registry has no capability {capability_id!r}")

    def entries_by_category(self) -> tuple[tuple[str, tuple[CatalogEntry, ...]], ...]:
        """All eight categories in their fixed order, each with its entries by `type_id`."""
        return tuple(
            (category, tuple(entry for entry in self.entries if entry.category == category))
            for category in SENSOR_CATEGORIES
        )

    def signal_model_kinds(self) -> tuple[str, ...]:
        """The kinds the catalog uses, in the order of `SIGNAL_MODEL_KINDS`."""
        used = [channel.signal_kind for entry in self.entries for channel in entry.channels]
        return tuple(kind for kind in SIGNAL_MODEL_KINDS if kind in used)

    def channel_bindings(self) -> tuple[tuple[str, str, str, str], ...]:
        """`(type_id, channel_id, attaches_to, uns_parameter)` of every channel, in catalog order.

        This is the order a channel is bound to a UNS path in, and INV-CAT-7
        asserts it is the same in two processes with different hash seeds.
        """
        return tuple(
            (entry.type_id, channel.channel_id, entry.attaches_to.text, channel.uns_parameter)
            for entry in self.entries
            for channel in entry.channels
        )


def load_sensor_catalog(
    root: str | Path,
    *,
    capabilities: str | Path | None = None,
    schemas_root: Path | None = None,
    allow_status_planned: bool = False,
    phases: Sequence[str] | None = None,
) -> SensorCatalog:
    """Read every category file under `root` and the capability registry beside it.

    `root` is the directory of category files, `catalog/sensors` in this
    repository. `capabilities` defaults to `capabilities.yaml` in the parent
    of `root`. `allow_status_planned` admits an entry with `status: planned`,
    which a release build refuses. `phases`, when given, is the set of phase
    names an entry may carry.

    Raises `twinflow.config.ConfigError` with every finding when any file
    fails its schema or a rule.
    """
    root = Path(root)
    registry_path = (
        Path(capabilities) if capabilities is not None else root.parent / ("capabilities.yaml")
    )
    schemas = _schemas_root(schemas_root)
    sources: dict[str, list[str]] = {}
    diagnostics: list[Diagnostic] = []

    registry_document = _read(
        registry_path, schemas / SENSOR_CAPABILITIES_SCHEMA, sources, diagnostics
    )
    registered: list[Any] = []
    if registry_document is not None:
        registered = list(registry_document["capabilities"])
        diagnostics += _check_registry(registered, registry_path.as_posix())
    capability_ids = [str(row["id"]) for row in registered]

    documents: list[tuple[str, str, Any]] = []
    for path in sorted(root.glob("*.yaml"), key=_category_order):
        display = path.as_posix()
        if path.stem not in SENSOR_CATEGORIES:
            sources[display] = path.read_text(encoding="utf-8").splitlines()
            hint = nearest(path.stem, list(SENSOR_CATEGORIES))
            diagnostics.append(
                Diagnostic(
                    code="TF-C501",
                    message=f"{path.name} is not a category file",
                    path=display,
                    line=1,
                    column=1,
                    suggestion=(
                        f"did you mean {hint}.yaml?"
                        if hint
                        else "name the file for one of the eight categories"
                    ),
                    notes=(f"the categories are: {', '.join(SENSOR_CATEGORIES)}",),
                )
            )
            continue
        document = _read(path, schemas / SENSOR_CATALOG_SCHEMA, sources, diagnostics)
        if document is not None:
            documents.append((path.stem, display, document))

    for category, display, document in documents:
        for node in document:
            diagnostics += _check_entry(
                node,
                display,
                category=category,
                capability_ids=capability_ids,
                registry_known=registry_document is not None,
                allow_status_planned=allow_status_planned,
                phases=phases,
            )
    diagnostics += _check_across(documents)

    if diagnostics:
        rendered = "\n\n".join(d.render(sources.get(d.path)) for d in diagnostics)
        raise ConfigError(diagnostics, rendered)

    entries = [_entry(node) for _, _, document in documents for node in document]
    entries.sort(key=lambda entry: (SENSOR_CATEGORIES.index(entry.category), entry.type_id))
    registry = sorted((_capability(row) for row in registered), key=lambda row: row.id)
    return SensorCatalog(entries=tuple(entries), capabilities=tuple(registry))


def _schemas_root(explicit: Path | None) -> Path:
    if explicit is not None:
        return explicit
    # packages/twinflow-sensors/src/twinflow/sensors/catalog.py -> repo root
    return Path(__file__).resolve().parents[5] / "schemas"


def _category_order(path: Path) -> tuple[int, str]:
    stem = path.stem
    known = SENSOR_CATEGORIES.index(stem) if stem in SENSOR_CATEGORIES else len(SENSOR_CATEGORIES)
    return (known, path.name)


def _read(
    path: Path, schema_path: Path, sources: dict[str, list[str]], diagnostics: list[Diagnostic]
) -> Any:
    """One file, parsed and held against its schema. None when either stage reported."""
    display = path.as_posix()
    text = path.read_text(encoding="utf-8")
    sources[display] = text.splitlines()
    document, found = parse(text, display)
    if not found:
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
        found = validate_schema(document, schema, display)
    diagnostics += found
    return None if found else document


def _mark(node: Any, key: str | None = None) -> tuple[int, int]:
    """The 1-based line and column a round-trip YAML node, or one of its keys, was read at."""
    lc = getattr(node, "lc", None)
    if lc is None:
        return (1, 1)
    if key is not None:
        try:
            line, column = lc.key(key)
        except (KeyError, TypeError, AttributeError):
            pass
        else:
            return (line + 1, column + 1)
    return (int(lc.line) + 1, int(lc.col) + 1)


def _mark_item(sequence: Any, index: int) -> tuple[int, int]:
    lc = getattr(sequence, "lc", None)
    if lc is None:
        return (1, 1)
    try:
        line, column = lc.item(index)
    except (KeyError, TypeError, AttributeError):
        return _mark(sequence)
    return (line + 1, column + 1)


def _finding(
    code: str,
    message: str,
    path: str,
    at: tuple[int, int],
    suggestion: str,
    *notes: str,
) -> Diagnostic:
    return Diagnostic(
        code=code,
        message=message,
        path=path,
        line=at[0],
        column=at[1],
        suggestion=suggestion,
        notes=notes,
    )


def _duplicates(nodes: Sequence[Any], key: str, what: str, path: str) -> list[Diagnostic]:
    """TF-C503: one finding for each repeat of an id inside one list."""
    first: dict[str, tuple[int, int]] = {}
    found: list[Diagnostic] = []
    for node in nodes:
        name = str(node[key])
        at = _mark(node, key)
        if name in first:
            found.append(
                _finding(
                    "TF-C503",
                    f"{what} {name!r} is declared twice",
                    path,
                    at,
                    "rename one of them, or remove the repeat",
                    f"first declared at line {first[name][0]}",
                )
            )
        else:
            first[name] = at
    return found


def _check_registry(rows: Sequence[Any], path: str) -> list[Diagnostic]:
    found = _duplicates(rows, "id", "capability", path)
    for row in rows:
        if "realised_by" not in row and "proven_by" not in row:
            found.append(
                _finding(
                    "TF-C505",
                    f"capability {row['id']!r} names nothing that realizes or proves it",
                    path,
                    _mark(row, "id"),
                    "add realised_by, proven_by, or both",
                    "a capability no code realizes cannot be claimed by a sensor type",
                )
            )
    return found


def _check_entry(
    node: Any,
    path: str,
    *,
    category: str,
    capability_ids: Sequence[str],
    registry_known: bool,
    allow_status_planned: bool,
    phases: Sequence[str] | None,
) -> list[Diagnostic]:
    found: list[Diagnostic] = []
    type_id = str(node["type_id"])

    if node["category"] != category:
        found.append(
            _finding(
                "TF-C501",
                f"{type_id} declares category {node['category']!r} in the file of {category!r}",
                path,
                _mark(node, "category"),
                f"move the entry to {node['category']}.yaml, or set category to {category!r}",
            )
        )
    if node["status"] == "planned" and not allow_status_planned:
        found.append(
            _finding(
                "TF-C514",
                f"{type_id} has status 'planned', which this load does not admit",
                path,
                _mark(node, "status"),
                "implement the type, or load with allow_status_planned",
            )
        )
    if phases is not None and node["phase"] not in phases:
        found.append(
            _finding(
                "TF-C515",
                f"{type_id} names phase {node['phase']!r}, which is not a known phase",
                path,
                _mark(node, "phase"),
                f"use one of: {', '.join(sorted(phases))}",
            )
        )

    unlocks = node["capability_unlocks"]
    # With no readable registry, every id would fail to resolve, and the
    # registry's own findings already say why.
    if registry_known:
        for index, capability in enumerate(unlocks):
            if capability not in capability_ids:
                hint = nearest(str(capability), list(capability_ids))
                found.append(
                    _finding(
                        "TF-C504",
                        f"{type_id} unlocks {capability!r}, which the registry does not list",
                        path,
                        _mark_item(unlocks, index),
                        (
                            f"did you mean {hint!r}?"
                            if hint
                            else "register the capability with the code that realizes it"
                        ),
                    )
                )

    channels = node["channels"]
    found += _duplicates(channels, "channel_id", f"{type_id} channel", path)
    has_limit = False
    for channel in channels:
        found += _check_channel(channel, type_id, path)
        has_limit = has_limit or any(name in channel.get("degradation", {}) for name in _LIMITS)
    if has_limit and "limit_source" not in node:
        found.append(
            _finding(
                "TF-C510",
                f"{type_id} has a numeric limit and no limit_source",
                path,
                _mark(node, "type_id"),
                "add limit_source, saying where the limits come from",
            )
        )

    modes = node.get("failure_modes", [])
    found += _duplicates(modes, "mode_id", f"{type_id} failure mode", path)
    channel_ids = [str(channel["channel_id"]) for channel in channels]
    for mode in modes:
        if mode["target_channel"] not in channel_ids:
            hint = nearest(str(mode["target_channel"]), channel_ids)
            found.append(
                _finding(
                    "TF-C512",
                    f"{type_id} mode {mode['mode_id']!r} targets {mode['target_channel']!r}, "
                    "which is not a channel of the entry",
                    path,
                    _mark(mode, "target_channel"),
                    f"did you mean {hint!r}?" if hint else f"use one of: {', '.join(channel_ids)}",
                )
            )
        if mode["catalog_id"] not in FAULT_CATALOG_IDS:
            hint = nearest(str(mode["catalog_id"]), list(FAULT_CATALOG_IDS))
            found.append(
                _finding(
                    "TF-C513",
                    f"{type_id} mode {mode['mode_id']!r} names {mode['catalog_id']!r}, "
                    "which is not an id of the fault catalog",
                    path,
                    _mark(mode, "catalog_id"),
                    (
                        f"did you mean {hint!r}?"
                        if hint
                        else "use an id from docs/design/variability-and-faults.md C.4 or C.5"
                    ),
                )
            )
    if not modes and not node.get("device_faults", []):
        found.append(
            _finding(
                "TF-C511",
                f"{type_id} declares no failure mode and no device fault",
                path,
                _mark(node, "type_id"),
                "add failure_modes or device_faults",
                "a sensor type that cannot fail gives a detector nothing to find",
            )
        )
    return found


def _check_channel(channel: Any, type_id: str, path: str) -> list[Diagnostic]:
    found: list[Diagnostic] = []
    name = f"{type_id}.{channel['channel_id']}"

    policy = channel["publish_policy"]
    if policy["kind"] == "periodic" and "interval_s" not in policy:
        found.append(
            _finding(
                "TF-C516",
                f"{name} publishes periodically with no interval",
                path,
                _mark(channel, "publish_policy"),
                "add interval_s, the seconds between two samples",
            )
        )
    if policy["kind"] == "event" and "interval_s" in policy:
        found.append(
            _finding(
                "TF-C516",
                f"{name} publishes on an event and also declares an interval",
                path,
                _mark(channel, "publish_policy"),
                "remove interval_s, or set kind to 'periodic'",
            )
        )

    drift = channel["drift"]
    if drift["kind"] == "none" and not str(drift.get("why", "")).strip():
        found.append(
            _finding(
                "TF-C506",
                f"{name} declares no drift and does not say why",
                path,
                _mark(channel, "drift"),
                "add why, or declare the drift the channel has",
                "INV-CAT-1: a channel cannot silently have no drift characteristic",
            )
        )

    msa = channel["msa"]
    sigmas = "repeatability_sigma" in msa and "reproducibility_sigma" in msa
    if not sigmas and "msa_note" not in msa:
        found.append(
            _finding(
                "TF-C507",
                f"{name} declares neither both variance components nor an msa_note",
                path,
                _mark(channel, "msa"),
                "add repeatability_sigma and reproducibility_sigma, or an msa_note excluding it",
            )
        )

    found += _check_limits(channel, name, path)
    return found


def _check_limits(channel: Any, name: str, path: str) -> list[Diagnostic]:
    """TF-C509: the limits rise in order, the range has an interior, and the limits are in it."""
    found: list[Diagnostic] = []
    degradation = channel.get("degradation", {})
    limits = [(key, float(degradation[key])) for key in _LIMITS if key in degradation]
    for (low_key, low), (high_key, high) in zip(limits, limits[1:], strict=False):
        if not low < high:
            found.append(
                _finding(
                    "TF-C509",
                    f"{name} has {low_key} {low:g} at or above {high_key} {high:g}",
                    path,
                    _mark(degradation, high_key),
                    "order the limits as warn_limit < alarm_limit < trip_limit",
                )
            )
    if "range" not in channel:
        return found
    bounds = channel["range"]
    low, high = float(bounds["min"]), float(bounds["max"])
    if not low < high:
        found.append(
            _finding(
                "TF-C509",
                f"{name} has range min {low:g} at or above max {high:g}",
                path,
                _mark(channel, "range"),
                "set min below max",
            )
        )
        return found
    for key, value in limits:
        if not low <= value <= high:
            found.append(
                _finding(
                    "TF-C509",
                    f"{name} has {key} {value:g} outside its range of {low:g} to {high:g}",
                    path,
                    _mark(degradation, key),
                    "a limit outside the range can never be reached by a reading",
                )
            )
    return found


def _check_across(documents: Sequence[tuple[str, str, Any]]) -> list[Diagnostic]:
    """TF-C502 and TF-C508: the two rules that span category files."""
    found: list[Diagnostic] = []
    types: dict[str, str] = {}
    bindings: dict[tuple[str, str], str] = {}
    for _, path, document in documents:
        for node in document:
            type_id = str(node["type_id"])
            line, column = _mark(node, "type_id")
            if type_id in types:
                found.append(
                    _finding(
                        "TF-C502",
                        f"sensor type {type_id!r} is declared twice",
                        path,
                        (line, column),
                        "a type lives in one category file; remove one declaration",
                        f"first declared at {types[type_id]}",
                    )
                )
                continue
            types[type_id] = f"{path}:{line}"
            for channel in node["channels"]:
                binding = (str(node["attaches_to"]), str(channel["uns_parameter"]))
                owner = f"{type_id}.{channel['channel_id']}"
                if binding in bindings:
                    found.append(
                        _finding(
                            "TF-C508",
                            f"{owner} publishes {binding[1]!r} on {binding[0]!r}, "
                            f"which {bindings[binding]} already does",
                            path,
                            _mark(channel, "uns_parameter"),
                            "give one of the two channels another uns_parameter",
                            "two channels on one UNS topic cannot be told apart",
                        )
                    )
                else:
                    bindings[binding] = owner
    return found


def _plain(value: Any) -> Any:
    """A YAML value as plain immutable data: sorted pairs for a mapping, a tuple for a list."""
    if isinstance(value, dict):
        return tuple((str(key), _plain(value[key])) for key in sorted(value, key=str))
    if isinstance(value, list):
        return tuple(_plain(item) for item in value)
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float):
        return float(value)
    if isinstance(value, str):
        # A folded YAML scalar ends in a line break the author did not write.
        return str(value).strip()
    return value


def _pairs(mapping: Any) -> tuple[tuple[str, Any], ...]:
    return tuple((str(key), _plain(mapping[key])) for key in sorted(mapping, key=str))


def _block(node: Any) -> CatalogBlock:
    return CatalogBlock(
        kind=str(node["kind"]),
        params=tuple(pair for pair in _pairs(node) if pair[0] != "kind"),
    )


def _optional_float(node: Any, key: str) -> float | None:
    return float(node[key]) if key in node else None


def _optional_text(node: Any, key: str) -> str | None:
    return str(node[key]).strip() if key in node else None


def _channel(node: Any) -> CatalogChannel:
    signal = node["signal_model"]
    msa = node["msa"]
    degradation = node.get("degradation")
    bounds = node.get("range")
    return CatalogChannel(
        channel_id=str(node["channel_id"]),
        measurand=str(node["measurand"]),
        unit=str(node["unit"]),
        datatype=str(node["datatype"]),
        uns_parameter=str(node["uns_parameter"]),
        publish_policy=_block(node["publish_policy"]),
        signal_kind=str(signal["kind"]),
        signal_params=_pairs(signal.get("params", {})),
        baseline=_block(signal["baseline"]),
        noise=_block(signal["noise"]),
        drift=_block(node["drift"]),
        msa=CatalogMsa(
            repeatability_sigma=_optional_float(msa, "repeatability_sigma"),
            reproducibility_sigma=_optional_float(msa, "reproducibility_sigma"),
            note=_optional_text(msa, "msa_note"),
            source=_optional_text(msa, "msa_source"),
        ),
        degradation=(
            None
            if degradation is None
            else CatalogDegradation(
                kind=str(degradation["kind"]),
                rate_per_day=_optional_float(degradation, "rate_per_day"),
                warn_limit=_optional_float(degradation, "warn_limit"),
                alarm_limit=_optional_float(degradation, "alarm_limit"),
                trip_limit=_optional_float(degradation, "trip_limit"),
            )
        ),
        range=None if bounds is None else (float(bounds["min"]), float(bounds["max"])),
        resolution=_optional_float(node, "resolution"),
        accuracy=_block(node["accuracy"]) if "accuracy" in node else None,
        unit_offset_sigma=_optional_float(signal, "unit_offset_sigma"),
    )


def _failure_mode(node: Any) -> CatalogFailureMode:
    return CatalogFailureMode(
        mode_id=str(node["mode_id"]),
        catalog_id=str(node["catalog_id"]),
        kind=str(node["kind"]),
        target_channel=str(node["target_channel"]),
        detection_signature=str(node["detection_signature"]).strip(),
        hazard=_block(node["hazard"]) if "hazard" in node else None,
        params=_pairs(node.get("params", {})),
        severity=int(node["severity"]) if "severity" in node else None,
        pf_interval_hours=_optional_float(node, "pf_interval_hours"),
    )


def _entry(node: Any) -> CatalogEntry:
    return CatalogEntry(
        type_id=str(node["type_id"]),
        display_name=str(node["display_name"]),
        category=str(node["category"]),
        status=str(node["status"]),
        phase=str(node["phase"]),
        attaches_to=ResourceSelector(str(node["attaches_to"])),
        edge_tier_default=int(node["edge_tier_default"]),
        capability_unlocks=tuple(str(item) for item in node["capability_unlocks"]),
        channels=tuple(_channel(channel) for channel in node["channels"]),
        failure_modes=tuple(_failure_mode(mode) for mode in node.get("failure_modes", [])),
        device_faults=tuple(str(item) for item in node.get("device_faults", [])),
        physics_note=_optional_text(node, "physics_note"),
        limit_source=_optional_text(node, "limit_source"),
    )


def _capability(node: Any) -> CatalogCapability:
    return CatalogCapability(
        id=str(node["id"]),
        realised_by=_optional_text(node, "realised_by"),
        proven_by=_optional_text(node, "proven_by"),
    )
