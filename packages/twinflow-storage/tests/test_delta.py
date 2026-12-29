"""The event log as a Delta table: what comes back is what went in, and once.

The tables here are real ones on local disk. No object store is reached.
"""

from __future__ import annotations

import sys
import threading
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("deltalake")
pytest.importorskip("pyarrow")

import deltalake
from deltalake import DeltaTable

from twinflow.kernel import SimClock, SimInstant
from twinflow.schemas import Envelope
from twinflow.storage import (
    EVENT_TABLE,
    ArchiveError,
    ConfigSnapshot,
    Historian,
    append_run,
    export,
    read_run_events,
    write_run,
)
from twinflow.storage.adapters.delta import STORAGE_ERROR_ATTEMPTS

EPOCH = datetime(2026, 1, 1, 8, 30, 0, 123456, tzinfo=UTC)
#: Values a table can lose: a float with no short form, text outside ASCII,
#: a null, an integer past 2**53, and structure.
PAYLOAD: dict[str, Any] = {
    "value": 0.1 + 0.2,
    "note": "caf\u00e9 \u6e29\u5ea6",
    "absent": None,
    "big": 2**60,
    "nested": {"z": [1, 2.5, "x"], "a": {}},
}


def recorded(
    run_id: str = "run-a",
    *,
    ticks: Iterable[int] = (5, 5, 40),
    payload: dict[str, Any] = PAYLOAD,
    sealed: bool = True,
) -> Historian:
    """Two producers whose events interleave, appended out of the total order."""
    clock = SimClock()
    snapshot = ConfigSnapshot(
        run_id=run_id,
        seed=1,
        replication_index=0,
        mode="simulation",
        config_hash="b" * 64,
        schema_snapshot_hash="c" * 64,
        faults_hash="d" * 64,
        profile="p.yaml",
        scenario=None,
        tick_hz=1_000_000,
        horizon_ticks=100,
        warmup_ticks=0,
    )
    historian = Historian(clock=clock, snapshot=snapshot)
    clock.advance_to(SimInstant(100))
    for producer in ("sim", "device-agent"):
        for seq, tick in enumerate(ticks):
            historian.append(
                Envelope(
                    specversion="1.0",
                    id=f"{run_id}-{producer}-{seq}",
                    source="/twinflow/storage/delta",
                    type="twinflow.telemetry.sensor_reading",
                    time=EPOCH,
                    datacontenttype="application/json",
                    subject="twinflow.telemetry.sensor_reading" if seq else None,
                    dataschema="twinflow:schemas/telemetry/sensor_reading/v1.json",
                    twinflowsimts=str(tick),
                    twinflowrunid=run_id,
                    twinflowproducerid=producer,
                    twinflowseq=str(seq),
                    data=payload,
                )
            )
    if sealed:
        historian.seal(started_wall_utc=None, finished_wall_utc=None, host="h", packages={})
    return historian


def rows(table: Path) -> int:
    return DeltaTable(str(table)).to_pyarrow_table(engine="datafusion").num_rows


def test_a_run_reads_back_to_the_same_events_and_the_same_hash(tmp_path):
    table = tmp_path / "event_log"
    run = recorded()

    assert append_run(table, run) is True
    events = read_run_events(table, "run-a", expected_hash=run.hash())
    assert events == run.replay()
    assert events[0].data == PAYLOAD


def test_the_table_is_the_one_the_format_declares(tmp_path):
    table = tmp_path / "event_log"
    append_run(table, recorded())
    opened = DeltaTable(str(table))

    assert opened.metadata().partition_columns == list(EVENT_TABLE.partition_by)
    assert opened.metadata().name == EVENT_TABLE.table
    assert [(f.name, f.nullable) for f in opened.schema().fields] == [
        (column.name, column.nullable) for column in EVENT_TABLE.columns
    ]


def test_runs_share_a_table_and_each_reads_back_alone(tmp_path):
    table = tmp_path / "event_log"
    first, second = recorded("run-a"), recorded("run-b", ticks=(1, 2))
    append_run(table, first)
    append_run(table, second)

    assert read_run_events(table, "run-a") == first.replay()
    assert read_run_events(table, "run-b") == second.replay()


def test_a_run_sent_again_adds_nothing(tmp_path):
    table = tmp_path / "event_log"
    append_run(table, recorded())
    version = DeltaTable(str(table)).version()

    assert append_run(table, recorded()) is False
    assert rows(table) == 6
    assert DeltaTable(str(table)).version() == version


def test_another_log_under_a_recorded_id_is_refused_and_the_first_one_stands(tmp_path):
    table = tmp_path / "event_log"
    run = recorded()
    append_run(table, run)

    with pytest.raises(ArchiveError, match="already holds run run-a"):
        append_run(table, recorded(payload={"value": 1}))
    assert read_run_events(table, "run-a") == run.replay()


def together(count: int, work: Any) -> list[Any]:
    """Run `work(i)` in `count` threads that start at one moment."""
    gate, results = threading.Barrier(count), []

    def one(index: int) -> None:
        gate.wait(30)
        try:
            results.append(work(index))
        except Exception as error:
            results.append(error)

    threads = [threading.Thread(target=one, args=(index,)) for index in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    return results


def test_writers_that_race_with_one_run_write_it_once(tmp_path):
    """The table does not exist yet, so they race to create it as well."""
    table = tmp_path / "event_log"
    results = together(8, lambda _: append_run(table, recorded()))

    assert sorted(results, key=str) == [False] * 7 + [True]
    assert rows(table) == 6


def test_writers_that_race_with_their_own_runs_all_land(tmp_path):
    table = tmp_path / "event_log"
    results = together(8, lambda index: append_run(table, recorded(f"run-{index}")))

    assert results == [True] * 8
    for index in range(8):
        run_id = f"run-{index}"
        assert read_run_events(table, run_id) == recorded(run_id).replay()


@pytest.mark.parametrize("committed", [False, True], ids=["before", "after"])
def test_a_storage_error_on_either_side_of_the_commit_still_writes_once(
    committed, tmp_path, monkeypatch
):
    """An error after the commit is the dangerous one: a plain retry would double the run."""
    table, real, calls = tmp_path / "event_log", deltalake.write_deltalake, []

    def failing(*args: Any, **kwargs: Any) -> None:
        calls.append(1)
        if len(calls) > 1:
            real(*args, **kwargs)
            return
        if committed:
            real(*args, **kwargs)
        raise OSError("Access is denied")

    monkeypatch.setattr(deltalake, "write_deltalake", failing)

    assert append_run(table, recorded()) is not committed
    assert rows(table) == 6


def test_a_storage_error_that_stays_is_raised_as_it_came(tmp_path, monkeypatch):
    calls = []

    def full(*args: Any, **kwargs: Any) -> None:
        calls.append(1)
        raise OSError("No space left on device")

    monkeypatch.setattr(deltalake, "write_deltalake", full)
    with pytest.raises(OSError, match="No space left"):
        append_run(tmp_path / "event_log", recorded())
    assert len(calls) == STORAGE_ERROR_ATTEMPTS


def test_a_run_that_is_not_sealed_is_not_written(tmp_path):
    with pytest.raises(ArchiveError, match="not sealed"):
        append_run(tmp_path / "event_log", recorded(sealed=False))
    assert not (tmp_path / "event_log").exists()


def test_a_run_with_no_events_is_recorded_as_empty(tmp_path):
    table = tmp_path / "event_log"

    assert append_run(table, recorded(ticks=())) is True
    assert append_run(table, recorded(ticks=())) is False
    assert read_run_events(table, "run-a") == ()


def test_a_read_that_finds_no_run_or_another_log_is_refused(tmp_path):
    table = tmp_path / "event_log"
    with pytest.raises(ArchiveError, match="no event table"):
        read_run_events(table, "run-a")
    append_run(table, recorded())
    for unknown in ("run-b", "x' OR '1'='1"):
        with pytest.raises(ArchiveError, match="holds no run"):
            read_run_events(table, unknown)
    with pytest.raises(ArchiveError, match="was expected"):
        read_run_events(table, "run-a", expected_hash="0" * 64)


@pytest.mark.parametrize("absent", ["deltalake", "pyarrow"])
def test_a_missing_driver_is_named_with_the_extra_that_installs_it(absent, tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, absent, None)

    with pytest.raises(ArchiveError, match=rf"needs {absent}.*twinflow-storage\[delta\]"):
        append_run(tmp_path / "event_log", recorded())


def test_the_command_loads_each_recorded_run_and_can_run_again(tmp_path, capsys):
    root, table = tmp_path / "runs", tmp_path / "event_log"
    for run_id in ("run-a", "run-b"):
        run = recorded(run_id)
        sidecar = run.seal(started_wall_utc=None, finished_wall_utc=None, host="h", packages={})
        write_run(run, sidecar, root)
    argv = ["--historian-root", str(root), "--table", str(table)]

    assert export.main(argv) == 0
    assert capsys.readouterr().out == "run-a: 6 events written\nrun-b: 6 events written\n"
    assert export.main(argv) == 0
    assert capsys.readouterr().out == "run-a: already in the table\nrun-b: already in the table\n"

    log = root / "run-b" / "events.jsonl"
    log.write_text("\n".join(log.read_text(encoding="utf-8").splitlines()[:-1]), encoding="utf-8")
    assert export.main(argv) == 2
    assert export.main(["--historian-root", str(tmp_path / "no"), "--table", str(table)]) == 2
