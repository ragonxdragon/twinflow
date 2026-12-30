---
title: twinflow-storage
description: The append-only historian, the per-run config snapshot it records beside a log, and the naming that makes it the system of record.
topic_type: concept
audience: contributors
---

# twinflow-storage

The plant historian. It holds one run's events in the order they happened, it
records the config that produced them, and it refuses a name or an event that
would make the run unreplayable later.

## Install

```bash
pip install twinflow-storage
```

The base install pulls `twinflow-kernel`, `twinflow-schemas`, and
`twinflow-config` and nothing else. Every database driver sits behind an extra,
so a reader who wants the historian contract does not download a Rust wheel to
read it. `twinflow-config` is there for the UNS grammar: a series has exactly
one name, that name is the six-level topic, and the rules for it live in the
package that owns the facility model rather than in a copy here.

## Use

```python
from twinflow.config import UnsPath
from twinflow.kernel import SimClock
from twinflow.storage import ConfigSnapshot, Historian, series_for

topic = UnsPath(
    enterprise="twinflow",
    site="dc-01",
    area="receiving",
    line="inbound-line-01",
    equipment="conveyor-02",
    parameter="motor_temp_c",
)
series = series_for(topic)          # one series, one name, one owning layer
subscription = topic.subscription(3)  # twinflow/dc-01/receiving/#

historian = Historian(clock=SimClock(), snapshot=ConfigSnapshot(...))
historian.append(envelope)
sidecar = historian.seal(...)       # the wall clock lands here, never in the log
```

## Why the historian is the L2 system of record

ARCHITECTURE.md section 4 places the historian at ISA-95 L2, running at Purdue
L3 and published into the DMZ at L3.5. That row is requirement RA-c, and a row
in a table drifts from the code with nothing failing at the moment it drifts.
So the row is the value `HISTORIAN`, and a test reads the table back and
compares the two.

Being the system of record has one mechanical consequence. A series has exactly
one name. That name is the six-level UNS topic of section 5, generated from
config. A second spelling gives two answers to what happened at one conveyor,
and something that gives two answers is a cache.

That is also why the grammar itself is imported rather than restated. Two sets
of patterns for the six levels are two answers to what a legal name is.
`UnsPath` in `twinflow.config` is the only one.

## What the log refuses

An append is checked at the seam rather than at the end of the run, because
every one of these defects is unrepairable once the producers have gone away.

| Code    | Refused                                           | Why it cannot wait                                    |
| ------- | ------------------------------------------------- | ----------------------------------------------------- |
| TF-S010 | An event from another run                         | Two runs in one log have no single total order        |
| TF-S011 | A gap in one producer's sequence                  | A gap cannot be filled after the run ends             |
| TF-S012 | An event id already recorded                      | A replay would count it twice                         |
| TF-S014 | An event stamped after the clock                  | A reading from the future has no position in a replay |
| TF-S015 | An append after the sidecar recorded the log hash | It would invalidate the hash already written          |

A reading buffered across a site-link outage is not one of these. It arrives
late and keeps its original sim-time timestamp, which is what `backfilled`
reports.

## The snapshot split

Doctrine D-01 split the run manifest. Wall-clock time and machine identity in
the first event made a byte-identical log impossible by construction. The
hashed core is `ConfigSnapshot` and carries neither. The sidecar is
`SnapshotProvenance` and carries both. That carve-out is a runtime check named
`provenance_leaks`. It refuses a snapshot that grows a field it must not have.

## The batch path

Decision D2 makes Delta the table format and DuckDB the query engine. Treating
one as both is the mistake that decision exists to avoid. The table, its
partition column, its sort order, and its codec are declared by `EVENT_TABLE`,
and `rows_for` produces the rows in the canonical total order.

`append_run` writes one sealed run to that table as one partition, and
`read_run_events` returns it as the envelopes that went in, in the log's order.

```python
from twinflow.storage import append_run, read_run_events

append_run("tables/event_log", historian)    # True, and False when it is there already
events = read_run_events("tables/event_log", "run-a", expected_hash=historian.hash())
```

A run is written once. Its commit carries a Delta application transaction named
for the run, so a job that sends it again adds nothing, and of two writers that
race with one run, one writes it. Another log under a recorded run id is
refused.

`python -m twinflow.storage.export --historian-root runs --table tables/event_log`
loads every recorded run under a directory. It verifies each run first, and it
is safe to run again.

The table is a path, or a URI of an object store delta-rs speaks, with
`storage_options` for that store. The tests write to local disk. No object store
has been written to, and no query engine reads the table yet.

`deltalake` and `pyarrow` are the `delta` extra of foundations section 2.7. The
one module that uses them imports them when it is called, so a base install
carries no driver.

## Replaying a run through a changed config

`replay_patch` answers what a recorded shift would have looked like with one
change. It replays what the world did from the record and has the model produce
again what the facility did. The line between the two is the exogenous
boundary, declared as `ExogenousStream` values: the event types of a stream and
the config paths it is generated from.

```python
from twinflow.storage import ExogenousStream, null_patch_identity, replay_patch

arrivals = ExogenousStream(
    name="pallet_arrivals",
    event_types=("twinflow.twin.pallet_created",),
    config_paths=("/flows", "/run"),
)
patch = [{"op": "replace", "path": "/layout/stations/1/capacity", "value": 1}]

null_patch_identity(recorded, streams=[arrivals], resimulate=line)
run = replay_patch(recorded, patch, streams=[arrivals], resimulate=line)
run.differences     # where the counterfactual log leaves the recorded one
```

The engine runs no simulation. `resimulate` is a port: a callable that takes
the patch and the recorded inputs and returns the log the model produced. This
package sits below the twin in the layering, so the model arrives from above.

A wrong boundary does not fail. It returns a result that reads like any other
and means nothing, so the engine checks the boundary three times.

| When           | Refused                                                     | Raised as          |
| -------------- | ----------------------------------------------------------- | ------------------ |
| Before the run | A patch to the config a replayed stream is generated from   | `BoundaryConflict` |
| After the run  | A returned log whose replayed events differ from the record | `BoundaryBroken`   |
| On no patch    | A log hash other than the recorded one                      | `ReplayDiverged`   |

The last row is invariant INV-SCN-01, the null-patch identity. A test at the
repository root runs it against the station line of `twinflow.twin` on the
shipped profile.

No command runs the engine yet. `tf replay` belongs to `twinflow-cli`.

## Reading a run at one event

A finding names the event that caused it. `moment` returns the state of a
projection on both sides of that event, with the events that led up to it.

```python
from twinflow.storage import moment, take_snapshots

hourly = take_snapshots(log, projection, every_ticks=3_600_000_000)
found = moment(log, finding_event_id, projection, snapshots=hourly)
found.before, found.after   # the state the event changed, and what it became
```

A projection is anything with `initial()` and `apply(state, event)`. A snapshot
only shortens the fold. It is checked against the log before it is used, and a
snapshot taken from another log is refused. A property test holds the state
reached with snapshots to the state a fold from the first event reaches.

## The fields of a product passport

Regulation (EU) 2024/1781 sets up a digital product passport, and its Annex III
lists the elements a passport can hold. `PASSPORT_FIELDS` names each field of
the twinflow passport against those elements, so a reader who knows the
regulation can find a value, and can see what is missing.

```python
from twinflow.storage import elements_without_a_field, fields_from_record, fields_named_by

fields_named_by("annex_iii.i")                   # facility_gln
fields_from_record("genealogy.custody_transfer") # facility_gln, custody_transfers
elements_without_a_field()                       # what the regulation names and no field holds
```

`exact` is the element itself. `partial` is less than the element asks for, and
the `note` of the field says what is missing. `none` is a field the regulation
has no element for.

| Field                       | Match   | Named against                        | Carried by                                                                          |
| --------------------------- | ------- | ------------------------------------ | ----------------------------------------------------------------------------------- |
| `digital_link_uri`          | exact   | `annex_iii.b`                        | `dpp.passport.issued.digital_link_uri`                                              |
| `gtin`                      | exact   | `annex_iii.c`                        | `Node.node_id`                                                                      |
| `lot`                       | partial | `annex_iii.b`                        | `Node.node_id`                                                                      |
| `serial`                    | partial | `annex_iii.b`                        | `Node.node_id`                                                                      |
| `item_revision`             | none    | none                                 | `Node.item_revision`                                                                |
| `manufacturer_gln`          | partial | `annex_iii.g`                        | E10, later                                                                          |
| `facility_gln`              | exact   | `annex_iii.i`                        | `genealogy.observation.biz_location_gln`, `genealogy.custody_transfer.location_gln` |
| `commodity_code`            | partial | `annex_iii.d`                        | `Node.attributes.hs_code`                                                           |
| `production_date`           | none    | none                                 | `Node.created_at`                                                                   |
| `component_lots`            | partial | `annex_iii.c`                        | `genealogy.transformation.inputs`                                                   |
| `materials`                 | partial | `annex_i.d`                          | E37, later                                                                          |
| `substances_of_concern`     | partial | `article_7_5.a`, `annex_i.f`         | E37, later                                                                          |
| `cradle_to_gate_kgco2e`     | partial | `annex_i.n`                          | `Node.attributes.carbon_kgco2e`                                                     |
| `spec_characteristics`      | partial | `annex_i.s`                          | E37, later                                                                          |
| `expected_life`             | partial | `annex_i.a`                          | E37, later                                                                          |
| `spare_part_item_ids`       | partial | `annex_i.b`                          | E37, later                                                                          |
| `recycled_content_fraction` | partial | `annex_i.h`                          | 6a4, later                                                                          |
| `disposition_history`       | none    | none                                 | 6a4, later                                                                          |
| `recovery_route`            | partial | `article_7_2_b.iii`, `article_7_5.e` | 6a4, later                                                                          |
| `coa_ref`                   | none    | none                                 | 6a11, later                                                                         |
| `inspection_severity`       | none    | none                                 | 6a11, later                                                                         |
| `open_ncr_refs`             | none    | none                                 | 6a11, later                                                                         |
| `custody_transfers`         | partial | `annex_iii.h`                        | `genealogy.custody_transfer.from_party`, `genealogy.custody_transfer.to_party`      |
| `merkle_root`               | none    | none                                 | `dpp.passport.issued.merkle_root`                                                   |
| `inclusion_proof`           | none    | none                                 | E35, later                                                                          |

This is a list of names. No package here writes a genealogy record yet, so a
record in the last column is one of the design, and no passport is built. The
names are no claim of conformity: Article 9(2) leaves the data a passport must
hold to a delegated act for each product group.

## The number this brick owes

Stored bytes per sensor reading is measured. `STORED_BYTES_PER_READING` is
28.31235 and `STORED_BYTES_MEASURED_ON` names the run:
`run_6187ed0d06c24eaf2d58bf92e7db13e6`. The figure is the Parquet data bytes of
20,000 readings of one motor temperature channel, written as the `EVENT_TABLE`
Delta table under zstd level 3 by `tools/measure_row_bytes.py`. It is for that
scenario, and it falls as the row count rises.

A test holds the two constants, the `x-twinflow-stored-bytes` keyword on the
subject schema, and the metric marker in the design documents to the record in
`artifacts/measured/`, so none of them can be filled alone.

The public symbols are listed in [API.md](API.md).
