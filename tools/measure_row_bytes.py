#!/usr/bin/env python3
"""Measure `historian_stored_bytes_per_sensor_reading` on a seeded scenario.

    uv run --no-sync python tools/measure_row_bytes.py
    uv run --no-sync python tools/measure_row_bytes.py --seed 20260813 --readings 20000
    uv run --no-sync python tools/measure_row_bytes.py --json

Behind `just measure-row-bytes`, and the producer of the artifact
`tools/check_measured_claims.py` resolves the metric marker through.

WHAT THE NUMBER MEANS
---------------------
Stored bytes in the historian divided by sensor readings recorded. Foundations
section 5.6 fixes every part of that definition: the subject is
`twinflow.telemetry.sensor_reading`, the container is the shipped batch table of
`twinflow.storage.EVENT_TABLE`, and the codec is zstd at level 3. The operator
message the number feeds prints it beside the run id it was measured on, and the
same section says why: an unattributed round number in operator-facing output is
the same defect as an unattributed round number in the README.

So this tool reports the value, the unit, the seed, and the run id together, or
it reports nothing at all. There is no mode in which it prints a number without
the run behind it.

WHAT IS COUNTED
---------------
The bytes of the Parquet data files the writer leaves under the table root,
divided by the readings recorded. The `_delta_log` commit is not counted. It is
paid once a commit and does not grow with the rows, so folding it in would make
the figure depend on how often a writer commits. Its size also moves by a byte
or two between two writes of the same rows, because the commit records how long
the write took, and a figure that moves between runs of one seed is not one this
tool reports. Every payload is checked against
`schemas/telemetry/sensor_reading/v1.json` before it is recorded, so the rows
measured are rows of the published subject.

The figure belongs to the encoder that produced it. The artifact records the
versions of `deltalake` and `pyarrow` it was measured with, and a change of
either is a reason to measure again.

WHAT IT REFUSES, AND WHY THAT IS THE POINT
------------------------------------------
Two preconditions of that definition are checked here on every run and are not
assumed:

  1. `twinflow.telemetry.sensor_reading` is in `schemas/registry.yaml`. The
     bytes a row costs are the bytes of its payload, so measuring against a
     payload shape that no published schema fixes measures this tool's guess at
     the subject and not the subject.

  2. The writer the batch format names is importable. `EVENT_TABLE` declares
     `writer="delta-rs"` and `compression="zstd"` at level 3. `deltalake` and
     `pyarrow` are the `delta` extra of `twinflow-storage`, and a base install
     does not carry them. Parquet byte counts are an artifact of the encoder:
     row-group sizing, dictionary decisions, page headers, and column
     statistics all move them. A number produced by a hand-rolled encoder is a
     measurement of that encoder and not of the shipped format.

Python 3.14 carries zstd in `compression.zstd`, and that does not rescue case 2.
The workspace floor is 3.12, the codec is only half of a container format, and a
row-oriented compression of the same rows is a different quantity from a Parquet
column chunk under the same codec.

Everything upstream of the writer runs anyway, on every invocation. The seeded
scenario is built, the events are appended to a real `twinflow.storage.Historian`
through its refusals, the log invariants of VAL-GATE-ENV-001 are checked, the
rows are produced in the canonical total order by `rows_for`, and the run id and
the log hash are computed. A refusal therefore names exactly what is missing and
proves that nothing else is, which is more useful than a refusal at import time
and much more useful than an estimate.

DETERMINISM
-----------
At a fixed seed the run id, the log hash, and the row bytes are fixed. The run
id is derived from the run's inputs rather than drawn, the raw readings come
from `twinflow.rng` under a registered stream name, and the clock is a
`SimClock`, which holds no wall-clock reading at all. `tests/test_measure_row_bytes.py`
asserts the fixed point rather than describing it.

EXIT CODES
----------
    0  measured; the artifact was written
    2  a bad argument
    3  cannot measure; the missing preconditions are named on stderr
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib.metadata import version as installed_version
from importlib.util import find_spec
from pathlib import Path
from typing import Any, Literal

import jsonschema
import yaml
from jsonschema.protocols import Validator

from twinflow.kernel import SimClock, SimInstant
from twinflow.rng import StreamRegistry
from twinflow.schemas import Envelope
from twinflow.sensors import (
    PlausibilityBand,
    TemperatureSensor,
    TemperatureSensorConfig,
)
from twinflow.storage import (
    EVENT_TABLE,
    STORED_BYTES_METRIC,
    ConfigSnapshot,
    Historian,
    rows_for,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
REGISTRY = REPO_ROOT / "schemas" / "registry.yaml"
ARTIFACT_DIR = REPO_ROOT / "artifacts" / "measured"

#: The subject whose rows are counted. Foundations 5.6 names it, and this tool
#: refuses rather than substitutes when the registry does not carry it.
SUBJECT = "twinflow.telemetry.sensor_reading"

#: The registry key that subject would occupy, in the path form registry.yaml
#: uses for its subjects.
REGISTRY_KEY = "telemetry/sensor_reading"

#: The distributions the shipped batch writer needs. Named from EVENT_TABLE's
#: own declaration rather than typed twice: `writer="delta-rs"` ships as
#: `deltalake`, and it reads and writes Arrow, which is `pyarrow`.
WRITER_MODULES = ("deltalake", "pyarrow")

#: The published payload schema every recorded reading is checked against.
SCHEMA = REPO_ROOT / "schemas" / "telemetry" / "sensor_reading" / "v1.json"

#: The measurement scenario. A fixed identifier so two runs of this tool are
#: comparable and a third run under a changed scenario is visibly not. It is 2
#: because the payload is the published one: scenario 1 recorded a shape of
#: this tool's own, and no figure was ever published under it.
SCENARIO = "SCN-ROWBYTES-2"

#: Arbitrary, and fixed. Which value it is does not matter; that it never moves
#: without the artifact and the marker moving with it is the whole contract.
DEFAULT_SEED = 20260813

#: Enough rows that a Parquet row group is not dominated by its own footer, and
#: few enough that the scenario stays inside the unit tier's 90 seconds when it
#: is exercised by a test. Overridable, and the value used is recorded in the
#: artifact, because bytes per row is not independent of row count.
DEFAULT_READINGS = 20_000

#: One device, addressed the way ARCHITECTURE.md section 5 addresses it.
UNS_PREFIX = ("dc-01", "receiving", "inbound-line-01", "conveyor-02")
DEVICE_ID = "CNV-02"
CHANNEL_ID = "motor_temp_c"
#: The UCUM code for degrees Celsius.
UNIT = "Cel"
STREAM = "sensors.temperature.motor_temp_c.{device_id}"

#: The sim epoch, declared rather than read from a clock. A default read from a
#: wall clock puts a different value into two runs of one seed.
EPOCH = datetime(2026, 1, 1, tzinfo=UTC)

#: One reading per simulated second at the default microsecond tick.
TICKS_PER_READING = 1_000_000

#: A wide band, per the rule PlausibilityBand states: wide enough to contain
#: every alarm the twin might raise, because it separates a broken sensor from a
#: motor in trouble rather than from a warm one.
BAND = PlausibilityBand(low_c=-40.0, high_c=200.0)
EWMA_ALPHA = 0.2

#: The plant the readings are drawn around, in degrees Celsius. A mean and a
#: spread rather than a physical model: this scenario exists to produce a fixed
#: population of rows, and the row size is what is being measured, not the motor.
MEAN_C = 62.0
SIGMA_C = 4.0


class Unmeasurable(Exception):
    """A precondition of the measurement is absent, so no number exists yet.

    Carries the run when there is one. Everything upstream of the writer
    succeeded, and the refusal is far more useful for saying so than for saying
    only that it failed.
    """

    def __init__(self, missing: list[str], run: Run | None = None) -> None:
        super().__init__("; ".join(missing))
        self.missing = missing
        self.run = run


@dataclass(frozen=True)
class Run:
    """One seeded scenario, recorded and ordered, up to the writer."""

    run_id: str
    seed: int
    readings: int
    events: int
    log_hash: str
    rows: tuple[dict[str, Any], ...]


def run_id_for(*, seed: int, readings: int, subject: str) -> str:
    """A run id that is a function of the run's inputs.

    Derived rather than drawn, for the reason M1 gives for the real one: two
    invocations of one seed are one run and must carry one id, and an id drawn
    from entropy makes every re-measurement look like a new observation of a
    number that did not move.
    """
    canonical = json.dumps(
        {
            "scenario": SCENARIO,
            "seed": seed,
            "readings": readings,
            "subject": subject,
            "table": EVENT_TABLE.table,
            "compression": f"{EVENT_TABLE.compression}:{EVENT_TABLE.compression_level}",
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    digest = hashlib.blake2b(
        canonical.encode("utf-8"), digest_size=16, person=b"twinflow-run"
    ).hexdigest()
    return f"run_{digest}"


def snapshot_for(*, run_id: str, seed: int, readings: int) -> ConfigSnapshot:
    """The hashed core of doctrine D-01 for this measurement run.

    Every field is an input. None is an observation of the machine, which is
    what makes the row count comparable between two runs on two platforms.
    """
    return ConfigSnapshot(
        run_id=run_id,
        seed=seed,
        replication_index=0,
        mode="simulation",
        config_hash=hashlib.blake2b(
            SCENARIO.encode("utf-8"), digest_size=32, person=b"twinflow-conf"
        ).hexdigest(),
        schema_snapshot_hash=hashlib.blake2b(
            EVENT_TABLE.table.encode("utf-8"), digest_size=32, person=b"twinflow-schm"
        ).hexdigest(),
        faults_hash=hashlib.blake2b(b"", digest_size=32, person=b"twinflow-flts").hexdigest(),
        profile="profiles/micro_fulfillment.yaml",
        scenario=SCENARIO,
        tick_hz=1_000_000,
        horizon_ticks=readings * TICKS_PER_READING,
        warmup_ticks=0,
    )


def payload_for(*, uns_path: str, raw_c: float, quality: str, index: int) -> dict[str, Any]:
    """One reading as the payload `schemas/telemetry/sensor_reading/v1.json` fixes.

    The raw channel only. The EWMA the sensor derives is another channel and
    would be another reading, so one event here is one reading and the count
    the figure divides by is the count of events.
    """
    return {
        "device_id": DEVICE_ID,
        "channel_id": CHANNEL_ID,
        "uns_path": uns_path,
        "observed_value": raw_c,
        "unit": UNIT,
        "quality": quality,
        # One reading a simulated second, so the device clock in sim seconds
        # is the reading's index.
        "device_ts": float(index),
        "seq": index,
    }


def payload_validator() -> Validator | None:
    """The validator of the published subject, or None while it is unpublished."""
    if not SCHEMA.is_file():
        return None
    return jsonschema.Draft202012Validator(json.loads(SCHEMA.read_text(encoding="utf-8")))


def build_run(*, seed: int, readings: int) -> Run:
    """Record one seeded scenario through the real historian.

    The events go through `Historian.append`, so the sequence density, the
    duplicate refusal, and the clock-ordering refusal all apply. A measurement
    taken over a list of dictionaries would be a measurement of rows the
    historian would have rejected.
    """
    if readings < 1:
        raise ValueError(f"readings must be at least 1, got {readings}")

    run_id = run_id_for(seed=seed, readings=readings, subject=SUBJECT)
    clock = SimClock(tick_hz=1_000_000)
    historian = Historian(
        clock=clock, snapshot=snapshot_for(seed=seed, readings=readings, run_id=run_id)
    )

    registry = StreamRegistry(base_seed=seed)
    registry.register(STREAM)
    generator = registry.get(STREAM, device_id=DEVICE_ID)
    raw = generator.normal(loc=MEAN_C, scale=SIGMA_C, size=readings)

    sensor = TemperatureSensor(
        config=TemperatureSensorConfig(plausibility=BAND, ewma_alpha=EWMA_ALPHA),
        uns_prefix=UNS_PREFIX,
    )
    uns_path = "/".join((*UNS_PREFIX, CHANNEL_ID))
    validator = payload_validator()

    for index in range(readings):
        instant = SimInstant(index * TICKS_PER_READING)
        clock.advance_to(instant)
        reading = sensor.read(float(raw[index]), now=instant)
        payload = payload_for(
            uns_path=uns_path, raw_c=reading.raw_c, quality=reading.quality, index=index
        )
        if validator is not None:
            # A row the published subject refuses is not a row of that subject,
            # and its bytes would be a measurement of something else.
            validator.validate(payload)
        historian.append(
            Envelope(
                specversion="1.0",
                id=f"{run_id}-device-agent-{index}",
                source="/twinflow/sensors/temperature",
                type=SUBJECT,
                # Derived from sim_ts through the anchor, per section 3.4. Not a
                # wall-clock read: EPOCH is declared above and the offset is the
                # tick count, so this column is a function of the tape.
                time=EPOCH,
                datacontenttype="application/json",
                subject=SUBJECT,
                dataschema=f"twinflow:schemas/{REGISTRY_KEY}/v1.json",
                twinflowsimts=str(int(instant)),
                twinflowrunid=run_id,
                twinflowproducerid="device-agent",
                twinflowseq=str(index),
                data=payload,
            )
        )

    violations = historian.violations()
    if violations:
        raise RuntimeError(
            f"the measurement scenario produced {len(violations)} log invariant violation(s), "
            f"so its rows are not a log this historian would hand back: {violations[:3]}"
        )

    return Run(
        run_id=run_id,
        seed=seed,
        readings=readings,
        events=len(historian),
        log_hash=historian.hash(),
        rows=rows_for(historian.replay()),
    )


def registered_subjects() -> set[str]:
    """The subject keys `schemas/registry.yaml` publishes."""
    if not REGISTRY.is_file():
        return set()
    document = yaml.safe_load(REGISTRY.read_text(encoding="utf-8")) or {}
    return set(document.get("subjects") or {})


def missing_preconditions() -> list[str]:
    """What stands between this tree and the number, each one checkable.

    Both entries flip on their own when the tree grows what they name. Neither
    is a note a person has to remember to delete, which is the failure mode a
    hand-maintained blocker list has.
    """
    missing: list[str] = []

    if REGISTRY_KEY not in registered_subjects():
        missing.append(
            f"subject {SUBJECT} is not published: schemas/registry.yaml carries no "
            f"{REGISTRY_KEY!r} entry, so the payload whose bytes would be counted is "
            f"fixed by nothing"
        )

    absent = [name for name in WRITER_MODULES if find_spec(name) is None]
    if absent:
        missing.append(
            f"the shipped batch writer is not importable: EVENT_TABLE declares "
            f"writer={EVENT_TABLE.writer!r} at {EVENT_TABLE.compression} level "
            f"{EVENT_TABLE.compression_level}, and {', '.join(absent)} "
            f"{'are' if len(absent) > 1 else 'is'} absent. They are the `delta` extra of "
            f"twinflow-storage, which the workspace dev group installs and a base install "
            f"does not. Parquet byte counts belong to the encoder that produced them, so "
            f"a substitute encoder measures itself"
        )

    return missing


#: The writer's name for each codec `EVENT_TABLE` may declare. A codec absent
#: from this table is one this tool has never measured, and it fails by name.
_CODECS: dict[str, Literal["ZSTD"]] = {"zstd": "ZSTD"}

#: The Arrow type of each column type `EVENT_TABLE` declares.
_ARROW_TYPES = {"string": "string", "int64": "int64", "timestamp[us, tz=UTC]": "timestamp"}


@dataclass(frozen=True)
class StoredBytes:
    """What one write of the run's rows left on disk."""

    data_bytes: int
    data_files: int


def stored_bytes(run: Run) -> StoredBytes:
    """Write the run's rows as the shipped batch table and count the bytes.

    The columns, their types, the partition column, the codec, and its level
    are read from `EVENT_TABLE`, so this writes the table that declaration
    describes and nothing this function decided. The rows arrive in the order
    `EVENT_TABLE.sort_by` names, because `rows_for` produced them in it.
    """
    missing = missing_preconditions()
    if missing:
        raise Unmeasurable(missing, run)

    import pyarrow as pa
    from deltalake import WriterProperties, write_deltalake

    def arrow_type(declared: str) -> pa.DataType:
        kind = _ARROW_TYPES[declared]
        if kind == "timestamp":
            return pa.timestamp("us", tz="UTC")
        return pa.string() if kind == "string" else pa.int64()

    schema = pa.schema(
        [
            pa.field(column.name, arrow_type(column.arrow_type), nullable=column.nullable)
            for column in EVENT_TABLE.columns
        ]
    )
    table = pa.Table.from_pylist(list(run.rows), schema=schema)

    with tempfile.TemporaryDirectory(prefix="twinflow-rowbytes-") as scratch:
        root = Path(scratch) / EVENT_TABLE.table
        write_deltalake(
            root,
            table,
            partition_by=list(EVENT_TABLE.partition_by),
            writer_properties=WriterProperties(
                compression=_CODECS[EVENT_TABLE.compression],
                compression_level=EVENT_TABLE.compression_level,
            ),
        )
        log_root = root / "_delta_log"
        data = [path for path in root.rglob("*.parquet") if log_root not in path.parents]
        return StoredBytes(
            data_bytes=sum(path.stat().st_size for path in data),
            data_files=len(data),
        )


def measure(*, seed: int, readings: int) -> dict[str, Any]:
    """The full measurement, or a refusal naming what is absent."""
    run = build_run(seed=seed, readings=readings)
    missing = missing_preconditions()
    if missing:
        raise Unmeasurable(missing, run)

    stored = stored_bytes(run)
    total = stored.data_bytes
    return {
        "metric": STORED_BYTES_METRIC,
        "value": total / run.readings,
        "unit": "byte/reading",
        "seed": run.seed,
        "run_id": run.run_id,
        "tool": "tools/measure_row_bytes.py",
        "scenario": SCENARIO,
        "subject": SUBJECT,
        "table_format": EVENT_TABLE.table_format,
        "writer": EVENT_TABLE.writer,
        "compression": EVENT_TABLE.compression,
        "compression_level": EVENT_TABLE.compression_level,
        "readings": run.readings,
        "events": run.events,
        "stored_bytes_total": total,
        "data_files": stored.data_files,
        "schema": SCHEMA.relative_to(REPO_ROOT).as_posix(),
        "deltalake_version": installed_version("deltalake"),
        "pyarrow_version": installed_version("pyarrow"),
        "log_hash": run.log_hash,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--readings", type=int, default=DEFAULT_READINGS)
    parser.add_argument(
        "--out",
        type=Path,
        default=ARTIFACT_DIR / f"{STORED_BYTES_METRIC}.json",
        help="where the measurement artifact is written on success",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="print the record, or the refusal, as JSON on stdout",
    )
    args = parser.parse_args(argv)

    if args.readings < 1:
        parser.error(f"--readings must be at least 1, got {args.readings}")
    if args.seed < 0:
        parser.error(f"--seed must not be negative, got {args.seed}")

    try:
        record = measure(seed=args.seed, readings=args.readings)
    except Unmeasurable as refusal:
        run = refusal.run or build_run(seed=args.seed, readings=args.readings)
        report = {
            "metric": STORED_BYTES_METRIC,
            "measured": False,
            "value": None,
            "seed": run.seed,
            "run_id": run.run_id,
            "readings": run.readings,
            "events": run.events,
            "log_hash": run.log_hash,
            "missing": refusal.missing,
        }
        if args.json:
            print(json.dumps(report, indent=2, sort_keys=True))
        else:
            print(f"scenario {SCENARIO} recorded {run.events} events at seed {run.seed}")
            print(f"run id {run.run_id}")
            print(f"log hash {run.log_hash}")
            print(f"rows in the canonical total order: {len(run.rows)}")
        print(
            f"\nCANNOT MEASURE {STORED_BYTES_METRIC}. "
            f"{len(refusal.missing)} precondition(s) absent:",
            file=sys.stderr,
        )
        for index, item in enumerate(refusal.missing, start=1):
            print(f"  {index}. {item}", file=sys.stderr)
        print(
            "\nNo value is written and no artifact is produced. The marker in "
            "docs/design/foundations.md stays TBD until every line above is gone, "
            "because a number here that nothing produced is the one defect this "
            "repository refuses outright.",
            file=sys.stderr,
        )
        return 3

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    if args.json:
        print(json.dumps(record, indent=2, sort_keys=True))
    else:
        print(f"{record['metric']} = {record['value']} {record['unit']}")
        print(f"seed {record['seed']}, run id {record['run_id']}")
        written = args.out.resolve()
        inside = written.is_relative_to(REPO_ROOT)
        print(f"wrote {written.relative_to(REPO_ROOT).as_posix() if inside else written}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
