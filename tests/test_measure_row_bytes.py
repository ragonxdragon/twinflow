"""The row-size measurement tool, and the two things it must never do.

It must never produce a number it did not measure, and it must never produce a
different number from one seed. The first is the repository's central rule; the
second is what makes the first worth anything, because an unreproducible
measurement is a claim with a run id stapled to it.

The committed record under artifacts/measured is held to a fresh measurement
here, so a writer upgrade that moves the bytes fails this file and the figure is
measured again.

Repository tooling under tools/ belongs to no distribution, so its tests live
here rather than inside a package.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import jsonschema
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
TOOL = REPO_ROOT / "tools" / "measure_row_bytes.py"
ARTIFACT = REPO_ROOT / "artifacts" / "measured" / "historian_stored_bytes_per_sensor_reading.json"
SCHEMA = REPO_ROOT / "schemas" / "telemetry" / "sensor_reading" / "v1.json"

#: Small enough to keep this file inside the unit tier's 90 second budget. The
#: row count is an input to the run id by design, so these tests pin behavior at
#: this count and never assert a value measured at another.
READINGS = 200


def _load():
    spec = importlib.util.spec_from_file_location("measure_row_bytes", TOOL)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    # Registered before execution, not after. The module uses dataclasses under
    # `from __future__ import annotations`, and dataclasses resolves a string
    # annotation through sys.modules[cls.__module__], which is None for a module
    # loaded from a path and never registered.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def tool():
    return _load()


def run_cli(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(  # noqa: S603
        [sys.executable, str(TOOL), *args],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )


def test_one_seed_gives_one_run_id_and_one_log(tool):
    """Two invocations of one seed are one run, not two observations."""
    first = tool.build_run(seed=7, readings=READINGS)
    second = tool.build_run(seed=7, readings=READINGS)
    assert first.run_id == second.run_id
    assert first.log_hash == second.log_hash
    assert first.rows == second.rows


def test_a_different_seed_gives_a_different_log(tool):
    """The seed reaches the readings. Without this the seed is decoration."""
    first = tool.build_run(seed=7, readings=READINGS)
    second = tool.build_run(seed=8, readings=READINGS)
    assert first.log_hash != second.log_hash


def test_the_run_id_moves_when_the_row_count_moves(tool):
    """Bytes per row is not independent of row count, so the id is not either."""
    assert (
        tool.build_run(seed=7, readings=READINGS).run_id
        != tool.build_run(seed=7, readings=READINGS + 1).run_id
    )


def test_every_reading_reaches_the_historian(tool):
    """The count the artifact would divide by is the count that was recorded."""
    run = tool.build_run(seed=7, readings=READINGS)
    assert run.events == READINGS
    assert len(run.rows) == READINGS


def test_the_rows_are_the_shipped_batch_columns(tool):
    """A measurement over a different column set measures a different table."""
    from twinflow.storage import EVENT_TABLE

    run = tool.build_run(seed=7, readings=READINGS)
    assert set(run.rows[0]) == {column.name for column in EVENT_TABLE.columns}


def test_the_rows_arrive_in_the_canonical_total_order(tool):
    """Invariant E4's order, which is what a replay reads them back in."""
    run = tool.build_run(seed=7, readings=READINGS)
    keys = [
        (row["twinflowsimts"], row["twinflowproducerid"], row["twinflowseq"]) for row in run.rows
    ]
    assert keys == sorted(keys)


def test_every_recorded_payload_is_a_row_of_the_published_subject(tool):
    """The bytes counted are bytes of the subject the registry publishes."""
    validator = jsonschema.Draft202012Validator(json.loads(SCHEMA.read_text(encoding="utf-8")))
    run = tool.build_run(seed=7, readings=READINGS)
    for row in run.rows:
        validator.validate(json.loads(row["data"]))
        assert row["dataschema"] == "twinflow:schemas/telemetry/sensor_reading/v1.json"


def test_a_payload_the_subject_refuses_is_never_recorded(tool, monkeypatch):
    """A scenario that drifts from the schema stops, and measures nothing."""
    published = tool.payload_for

    def drifted(**fields):
        return {**published(**fields), "values": {"motor_temp_c": 62.0}}

    monkeypatch.setattr(tool, "payload_for", drifted)
    with pytest.raises(jsonschema.ValidationError):
        tool.build_run(seed=7, readings=READINGS)


def test_both_preconditions_are_present_in_this_tree(tool):
    """The subject is published and the workspace installs the writer."""
    assert tool.missing_preconditions() == []


def test_a_tree_that_does_not_publish_the_subject_refuses(tool, monkeypatch, tmp_path):
    """Without a published schema the payload is fixed by nothing, so no number."""
    registry = tmp_path / "registry.yaml"
    registry.write_text("subjects:\n  envelope: {}\n", encoding="utf-8")
    monkeypatch.setattr(tool, "REGISTRY", registry)

    with pytest.raises(tool.Unmeasurable) as caught:
        tool.measure(seed=7, readings=READINGS)
    assert len(caught.value.missing) == 1
    assert "schemas/registry.yaml" in caught.value.missing[0]


def test_an_install_without_the_writer_refuses(tool, monkeypatch):
    """A base install carries no writer, and a substitute encoder measures itself."""
    monkeypatch.setattr(tool, "find_spec", lambda name: None)

    with pytest.raises(tool.Unmeasurable) as caught:
        tool.measure(seed=7, readings=READINGS)
    assert "deltalake" in caught.value.missing[0]
    assert "pyarrow" in caught.value.missing[0]


def test_a_refusal_exits_three_and_writes_no_artifact(tool, monkeypatch, tmp_path, capsys):
    """Exit 3 is "cannot measure". It is not exit 0 with a blank where a number goes."""
    monkeypatch.setattr(tool, "find_spec", lambda name: None)
    out = tmp_path / "should-not-exist.json"

    code = tool.main(["--readings", str(READINGS), "--json", "--out", str(out)])
    printed = capsys.readouterr()
    report = json.loads(printed.out)

    assert code == 3
    assert not out.exists()
    assert "CANNOT MEASURE" in printed.err
    # The scenario ran. Only the writer is missing, and the report says which.
    assert report["measured"] is False
    assert report["value"] is None
    assert report["events"] == READINGS
    assert len(report["missing"]) == 1


def test_one_seed_gives_one_figure(tool):
    """The bytes are a function of the run. Two measurements of one run agree."""
    first = tool.measure(seed=7, readings=READINGS)
    second = tool.measure(seed=7, readings=READINGS)
    assert first == second


def test_the_figure_is_the_data_bytes_over_the_readings(tool):
    """The quotient is stated, so a reader can redo it from the record."""
    record = tool.measure(seed=7, readings=READINGS)
    assert record["value"] == record["stored_bytes_total"] / record["readings"]
    assert record["data_files"] == 1
    # The commit log is not counted: its size moves between two writes of one run.
    assert "delta_log_bytes" not in record


def test_the_record_carries_its_whole_attribution(tool):
    """A figure with no run, no unit, or no encoder version is not a measurement."""
    record = tool.measure(seed=7, readings=READINGS)
    for field in ("unit", "seed", "run_id", "tool", "scenario", "subject", "schema", "log_hash"):
        assert record[field] not in (None, "")
    assert record["unit"] == "byte/reading"
    assert record["compression"] == "zstd"
    assert record["compression_level"] == 3
    assert record["deltalake_version"]
    assert record["pyarrow_version"]


def test_bytes_per_reading_falls_as_the_row_count_rises(tool):
    """The rows of a file share its footer, which is why the count is in the run id."""
    few = tool.measure(seed=7, readings=READINGS)
    more = tool.measure(seed=7, readings=READINGS * 10)
    assert more["value"] < few["value"]


def test_the_committed_record_is_what_the_tool_measures(tool):
    """The observation that would fail this: a figure in the tree nobody can reproduce.

    The default scenario is measured again and held to the committed record,
    field for field. A writer upgrade that moves the bytes fails here, and the
    answer is to measure again and publish the new figure with its run.
    """
    committed = json.loads(ARTIFACT.read_text(encoding="utf-8"))
    measured = tool.measure(seed=tool.DEFAULT_SEED, readings=tool.DEFAULT_READINGS)
    assert measured == committed


def test_the_cli_writes_the_record_and_exits_zero(tmp_path):
    out = tmp_path / "record.json"
    done = run_cli("--readings", str(READINGS), "--seed", "7", "--out", str(out))
    assert done.returncode == 0, done.stdout + done.stderr
    record = json.loads(out.read_text(encoding="utf-8"))
    assert record["readings"] == READINGS
    assert record["seed"] == 7
    assert str(record["value"]) in done.stdout


def test_the_cli_refuses_a_zero_row_scenario():
    """Dividing bytes by zero readings is not a measurement of anything."""
    assert run_cli("--readings", "0").returncode == 2
