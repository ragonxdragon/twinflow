"""The append-only historian, and the naming that makes it the L2 record.

WP-P1-05 names the historian and fixes its place in the Purdue layer map;
WP-P1-06 records the event log with a per-run config snapshot, which is what
lets a run be replayed rather than described.
"""

from __future__ import annotations

from twinflow.storage.adapters import (
    ARRIVALS_FILE,
    EVENTS_FILE,
    PROVENANCE_FILE,
    SNAPSHOT_FILE,
    ArchiveError,
    append_run,
    discover_runs,
    read_run,
    read_run_events,
    write_run,
)
from twinflow.storage.counterfactual import (
    RESIMULATED,
    VERBATIM,
    BoundaryBroken,
    BoundaryConflict,
    CounterfactualError,
    CounterfactualRun,
    ExogenousStream,
    PatchOp,
    ReplayDiverged,
    Resimulate,
    check_boundary,
    exogenous_events,
    null_patch_identity,
    replay_patch,
)
from twinflow.storage.historian import (
    EVENT_TABLE,
    PROVENANCE_MARKERS,
    STORED_BYTES_MEASURED_ON,
    STORED_BYTES_METRIC,
    STORED_BYTES_PER_READING,
    Column,
    ConfigSnapshot,
    Historian,
    HistorianError,
    SnapshotProvenance,
    TableFormat,
    provenance_leaks,
    rows_for,
)
from twinflow.storage.naming import (
    HISTORIAN,
    PURDUE_LEVELS,
    LayerPlacement,
    SeriesName,
    series_for,
)
from twinflow.storage.passport import (
    ESPR_ELEMENTS,
    PASSPORT_FIELDS,
    EsprElement,
    PassportField,
    PassportGroup,
    TermMatch,
    elements_without_a_field,
    fields_from_record,
    fields_named_by,
)

# The UNS grammar is not on this surface and is not re-exported either.
# `UnsPath`, `NamingError`, and the level constants are owned by twinflow.config,
# which owns the facility model the namespace projects, and boundary rule A1.4
# gives a public symbol exactly one owning package. A caller building a topic
# imports it from there and hands it to `series_for`, so there is one spelling
# of a series name in the workspace rather than one per consumer.
from twinflow.storage.time_travel import (
    Moment,
    Projection,
    StateSnapshot,
    TimeTravelError,
    moment,
    state_at,
    take_snapshots,
)

#: Read by tool.hatch.version, so this is the only place the version is written.
__version__ = "0.1.0"

__all__ = [
    "ARRIVALS_FILE",
    "ArchiveError",
    "BoundaryBroken",
    "BoundaryConflict",
    "Column",
    "ConfigSnapshot",
    "CounterfactualError",
    "CounterfactualRun",
    "ESPR_ELEMENTS",
    "EVENTS_FILE",
    "EVENT_TABLE",
    "EsprElement",
    "ExogenousStream",
    "HISTORIAN",
    "Historian",
    "HistorianError",
    "LayerPlacement",
    "Moment",
    "PASSPORT_FIELDS",
    "PROVENANCE_FILE",
    "PROVENANCE_MARKERS",
    "PURDUE_LEVELS",
    "PassportField",
    "PassportGroup",
    "PatchOp",
    "Projection",
    "RESIMULATED",
    "ReplayDiverged",
    "Resimulate",
    "SNAPSHOT_FILE",
    "STORED_BYTES_MEASURED_ON",
    "STORED_BYTES_METRIC",
    "STORED_BYTES_PER_READING",
    "SeriesName",
    "SnapshotProvenance",
    "StateSnapshot",
    "TableFormat",
    "TermMatch",
    "TimeTravelError",
    "VERBATIM",
    "__version__",
    "append_run",
    "check_boundary",
    "discover_runs",
    "elements_without_a_field",
    "exogenous_events",
    "fields_from_record",
    "fields_named_by",
    "moment",
    "null_patch_identity",
    "provenance_leaks",
    "read_run",
    "read_run_events",
    "replay_patch",
    "rows_for",
    "series_for",
    "state_at",
    "take_snapshots",
    "write_run",
]
