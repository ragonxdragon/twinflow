"""Facility templates, and the doctor that reads a facility file against one.

A new facility file starts as a copy of a template, which is a shipped profile
the twin already runs. `init_facility` writes that copy. `doctor` reads the file
its author has been editing and reports what the loader has no reason to say,
because none of it is an error:

    Which measured values are still the template's. A run of that file
    describes the template's building under the author's name.

    Where the file has left the line the twin runs, so a run would refuse it.

    What the file describes that no model runs, and what a building has that
    the facility schema has no member for.

Everything here is relative to the template. This package sits below the twin
and may not import it, so the doctor does not ask the twin what it models. It
holds the one fact it needs as data: a template is a file the twin runs. The
test beside the demo holds that fact to the demo, and CONFIGURING.md is the
walk through this module that gate VAL-GATE-CONFTUT-001 scripts.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from twinflow.config._impl.errors import Diagnostic, Severity
from twinflow.config._impl.loader import _line_col, load_facility

#: The templates `init_facility` can write, by the name an author types, each a
#: file under profiles/. A template is a profile the twin runs today, so a name
#: is added here when a profile gains a running model and not before.
TEMPLATES: Mapping[str, str] = {"micro": "micro_fulfillment.yaml"}

DEFAULT_TEMPLATE = "micro"

#: A measured value that still equals the template's.
STILL_DEFAULT = "TF-C401"

#: A station or flow the template has, absent or changed in a way a run reads.
OFF_TEMPLATE = "TF-C411"

#: A station or flow the template lacks. It validates, and no model runs it.
NO_MODEL = "TF-C412"

#: Where a run takes the quantities of `SCHEMA_GAPS` from until the schema
#: carries them.
DECLARED_IN = "scripts/demo/ten_minute_demo.py"


@dataclass(frozen=True)
class Gap:
    """One thing a building has that facility schema v1 has no member for."""

    quantity: str
    #: The names in `DECLARED_IN` that hold the value every run uses instead.
    declared_as: tuple[str, ...]


#: What the facility schema cannot carry. The loader refuses an unknown key, so
#: an author cannot write any of these into the file, and every run takes them
#: from the constants named here whatever the file says.
SCHEMA_GAPS: tuple[Gap, ...] = (
    Gap(
        quantity="the service time of a station, as a distribution family and its parameters",
        declared_as=("UNLOAD_TIME", "PUTAWAY_TIME"),
    ),
    Gap(
        quantity="the buffer between two stations, in pallets",
        declared_as=("STAGING_CAPACITY",),
    ),
    Gap(
        quantity="what arrives: the SKU and quantity on each pallet, and how arrivals are spaced",
        declared_as=("arrival_trace",),
    ),
    Gap(
        quantity="the equipment on a line and the sensors on it",
        declared_as=("PORTAL_PREFIX", "TEMPERATURE_PREFIX"),
    ),
)


@dataclass(frozen=True)
class DoctorReport:
    """What `doctor` found in one facility file, read against one template."""

    path: str
    template: str
    still_default: tuple[Diagnostic, ...]
    off_template: tuple[Diagnostic, ...]
    no_model: tuple[Diagnostic, ...]
    gaps: tuple[Gap, ...] = SCHEMA_GAPS

    @property
    def findings(self) -> tuple[Diagnostic, ...]:
        """Every finding about this file. The gaps are about the schema, not the file."""
        return self.still_default + self.off_template + self.no_model

    def render(self, source_lines: list[str] | None = None) -> str:
        """The report an author reads, one section per question."""
        out = [f"facility doctor: {self.path} against the {self.template} template"]
        sections = (
            (f"Still the {self.template} template's value", self.still_default),
            ("Off the line the twin runs", self.off_template),
            ("In this file and in no run", self.no_model),
        )
        for title, found in sections:
            out.append("")
            out.append(f"{title}: {len(found) or 'none'}")
            for finding in found:
                out.append("")
                out.append(finding.render(source_lines))
        out.append("")
        out.append(f"Not carried by facility schema v1: {len(self.gaps)}")
        out.append(f"  Every run takes these from {DECLARED_IN}, whatever this file says.")
        for gap in self.gaps:
            out.append(f"  - {gap.quantity} ({', '.join(gap.declared_as)})")
        return "\n".join(out)


def _profiles_root(explicit: Path | None) -> Path:
    if explicit is not None:
        return explicit
    # packages/twinflow-config/src/twinflow/config/_impl/doctor.py -> repo root
    return Path(__file__).resolve().parents[6] / "profiles"


def template_path(name: str = DEFAULT_TEMPLATE, *, profiles_root: Path | None = None) -> Path:
    """The shipped profile a template name stands for."""
    if name not in TEMPLATES:
        raise ValueError(f"no facility template named {name!r}; there is {', '.join(TEMPLATES)}")
    return _profiles_root(profiles_root) / TEMPLATES[name]


def init_facility(
    target: str | Path,
    *,
    template: str = DEFAULT_TEMPLATE,
    profiles_root: Path | None = None,
) -> Path:
    """Write `template` at `target` as the file an author starts from.

    The copy is byte for byte, comments included, because the comments are
    where the template says what it cannot carry. A file already at `target`
    is left alone and `FileExistsError` is raised: it may hold a shift of
    somebody's measurements.
    """
    target = Path(target)
    source = template_path(template, profiles_root=profiles_root).read_bytes()
    with target.open("xb") as handle:
        handle.write(source)
    return target


def doctor(
    path: str | Path,
    *,
    template: str = DEFAULT_TEMPLATE,
    schemas_root: Path | None = None,
    profiles_root: Path | None = None,
) -> DoctorReport:
    """Read one facility file against the template it started from.

    Raises `ConfigError` when the file does not load. The doctor reads a
    configuration, and a file with an error in it is not one yet.
    """
    path = Path(path)
    document, _ = load_facility(path, schemas_root=schemas_root)
    reference, _ = load_facility(
        template_path(template, profiles_root=profiles_root), schemas_root=schemas_root
    )
    display = path.as_posix()
    off_template, no_model = _structure(document, reference, display, template)
    return DoctorReport(
        path=display,
        template=template,
        still_default=tuple(_still_default(document, reference, display, template)),
        off_template=tuple(off_template),
        no_model=tuple(no_model),
    )


def _show(value: Any) -> str:
    return repr(str(value)) if isinstance(value, str) else str(value)


def _by_id(entries: Any) -> dict[str, Any]:
    return {str(entry["id"]): entry for entry in entries}


def _finding(
    code: str, message: str, display: str, node: Any, key: str, suggestion: str
) -> Diagnostic:
    line, column = _line_col(node, key)
    return Diagnostic(
        code=code,
        message=message,
        path=display,
        line=line,
        column=column,
        severity=Severity.WARNING,
        suggestion=suggestion,
    )


def _still_default(document: Any, reference: Any, display: str, template: str) -> list[Diagnostic]:
    """The values an author measures, where each still equals the template's."""
    found: list[Diagnostic] = []

    def compare(node: Any, other: Any, key: str, label: str, how: str) -> None:
        if key in node and key in other and node[key] == other[key]:
            message = f"{label} is still the {template} template's {_show(other[key])}"
            found.append(_finding(STILL_DEFAULT, message, display, node, key, how))

    facility, theirs = document["facility"], reference["facility"]
    compare(facility, theirs, "name", "facility.name", "name the site this file describes")
    compare(
        facility,
        theirs,
        "timezone",
        "facility.timezone",
        "set the IANA zone the building keeps its shifts in",
    )
    compare(
        document["run"],
        reference["run"],
        "horizon_seconds",
        "run.horizon_seconds",
        "set the length of the shift to run, in seconds",
    )

    stations = _by_id(reference["layout"]["stations"])
    for station in document["layout"]["stations"]:
        other = stations.get(str(station["id"]))
        if other is not None:
            compare(
                station,
                other,
                "capacity",
                f"the capacity of station {_show(station['id'])}",
                "count the units of work this station holds at once",
            )

    flows = _by_id(reference["flows"])
    for flow in document["flows"]:
        other = flows.get(str(flow["id"]))
        if other is not None:
            compare(
                flow,
                other,
                "arrival_rate_per_hour",
                f"the arrival rate of flow {_show(flow['id'])}",
                "count the arrivals over a shift and divide by its hours",
            )
    return found


def _structure(
    document: Any, reference: Any, display: str, template: str
) -> tuple[list[Diagnostic], list[Diagnostic]]:
    """Where the file left the template's line, and what it added beyond it."""
    off: list[Diagnostic] = []
    extra: list[Diagnostic] = []

    layout = document["layout"]
    theirs = _by_id(reference["layout"]["stations"])
    mine = _by_id(layout["stations"])
    line_ids = ", ".join(theirs)

    for station in layout["stations"]:
        name = str(station["id"])
        other = theirs.get(name)
        if other is None:
            extra.append(
                _finding(
                    NO_MODEL,
                    f"station {_show(name)} takes no part in a run: the twin runs the "
                    f"{template} template's stations ({line_ids}) and no other",
                    display,
                    station,
                    "id",
                    "keep it to describe the building; a run leaves it out",
                )
            )
        elif station["type"] != other["type"]:
            off.append(
                _finding(
                    OFF_TEMPLATE,
                    f"station {_show(name)} is typed {_show(station['type'])} and the twin "
                    f"runs it as {_show(other['type'])}",
                    display,
                    station,
                    "type",
                    f"set the type back to {other['type']}",
                )
            )
    for name in theirs:
        if name not in mine:
            off.append(
                _finding(
                    OFF_TEMPLATE,
                    f"the line the twin runs needs station {_show(name)} and this file has "
                    "none by that id",
                    display,
                    layout,
                    "stations",
                    f"keep the template's station ids; add {name} back",
                )
            )

    their_flows = _by_id(reference["flows"])
    my_flows = _by_id(document["flows"])
    fed = {str(flow["station_id"]): name for name, flow in their_flows.items()}

    for flow in document["flows"]:
        name = str(flow["id"])
        feeds = str(flow["station_id"])
        other = their_flows.get(name)
        if other is None and feeds in fed:
            off.append(
                _finding(
                    OFF_TEMPLATE,
                    f"flow {_show(name)} is a second flow into station {_show(feeds)}, where "
                    "the template has one and a run reads one",
                    display,
                    flow,
                    "id",
                    f"add its rate to flow {fed[feeds]} and remove it",
                )
            )
        elif other is None:
            extra.append(
                _finding(
                    NO_MODEL,
                    f"flow {_show(name)} takes no part in a run: it feeds station "
                    f"{_show(feeds)}, which the twin does not run",
                    display,
                    flow,
                    "id",
                    "keep it to describe the building; a run leaves it out",
                )
            )
        elif feeds != str(other["station_id"]):
            off.append(
                _finding(
                    OFF_TEMPLATE,
                    f"flow {_show(name)} feeds station {_show(feeds)} and the template's "
                    f"feeds {_show(other['station_id'])}",
                    display,
                    flow,
                    "station_id",
                    f"set station_id back to {other['station_id']}",
                )
            )
    for name in their_flows:
        if name not in my_flows:
            off.append(
                _finding(
                    OFF_TEMPLATE,
                    f"the line the twin runs reads flow {_show(name)} and this file has "
                    "none by that id",
                    display,
                    document,
                    "flows",
                    f"keep the template's flow ids; add {name} back",
                )
            )
    return off, extra
