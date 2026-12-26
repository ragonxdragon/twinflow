"""The reading a device publishes, and the answer key that never travels with it.

WP-P3-04, docs/design/iot-fleet.md 4.4 and 5.12, and
docs/design/variability-and-faults.md R7 and C.3. An `ObservedSample` holds
both halves of a sample: what the device reports, and the answer key beside
it. This module takes the two apart and keeps them apart.

`reading_record` builds the payload of `twinflow.telemetry.sensor_reading`,
the semantic record 4.4 names `iot.telemetry.reading.v1`. It carries the
reported value and nothing of the answer key. A value that is not finite is
published as null with the quality `bad`, because the published schema lets
no reading with a null value be `good` and JSON cannot carry not-a-number.
Any other value is `good`. A sample the device did not report, the `None` of
a dropout, makes no reading and is refused.

`ground_truth_record` builds the companion: the clean value, the fault tags,
and the fault instance ids of one sample. One is written for every sample
generated, also for one the deadband suppressed, for one a dropout removed,
and for one a node with no connection did not send, so the answer key has
no gap where the telemetry does. Its `disposition` says which of the four
happened.

`label_leaks` is the check behind rule R7. It walks anything a detector could
be handed and returns each place the answer key shows: a field named as the
answer key is named, or a string holding a fault instance id or a fault class
id of the run. A clean document returns nothing.

`write_fault_run_files` writes the two files C.2 and C.3 place in a run
directory: `fault_schedule.json`, the artifact of the schedule, and
`ground_truth/faults.jsonl`, one record per fault instance. It returns the
SHA-256 of each, which is what a run manifest records. A run directory is
written once, so a file that is already there is refused.

Three choices are this module's. The design joins the companion to its
reading by `reading_event_id`, the id of an event envelope, and nothing at
this layer makes an envelope. The join key here is the device, the channel,
and the `seq` of the reading. A sample with no reading has a null `seq` and
is found by its `device_ts`, and by its `clock_epoch_id` too when its clock
has one, since a clock stepped back reads one time twice. The quality
`uncertain`, which 5.2 step 4 gives a clipped reading, is not produced:
whether a reading is clipped at all is an open conflict between that step
and variability-and-faults.md B.10. And `device_ts` is the sim time of the
sample unless the record is given the stamp of a device clock.

Not here: the event envelope and the subject that carry a reading, the
ground-truth Delta root of 5.12 and the agent session that cannot reach it,
`ground_truth/rul.parquet`, and the run manifest that records the digests.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any

from twinflow.sensors.catalog import SensorCatalog
from twinflow.sensors.device_clock import ClockStamp
from twinflow.sensors.faults import ObservedSample
from twinflow.sensors.signal_models import SampleContext

if TYPE_CHECKING:
    # The schedule module reads the list of node fault modes, whose
    # connection module imports the device module, which imports this one.
    from twinflow.sensors.fault_schedule import SensorFaultSchedule

__all__ = [
    "ANSWER_KEY_FIELDS",
    "Disposition",
    "FAULT_GROUND_TRUTH_FILE",
    "FAULT_SCHEDULE_FILE",
    "FaultRunFiles",
    "READING_SCHEMA",
    "ground_truth_record",
    "label_leaks",
    "read_fault_ground_truth",
    "reading_order_key",
    "reading_record",
    "schedule_labels",
    "write_fault_run_files",
]

#: The published schema of a reading, as a path below the schemas root.
READING_SCHEMA = "telemetry/sensor_reading/v1.json"

#: The field names of the answer key. iot-fleet 5.12 lists the first four for
#: INV-GT-1, and variability-and-faults.md C.3 adds the two ids for R7.
ANSWER_KEY_FIELDS = (
    "clean_value",
    "fault_tags",
    "fault_instance_ids",
    "ground_truth",
    "fault_id",
    "instance_id",
)

#: The artifact of the fault schedule, below a run directory.
FAULT_SCHEDULE_FILE = "fault_schedule.json"
#: The answer key of the fault instances, below a run directory.
FAULT_GROUND_TRUTH_FILE = "ground_truth/faults.jsonl"


class Disposition(StrEnum):
    """What became of one generated sample."""

    #: The device published a reading of it.
    PUBLISHED = "published"
    #: The deadband held it back.
    DEADBANDED = "deadbanded"
    #: A dropout removed it, and the device reported nothing.
    DROPPED = "dropped"
    #: The device numbered it for publishing, and its edge node had no
    #: connection to send it on. Nothing here buffers it.
    UNSENT = "unsent"


def reading_record(
    observed: ObservedSample,
    *,
    device_id: str,
    channel_id: str,
    uns_path: str,
    seq: int,
    edge_node_id: str | None = None,
    stamp: ClockStamp | None = None,
) -> dict[str, Any]:
    """The payload of one reading, as the published schema fixes it.

    `seq` is the number of the reading on its channel, counted from zero. The
    record holds no field of the answer key. `stamp` is what the clock of the
    device gives the record: with one, `device_ts` is the time the clock
    believes and the record names its `clock_epoch_id`. With none,
    `device_ts` is the sim time of the sample.
    """
    value = observed.observed_value
    if value is None:
        raise ValueError(
            f"{device_id}.{channel_id} reported nothing at {observed.at_s:g} s, "
            "and a sample the device did not report makes no reading"
        )
    if isinstance(seq, bool) or not isinstance(seq, int) or seq < 0:
        raise ValueError(f"{device_id}.{channel_id} was given the seq {seq!r}; it counts from 0")
    finite = math.isfinite(value)
    record: dict[str, Any] = {
        "device_id": device_id,
        "channel_id": channel_id,
        "uns_path": uns_path,
        "observed_value": float(value) if finite else None,
        "unit": observed.unit,
        "quality": "good" if finite else "bad",
        "device_ts": float(observed.at_s),
        "seq": seq,
    }
    if edge_node_id is not None:
        record["edge_node_id"] = edge_node_id
    if stamp is not None:
        record["device_ts"] = float(stamp.device_ts)
        record["clock_epoch_id"] = stamp.clock_epoch_id
    return record


def reading_order_key(record: Mapping[str, Any]) -> tuple[str, int, float]:
    """The key iot-fleet.md 4.4 orders the readings of one channel by.

    It is the device, the clock epoch, and the device time. A
    `clock_epoch_id` ends in the count of the epoch after its last colon,
    and the key holds that count as a number: as text, epoch 10 sorts ahead
    of epoch 9. A record with no `clock_epoch_id` is in epoch zero.
    """
    epoch_id = record.get("clock_epoch_id")
    epoch = 0
    if epoch_id is not None:
        count = str(epoch_id).rpartition(":")[2]
        if not count.isascii() or not count.isdigit():
            raise ValueError(
                f"the clock_epoch_id {epoch_id!r} does not end in the count of its epoch"
            )
        epoch = int(count)
    return str(record["device_id"]), epoch, float(record["device_ts"])


def ground_truth_record(
    observed: ObservedSample,
    *,
    device_id: str,
    channel_id: str,
    disposition: Disposition = Disposition.PUBLISHED,
    seq: int | None = None,
    stamp: ClockStamp | None = None,
) -> dict[str, Any]:
    """The answer key of one sample. It goes to the ground-truth store only.

    `seq` is the `seq` of the reading the record joins, and is given exactly
    when the sample was published or was numbered and not sent. `stamp` is
    the stamp the reading took.
    With one, the record carries the `device_ts` and the `clock_epoch_id`
    of the reading, and `sim_ts`, the sim time of the sample, beside them:
    how far the clock was off is part of the answer key.
    """
    disposition = Disposition(disposition)
    if (seq is None) == (disposition in (Disposition.PUBLISHED, Disposition.UNSENT)):
        raise ValueError(
            f"{device_id}.{channel_id} at {observed.at_s:g} s is {disposition.value} with the "
            f"seq {seq!r}; a sample that was published or not sent has the seq of its "
            "reading and no other has one"
        )
    if (observed.observed_value is None) != (disposition is Disposition.DROPPED):
        raise ValueError(
            f"{device_id}.{channel_id} at {observed.at_s:g} s is {disposition.value} and its "
            f"reported value is {observed.observed_value!r}; a dropped sample is the one with "
            "no reported value"
        )
    record: dict[str, Any] = {
        "device_id": device_id,
        "channel_id": channel_id,
        "device_ts": float(observed.at_s),
        "seq": seq,
        "disposition": disposition.value,
        "clean_value": float(observed.clean_value),
        "fault_tags": list(observed.fault_tags),
        "fault_instance_ids": list(observed.fault_instance_ids),
    }
    if stamp is not None:
        record["device_ts"] = float(stamp.device_ts)
        record["clock_epoch_id"] = stamp.clock_epoch_id
        record["sim_ts"] = float(observed.at_s)
    return record


def schedule_labels(schedule: SensorFaultSchedule) -> tuple[str, ...]:
    """The strings of a schedule that name a fault: its instance ids and its class ids.

    The node faults of the schedule are read as its sensor faults are.
    """
    labels = {fault.instance_id for fault in (*schedule.faults, *schedule.node_faults)}
    labels.update(fault.catalog_id for fault in (*schedule.faults, *schedule.node_faults))
    return tuple(sorted(labels))


def label_leaks(document: Any, *, labels: Iterable[str] = ()) -> tuple[str, ...]:
    """Each place a document shows the answer key, as `what at where`.

    `document` is a mapping, a list or a tuple, a scalar, or a dataclass,
    nested to any depth. A dataclass is read field by field, so a message
    object is scanned as it stands. A leak is a key or a field that is an
    answer-key field name, or a string, as a key or as a value, that holds
    one of `labels`. Pass `schedule_labels` of the run for `labels`. A clean
    document returns an empty tuple.
    """
    wanted = tuple(sorted({label for label in labels if label}))
    found: list[str] = []

    def text(value: str, where: str) -> None:
        found.extend(f"label {label} at {where}" for label in wanted if label in value)

    def walk(value: Any, where: str) -> None:
        if dataclasses.is_dataclass(value) and not isinstance(value, type):
            fields = {field.name: getattr(value, field.name) for field in dataclasses.fields(value)}
            walk(fields, where)
        elif isinstance(value, Mapping):
            for key in sorted(value, key=str):
                inner = f"{where}.{key}"
                if key in ANSWER_KEY_FIELDS:
                    found.append(f"field {key} at {inner}")
                if isinstance(key, str):
                    text(key, inner)
                walk(value[key], inner)
        elif isinstance(value, str):
            text(value, where)
        elif isinstance(value, (bytes, bytearray)):
            text(bytes(value).decode("utf-8", errors="replace"), where)
        elif isinstance(value, (list, tuple)):
            for index, item in enumerate(value):
                walk(item, f"{where}[{index}]")

    walk(document, "$")
    return tuple(found)


@dataclass(frozen=True, slots=True)
class FaultRunFiles:
    """The fault files of one run directory, with the digest a manifest records for each."""

    schedule_path: Path
    #: The SHA-256 of `fault_schedule.json`. It is `SensorFaultSchedule.digest()`.
    schedule_sha256: str
    ground_truth_path: Path
    #: The SHA-256 of `ground_truth/faults.jsonl`.
    ground_truth_sha256: str
    #: How many fault instances the two files hold.
    faults: int


def _line(record: Mapping[str, Any]) -> str:
    return json.dumps(record, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n"


def write_fault_run_files(
    run_dir: str | Path,
    schedule: SensorFaultSchedule,
    catalog: SensorCatalog,
    *,
    levels: Mapping[tuple[str, str], float] | None = None,
    k: float = 3.0,
    node_detectable_from: Mapping[str, float | None] | None = None,
    contexts: Mapping[tuple[str, str], Sequence[SampleContext]] | None = None,
) -> FaultRunFiles:
    """Write the schedule artifact and the fault answer key of a run.

    `levels`, `k`, and `contexts` are those of
    `SensorFaultSchedule.ground_truth`, and
    `node_detectable_from` is the argument of `node_ground_truth`. A
    schedule that holds a node fault needs it, so that the key holds every
    fault of the schedule. The records are written in order of onset and
    then of instance id, sensor faults and node faults together.

    The answer key is built before anything is written, so a schedule it
    cannot be built for leaves the directory as it was. Each file is refused
    when it is already there.
    """
    root = Path(run_dir)
    schedule_path = root / FAULT_SCHEDULE_FILE
    truth_path = root / FAULT_GROUND_TRUTH_FILE
    for path in (schedule_path, truth_path):
        if path.exists():
            raise FileExistsError(
                f"{path} is already written; a run directory is written once, "
                "and a second schedule belongs to a second run"
            )
    if schedule.node_faults and node_detectable_from is None:
        raise ValueError(
            f"the schedule holds {len(schedule.node_faults)} node fault(s), the first "
            f"{schedule.node_faults[0].instance_id}, and no node_detectable_from; a run "
            "directory holds the key of every fault of its schedule"
        )
    truth = sorted(
        (
            *schedule.ground_truth(catalog, levels=levels, k=k, contexts=contexts),
            *schedule.node_ground_truth(node_detectable_from or {}),
        ),
        key=lambda record: (record.inject_sim_ts, record.instance_id),
    )
    schedule_bytes = schedule.to_json().encode("utf-8")
    truth_bytes = "".join(_line(record.as_record()) for record in truth).encode("utf-8")
    truth_path.parent.mkdir(parents=True, exist_ok=True)
    schedule_path.write_bytes(schedule_bytes)
    truth_path.write_bytes(truth_bytes)
    return FaultRunFiles(
        schedule_path=schedule_path,
        schedule_sha256=hashlib.sha256(schedule_bytes).hexdigest(),
        ground_truth_path=truth_path,
        ground_truth_sha256=hashlib.sha256(truth_bytes).hexdigest(),
        faults=len(truth),
    )


def read_fault_ground_truth(run_dir: str | Path) -> tuple[dict[str, Any], ...]:
    """The fault answer key of a run, one record per instance, in file order.

    For the scoring harness. A detector never calls it.
    """
    path = Path(run_dir) / FAULT_GROUND_TRUTH_FILE
    records = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        record = json.loads(line)
        if not isinstance(record, dict):
            raise ValueError(f"{path} line {number} is not a record")
        records.append(record)
    return tuple(records)
