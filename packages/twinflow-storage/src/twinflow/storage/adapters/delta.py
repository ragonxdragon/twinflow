"""The event log as a Delta table: the writer and the reader `EVENT_TABLE` names.

A sealed run becomes one partition of the table, and `read_run_events` returns
it as the envelopes that went in, so the hash of what comes back is the hash of
the run. The columns, the partition, the sort order, and the codec are all read
from `EVENT_TABLE`, and nothing here decides one of them.

ONE RUN IS WRITTEN ONCE

A job that stops after its commit and starts again sends the same run twice,
and an append would double every event. Each commit carries a Delta application
transaction named for the run. A writer looks for that marker in the version of
the table it then commits against, so a resend finds it, and of two writers that
race, Delta refuses the second. The refused writer looks again and finds the
marker too. A run that is already there is compared by its log hash: the same log is
left alone, and another log under the same id is refused.

WHERE THE TABLE IS

A path, or a URI of an object store delta-rs speaks, with `storage_options` for
that store. The options can hold a credential, so no message here repeats them.

`deltalake` and `pyarrow` are the `delta` extra. Each is imported by the
function that needs it, so this package imports with neither installed.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Literal

from twinflow.schemas import Envelope, in_total_order, log_hash
from twinflow.storage.adapters.files import ArchiveError
from twinflow.storage.historian import EVENT_TABLE, Historian, rows_for

if TYPE_CHECKING:
    import pyarrow as pa
    from deltalake import DeltaTable, WriterProperties

#: The application id of the marker a run's commit carries, before the run id.
#: Changing it makes every run already in a table look absent.
RUN_MARKER: Final = "twinflow.event_log/"

#: Attempts at one commit. Each refusal means another writer committed, so the
#: limit is reached only behind that many other writers.
COMMIT_ATTEMPTS: Final = 32

#: How many of those attempts a storage error may use. Two writers on Windows
#: can collide on the file a commit is staged in, and one of them is told access
#: is denied. A full disk or a wrong credential reads the same, so the last such
#: error is raised as it came.
STORAGE_ERROR_ATTEMPTS: Final = 8

#: The envelope attributes with no column, which `EVENT_TABLE` explains.
_CONSTANTS: Final = {"specversion": "1.0", "datacontenttype": "application/json"}

_EPOCH: Final = datetime(1970, 1, 1, tzinfo=UTC)

_CODECS: Final[dict[str, Literal["ZSTD"]]] = {"zstd": "ZSTD"}


def append_run(
    table_uri: Path | str,
    historian: Historian,
    *,
    storage_options: Mapping[str, str] | None = None,
) -> bool:
    """Write one sealed run to the table. False when the same run is there already.

    The table is created when it is absent.
    """
    _require_extra()
    from deltalake import CommitProperties, Transaction, write_deltalake
    from deltalake.exceptions import CommitFailedError

    run_id = historian.snapshot.run_id
    if not historian.sealed:
        raise ArchiveError(
            f"run {run_id} is not sealed, and a table row cannot follow a log that still moves"
        )
    rows = event_rows_table(rows_for(historian.events()))
    marker = f"{RUN_MARKER}{run_id}"
    storage_errors = 0
    for _ in range(COMMIT_ATTEMPTS):
        # An attempt that failed may have committed first. The next one opens the
        # table again and looks for the marker, so no attempt can write twice.
        try:
            table = _open_or_create(table_uri, storage_options)
            if table.transaction_version(marker) is not None:
                _require_same_log(table, historian)
                return False
            write_deltalake(
                table,
                rows,
                mode="append",
                writer_properties=event_writer_properties(),
                commit_properties=CommitProperties(app_transactions=[Transaction(marker, 1)]),
            )
        except CommitFailedError:
            continue
        except OSError:
            storage_errors += 1
            if storage_errors == STORAGE_ERROR_ATTEMPTS:
                raise
            continue
        return True
    raise ArchiveError(
        f"run {run_id} was not written: other writers took all {COMMIT_ATTEMPTS} attempts"
    )


def read_run_events(
    table_uri: Path | str,
    run_id: str,
    *,
    expected_hash: str | None = None,
    storage_options: Mapping[str, str] | None = None,
) -> tuple[Envelope, ...]:
    """One run's events in the canonical total order.

    With `expected_hash`, which is the hash the run's sidecar carries, a run
    that does not come back to it is refused.
    """
    _require_extra()
    from deltalake import DeltaTable
    from deltalake.exceptions import TableNotFoundError

    try:
        table = DeltaTable(str(table_uri), storage_options=_options(storage_options))
    except TableNotFoundError:
        raise ArchiveError(f"there is no event table to read run {run_id!r} from") from None
    if table.transaction_version(f"{RUN_MARKER}{run_id}") is None:
        raise ArchiveError(f"the event table holds no run {run_id!r}")
    events = _events(table, run_id)
    if expected_hash is not None and log_hash(events) != expected_hash:
        raise ArchiveError(
            f"run {run_id} reads back to log hash {log_hash(events)}, and {expected_hash} was "
            f"expected, so the table does not hold the log that was recorded"
        )
    return events


def event_rows_table(rows: Iterable[Mapping[str, object]]) -> pa.Table:
    """The rows of `rows_for` as Arrow, typed as `EVENT_TABLE` declares them."""
    _require_extra()
    import pyarrow as pa

    return pa.Table.from_pylist([dict(row) for row in rows], schema=_arrow_schema())


def event_writer_properties() -> WriterProperties:
    """The codec and level `EVENT_TABLE` names, as the writer takes them."""
    _require_extra()
    from deltalake import WriterProperties

    return WriterProperties(
        compression=_CODECS[EVENT_TABLE.compression],
        compression_level=EVENT_TABLE.compression_level,
    )


def _arrow_schema() -> pa.Schema:
    import pyarrow as pa

    types = {
        "string": pa.string(),
        "int64": pa.int64(),
        "timestamp[us, tz=UTC]": pa.timestamp("us", tz="UTC"),
    }
    return pa.schema(
        [
            pa.field(column.name, types[column.arrow_type], nullable=column.nullable)
            for column in EVENT_TABLE.columns
        ]
    )


def _open_or_create(uri: Path | str, options: Mapping[str, str] | None) -> DeltaTable:
    from deltalake import DeltaTable

    if DeltaTable.is_deltatable(str(uri), storage_options=_options(options)):
        return DeltaTable(str(uri), storage_options=_options(options))
    return DeltaTable.create(
        str(uri),
        _arrow_schema(),
        mode="ignore",
        partition_by=list(EVENT_TABLE.partition_by),
        name=EVENT_TABLE.table,
        storage_options=_options(options),
    )


def _require_same_log(table: DeltaTable, historian: Historian) -> None:
    stored = log_hash(_events(table, historian.snapshot.run_id))
    if stored != historian.hash():
        raise ArchiveError(
            f"the event table already holds run {historian.snapshot.run_id} with log hash "
            f"{stored}, and this one hashes to {historian.hash()}. A recorded run is not replaced"
        )


def _events(table: DeltaTable, run_id: str) -> tuple[Envelope, ...]:
    import pyarrow as pa

    # The filter is a tuple and not SQL text, so a run id is a value and
    # never a part of a statement.
    (partition,) = EVENT_TABLE.partition_by
    found = table.to_pyarrow_table(filters=[(partition, "=", run_id)], engine="datafusion")
    # An instant is read as its count of microseconds. As a timestamp with a
    # zone it needs a time zone database, and Windows ships none.
    for column in EVENT_TABLE.columns:
        if column.arrow_type.startswith("timestamp"):
            place = found.schema.get_field_index(column.name)
            counted = found.column(place).cast(pa.timestamp("us", tz="UTC")).cast(pa.int64())
            found = found.set_column(place, column.name, counted)
    # The engine promises no row order, so the log's own order is put back.
    return tuple(in_total_order([_envelope(row) for row in found.to_pylist()]))


def _envelope(row: Mapping[str, Any]) -> Envelope:
    fields: dict[str, Any] = dict(_CONSTANTS)
    for column in EVENT_TABLE.columns:
        value = row[column.name]
        if value is None:
            continue
        if column.name == "data":
            value = json.loads(value)
        elif column.arrow_type.startswith("timestamp"):
            value = _EPOCH + timedelta(microseconds=value)
        elif column.arrow_type == "int64":
            value = str(value)
        fields[column.name] = value
    return Envelope.model_validate(fields)


def _options(options: Mapping[str, str] | None) -> dict[str, str] | None:
    return None if options is None else dict(options)


def _require_extra() -> None:
    try:
        import deltalake  # noqa: F401
        import pyarrow  # noqa: F401
    except ImportError as absent:
        raise ArchiveError(
            f"the event table needs {absent.name}, which the delta extra installs: "
            f"pip install 'twinflow-storage[delta]'"
        ) from None


__all__ = [
    "COMMIT_ATTEMPTS",
    "RUN_MARKER",
    "STORAGE_ERROR_ATTEMPTS",
    "append_run",
    "event_rows_table",
    "event_writer_properties",
    "read_run_events",
]
