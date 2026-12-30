---
title: twinflow-sensors API
description: Public symbols of twinflow.sensors, and the precise boundary of what the Sparkplug B implementation claims.
topic_type: reference
audience: contributors
---

# twinflow-sensors API

Everything below is importable from `twinflow.sensors`. Anything not listed
here is private regardless of where it lives, per boundary rule A1.1.

## Addressing

`UnsPath` is not here. The six-level ISA-95 grammar of ARCHITECTURE.md section 5
is owned by `twinflow.config`, because that section makes the namespace a
projection of the facility model and that package owns the model. Import it
from there:

```python
from twinflow.config import UnsPath
```

`PortalReader.publish` and `TemperatureSensor.publish` return `(UnsPath, value)`
pairs, so a caller naming the type imports it from `twinflow.config`, which is
already installed as a dependency of this one. It is not re-exported here:
boundary rule A1.4 gives a public symbol exactly one owning package, and a
second surface carrying the same name is how two spellings of one address get
started. The publish side and the historian in `twinflow.storage` now validate
against one definition, so the two renderings cannot disagree.

## Sparkplug B session (`sparkplug`)

| Symbol                                 | What it is                                                                   |
| -------------------------------------- | ---------------------------------------------------------------------------- |
| `EdgeNodeSession`                      | One MQTT client session for one edge node and the devices below it           |
| `SparkplugIds`                         | `group_id`, `edge_node_id`, `device_id`. Round-trips with `UnsPath`          |
| `GROUP_DELIMITER`                      | `":"`, the character the first three ISA-95 levels are joined with           |
| `mirror_topic_for(path, root=None)`    | The plain ISA-95 topic the JSON mirror publishes on                          |
| `MessageType`                          | `NBIRTH NDATA NDEATH DBIRTH DDATA DDEATH NCMD DCMD STATE`                    |
| `DataType`                             | The payload definition's datatype enumeration                                |
| `Quality`                              | `BAD` 0, `GOOD` 192, `STALE` 500                                             |
| `MetricSpec`                           | A metric a device declares at birth: name, datatype, unit, engineering range |
| `Metric`, `Payload`, `Message`         | The payload value objects                                                    |
| `WillRegistration`                     | The NDEATH to register as the MQTT Last Will, with its own QoS and retain    |
| `MirrorRecord`                         | One derived JSON record on the plain ISA-95 path, with its bytes in `wire`   |
| `mirror_record(path, ...)`             | Builds the payload of `schemas/iot/uns_mirror/v1.json` for one point         |
| `topic_for(ids, type, device_id=None)` | Renders one Sparkplug topic                                                  |
| `state_topic_for(host_id)`             | `spBv1.0/STATE/{host_id}`                                                    |
| `qos_and_retain_for(type)`             | The QoS and retain flag for one topic class                                  |
| `QOS_BY_TOPIC_CLASS`, `QosRow`         | The matrix, with the rule id or the written basis per row                    |
| `NAMESPACE`                            | `"spBv1.0"`                                                                  |
| `SEQUENCE_MODULUS`                     | `256`                                                                        |
| `BDSEQ_METRIC`, `REBIRTH_METRIC`       | `"bdSeq"`, `"Node Control/Rebirth"`                                          |
| `MIRROR_QOS`, `MIRROR_RETAIN`          | The mirror's delivery flags, a repository choice                             |
| `MIRROR_STALE_AFTER_S`                 | `300.0`, the `stale_after_s` of a record unless another is given             |

`SparkplugIds.for_path(path)` maps an ISA-95 address onto the three Sparkplug
identifiers and `ids.to_uns_path(parameter)` maps it back, which is what makes
the claim in ARCHITECTURE.md section 5.1 checkable rather than asserted. The
mapping lives here rather than beside the grammar because it is one protocol's
reading of an address: the six levels are shared with the historian, the
`group_id` join is not, and pushing it down would make the config layer carry a
wire protocol it never speaks.

### Session order

`connect()` must come first and returns the `WillRegistration`. The ordering is
the point: `bdSeq` increments, the NDEATH carrying it is registered as the will,
and only then does the CONNECT happen and the NBIRTH follow. A will registered
after the birth is a will the broker never publishes for the failure it exists
to cover.

```
connect()            -> WillRegistration   bdSeq++, NDEATH, no seq
node_birth()         -> Message            NBIRTH, seq 0
device_birth(id)     -> Message            DBIRTH, alias table
node_data({...})     -> Message            NDATA, by alias
device_data(id, {})  -> Message            DDATA, by alias
device_death(id)     -> Message            DDEATH
connection_lost()    -> None               closes, nothing published
rebirth()            -> tuple[Message,...] NBIRTH + every DBIRTH, seq back to 0
handle_node_command({...}) -> tuple[Message, ...]
alias_table()        -> dict[(device_id | None, name), int]
datatypes()          -> dict[int, DataType]  the datatype behind each alias
mirror_records(msg)  -> tuple[MirrorRecord, ...]
mirror_tombstones(id)-> tuple[MirrorRecord, ...]
```

`mirror_records` gives the records a `NamespaceMirror` gives for the same
message. `device_ts` and `ingest_ts` are seconds since the scenario epoch. A
null value is `bad`, and a null in a birth makes no record.

Refusals are deliberate and each has a test: publishing before `connect()`,
a DBIRTH before NBIRTH, a DDATA from a device that has not birthed, and a
metric no birth certificate declared.

`is_connected` says whether a session is open. `is_born` says whether the
NBIRTH and every DBIRTH of the session have gone out, which is the condition
a data message is published under.

### Primary host

`EdgeNodeSession(..., primary_host_id=None, servers=())` takes the host
application the edge node waits for and the connection list it walks. With no
`primary_host_id` the session watches no host, births as soon as it is
connected, and `receive_state` returns nothing. With no `servers` the list
holds one server.

```
state_subscription          -> str | None   spBv1.0/STATE/<primary_host_id>
server                      -> str          the server it is on, or the next connect() opens
primary_host_online         -> bool         this connection heard the host online
primary_host_id             -> str | None
receive_state(topic, bytes) -> tuple[Message, ...]   the NDEATH to publish when it leaves
server_walks                -> int          times it left a server for an offline host
ignored_states              -> int          STATE messages of the host not acted on
```

| Rule                                                                              | Where it comes from                                      |
| --------------------------------------------------------------------------------- | -------------------------------------------------------- |
| No NBIRTH, DBIRTH or rebirth until an online STATE of the host is taken           | Specification, `...birth-publish-phid-wait`              |
| Only a topic whose last token is the configured host id is read                   | Specification, `...phid-wait-id`                         |
| `online` is the JSON boolean; `timestamp` is a JSON integer                       | Specification for the flag; the integer is this package  |
| An online message older than the newest STATE of the server is not taken          | Specification, `...phid-wait-timestamp`                  |
| An offline message not older than the last online one: NDEATH, close, next server | Specification, `...phid-offline`, `...host-offline`      |
| An older offline message is counted and changes nothing                           | Specification, `...host-offline-timestamp`               |
| The first STATE heard on a server is taken as its flag says                       | Specification, the note under `...phid-offline`          |
| Timestamps are kept for each server apart                                         | This package. On one server it is the same as one memory |
| A session that leaves before any NBIRTH publishes no NDEATH                       | This package: a birth is the first message published     |
| After the last server of the list the walk opens the first again                  | This package                                             |
| A payload that is not the JSON document of a STATE is counted in `ignored_states` | This package                                             |

`receive_state` raises `RuntimeError` on a session that is not connected,
since a message can reach a client only over a connection. A
`primary_host_id` MQTT cannot carry in a topic, a server with no label, and a
list naming one server twice each raise `ValueError` at construction.

### Alias assignment

Aliases are unique across the **entire** edge node, node metrics and every
device's metrics together, because that is the scope the specification gives
them. Assignment sorts the keys byte-wise over their UTF-8 encoding and numbers
from 1. Alias 0 is never assigned, so a zero alias is always a bug and is
detectable as one; that last part is a repository rule, not a specification
rule.

Aliases may be reassigned across a birth boundary, so a consumer that caches
them across one is broken. This implementation happens to reproduce the same
table from the same input, which is a property of the sorting rule rather than
a guarantee a consumer may lean on.

### What this package does not claim

Gate **VAL-GATE-SPARK-001** names the Eclipse Sparkplug Technology Compatibility
Kit, edge-node profile, as its arbiter, and is falsified by one failure on that
profile. Gate **VAL-GATE-SPARK-002** names the same kit's host application
profile. That suite has not been run against this code. Nothing here can be
read as a conformance claim, and doctrine D-11 rule 1 is why this section is
written at all: this repository is never a reference for itself.

Specifically still owed:

| Owed                                                                 | Why it is not here                                                                                                                                                                            |
| -------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| A `DataType` table generated from a machine-readable schema          | `sensor-catalog.md` D.3.2 asks for generation with a test that fails on drift. The values here are transcribed from that section by hand, and `wire.py` reads them rather than restating them |
| `ConformanceMatrix` reading `schemas/iot/sparkplug/conformance.yaml` | The file lives under the contract directory, which this work package does not own. `QOS_BY_TOPIC_CLASS` is the in-code stand-in and will be checked against that file once it exists          |
| A committed TCK result under `artifacts/tck/`                        | Requires a Java and Maven job and a real broker                                                                                                                                               |
| A live MQTT client for the edge node or the host application         | Both sessions return what a client would send and take what it was delivered. The transport sits above the domain layer                                                                       |
| A Primary Host on several MQTT servers at once                       | One `HostAppSession` is one session with one server. The edge node walks a connection list, and nothing here moves it off a server it cannot reach, which takes a live client                 |

The tests here assert the session rules against the normative statements
restated in ARCHITECTURE.md 5.1 and `docs/design/iot-fleet.md` 5.4. No test
compares the encoder against the encoder, and none of them is evidence of
conformance.

## Sparkplug B host application (`host`)

| Symbol                       | What it is                                                                            |
| ---------------------------- | ------------------------------------------------------------------------------------- |
| `HostAppSession`             | One MQTT client session of one Host Application                                       |
| `HostConnect`                | What the CONNECT carries: the will, and the clean-session flags                       |
| `StateMessage`               | One STATE message: topic, `online`, `timestamp`, QoS, retain, and `payload`           |
| `HostNodeState`              | What the host holds for one edge node: online, `bdSeq`, metrics, devices              |
| `HostDeviceState`            | What the host holds for one device: online, when it went offline, metrics             |
| `HostMetricState`            | One held metric: name, datatype, alias, value, timestamp, quality, `stale_at`, `unit` |
| `HostUpdate`                 | One message the host applied, with its metrics under their names                      |
| `DEFAULT_REORDER_TIMEOUT_MS` | `2000`, a repository choice; the specification fixes no value                         |

`HostAppSession(host_id=, clock=, epoch_ms=0, subscriptions=("spBv1.0/#",), reorder_timeout_ms=2000, on_update=None)`
takes the same injected clock and epoch an `EdgeNodeSession` takes.

`on_update` is called with a `HostUpdate` for each message the host applies,
in the order it applies them. A message that is held is told when it is
taken, and one that is dropped or ignored is not told. A `HostUpdate` has
`message_type`, `group_id`, `edge_node_id`, `device_id` (`None` for the node
itself), `at` (UTC milliseconds), `seq`, and `metrics`. An NDEATH makes one
for the node and one for each device that was online, with every metric.

| Method                                                   | Returns                                                                 |
| -------------------------------------------------------- | ----------------------------------------------------------------------- |
| `connect()`                                              | `HostConnect`, whose will is the death stamped with the CONNECT instant |
| `subscribe()`                                            | The topic filters, the host's own STATE topic first                     |
| `birth()`                                                | The birth `StateMessage`, stamped as the will is                        |
| `disconnect()`                                           | The death `StateMessage` to publish before the connection closes        |
| `receive_state(topic, payload)`                          | The birth again when a STATE says this host is offline, else `None`     |
| `receive(message)`                                       | The commands to publish, which are rebirth requests                     |
| `poll()`                                                 | The rebirth requests owed for reorder timers that ran out               |
| `nodes()`, `node(group_id, edge_node_id)`                | Frozen snapshots of what the host holds                                 |
| `datatypes(group_id, edge_node_id)`                      | The datatype each alias of that node was born with                      |
| `rebirth_request(group_id, edge_node_id)`                | An NCMD writing `true` to `Node Control/Rebirth`                        |
| `node_command(group_id, edge_node_id, writes)`           | An NCMD writing metrics the NBIRTH declared                             |
| `device_command(group_id, edge_node_id, device, writes)` | A DCMD writing metrics the DBIRTH declared                              |

`connect`, `subscribe`, and `birth` are taken in that order and each is
refused out of it. `receive`, `disconnect`, and the three command methods are
refused until the birth is published.

`receive` raises `ValueError` for a STATE message, which carries JSON and goes
to `receive_state`, and for a topic that is not the topic of its message type.
It ignores an NCMD or a DCMD, which a subscription to the whole namespace
delivers. A command method raises `KeyError` for a node or device the host
holds no birth for and for a metric the birth did not declare, and `ValueError`
for a value the datatype cannot hold.

The session counts two things a caller can read: `rebirth_requests`, and
`ignored_deaths` for an NDEATH that matched no live NBIRTH.

Three behaviors are choices of this package and not of the specification: the
two-second default reorder timeout, one outstanding rebirth request for a node
at a time, and the refusal of a command on an undeclared metric.

## Namespace mirror (`mirror`)

`NamespaceMirror(*, clock, epoch_ms=0, root=None, stale_after_s=300.0, qos=1)`
makes the JSON records a site gateway publishes. `clock` and `epoch_ms` are
those of its `HostAppSession`. `root` is a level in front of the six. The
constructor raises `ValueError` for a `root` that is not an identifier, a
`stale_after_s` not above zero, and a `qos` other than 0 or 1.

| Member            | What it returns                                                        |
| ----------------- | ---------------------------------------------------------------------- |
| `records(update)` | The `MirrorRecord` values to publish for one `HostUpdate`              |
| `unmirrored`      | How many metrics made no record for want of an address or a JSON value |

## Mirror redelivery (`redelivery`)

| Symbol               | What it is                                                             |
| -------------------- | ---------------------------------------------------------------------- |
| `RedeliveryPath`     | The QoS 1 connection of the mirror under its F-NET-REDELIVER instances |
| `MirrorDelivery`     | One copy of one record as it arrives                                   |
| `MirrorReader`       | A subscriber that takes each record once and counts the repeats        |
| `MirrorReaderCounts` | `taken`, `repeats`, and `flagged`                                      |
| `REDELIVER_FAULT_ID` | `"F-NET-REDELIVER"`                                                    |
| `REDELIVER_MODE_ID`  | `"mqtt_redelivery"`                                                    |
| `MAX_INFLIGHT`       | `64`, the messages in flight unless another number is given            |
| `MAX_PACKET_ID`      | `65535`                                                                |

`RedeliveryPath(faults=(), *, max_inflight=64)` takes `FaultInstance` values
whose `mode_id` is `mqtt_redelivery` and whose one parameter is
`redeliver_fraction`, above 0 and at most 1. It raises `TransportFaultError`
for another mode, another parameter, a fraction out of range, two instances of
one id or whose windows overlap, and a `max_inflight` outside 1 to 65,535. It
takes no draw.

| Member                             | What it returns                                                  |
| ---------------------------------- | ---------------------------------------------------------------- |
| `send(at_s, record)`               | The `MirrorDelivery` of the record                               |
| `reconnect(at_s)`                  | The copies sent again, empty while no fault acts                 |
| `ground_truth()`                   | One record for each copy that was sent again                     |
| `faults`                           | The instances, in order of onset                                 |
| `inflight`                         | How many messages a reconnect now could send again               |
| `sent`, `delivered`, `redelivered` | Counts of records handed over, copies arrived, and copies resent |

`send` and `reconnect` raise `TransportFaultError` for an instant that is not
finite or is before the last one. A record at QoS 0 has no packet identifier
and is never sent again.

`MirrorDelivery` has `position` (place in the send order, from zero),
`arrival` (place in the arrival order, from zero), `sent_s`, `arrived_s`,
`record`, `packet_id`, `dup`, and `instance_id`. A record of `ground_truth()`
is a `dict` with `fault_id`, `mode_id`, `instance_id`, `position`, `arrival`,
`sent_s`, `arrived_s`, `packet_id`, `topic`, and `seq`.

`MirrorReader(*, window=64)` remembers the last `window` records it took.
`take(topic, payload, *, dup=False)` returns whether the arrival is new.
`counts` returns the `MirrorReaderCounts`.

## Wire codec (`wire`)

| Symbol                                       | What it is                                             |
| -------------------------------------------- | ------------------------------------------------------ |
| `encode_payload(payload, *, datatypes=None)` | A `Payload` as the bytes a publish carries             |
| `decode_payload(data, *, datatypes=None)`    | The `Payload` those bytes carry                        |
| `encode_metric(metric, *, datatype=None)`    | One `Metric` as the bytes it takes inside a payload    |
| `decode_metric(data, *, datatype=None)`      | The `Metric` those bytes carry                         |
| `to_unsigned(value, bits)`                   | A signed value as the unsigned number its field stores |
| `to_signed(value, bits)`                     | The signed value an unsigned field stores              |
| `WireError`                                  | A payload or a metric the codec cannot write or read   |

A birth metric carries its datatype, and the codec writes it at field 4. A
metric in a data message carries an alias and a value and no datatype, and
the value field a value goes in depends on the datatype. `datatypes` maps an
alias to the datatype it was born with. `EdgeNodeSession.datatypes()` returns
that table for the node that publishes, and
`HostAppSession.datatypes(group_id, edge_node_id)` returns it for a node whose
births the host holds. With the table the codec writes the value in the field
of that datatype and leaves field 4 off the wire. `datatype` is the same thing
for one metric.

```python
table = session.datatypes()
wire = encode_payload(message.payload, datatypes=table)
assert decode_payload(wire, datatypes=table) == message.payload
```

`encode_metric` raises `WireError` for a metric that carries no datatype when
none is given for it, and for a `datatype` that differs from the one the
metric carries. `decode_metric` returns a metric whose `datatype` is the one
on the wire, and `None` when the bytes carry none. It raises `WireError` for a
whole number that has no datatype on the wire and none given: the schema
stores a signed value in an unsigned field, so the bytes of minus five and of
4,294,967,291 are the same. A value in a float, double, Boolean, or string
field is read with no datatype, because the field says what it is.

Not built: a table keyed by metric name. `HostAppSession` addresses a command
metric by name, so a whole-number command metric with no datatype is refused
on reading. `HostAppSession` writes the datatype on each command metric it
sends. The conformance row `tck-id-payloads-metric-datatype-not-req` covers
NDATA, NCMD, DDATA, and DCMD, and its check reads DDATA only.

## Sparkplug B conformance table and runner (`conformance`)

| Symbol                                 | What it is                                                                          |
| -------------------------------------- | ----------------------------------------------------------------------------------- |
| `ASSERTIONS`                           | Every v3.0.0 assertion identifier, keyed by the id the specification anchors        |
| `Assertion`                            | One row: id, profile, level, the requirement in this repository's words, exclusion  |
| `Profile`                              | `EDGE_NODE`, `HOST_APPLICATION`, `MQTT_SERVER`                                      |
| `Level`                                | The requirement strength a row carries, as the specification grades it              |
| `Exclusion`                            | Why a row is out of scope here, one reason per named missing capability             |
| `SPEC_VERSION`, `SPEC_ASSERTION_COUNT` | `"3.0.0"`, `299`                                                                    |
| `assertions_for(profile)`              | The rows of one conformance profile                                                 |
| `in_scope_assertions()`                | The rows this repository answers for                                                |
| `exclusions_by_reason(profile)`        | The out-of-scope ids of one profile, grouped by reason                              |
| `run_edge_node_conformance(clock)`     | Plays one edge-node session and rules on every in-scope edge-node assertion         |
| `run_host_application_conformance()`   | Plays host sessions against an edge node and rules on every in-scope host assertion |
| `ConformanceReport`, `AssertionResult` | The profile ruled on, the per-assertion verdicts, and the observation behind each   |
| `Coverage`, `edge_node_coverage()`     | The denominator: each profile's total and in scope, passed, failed, exclusions      |
| `host_application_coverage()`          | The same statement for a host application run                                       |
| `format_report(report)`                | One report as text; `python -m twinflow.sensors.conformance` prints both            |

The identifiers are published facts and the statements are written here rather
than copied, because the specification and its compatibility kit are EPL-2.0
and this repository is Apache-2.0. No compatibility kit source was read.

`ConformanceReport.conformant` being true would mean the in-scope subset held,
which is not conformance. The table carries 299 assertions. 201 of them are on
the edge-node profile, and this package is in scope for 156 of those, all
passing. 87 are on the host application profile, and this package is in scope
for 80 of those, all passing. The other 11 constrain an MQTT Server, and none
is in scope. Each runner reports the denominator beside the count, and the gate
reads both.

The seven host application assertions out of scope are the two clean-session
flags of the CONNECT and the DISCONNECT packet that may follow a death, which
belong to a live MQTT client; the three rules for a Primary Host on several
MQTT servers; and the uniqueness of a host id across an infrastructure.

Assertions a session does not satisfy are recorded as `KNOWN_FAILURES` in
`tests/test_conformance.py` and `tests/test_host_conformance.py` rather than
excluded from the table, so fixing one or introducing another fails a test.
Each of those files also breaks its session one way at a time and fails if a
passing check survives every break.

## RFID portal (`portal`)

| Symbol                  | What it is                                                                 |
| ----------------------- | -------------------------------------------------------------------------- |
| `PortalReader`          | One portal: its inventory, its faults, its telemetry                       |
| `ReaderConfig`          | Sensitivity floor, silence threshold, cap, optional EPC prefix             |
| `TagRead`               | One read record: EPC, sim timestamp, antenna port, RSSI, phase, read count |
| `InventoryAccumulator`  | Bounded accumulation keyed by (EPC, antenna)                               |
| `ReadAggregate`         | Count, min, max, and read-count-weighted mean RSSI for one key             |
| `EpcPrefixFilter`       | The read zone's inventory filter. Refuses an empty prefix                  |
| `PortalTelemetry`       | One window's published values, absent ones omitted                         |
| `PortalFault`           | `UNREACHABLE`, `SILENT`                                                    |
| `diagnose_portal(...)`  | The decision rule that keeps those two apart                               |
| `beta_scaled(rng, ...)` | `beta_scaled(lo, hi, mean, conc)` from variability-and-faults A            |
| `EPC`, `EPC_LENGTH`     | The 24-character uppercase-hex Gen2 identifier pattern                     |
| `TYPICAL_RSSI_BAND_DBM` | `(-70, -40)`. A repo-defined modeling assumption, not a measurement        |

`InventoryAccumulator` publishes two drop counters and they mean different
things. `dropped_new_epcs` counts **distinct** tags the cap refused and sizes
the loss. `dropped_reads` counts the read records discarded and is larger
whenever a refused tag was seen more than once. A single counter would let a
reader that saw one refused tag a hundred times report the same loss as one
that missed a hundred distinct pallets.

`PortalReader.observe()` raises on a read below the configured sensitivity,
because such a read does not happen: the sensitivity is the floor below which
the reader cannot demodulate a backscatter response at all. Deciding what is
readable belongs to the RF layer.

## Link budget (`rf`)

| Symbol                             | What it is                                                             |
| ---------------------------------- | ---------------------------------------------------------------------- |
| `LinkTerms`                        | Every term of one tag's budget against one antenna, and both margins   |
| `path_loss_db(...)`                | The exponent model, pinned to free space at one meter                  |
| `free_space_path_loss_db(...)`     | The Friis path loss between isotropic antennas                         |
| `rician_survival(k_db, fade_db)`   | The chance Rician fading gives at least that much gain                 |
| `dipole_pattern_db(angle)`         | A short dipole's gain against its peak                                 |
| `patch_pattern_db(angle, ...)`     | A patch's gain against its peak, cosine to the exponent                |
| `circular_to_linear_loss_db()`     | What a circular reader antenna loses into a linear tag                 |
| `linear_polarization_loss_db(...)` | Loss between two linear polarizations at an angle                      |
| `occlusion_loss_db(material, n)`   | Loss through `n` layers of one material                                |
| `center_frequency_hz(band)`        | The carrier a band is computed at                                      |
| `wavelength_m(frequency_hz)`       | The wavelength of a carrier                                            |
| `Band`                             | `US_902_928`, `EU_865_868`, `EU_915_921`                               |
| `Material`                         | `NONE`, `CARDBOARD`, `LIQUID`, `METAL`, in the order they attenuate    |
| `PhysicalConstant`                 | One number, its unit, and its source. Refuses an empty source          |
| `MODELING_ASSUMPTION`              | The one source string a number with no publication behind it may carry |
| `SPEED_OF_LIGHT`                   | The SI defining constant                                               |
| `OCCLUSION_LOSS_DB`                | Loss per layer by material. Assumptions that claim an ordering only    |
| `MAX_K_FACTOR_DB`                  | The largest Rician K factor `rician_survival` accepts                  |
| `RfError`                          | A quantity outside what the model computes or physics allows           |

`LinkTerms.fade_threshold_db` is the fading gain a round needs for both links
to close. One draw of the channel serves a round. The signal crosses that
channel once on the way out and again on the way back. So a gain of `f`
decibels adds `f` to the forward margin and `2f` to the reverse margin.

`LinkTerms.closes` is true when both links close on the average channel.
`LinkTerms.round_probability(k_db)` is the chance they close on one round.

The budget applies polarization loss and occlusion loss on the forward link
only. That is the budget as `docs/design/iot-fleet.md` 5.21 writes it.

## Read zone (`read_zone`)

| Symbol                          | What it is                                                            |
| ------------------------------- | --------------------------------------------------------------------- |
| `ReadZone`                      | One portal: antennas, depth along travel, round rate, noise floor     |
| `Antenna`                       | Position, boresight, pattern, gain, power, cable loss, polarization   |
| `TagModel`                      | One tag type: sensitivity, backscatter loss, peak gain                |
| `TagPose`                       | Where a tag is, which way its dipole points, and what it sits behind  |
| `Propagation`                   | Path-loss exponent and Rician K factor of a zone                      |
| `Vec3`, `Orientation`           | A point in meters with z up, and a direction as azimuth and elevation |
| `Polarization`                  | `RHCP`, `LHCP`, `LINEAR_H`, `LINEAR_V`                                |
| `PatchPattern`, `DipolePattern` | The two reader antenna patterns                                       |
| `link_terms(...)`               | The budget of one tag against one antenna of a zone                   |
| `round_supply(...)`             | The rounds a pass holds, and the rounds a tag is heard alone in       |
| `singulation_probability(t, q)` | The chance a tag answers alone among `t` tags in `2 ** q` slots       |
| `read_probability(...)`         | The chance one tag is read on one pass, and the cause a miss carries  |
| `draw_reads(rng, model)`        | The rounds that read the tag on one sampled pass                      |
| `PassRead`, `RoundSupply`       | What the two functions above return                                   |
| `MissCause`                     | The six things a missed pass can have run out of                      |
| `RF_CONSTANTS`                  | Every `PhysicalConstant` the RF model ships                           |

A zone with several antennas gives each round to one antenna, in the order the
zone lists them. A round left over goes to the antenna listed first.

`read_probability` evaluates the budget at the one position the `TagPose`
names. It does not move the tag through the zone during the pass.

`draw_reads` uses the injected generator through its `binomial` method. Zero
is a miss, and the miss carries `PassRead.miss_cause`.

`draw_passes(rng, model, passes)` draws many passes in one call an antenna. It
returns the generator's own array, one entry a pass, because this package
imports no array library.

`link_terms` takes three flags, `aligned`, `unoccluded`, and `quiet`. Each
removes one family of loss, which is how a miss is charged to its cause.

Tabulated gain grids are not supported as an antenna pattern. `read_zone` does
not check the regulatory ceilings on radiated power. `regulatory` does.

`PatchPattern.half_power_beamwidth_deg` and
`DipolePattern.half_power_beamwidth_deg` give the widest half-power cut of the
pattern. A dipole gives 360.

## Read rate fault (`read_rate`)

| Symbol                             | What it is                                                          |
| ---------------------------------- | ------------------------------------------------------------------- |
| `READRATE_FAULT_ID`                | `F-DEV-READRATE`, the fault class                                   |
| `DEGRADED_READ_RATE_MODE_ID`       | `degraded_read_rate`, the mode a `FaultInstance` names              |
| `read_rate_fall(fault, at_s)`      | What one instance takes off the read rate at one instant            |
| `DegradedPortal`                   | One portal, its `PassRead`, and the read rate faults that act on it |
| `DegradedPortal.observe(at_s, n)`  | One pass with the faults applied, as an `ObservedPass`              |
| `DegradedPortal.true_rate(at_s)`   | The chance a pass at that instant yields a read                     |
| `DegradedPortal.fall(at_s)`        | The sum the active instances take off the rate, never over the rate |
| `DegradedPortal.detectable_from()` | The earliest instant the fall of one instance is `k` deviations     |
| `DegradedPortal.ground_truth()`    | One record an instance, with the rate it leaves                     |
| `ObservedPass`                     | `reads`, `clean_reads`, `true_rate`, `instance_ids`, `read`, `lost` |
| `ReadRateFaultError`               | Raised for a portal, an instance, or a pass the module can not take |

An instance takes two parameters, `delta_rate` and `ramp_h`, and both are
needed. `delta_rate` is over 0, at most 1, and at most the clean read rate
of the portal. `ramp_h` is 0 for a step.

`observe` takes passes in time order. `n` is the count of reads
`draw_reads` gave for the pass, and the portal changes it to 0 or leaves
it. Each active instance takes one draw a pass, from the generator
`streams("fault.F-DEV-READRATE.<instance>.progression")` returns, and asks
for that generator at the first pass it is active on.

Two instances on one pass thin it in turn, in the order of their onsets
and then their ids. The first keeps the share that takes the rate down by
its fall, and the second the share that takes what is left down by its
own.

`detectable_from(instance_id, *, subgroup_passes, k=3.0)` returns `None`
for a fall that stays under `k` standard deviations of the share read in
`subgroup_passes` passes, and for an instant at or after the clear of the
instance.

The module has no fault schedule entry, no read event, and no chart. A
caller builds each `FaultInstance` and plots the passes it gets back.

## Antenna placement (`placement`)

| Symbol                                  | What it is                                                          |
| --------------------------------------- | ------------------------------------------------------------------- |
| `PlacementProblem`                      | One antenna of a scene, the poses to read, and the search space     |
| `Span`                                  | A closed range of one quantity. `Span.fixed(v)` holds it still      |
| `Setting`                               | An antenna's position, aim, and power, and the conveyor's speed     |
| `evaluate(problem, setting)`            | The three measures of one setting, as an `Evaluation`               |
| `Evaluation`                            | Read rate, cross-read rate, throughput cost, and the two directions |
| `search(problem, rng, trial_budget=n)`  | `n` sampled settings and the scene's own, as a `PlacementResult`    |
| `PlacementResult`                       | Every `Candidate`, with `front`, `ranked(weights)`, `best(weights)` |
| `Candidate`                             | A trial number, its `Setting`, and its `Evaluation`                 |
| `pareto_front(candidates)`              | The candidates no other candidate dominates                         |
| `Weights`                               | A stated preference among the measures, with `score(evaluation)`    |
| `whatif_reaim_antenna(problem, aim)`    | The deltas of a new boresight                                       |
| `whatif_set_power(problem, dbm)`        | The deltas of a new transmit power                                  |
| `whatif_add_antenna(problem, antenna)`  | The deltas of one more antenna on the portal                        |
| `whatif_set_conveyor_speed(problem, v)` | The deltas of a new conveyor speed                                  |
| `WhatIf`                                | The before, the after, the three deltas, and `compliant`            |
| `pose_read_probabilities(problem, s)`   | The chance each pose is read at its own portal under a setting      |
| `sample_read_rates(rng, whatif, ...)`   | Read-rate samples of both arms of a what-if, as `ReadRateSamples`   |
| `ReadRateSamples`                       | The samples `before` and `after`, and the count of `draws`          |

Trial 0 of a `PlacementResult` is the scene as it stands. `trials` counts the
sampled settings and does not count trial 0.

`PlacementProblem.speed_mps` is the range of speeds the search may slow the
conveyor to. The search never runs the conveyor faster than
`pallet_speed_mps`.

`PlacementProblem.foreign_poses` lists tags that sit at neighboring portals,
each with the id of its portal. A read of one by the problem's portal is a
cross-read. `Evaluation.cross_reads_in` is that part of the rate, and
`Evaluation.cross_reads_out` is the part where a neighbor reads this portal's
tags.

`Evaluation.dominates` compares the read rate, the cross-read rate, and the
throughput cost. It does not compare the two directions.

`search` uses the injected generator through its `uniform` method. A `Span`
with one value draws nothing.

`whatif_set_power` does not turn a power down to the ceiling. It reports
`WhatIf.compliant` as `False` instead.

A second antenna shares the reader's rounds with the first. Each antenna gets
its share of the rounds a pass holds.

`WhatIf.pose_read_before` and `WhatIf.pose_read_after` hold the chance each
pose is read at its own portal, in the problem's pose order.
`sample_read_rates(rng, whatif, replications=r, passes=n)` draws `r` samples
of `n` passes for each arm. Pass `i` is at pose `i` modulo the count of poses.
It uses the injected generator through its `random` method, and both arms read
the same draws.

## Diagnosis (`diagnose`)

| Symbol                                            | What it is                                                       |
| ------------------------------------------------- | ---------------------------------------------------------------- |
| `diagnose(evidence)`                              | The verdict on one portal's drop, as a `Diagnosis`               |
| `Diagnosis`                                       | A `Cause`, the signals it rests on, and the vote of every signal |
| `Cause`                                           | `PHYSICS`, `DEVICE`, `UNDETERMINED`                              |
| `Signal`                                          | The seven rows of the design's table, in its order               |
| `PortalWindow`                                    | What one portal showed over one window of passes                 |
| `BandCount`                                       | Passes and reads of the tags in one orientation band             |
| `evidence(reference, suspect)`                    | Two windows reduced to a `PortalEvidence`                        |
| `PortalEvidence`                                  | One number for each signal. `None` is a signal nobody observed   |
| `votes(evidence)`                                 | The column of the table each signal matches, as `Vote` values    |
| `majority(votes, among)`                          | The larger column among the named signals                        |
| `correlation(xs, ys)`                             | Pearson's, or `None` where a series never varies                 |
| `vswr_from_reflection(r)`, `reflection_from_vswr` | A standing-wave ratio and the reflection that sets it up         |
| `mismatch_loss_db(r)`                             | What a reflecting joint costs the power through it               |
| `DIAGNOSIS_CONSTANTS`                             | Every threshold of the rule, each a labeled assumption           |

`diagnose` reads its evidence in a fixed order. A risen VSWR decides for the
device. An unhealthy reader decides for the device. A strong correlation with
load decides for physics. Otherwise the signals of the link vote.

`Diagnosis.decided_by` names the one signal that decided alone, or the link
signals that voted for the winning side. It is empty for `UNDETERMINED`.

`Diagnosis.majority` is the plain count of the seven votes. It can differ from
`Diagnosis.cause`.

The signals of the link are the read rate by orientation, the RSSI, the read
share by port, and the neighbors' read rate. A neighbor votes for physics
where its read rate rose and does not vote where it did not.

`evidence` takes the correlation with load as an argument. A `PortalWindow`
holds counts, and the correlation needs a record of each pass.

A band with fewer than 30 passes in either window, or with no read in the
reference window, is left out of the orientation spread.

`PortalWindow.vswr` holds one reading for each antenna port, and both windows
must hold the same ports.

## Regulatory limits (`regulatory`)

| Symbol                            | What it is                                                          |
| --------------------------------- | ------------------------------------------------------------------- |
| `REGULATORY_LIMITS`               | One `RegulatoryLimit` for each `Band`                               |
| `RegulatoryLimit`                 | Region, band, quantity, ceiling in dBm, source, and beam rules      |
| `BeamwidthRule`                   | Above a radiated power in milliwatts, the widest beam allowed       |
| `Region`                          | `FCC`, `ETSI`                                                       |
| `PowerQuantity`                   | `PEAK_CONDUCTED`, `EFFECTIVE_RADIATED`                              |
| `region_of(band)`                 | The regulation a band is operated under                             |
| `eirp_dbm(antenna)`               | Power radiated on boresight, relative to an isotropic antenna       |
| `effective_radiated_power_dbm(a)` | Power radiated on boresight, relative to a half-wave dipole         |
| `check_antenna(antenna)`          | One antenna against the limit of its band, as a `Compliance`        |
| `check_zone(zone)`                | Every antenna of a portal, in the portal's order                    |
| `require_compliant(zone)`         | Raises `RegulatoryError` when an antenna of the portal is over      |
| `max_tx_power_dbm(antenna)`       | The most conducted power the reader may feed the antenna            |
| `Compliance`                      | The value, the allowed value, the beam-width, and the violations    |
| `RegulatoryError`                 | An `RfError` that names the portal and every breach                 |
| `HALF_WAVE_DIPOLE_GAIN_DBI`       | The gain of a half-wave dipole over isotropic, a `PhysicalConstant` |

`Compliance.value_dbm` is in the quantity of the limit. It is conducted power in
the United States band and effective radiated power in the two European bands.

`Compliance.allowed_dbm` is the most of that quantity the antenna may carry.
It accounts for the antenna's gain in the United States band and for its
beam-width in the European bands.

`Compliance.headroom_db` is `allowed_dbm` minus `value_dbm`. It is negative when
the antenna is over its limit.

Cable loss does not raise the conducted power the United States limit allows.

The beam-width rules apply above their power and not at it. An antenna at
exactly 1000 mW is held to the rule for 1000 mW and below.

## Cross-reads (`cross_read`)

| Symbol                       | What it is                                                              |
| ---------------------------- | ----------------------------------------------------------------------- |
| `DockScene`                  | Neighboring portals in one frame, with shields and presence gates       |
| `Shield`                     | Material between two portals, with its loss on each link                |
| `portal_hearings(...)`       | Every portal of a scene against one tag at one of them                  |
| `cross_read_candidates(...)` | The neighbors that can read a tag that is not theirs, most likely first |
| `PortalHearing`              | One portal's result: the true portal, the pass, and the acceptance      |
| `draw_hearings(rngs, h)`     | The accepted rounds at each portal on one sampled pass                  |

`PortalHearing.is_cross_read` is `True` when the reading portal is not the
portal the tag is at. `p_heard` is the chance the reader reads the tag.
`p_read` is the chance the read is also accepted.

`portal_hearings` takes `tags_in_zone` as a mapping from a portal id to the
population that reader is singulating. A portal the mapping does not name is
singulating one tag.

`DockScene.with_antenna`, `with_zone`, `with_shield`, and `with_presence_gate`
each return a new scene. A `DockScene` is not changed in place.

A shielded path is computed as the neighbor's antenna with the shield's loss
added to its cable loss. A miss on that path is charged to range and not to
occlusion.

`draw_hearings` takes one generator for each portal. It draws the rounds and
then the gate, through the generator's `binomial` and `random` methods. A
neighbor draws its gate on every pass, so a scene with a gate and the scene
without it stay on the same draws.

`read_probability` and `round_supply` accept `dwell_s`. It names how long the
reader has the tag in the air when that is not the zone's depth over the speed.

## Inventory round (`gen2`)

| Symbol                               | What it is                                                       |
| ------------------------------------ | ---------------------------------------------------------------- |
| `QLoop`                              | The reader's adaptation loop: opening Qfp, step, and bounds on Q |
| `ANNEX_D_LOOP`                       | `QLoop()` with the defaults of Annex D, Figure D-1               |
| `DEFAULT_Q`, `Q_STEP`                | The opening Q and the step, each a `PhysicalConstant`            |
| `MIN_Q`, `MAX_Q`                     | The range of Q on the air interface, 0 and 15                    |
| `SLOT_COUNTER_BITS`                  | The width of a tag's slot counter, 15                            |
| `load_slots(rng, q, count)`          | The slots a count of tags load, as the generator's own array     |
| `load_slot(rng, q)`                  | The slot one tag loads, as an `int`                              |
| `frame_outcome(rng, tags, q)`        | One drawn frame, counted into empty, single, and collided slots  |
| `expected_frame_throughput(tags, q)` | The expected share of a frame's slots that read a tag            |
| `best_q(tags)`                       | The Q whose frame has the highest expected throughput            |
| `run_inventory(rng, tags, loop)`     | One inventory of a population under a loop, slot by slot         |
| `default_slot_budget(tags)`          | The slots an inventory may spend before it stops                 |
| `FrameOutcome`, `InventoryRun`       | What `frame_outcome` and `run_inventory` return                  |

`QLoop.q(qfp)` is the nearest integer to `qfp` inside the loop's bounds. A tie
rounds up. `QLoop.step(qfp, replies)` is the fractional Q after one slot.

`QLoop` refuses a bound on Q outside 0 to 15, a step that is not above zero,
and an opening Qfp outside its own bounds. The refusal is an `RfError`.

`run_inventory` stops when every tag is read or when the slot budget is spent.
`InventoryRun.complete` is `False` in the second case. The budget is a count of
slots and never a duration.

`InventoryRun.q_trajectory` holds the Q in force at each slot.
`InventoryRun.queries` counts the Query and QueryAdjust commands. Each command
makes every unread tag load a new slot.

A reply that the reader hears alone is always a read. A round lost to the radio
link belongs to `read_zone`, and `gen2` does not model it.

`load_slots` uses the injected generator through its `integers` method.

## Temperature sensor (`temperature`)

| Symbol                               | What it is                                              |
| ------------------------------------ | ------------------------------------------------------- |
| `TemperatureSensor`                  | One motor temperature channel                           |
| `TemperatureSensorConfig`            | Plausibility band and EWMA constant                     |
| `PlausibilityBand`                   | The range outside which a reading is not a measurement  |
| `PlausibilityViolation`              | Which bound was left, its limit, and the observed value |
| `TemperatureReading`                 | Raw and derived together, with quality                  |
| `RAW_PARAMETER`, `DERIVED_PARAMETER` | `"motor_temp_c"`, `"motor_temp_ewma_c"`                 |
| `ABSOLUTE_ZERO_C`                    | `-273.15`                                               |

A `PlausibilityBand` is not an alarm limit and not the engineering range. A
motor above its alarm limit is a real motor in trouble; a motor at -270 C is a
broken sensor. Only the second belongs here, so the band is wide enough to
contain every alarm the twin might raise.

## Motor vibration (`vibration`)

| Symbol                        | What it is                                                        |
| ----------------------------- | ----------------------------------------------------------------- |
| `MotorVibration`              | One vibration RMS channel on a motor                              |
| `VibrationChannelConfig`      | The two levels, the noise, the window period, and the alarm limit |
| `BearingFault`                | The F-MECH-BEARING ramp of one fault instance                     |
| `BearingGroundTruth`          | The answer key of one fault, which a detector never reads         |
| `VibrationSeries`             | What one run observed, with the answer key beside it              |
| `shift_schedule`              | A run of twin states whose daily running hours change             |
| `VIBRATION_PARAMETER`         | `"vibration_rms_mm_s"`                                            |
| `BEARING_FAULT_ID`            | `"F-MECH-BEARING"`                                                |
| `MOTOR_RUNNING`, `MOTOR_IDLE` | `"running"`, `"idle"`                                             |
| `VibrationError`              | A channel or a fault that cannot be simulated as given            |

The channel reads one level while the motor runs and another while it idles,
so a longer shift raises the raw series with nothing wrong. The fault is the
power-law ramp of `docs/design/variability-and-faults.md` C.5. The levels, the
noise, and the alarm limit are defaults this repository defines. They are
modeling assumptions and come from no measured motor.

`MotorVibration.ground_truth` computes the answer key from the fault's own
parameters. Nothing in the run reads it.

## Sensor catalog (`catalog`)

| Symbol                       | What it is                                                                 |
| ---------------------------- | -------------------------------------------------------------------------- |
| `load_sensor_catalog`        | Reads the category files and the capability registry, or raises            |
| `SensorCatalog`              | Every entry that loaded, in a fixed order, and the registry                |
| `CatalogEntry`               | One sensor type                                                            |
| `CatalogChannel`             | One channel: unit, datatype, UNS parameter, signal model, drift, MSA       |
| `CatalogBlock`               | A block tagged by `kind`, with its parameters sorted by name               |
| `CatalogMsa`                 | Two variance components, or the note that excludes the channel             |
| `CatalogDegradation`         | How a channel degrades, and its warn, alarm, and trip limits               |
| `CatalogFailureMode`         | One way a channel fails, tied to an id of the fault catalog                |
| `CatalogCapability`          | One capability, with the code that realizes it and the test that proves it |
| `ResourceSelector`           | The `attaches_to` selector: names, `*` for one level, `**` for one or more |
| `SelectorError`              | A selector or a resource path outside the grammar                          |
| `SENSOR_CATEGORIES`          | The eight categories, in the order entries are returned                    |
| `SIGNAL_MODEL_KINDS`         | The twelve signal-model kinds                                              |
| `FAULT_CATALOG_IDS`          | Every id of the fault catalog, C.4 then C.5                                |
| `SENSOR_CATALOG_SCHEMA`      | `"config/sensor_catalog/v1.json"`                                          |
| `SENSOR_CAPABILITIES_SCHEMA` | `"config/sensor_capabilities/v1.json"`                                     |

```python
load_sensor_catalog(
    root,                        # the directory of category files
    *,
    capabilities=None,           # default: capabilities.yaml in the parent of root
    schemas_root=None,           # default: the schemas directory of the repository
    allow_status_planned=False,  # a release load refuses a planned entry
    phases=None,                 # when given, the phase names an entry may carry
) -> SensorCatalog
```

A failed load raises `twinflow.config.ConfigError`. Its `diagnostics` list
holds every finding, and each one has a code, a path, a line, a column, and a
suggestion. `TF-C001`, `TF-C011`, `TF-C012`, and `TF-C013` come from the parse
and the schema. `TF-C501` to `TF-C516` are this module's rules, and README.md
lists them.

`SensorCatalog.entries` is ordered by category in the order of
`SENSOR_CATEGORIES`, then by `type_id`. Channels, failure modes,
`capability_unlocks`, and `device_faults` keep their YAML order.
`channel_bindings()` returns `(type_id, channel_id, attaches_to,
uns_parameter)` for every channel in that order. Nothing a load returns is a
set, a dict, or a list.

`ResourceSelector.matches(resource)` takes a dot-delimited resource path.
`*` selects exactly one level and `**` selects one or more. A wildcard is a
whole segment.

A failure mode's `hazard`, `params`, `severity`, and `pf_interval_hours` are
optional. Nothing in the repository reads them from the catalog.

## Signal models (`signal_models`)

| Symbol                   | What it is                                                                        |
| ------------------------ | --------------------------------------------------------------------------------- |
| `bind_channel`           | Binds one channel of a catalog entry to the model of its kind                     |
| `BoundChannel`           | One channel of one device: `sample`, `series`, `quantize`, and `drifts`           |
| `SampleContext`          | The instant of a sample and what the twin reports: state, load, environment       |
| `ChannelSample`          | `at_s`, `level`, `unit_offset`, `drift`, `noise`, their sum `clean_value`, `unit` |
| `SignalModel`            | The protocol of a model: `level(ctx) -> float`                                    |
| `SignalModelRegistry`    | The models registered for the kinds, one per kind                                 |
| `SIGNAL_MODELS`          | The registry `bind_channel` reads unless it is handed another                     |
| `register_signal_model`  | `SIGNAL_MODELS.register`, a decorator taking the kind                             |
| `noise_stream`           | `sensor.<measurand>.<device_id>.noise`, the stream a channel's noise draws        |
| `noise_sd`               | The standard deviation of a channel's noise term, stationary for AR(1)            |
| `drift_stream`           | `sensor.<measurand>.<device_id>.drift`, the stream a channel's drift draws        |
| `unit_offset_stream`     | `provision.device.<device_id>.unit_offset`, the stream of a device's offsets      |
| `provision_unit_offsets` | The unit offset of each channel of one device, one draw a channel                 |
| `SignalModelError`       | A channel a model cannot sample as declared, or a sample it cannot take           |

`steady_state`, `duty_cycled`, `first_order_lag`, and `counter` are registered. README.md
gives the baseline and the parameters each one reads. `bind_channel` raises
`SignalModelError` when the kind has no model, or when the model refuses the
baseline, the noise, the drift, or a parameter. The message begins with
`type_id.channel_id`.

A factory registered for a kind takes the `CatalogChannel` and that owner
name, and returns a model. `SignalModelRegistry.register` refuses a kind
outside `SIGNAL_MODEL_KINDS`, and it refuses a second factory for a kind with
both providers named.

A `BoundChannel` holds the state of its model, so each device binds its own.
Samples go in time order. A sample before the last one is refused.

`sample(ctx, rng, drift_rng=None)` and `series(contexts, rng, drift_rng=None)`
take two injected generators. `rng` draws the noise and `drift_rng` draws the
drift, and each is used through its `normal` method only. Build them with
`twinflow.rng.generator_for(noise_stream(channel, device_id), base_seed=...)`
and the same call on `drift_stream`. A channel whose `drifts` is true raises
`SignalModelError` when `drift_rng` is missing. `clean_value` is `level` plus
`drift` plus the noise of the sample.

The noise kinds are `gaussian`, `ar1`, and `none`. The drift kinds are
`wiener` and `none`. Any other kind is refused when the channel is bound.

`bind_channel(entry, channel_id, *, unit_offset=None)` takes the offset of
the device being bound, from `provision_unit_offsets(entry, rng)`. It raises
`SignalModelError` when the channel declares a `unit_offset_sigma` and no
offset is given, when the offset is not finite, and when an offset other than
0 is given for a channel that declares no sigma.

`BoundChannel.quantize(value)` returns the nearest multiple of the channel's
`resolution`, the even one on a tie. It returns the value as given when the
channel has no resolution or the value is not finite. `sample` does not call
it, and it does not clip to `range`.

## Fault transforms (`faults`)

| Symbol                      | What it is                                                                                              |
| --------------------------- | ------------------------------------------------------------------------------------------------------- |
| `FaultInjector`             | The faults of one channel of one device: `apply`, `series`, and `detectable_from`                       |
| `FaultInstance`             | One instance of a failure mode: `instance_id`, `mode_id`, `onset_s`, `clear_s`, `params`                |
| `ObservedSample`            | `at_s`, `observed_value`, `unit`, and the answer key: `clean_value`, `fault_tags`, `fault_instance_ids` |
| `FaultTransform`            | The protocol of a transform: `draws`, `idle`, `apply`, and `detectable_from`                            |
| `FaultContext`              | What a transform factory is handed: the mode, the instance, the channel, the merged `params`            |
| `FaultTransformRegistry`    | The transforms registered for the fault kinds, one per kind                                             |
| `FAULT_TRANSFORMS`          | The registry a `FaultInjector` reads unless it is handed another                                        |
| `register_fault_mode`       | `FAULT_TRANSFORMS.register`, a decorator taking the kind                                                |
| `fault_stream`              | `fault.<catalog_id>.<serial>.progression`, the stream one instance draws                                |
| `detectable_instant`        | The instant `FaultInjector.detectable_from` returns, for an instance in no injector                     |
| `FaultTransformError`       | A fault an injector cannot apply as declared, or a sample it cannot take                                |
| `sensor_mode_compatibility` | Each mode a detector may guess, and the modes of its fault class it stands for beyond itself            |

`drift`, `stuck_at`, `calibration`, `noise_up`, and `dropout` are registered.
README.md gives the parameters each one reads.

`dropout` reads `probability` and `noise_up` reads `duty_cycle`: the share of
active samples the fault acts on, above 0 and at most 1, default 1. At 1 the
transform takes no draw. Below 1 it takes one draw per active sample, also on
a sample another fault dropped. `burst_len_mean`, at least 1, puts the samples
acted on in runs whose length is geometric with that mean. `FaultInjector`
raises `FaultTransformError` for a `burst_len_mean` beside a share of 1, and
for a share above `burst_len_mean / (burst_len_mean + 1)`.

`detectable_instant(entry, instance, *, level=None, k=3.0, contexts=None)`
returns what `FaultInjector.detectable_from` returns, for an instance that is
in no injector. It needs no generator. It raises `FaultTransformError` for a
mode the entry does not declare.

`FaultInjector(entry, channel_id, instances, *, rngs=None)` takes the schedule
of a device. It applies the instances whose mode targets `channel_id` and
leaves the rest to the injectors of the other channels. `instances` reports
the ones it took, in chain order. It raises `FaultTransformError` when an
instance names a mode the entry does not declare, when two instances share an
id, when a kind has no transform, when a transform refuses a parameter, and
when a transform that draws has no generator in `rngs`. `rngs` maps an
instance id to the generator of `fault_stream(mode.catalog_id, instance_id)`.
The stream of instance `F-DEV-DRIFT.0003` is
`fault.F-DEV-DRIFT.0003.progression`: an instance id that starts with its
class id and a dot gives the stream what follows the dot, and any other id
is carried whole.

`apply` takes a `ChannelSample` from a `BoundChannel` and returns an
`ObservedSample`. Samples go in time order. `observed_value` is `None` for a
dropped sample. The injector does not round: pass the reported value to
`BoundChannel.quantize`.

A `FaultInstance` is active on a sample at `at_s` when
`onset_s <= at_s < clear_s`, and from `onset_s` on when `clear_s` is `None`.

The chain order is the order of `entry.failure_modes`, then `onset_s`, then
`instance_id`. A tag in `fault_tags` is `kind:mode_id`.

`detectable_from(instance_id, *, level=None, k=3.0, contexts=None)` returns the earliest
instant the effect of one instance, taken alone, is beyond `k` times
`noise_sd(entry, channel_id)`. It returns `None` when the effect never gets
that far or the instance clears first. It raises `FaultTransformError` when
the injector applies no such instance, when `k` is not above 0, and when a
`stuck_at` or `calibration` instance is asked without a `level`.

A `stuck_at` instance of mode `last` on a `counter` channel takes no `level`.
It needs `contexts`, a `SampleContext` for each sample of the channel in time
order from before the onset, and a call without them raises
`FaultTransformError`. The instant is that of the first active sample whose
true count is not the one held, and `None` when no sample given is one. On a
channel of another kind a held last value returns `None`.

A factory registered for a kind takes a `FaultContext` and returns a
transform. `idle` is called with each sample the instance is not active on,
and `apply` with each one it is active on. `value` is `None` once a sample is
dropped. `detectable_from(threshold, level)` returns the instant the effect
passes `threshold`, or `None`.

`sensor_mode_compatibility(catalog, guess_classes=None)` returns a mapping
from a mode of the catalog to a sorted tuple of the other modes of its fault
class, on any sensor type. It is what `MttdAccountant(compatible_modes=...)`
of `twinflow.fleet` takes. A mode that is the one mode of its class has no
entry. `guess_classes` maps a guess that is no mode of the catalog to its
fault class, and the guess then stands for every mode of that class. A class
with no mode in the catalog, a guess that is a mode already, and a mode id
the catalog gives two classes raise a `ValueError`.
`node_mode_compatibility` is the same rule for the faults of an edge node.

## Deadband (`deadband`)

| Symbol             | What it is                                                                                        |
| ------------------ | ------------------------------------------------------------------------------------------------- |
| `DeadbandPolicy`   | `kind`, `value`, `max_publish_interval_s`: how far a value has to move and how long silence lasts |
| `DeadbandKind`     | `NONE`, `ABSOLUTE`, `PERCENT`                                                                     |
| `DeadbandFilter`   | The deadband of one channel of one device: `offer`, `band`, `policy`, `counters`                  |
| `DeadbandDecision` | One sample and whether it is published: `at_s`, `value`, `published`, `reason`, `reference`       |
| `BufferCounters`   | `generated`, `published`, `dropped`, `buffered`, `deadbanded`, `balanced`, `suppression_rate`     |
| `deadband_for`     | The filter of one catalog channel, with the span its `range` declares                             |
| `DeadbandError`    | A deadband that cannot be applied as declared, or a sample it cannot take. A `ValueError`         |

`DeadbandPolicy(kind=DeadbandKind.NONE, value=0.0, max_publish_interval_s=None)`
takes a kind as the enum or as its text. `DeadbandPolicy.from_mapping(block)`
reads the keys `kind`, `value`, and `max_publish_interval_s`, and refuses any
other key by name. `band(span=None)` returns the width in the unit of the
channel: the value for `absolute`, and `value / 100 * span` for `percent`.

`DeadbandFilter(policy, *, span=None, counters=None)` keeps its own
`BufferCounters` unless it is handed the device's. `offer(at_s, value)` takes
samples in time order and returns a `DeadbandDecision`. Its `reason` is
`no_deadband`, `first`, `change`, or `interval` for a published sample and
`inside_band` for a suppressed one, decided in that order. `reference` is the
last value published before the sample.

`offer` raises `DeadbandError` for a sample earlier than the one before it and
for a value that is not a number type, such as the `None` of a dropped sample.
A policy raises it for an unknown kind, a value that is not above 0 for
`absolute` and `percent`, a value other than 0 for `none`, a percent above
100, and a heartbeat that is not above 0. `deadband_for` raises it for a
`percent` policy on a channel that declares no `range`.

`BufferCounters.balanced` is INV-SF-1 of `docs/design/iot-fleet.md`:
`generated == published + dropped + buffered + deadbanded`. The filter moves
`generated`, `published`, and `deadbanded`. Nothing in this package moves
`dropped` or `buffered`.

## Fault schedule (`fault_schedule`)

| Symbol                       | What it is                                                                                                                                  |
| ---------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------- |
| `SensorFaultSchedule`        | Every fault instance of a run: `faults`, `faults_in_baseline`, `node_faults`, `for_device`, `for_node`, `ground_truth`, `to_json`, `digest` |
| `ScheduledFault`             | One instance with its device: ids, `catalog_id`, `channel_id`, `onset_s`, `clear_s`, `params`, `source`                                     |
| `ScheduledNodeFault`         | One instance with its edge node: ids, `catalog_id`, `onset_s`, `clear_s`, `params`, `source`                                                |
| `FaultGroundTruth`           | The answer key of one scheduled fault: the fields of `iot.fault.injected.v1`, `clear_sim_ts`, `schedule_source`                             |
| `load_fault_schedule`        | Reads an explicit YAML schedule, or an artifact, and holds it against the catalog                                                           |
| `materialize_fault_schedule` | Samples a schedule from the hazards the catalog declares                                                                                    |
| `FAULT_SCHEDULE_STREAM`      | `schedule.faults`, the one stream a schedule is sampled from                                                                                |
| `FAULT_SCHEDULE_SCHEMA`      | `config/sensor_fault_schedule/v1.json`, below the schemas root                                                                              |
| `FAULT_SCHEDULE_FORMAT`      | `1`, the `format` a file and an artifact carry                                                                                              |

`load_fault_schedule(path, catalog, *, devices=None, edge_nodes=None, baseline_until_s=None)`
raises `twinflow.config.ConfigError` with every finding when the file fails
its schema or one of the rules TF-C520 to TF-C531, which README.md lists.
`devices` maps a device id to the `type_id` of its entry. When given, a fault
on a device it does not hold, or holds as another type, is refused.
`edge_nodes` holds the edge node ids of the fleet. When given, a node fault
on another is refused. `baseline_until_s` is the end of the baseline window.
When given, an earlier onset is refused unless the file sets
`faults_in_baseline: true`.

A fault of the file carries `instance_id`, `device_id`, `type_id`, `mode_id`,
and `onset_s`, and may carry `clear_s`, `params`, and `schedule_source`.
`instance_id` is the `catalog_id` of the mode, a dot, and a serial of four
digits or more. A value of `params` is a number, a string, or a boolean.

A node fault of the file is listed under `node_faults`. It carries
`instance_id`, `edge_node_id`, `mode_id`, and `onset_s`, and may carry
`clear_s`, `params`, and `schedule_source`, which is `explicit`. `mode_id`
is a mode of `NODE_FAULT_MODES`, and `instance_id` is the fault class of
that mode, a dot, and a serial. An instance id is unique across the two
lists. Two node faults that act on one part of one edge node are refused
when the second starts before the first clears, or when the first does not
clear.

`materialize_fault_schedule(catalog, devices, rng, *, horizon_s, start_s=0.0)`
takes the generator of `FAULT_SCHEDULE_STREAM`. It walks the devices in order
of id and the modes of each entry in the order declared, and takes one draw
for each mode with a `hazard`. An onset is `start_s` plus the time drawn, and
is kept when it is before `horizon_s`. Serials count from `0001` within a
fault class, in order of onset. It raises `FaultTransformError` when a hazard
is of a kind other than `exponential` or `weibull`, when a hazard parameter
is missing, not above zero, or not one its kind reads, and when `horizon_s`
is not after `start_s`.

A `SensorFaultSchedule` holds its faults in order of `onset_s`, then of
`instance_id`, whatever order it was given them in. `for_device(device_id)`
returns `FaultInstance` values. `to_json()` returns one line of JSON with
sorted keys and a line break at its end, and `digest()` the SHA-256 of those
bytes in hexadecimal. `catalog_id` and `channel_id` of a `ScheduledFault` are
read from the catalog and are not in the artifact.

`node_faults` is held in the same order. `for_node(edge_node_id, fault_id=None)`
returns the node faults of one edge node as `FaultInstance` values, and
those of one fault class when `fault_id` names it. The artifact has the key
`node_faults` when the schedule holds a node fault and not otherwise.
`catalog_id` of a `ScheduledNodeFault` is read from `NODE_FAULT_MODES` and
is not in the artifact. `materialize_fault_schedule` samples no node fault.

`ground_truth(catalog, *, levels=None, k=3.0, contexts=None)` returns one `FaultGroundTruth`
for each sensor fault, in the order of the schedule, and none for a node
fault. Its fields are `fault_id`,
`instance_id`, `device_id`, `channel_id`, `mode_id`, `catalog_id`, `params`,
`inject_sim_ts`, `detectable_from_sim_ts`, `clear_sim_ts`, and
`schedule_source`. `fault_id` and `catalog_id` are both the fault class of
the mode. `params` is the mode's parameters with the instance's laid over
them. `detectable_from_sim_ts` is `detectable_instant` of the instance, and
is `None` when the effect never clears the noise. `levels` maps
`(device_id, channel_id)` to the fault-free level of a channel, and the call
raises `FaultTransformError` when a `stuck_at` or `calibration` fault has
none. `contexts` maps the same pair to the `SampleContext` of each sample of
the channel, and the call raises the same error when a register that holds
its last count has none. `as_record()` returns the fields as a mapping that `json.dumps` takes.
`injected_record()` returns the nine key fields of `iot.fault.injected.v1`
alone, the payload `schemas/iot/fault_injected/v1.json` publishes.

`node_ground_truth(detectable_from)` returns one `FaultGroundTruth` for each
node fault, in the order of the schedule. `detectable_from` maps the
instance id of each node fault to the first instant the run shows the fault
at, in seconds, or to `None` for a fault the run does not show. A record has
the edge node as its `device_id`, `None` as its `channel_id`, and the
parameters of the instance as its `params`. The call raises `ValueError`
when a node fault has no entry, when an entry names no node fault of the
schedule, and when an instant is not finite or is before the onset of its
fault. An instant after the clear is taken.

## Node fault modes (`node_faults`)

| Symbol                                        | What it is                                                                                        |
| --------------------------------------------- | ------------------------------------------------------------------------------------------------- |
| `NODE_FAULT_MODES`                            | Every fault mode that acts on an edge node as a whole and is built, as a tuple of `NodeFaultMode` |
| `NodeFaultMode`                               | One mode: `mode_id`, `fault_id`, `acts_on`, `check`                                               |
| `node_fault_mode(mode_id)`                    | The mode of that id, or `None`                                                                    |
| `node_mode_compatibility(guess_classes=None)` | Each mode a detector may guess, and the modes of its fault class it stands for beyond itself      |

| `mode_id`                  | `fault_id`         | `acts_on`    |
| -------------------------- | ------------------ | ------------ |
| `out_of_order_delivery`    | `F-NET-REORDER`    | `order`      |
| `uplink_latency_inflation` | `F-NET-LATENCY`    | `latency`    |
| `link_flap`                | `F-DEV-DROP`       | `connection` |
| `watchdog_reset`           | `F-DEV-CRASHLOOP`  | `connection` |
| `panic_loop`               | `F-DEV-CRASHLOOP`  | `connection` |
| `heap_leak`                | `F-DEV-CRASHLOOP`  | `connection` |
| `clock_drift_ppm`          | `F-DEV-CLOCKDRIFT` | `clock`      |
| `clock_step`               | `F-DEV-CLOCKDRIFT` | `clock`      |
| `sntp_unreachable`         | `F-DEV-CLOCKDRIFT` | `clock`      |

`check(instance)` takes a `FaultInstance` and raises a `ValueError` for one
the module of the mode refuses: a `TransportFaultError`, a
`ConnectionFaultError`, or a `ClockFaultError`. It is the check
`ReorderPath`, `LatencyPath`, `down_windows`, and `clock_trajectory` each
make of an instance. `acts_on` names the part of a node one instance at a
time acts on.

`node_mode_compatibility()` returns a mapping from a mode to a sorted
tuple of the other modes of its fault class, in the order of the mode ids.
It is what `MttdAccountant(compatible_modes=...)` of `twinflow.fleet`
takes. A mode that is the one mode of its class has no entry.
`guess_classes` maps a guess that is no mode of `NODE_FAULT_MODES` to its
fault class, and the guess then stands for every mode of that class. A
class with no built mode, or a guess that is a built mode already, raises a
`ValueError`.

## Records (`records`)

| Symbol                    | What it is                                                                                     |
| ------------------------- | ---------------------------------------------------------------------------------------------- |
| `reading_record`          | The payload of one reading, as `telemetry/sensor_reading/v1.json` fixes it                     |
| `ground_truth_record`     | The answer key of one sample: clean value, fault tags, fault instance ids, and its disposition |
| `Disposition`             | What became of a sample: `published`, `deadbanded`, `dropped`, `unsent`                        |
| `label_leaks`             | Each place a document shows the answer key                                                     |
| `schedule_labels`         | The instance ids and the fault class ids of a schedule, sorted                                 |
| `ANSWER_KEY_FIELDS`       | The six field names `label_leaks` reports wherever they are a key or a field                   |
| `write_fault_run_files`   | Writes the schedule artifact and the fault answer key of a run directory                       |
| `read_fault_ground_truth` | Reads the fault answer key of a run directory back, for a scoring harness                      |
| `FaultRunFiles`           | The two paths written, the SHA-256 of each, and the count of faults                            |
| `FAULT_SCHEDULE_FILE`     | `fault_schedule.json`, below a run directory                                                   |
| `FAULT_GROUND_TRUTH_FILE` | `ground_truth/faults.jsonl`, below a run directory                                             |
| `READING_SCHEMA`          | `telemetry/sensor_reading/v1.json`, below the schemas root                                     |
| `reading_order_key`       | The key that orders the readings of one channel: device, clock epoch, device time              |

`reading_record(observed, *, device_id, channel_id, uns_path, seq, edge_node_id=None, stamp=None)`
returns `device_id`, `channel_id`, `uns_path`, `observed_value`, `unit`,
`quality`, `device_ts`, and `seq`, with `edge_node_id` when one is given.
`device_ts` is `observed.at_s`. With a `ClockStamp` as `stamp`, `device_ts`
is the time of the stamp and the record has a `clock_epoch_id`. A value
that is not finite gives `observed_value` null and `quality` `bad`, and any
other value gives `good`. It raises `ValueError` when
`observed.observed_value` is `None`, and when `seq` is not an integer of
zero or more.

`ground_truth_record(observed, *, device_id, channel_id, disposition=Disposition.PUBLISHED, seq=None, stamp=None)`
returns `device_id`, `channel_id`, `device_ts`, `seq`, `disposition`,
`clean_value`, `fault_tags`, and `fault_instance_ids`. With a `stamp`,
`device_ts` is the time of the stamp, and the record also has
`clock_epoch_id` and `sim_ts`, which is `observed.at_s`. `disposition` is a
`Disposition` or its text. It raises `ValueError` when a `published` or an
`unsent` sample has no `seq`, when another disposition has one, when a
`dropped` sample has a reported value, and when another disposition has
none.

`reading_order_key(record)` returns `(device_id, epoch, device_ts)`, where
`epoch` is the whole number after the last colon of `clock_epoch_id`, and 0
for a record with none. It raises `ValueError` for a `clock_epoch_id` that
does not end in a count.

`label_leaks(document, *, labels=())` returns a tuple of findings, each
`field <name> at <path>` or `label <label> at <path>`, with the path written
from `$`. Mappings are walked in order of key, and a dataclass is read field
by field. A label is found as a substring of a string, of a key, and of
bytes read as UTF-8. An empty label matches nothing. `ANSWER_KEY_FIELDS` is
`clean_value`, `fault_tags`, `fault_instance_ids`, `ground_truth`,
`fault_id`, and `instance_id`.

`write_fault_run_files(run_dir, schedule, catalog, *, levels=None, k=3.0, node_detectable_from=None, contexts=None)`
passes `levels`, `k`, and `contexts` to `SensorFaultSchedule.ground_truth` and
`node_detectable_from` to `node_ground_truth`, and raises what they raise,
before anything is written. It raises `FileExistsError` when either file is
already there, and `ValueError` for a schedule that holds a node fault when
`node_detectable_from` is left out. The records of the sensor faults and
the node faults are written in one order, by `inject_sim_ts` and then by
`instance_id`. Each line of `ground_truth/faults.jsonl` is
JSON with sorted keys and ends in a line feed. `schedule_sha256` of the
result equals `schedule.digest()`.

`read_fault_ground_truth(run_dir)` returns the records in file order, which
is the order of the schedule. It skips a blank line and raises `ValueError`
on a line that is not a JSON object.

## Catalog device (`device`)

| Symbol               | What it is                                                                           |
| -------------------- | ------------------------------------------------------------------------------------ |
| `CatalogDevice`      | One device of one catalog entry at one address, sampled in the order of the chain    |
| `ChannelOutcome`     | What became of one sample of one channel: its reading, if any, and its answer key    |
| `changed_metrics`    | The metric values `EdgeNodeSession.device_data` takes, from the readings of outcomes |
| `CatalogDeviceError` | A device that cannot be built from its entry, or a sample it cannot take             |

`CatalogDevice(entry, ids, streams, *, faults=(), deadband=None)` takes a
`CatalogEntry`, the `SparkplugIds` of the device, and a callable that
returns the generator of a named stream. It calls `streams` once for each
name: `unit_offset_stream` of the device, `noise_stream` of each channel,
`drift_stream` of each channel that drifts, and `fault_stream` of each fault
instance whose mode targets a channel. `faults` are `FaultInstance` values.
`deadband` is a `DeadbandPolicy` for every channel, or a mapping from
channel id to policy, and a channel with none publishes every sample.

It raises `CatalogDeviceError` when `ids` has no device id, when a channel
is of a datatype other than `Float`, `Double`, and the eight whole-number
datatypes `Int8` to `UInt64`, when a whole-number channel has a `resolution`
that is not a whole number of 1 or more, and when `deadband` names a channel
the entry does not declare. `sample` raises it when a whole-number channel
reports a value its datatype cannot carry. It raises `SignalModelError`,
`FaultTransformError`, and `DeadbandError` as `bind_channel`,
`FaultInjector`, and `deadband_for` do.

| Member                  | What it returns                                                                          |
| ----------------------- | ---------------------------------------------------------------------------------------- |
| `entry`, `ids`          | What the device was built from                                                           |
| `device_id`             | `ids.device_id`                                                                          |
| `channels`              | The channel ids, in the order the entry declares them                                    |
| `metric_specs`          | One `MetricSpec` per channel: `uns_parameter`, datatype, unit, and `range` when declared |
| `uns_path(channel_id)`  | `ids.to_uns_path` of the channel's `uns_parameter`                                       |
| `published(channel_id)` | How many readings the channel has published, which is the `seq` of the next one          |
| `due(at_s)`             | The channels whose cadence has come round at `at_s`, in declared order                   |
| `counters`              | The `BufferCounters` every channel moves                                                 |
| `dropouts`              | How many samples a dropout removed                                                       |
| `unsent`                | How many samples the device numbered and its edge node did not send                      |

`due(at_s)` returns a channel with a periodic `publish_policy` when it has
taken no sample yet, and after that once its `interval_s` has passed since
its last sample. A channel whose policy is `event` is never returned.

`sample(ctx, channels=None, *, stamp=None, connected=True)` returns one
`ChannelOutcome` for each channel, in the order the entry declares them.
`channels` names the channels to sample, and a channel not named takes no
sample and no draw. `stamp` is a `ClockStamp`, and the two records of each
sample take it. `connected` false is a device whose edge node has no
connection: the sample takes its draws, passes the deadband and takes its
`seq` as at any other instant, the outcome of a sample the deadband let
through is `unsent` with no reading, and the counters hold it as dropped.
It raises
`CatalogDeviceError` for a channel the entry does not declare, and for an
instant earlier than the last sample of a channel it would sample. That
check is made for every channel before one is sampled.

A `ChannelOutcome` has `channel_id`, `metric`, `observed`, `disposition`,
`decision`, `reading`, and `ground_truth`. `observed` is the
`ObservedSample` after the rounding, and it holds the answer key. `reading`
is the `reading_record` of a published sample and `None` otherwise.
`decision` is the `DeadbandDecision`, and `None` for a dropped sample.
`ground_truth` is the `ground_truth_record` of the sample.

`ddata(session, outcomes)` returns
`session.device_data(device_id, changed_metrics(outcomes))`, or `None` when
no outcome has a reading. `changed_metrics(outcomes)` maps the `metric` of
each outcome with a reading to its `observed_value`.

## Edge node of catalog devices (`edge_node`)

| Symbol            | What it is                                                                   |
| ----------------- | ---------------------------------------------------------------------------- |
| `CatalogEdgeNode` | One `EdgeNodeSession` and the `CatalogDevice` children it hosts              |
| `NodeStep`        | What one instant produced on a node: `outcomes`, `messages`, and `unsent`    |
| `DevicePlacement` | Where a device of a fleet is: `device_id`, `type_id`, `edge_node_id`         |
| `catalog_fleet`   | Builds the nodes of a fleet from a catalog, placements, and a fault schedule |

`CatalogEdgeNode(group_id, edge_node_id, devices, *, clock, epoch_ms=0, node_metrics=(), primary_host_id=None, servers=())`
builds the session with the `metric_specs` of each device. The keyword
arguments are those of `EdgeNodeSession`. It raises `CatalogDeviceError`
when `devices` is empty, when a device is addressed below another group or
edge node, and when two devices share an id.

| Member              | What it returns                                                      |
| ------------------- | -------------------------------------------------------------------- |
| `session`           | The `EdgeNodeSession`. The caller connects it                        |
| `ids`               | The `SparkplugIds` of the node, with an empty device id              |
| `devices`           | The devices, in order of device id                                   |
| `device(device_id)` | One device, or `CatalogDeviceError` naming the ones the node hosts   |
| `counters`          | A `BufferCounters` holding the sum over the devices                  |
| `births()`          | The NBIRTH and then the DBIRTH of each device, in order of device id |
| `sample(contexts)`  | A `NodeStep`                                                         |

`sample(contexts, *, connected=True)` takes one `SampleContext` for every
device, or a mapping
from device id to context, and a device the mapping does not name takes no
sample. For each device it samples the channels `device.due(ctx.at_s)`
returns and calls `device.ddata`. `NodeStep.outcomes` is a tuple of
`(device_id, ChannelOutcome)` in order of device id and then of channel.
`NodeStep.messages` holds one DDATA for each device that published, in order
of device id. A node whose clock is a `DeviceClock` passes
`clock.stamp(device_id)` to `device.sample`, so the records of the sample
carry the time the session writes on the DDATA. `connected` false is a node
with no connection: each device samples with `connected` false, no DDATA is
built, and `NodeStep.unsent` counts the devices with an `unsent` outcome.
It raises `RuntimeError` when the session is not born and `connected` is
true, before any sample is taken, and `CatalogDeviceError` when the mapping
names a device the node does not host.

`catalog_fleet(catalog, group_id, placements, streams, *, clock, epoch_ms=0, schedule=None, deadband=None, primary_host_id=None, servers=())`
returns the nodes in order of edge node id. `streams` is the callable
`CatalogDevice` takes. `clock` is one clock for every edge node, or a
mapping from edge node id to the clock of that node. `schedule` is a
`SensorFaultSchedule`, and each device takes `schedule.for_device` of its
id. `deadband` is one `DeadbandPolicy` for every channel of every device,
or a mapping from `type_id` to policy. It raises `CatalogDeviceError` when
two placements share a device id, when a placement names a type the catalog
does not hold, when a scheduled fault is on a device the fleet does not
hold or holds as another type, when a node fault is on an edge node no
placement is on, when `deadband` names a type no placement is of, and when
a mapping of clocks leaves an edge node out or names one no placement is
on. It applies no node fault: `scheduled_fleet` builds the path, the clock,
and the connection driver of each node from them.

## Delivery path and reorder fault (`transport`)

| Symbol                | What it is                                                              |
| --------------------- | ----------------------------------------------------------------------- |
| `ReorderPath`         | The delivery path of one edge node under its F-NET-REORDER instances    |
| `DeliveredMessage`    | One message as it arrives, with its place in the send and arrival order |
| `TransportFaultError` | A fault instance or a send the path refuses. A `ValueError`             |
| `REORDER_FAULT_ID`    | `"F-NET-REORDER"`                                                       |
| `REORDER_MODE_ID`     | `"out_of_order_delivery"`                                               |

`ReorderPath(faults=(), streams=None)` takes `FaultInstance` values whose
`mode_id` is `out_of_order_delivery` and whose `params` are exactly
`reorder_p`, a number above 0 and at most 1, and `max_displacement`, an
integer of 1 or more. `streams` is a callable from a stream name to a
generator with `random()` and `integers(low, high)`. The path asks it for
`fault_stream("F-NET-REORDER", instance_id)` at the first send the instance
acts on. The constructor raises `TransportFaultError` for another mode, a
missing or unknown parameter, a parameter out of range, two instances of
one id, two instances whose windows overlap, and a fault with no `streams`.

| Member                | What it returns                                                          |
| --------------------- | ------------------------------------------------------------------------ |
| `send(at_s, message)` | The `DeliveredMessage` values that arrive on this send, in arrival order |
| `flush()`             | Every held message, in the order their turns would have come             |
| `ground_truth()`      | One record for each message that arrived after one sent later than it    |
| `faults`              | The instances, in order of onset                                         |
| `held`                | How many messages are sent and have not arrived                          |
| `sent`, `delivered`   | Counts of messages handed to the path and arrived                        |
| `reordered`           | Count of messages that arrived out of order                              |

`send` raises `TransportFaultError` for an instant that is not finite and
for one before the last send, in both cases before any draw. A send inside
a fault window takes one draw, and two when the message is held. A send
outside every window takes none.

`flush(at_s=None)` takes the instant the held messages arrive, and uses the
instant of the last send when given none. It raises `TransportFaultError`
for an instant before the last send.

`DeliveredMessage` has `position` (place in the send order, from zero),
`arrival` (place in the arrival order, from zero), `sent_s`, `arrived_s`
(the instant of the send that released it, or of the flush), `message` (the
object that was sent), `instance_id` (the instance that held it, or `None`),
and `late` (whether a message sent later arrived first).

A record of `ground_truth()` is a `dict` with `fault_id`, `mode_id`,
`instance_id`, `position`, `arrival`, `sent_s`, `arrived_s`, `topic`, and
`seq`.

### Reorder monitor

| Symbol               | What it is                                                              |
| -------------------- | ----------------------------------------------------------------------- |
| `ReorderMonitor`     | The two detectors C.4 names for F-NET-REORDER, on a listener's arrivals |
| `ReorderBasis`       | `SEQ` or `SOURCE_TIMESTAMP`: what the rate monitor calls out of order   |
| `ReorderObservation` | What the monitor made of one arrival                                    |
| `ReorderAlarm`       | The share of a node's window reached the limit                          |
| `ReorderCounts`      | What the monitor has counted for one edge node                          |

`ReorderMonitor(*, basis, window, alarm_rate)` takes all three by keyword
and has no default for any. `window` is an integer of 1 or more, and
`alarm_rate` is a number above 0 and at most 1. It raises
`TransportFaultError` for either out of range and `ValueError` for a basis
that is not one of the two.

`observe(at_s, message)` returns a `ReorderObservation`, or `None` for a
STATE message, an NCMD, a DCMD, and an NDEATH. It raises
`TransportFaultError` for an instant that is not finite and for one before
the last arrival. `counts(group_id, edge_node_id)` returns a
`ReorderCounts`, all zero for a node it has not heard.

`ReorderObservation` has `arrival` (place among the arrivals observed from
its node, from zero), `at_s`, `group_id`, `edge_node_id`, `behind_seq`,
`behind_timestamp`, and `alarm` (a `ReorderAlarm` or `None`).
`ReorderAlarm` has `at_s`, `group_id`, `edge_node_id`, `rate`, `window`,
`basis`, and `since_s`, the instant of the oldest arrival of the window.
`ReorderCounts` has `arrivals`, `behind_seq`, `behind_timestamp`,
`alarms`, and `in_alarm`.

A `seq` is behind when it is fewer than 128 behind the latest one taken
since the node's last NBIRTH. An NBIRTH starts the count again, and an
NDEATH ends it until the next NBIRTH.

### Latency path

| Symbol                      | What it is                                                         |
| --------------------------- | ------------------------------------------------------------------ |
| `LatencyPath`               | The delivery path of one edge node, with a latency on each message |
| `latency_stream(entity_id)` | `telemetry.ingest.<entity_id>.latency`, the stream of a path       |
| `LATENCY_FAULT_ID`          | `F-NET-LATENCY`                                                    |
| `LATENCY_MODE_ID`           | `uplink_latency_inflation`                                         |
| `INGEST_LATENCY_MEDIAN_S`   | `0.015`, the median of the publish-to-historian row of B.3         |
| `INGEST_LATENCY_SIGMA_LOG`  | `0.7`, the `sigma_log` of the same row                             |

`LatencyPath(entity_id, streams, *, median_s=0.015, sigma_log=0.7, faults=())`
takes the entity id that names its stream and a callable that returns the
generator of a named stream. `send(at_s, message, *, stream=None)` returns
one `DeliveredMessage`: `position` and `arrival` are the place in the send
order, `arrived_s` is the send plus the latency and is never before the
arrival of the message sent before it, `instance_id` is the fault instance
that acted on the message or `None`, and `late` is false.

The latency is `median_s * exp(sigma_log * Z)`. An instance that acts on a
message makes it
`median_s * median_multiplier * exp((sigma_log + sigma_log_delta) * Z)` with
the same `Z`. Each send takes one draw from the stream of the path. A send
in the window of an instance whose `duty_cycle` is below 1 takes one more,
from `fault_stream("F-NET-LATENCY", instance_id)`.

An instance may give `ramp_h`, the hours its onset takes, and is a step
with none or with 0. At the share `s` of the ramp gone the latency is
`median_s * (1 + s * (median_multiplier - 1)) * exp((sigma_log + s * sigma_log_delta) * Z)`.
The instance does not act on a send at a share of 0, and such a send has an
`instance_id` of `None`.

Two calls keep the stream of the path where a clean run has it. A message
a fault caused, such as the will of a lost connection, is sent with
`stream` naming a stream of that fault, and its `Z` is drawn there.
`skip(count=1)` takes the draws of `count` messages a node did not send and
delivers nothing. It raises `TransportFaultError` for a count that is not a
whole number of 0 or more. `skipped` counts them.

`sent` counts the messages handed to the path and `inflated` the ones an
instance acted on. `stream` is the name of the path's stream, and `faults`
the instances in order of onset. `ground_truth()` returns one record an
instance with `fault_id`, `mode_id`, `instance_id`, `onset_s`, `clear_s`,
`median_multiplier`, `sigma_log_delta`, `duty_cycle`, `ramp_h`, the
`median_s` and `sigma_log` it has from the end of its ramp, and `positions`.

The constructor raises `TransportFaultError` for an entity id that is empty,
holds a dot, or has a space around it, for a `median_s` that is not above
zero, for a `sigma_log` below zero, for an instance of another mode, for a
missing or unknown parameter, for a `median_multiplier` below 1, a
`sigma_log_delta` below 0, both at their floors, a `duty_cycle` outside
`(0, 1]`, a `ramp_h` below 0, two instances of one id, and two instances
whose windows overlap.
`send` raises it for an instant that is not finite or is before the last
send, before any draw.

### Latency monitor

| Symbol               | What it is                                                              |
| -------------------- | ----------------------------------------------------------------------- |
| `LatencyMonitor`     | The two detectors C.4 names for F-NET-LATENCY, on a listener's arrivals |
| `LatencyObservation` | What the monitor made of one arrival                                    |
| `LatencyAlarm`       | The percentile of a node's window went over the limit                   |
| `LatencyCounts`      | What the monitor has counted for one edge node                          |

`LatencyMonitor(*, window, quantile, limit_s, epoch_ms=0)` takes all four by
keyword. `window` is an integer of 1 or more, `quantile` a number above 0
and at most 1, `limit_s` a finite number of seconds above 0, and `epoch_ms`
the integer wall clock time of sim time zero in milliseconds, as the edge
node has it. It raises `TransportFaultError` for any of the four out of
range. `window`, `quantile`, and `limit_s` read back what was given.

`observe(at_s, message)` returns a `LatencyObservation`, or `None` for a
STATE message, an NCMD, a DCMD, and an NDEATH. It raises
`TransportFaultError` for an instant that is not finite, for one before the
last arrival, and for a topic too short to name an edge node.
`counts(group_id, edge_node_id)` returns a `LatencyCounts`, all zero for a
node it has not heard.

`LatencyObservation` has `arrival` (place among the arrivals observed from
its node, from zero), `at_s`, `group_id`, `edge_node_id`, `latency_s`,
`percentile_s`, `within`, and `alarm` (a `LatencyAlarm` or `None`).
`LatencyAlarm` has `at_s`, `group_id`, `edge_node_id`, `percentile_s`,
`within`, `window`, `quantile`, `limit_s`, and `since_s`, the instant of
the oldest arrival of the window. `LatencyCounts` has
`arrivals`, `over_limit` (arrivals whose own latency was over the limit),
`alarms`, and `in_alarm`.

`latency_s` is `at_s` less the source timestamp of the message, with
`epoch_ms` taken off the timestamp. `percentile_s` is the nearest rank of
`quantile` among the latencies the window holds: the least of them for which
the share of the window at or under it is at least `quantile`. `within` is
the share of them at or under `limit_s`. Before the window is full both are
read over the arrivals it holds, and no alarm is raised.

## Boot record (`boot`)

| Symbol                 | What it is                                                      |
| ---------------------- | --------------------------------------------------------------- |
| `ResetReason`          | A `StrEnum` of the sixteen reset reasons the design lists       |
| `BootRecord`           | One boot of a device, as the device reports it                  |
| `BootLog`              | The counts one device keeps across its boots                    |
| `BootError`            | A `ValueError`: a log or a boot that is refused                 |
| `FAULT_RESET_REASONS`  | `panic`, `int_wdt`, `task_wdt`, `wdt`, `brownout`, `cpu_lockup` |
| `CRASH_LOOP_THRESHOLD` | 5, the fault boots that make a crash loop                       |
| `CRASH_LOOP_WINDOW_S`  | 600.0, the seconds those boots fall inside                      |

`ResetReason` has the members `unknown`, `poweron`, `ext`, `sw`, `panic`,
`int_wdt`, `task_wdt`, `wdt`, `deepsleep`, `brownout`, `sdio`, `usb`,
`jtag`, `efuse`, `pwr_glitch`, and `cpu_lockup`.

`BootLog(device_id, *, crash_loop_threshold=5, crash_loop_window_s=600.0,
fault_reset_reasons=FAULT_RESET_REASONS, firmware_version=None,
firmware_hash=None, ota_slot=None)` starts with no boot. It raises
`BootError` for an empty `firmware_version`, a `firmware_hash` that is not
64 lowercase hexadecimal characters, and an `ota_slot` that is not `a` or
`b`. `BootRecord.record()` is the payload
`schemas/iot/device_boot/v1.json` publishes.

| Member                                                                   | What it is                                             |
| ------------------------------------------------------------------------ | ------------------------------------------------------ |
| `boot(at_s, reset_reason, *, reset_at_s=None, free_heap_min_bytes=None)` | Records one boot and returns its `BootRecord`          |
| `records`                                                                | Every boot so far, in order                            |
| `in_crash_loop`                                                          | Whether the last boot found the device in a crash loop |
| `device_id`                                                              | The device of the log                                  |

`boot` takes the reason as a `ResetReason` or its value. `reset_at_s` is
the instant the device reset. The first boot of a log is given none, and
every other boot is given one that lies between the boot before and this
one. `free_heap_min_bytes` is the low-water mark of the heap before the
reset, a whole number of bytes of 0 or more, for a device that reports
one. A boot whose reason is in the fault set is a fault boot. The device is
in a crash loop when at least `crash_loop_threshold` fault boots are less
than `crash_loop_window_s` before this boot, this boot among them.

A `BootRecord` has `device_id`, `at_s`, `reset_reason`,
`uptime_before_reset_s`, `boot_count`, `crash_loop_count`, `brownout_count`,
`firmware_version`, `firmware_hash`, `ota_slot`, and
`free_heap_min_bytes`. The first boot of a
log has a `boot_count` of 1. `uptime_before_reset_s` is `reset_at_s` less
the instant of the boot before, and `None` on the first boot.
`crash_loop_count` rises by one at a
boot that finds the device in a crash loop when the boot before did not.
`brownout_count` is the boots so far whose reason is `brownout`. The three
firmware fields are what the log was given, and `free_heap_min_bytes` is
what the boot was given, or `None`.

`record()` returns a mapping with the eleven key fields
`docs/design/iot-fleet.md` 4.3 lists for `iot.device.boot.v1`:
`device_id`, `reset_reason`, `uptime_before_reset_s`, `boot_count`,
`crash_loop_count`, `brownout_count`, `free_heap_min_bytes`,
`firmware_version`, `firmware_hash`, `ota_slot`, and `ota_pending_verify`.
`reset_reason` is the value of the member. `ota_pending_verify` is always
`None`.

| Symbol              | What it is                                                            |
| ------------------- | --------------------------------------------------------------------- |
| `UptimeMonitor`     | Tells a device that resets soon after it boots, from its boot records |
| `UptimeObservation` | What the monitor made of one boot record                              |
| `UptimeAlarm`       | A device reset after less time up than the limit allows               |
| `UptimeCounts`      | What the monitor has counted for one device                           |

`UptimeMonitor(*, limit_s)` has `observe(record)`, `counts(device_id)`, and
`limit_s`. `observe` takes a `BootRecord` and returns an
`UptimeObservation` with `at_s`, `device_id`, `uptime_s`, `short`, and
`alarm`. A boot is short when its `uptime_before_reset_s` is under
`limit_s`. The first short boot of a device carries an `UptimeAlarm`, and
no other boot does until one of the device reports an uptime at or over the
limit. A boot whose uptime is `None` is not short and ends no alarm.

An `UptimeAlarm` has `at_s`, `device_id`, `uptime_s`, `limit_s`,
`reset_reason`, and `boot_count`, all of the boot that reported the uptime,
and `since_s`, which is `at_s`. `UptimeCounts` has `boots`, `short`,
`alarms`, and `in_alarm`, and is all zeros for a device the monitor has not
seen.

`UptimeMonitor` raises `BootError` for a limit that is not a finite number
above 0. `observe` raises it for a record that is not a `BootRecord`, and
for a boot of a device that is earlier than the last one taken from it or
has a `boot_count` that is not above it.

`BootLog` raises `BootError` for a `device_id` that is not a string with a
character in it, for a threshold that is not a whole number of 1 or more,
for a window that is not a finite number above 0, and for a fault reason
that is not a reset reason. `boot` raises it for a reason that is not a
reset reason, for an `at_s` that is not finite, for a `reset_at_s` on the
first boot, for none on a later boot, and for one that is not between the
two boots.

## Connection faults (`connection`)

| Symbol                                     | What it is                                                                          |
| ------------------------------------------ | ----------------------------------------------------------------------------------- |
| `down_windows(fault, streams, *, until_s)` | The stretches one instance leaves its edge node with no connection                  |
| `DownWindow`                               | One such stretch: `instance_id`, `mode_id`, `down_s`, `up_s`, `free_heap_min_bytes` |
| `DroppingEdgeNode`                         | One `CatalogEdgeNode` driven through its down windows                               |
| `ConnectionChange`                         | One instant the connection changed, and what a listener hears                       |
| `ConnectionFaultError`                     | A `ValueError`: an instance, a window, or a step that is refused                    |
| `DROP_FAULT_ID`                            | `F-DEV-DROP`                                                                        |
| `CRASHLOOP_FAULT_ID`                       | `F-DEV-CRASHLOOP`                                                                   |
| `LINK_FLAP_MODE_ID`                        | `link_flap`, a mode of F-DEV-DROP                                                   |
| `WATCHDOG_RESET_MODE_ID`                   | `watchdog_reset`, a mode of F-DEV-CRASHLOOP                                         |
| `PANIC_LOOP_MODE_ID`                       | `panic_loop`, a mode of F-DEV-CRASHLOOP                                             |
| `HEAP_LEAK_MODE_ID`                        | `heap_leak`, a mode of F-DEV-CRASHLOOP                                              |

`down_windows` takes a `FaultInstance` of one of the four modes and returns a
tuple of `DownWindow` in time order. A `link_flap` instance gives
`mean_up_s` and `mean_down_s`, both above 0. A `watchdog_reset` instance
gives `crash_period_s` and `boot_time_s`, both above 0, and `jitter_s`, at
least 0, with `boot_time_s` plus `jitter_s` less than `crash_period_s`. No
window starts at or after `until_s` or the clear of the instance, and no
window ends after the clear. The draws come from
`fault_stream("F-DEV-DROP", instance_id)` or
`fault_stream("F-DEV-CRASHLOOP", instance_id)`: two a window for a link, the
time down and then the time up, and one a crash for a crash loop, with none
when `jitter_s` is 0.

A `panic_loop` instance gives the three parameters of `watchdog_reset` and
`free_heap_min_bytes` and `heap_jitter_bytes`, both at least 0. A
`heap_leak` instance gives those five and `heap_drop_bytes`, above 0. Each
window of the two modes has a `free_heap_min_bytes`: the parameter of that
name, less `heap_drop_bytes` for every crash before it, plus a uniform
draw between minus and plus `heap_jitter_bytes`, as a whole number of
bytes of 0 or more. The draw is one a crash from
`fault_stream("F-DEV-CRASHLOOP", instance_id, "heap")`, with none when
`heap_jitter_bytes` is 0. A window of the other two modes has `None`.

It raises `ConnectionFaultError` for another mode, for a missing or unknown
parameter, for a parameter that is not a finite number in its range, and
for an `until_s` that is not finite. `DownWindow` raises it for another
mode, for an instant that is not finite, and for an `up_s` that is not after
its `down_s`. `DownWindow.fault_id` is the class of its mode.

`DroppingEdgeNode(node, windows, *, boot_log=None)` sorts the windows by
time and raises `ConnectionFaultError` for two that overlap and for a node
with a primary host application. `boot_log` is the `BootLog` the driver
counts the boots of its node in. With none it builds one for the edge node
id, with the defaults of `BootLog`.

| Member             | What it is                                                              |
| ------------------ | ----------------------------------------------------------------------- |
| `start(at_s=0.0)`  | Opens the first session and returns the NBIRTH and each DBIRTH          |
| `next_change_s`    | The next instant the connection changes, or `None`                      |
| `change()`         | Performs that change and returns a `ConnectionChange`                   |
| `sample(contexts)` | `CatalogEdgeNode.sample`, with `connected` false while the node is down |
| `ground_truth()`   | One record an instance, with its windows                                |
| `is_up`            | Whether the node holds a connection                                     |
| `connects`         | How many sessions the node has opened                                   |
| `losses`           | How many times the node has lost its connection                         |
| `boots`            | The `BootRecord` of each boot of the node so far, in order              |
| `node`, `windows`  | The node, and its windows in time order                                 |

`change()` expects the clock of the node at `next_change_s`. On a loss it
calls `EdgeNodeSession.connection_lost()` and returns the will of the
session as the one message. On a return it calls `connect()` and returns the
birth certificates. `ConnectionChange` has `at_s`, `instance_id`, `up`,
`messages`, and `boot`.

`start(at_s)` records a boot at `at_s` with the reason `poweron`. A return
from a window of `watchdog_reset` records a boot at the end of the window
with the reason `task_wdt` and the start of the window as its reset, and
`boot` of the change is its `BootRecord`. A return from a window of
`panic_loop` or `heap_leak` records one with the reason `panic` and the
`free_heap_min_bytes` of the window. `boot` is `None` on a loss and on a
return from a window of `link_flap`, which records no boot.

`start()`, `change()`, and `sample()` raise `ConnectionFaultError` out of
order: a second `start()`, a `change()` or a `sample()` before the first, a
`change()` when the connection does not change again, and a `sample()` at or
after `next_change_s`.

Each record of `ground_truth()` has `fault_id`, `mode_id`, `instance_id`,
`edge_node_id`, and `windows`, a tuple of `(down_s, up_s)`.

### Connection monitors

| Symbol              | What it is                                                                 |
| ------------------- | -------------------------------------------------------------------------- |
| `MessageGapMonitor` | The message-gap monitor C.4 names for F-DEV-DROP, on a listener's arrivals |
| `MessageGapAlarm`   | An edge node was silent for longer than the limit                          |
| `MessageGapCounts`  | What the gap monitor has counted for one edge node                         |
| `BirthRateMonitor`  | The births-per-hour chart C.4 names for F-DEV-CRASHLOOP                    |
| `BirthObservation`  | What the chart made of one NBIRTH                                          |
| `BirthRateAlarm`    | An edge node was born more often than the limit allows                     |
| `BirthRateCounts`   | What the chart has counted for one edge node                               |

`MessageGapMonitor(*, limit_s)` takes a finite number of seconds above 0.
`observe(at_s, message)` takes one arrival and returns a `MessageGapAlarm`
when the arrival ends a silence longer than the limit that no check found,
and `None` otherwise. `check(at_s)` returns the alarms of the nodes silent
for longer than the limit at `at_s`, in order of group and node, one for
each silence. An NBIRTH, a DBIRTH, an NDATA, a DDATA, and a DDEATH end a
silence. An NDEATH, a STATE message, and a command do not. A node is watched
from the first message heard from it.

`MessageGapAlarm` has `at_s`, `group_id`, `edge_node_id`, `last_heard_s`,
`silent_s`, `limit_s`, and `since_s`, which is `last_heard_s`.
`counts(group_id, edge_node_id)` returns a
`MessageGapCounts` with `arrivals`, `alarms`, and `in_alarm`, all zero for a
node it has not heard.

`BirthRateMonitor(*, limit, window_s=3600.0)` takes an integer limit of 1
or more and a finite window above 0 seconds. `observe(at_s, message)`
returns a `BirthObservation` for an NBIRTH and `None` for any other message.
`births` is the count of NBIRTH messages of the node that arrived after
`at_s - window_s`, the newest among them. An alarm is raised when `births`
is above `limit`, once, and again only after an NBIRTH has found the count
at or under it.

`BirthObservation` has `at_s`, `group_id`, `edge_node_id`, `births`, and
`alarm` (a `BirthRateAlarm` or `None`). `BirthRateAlarm` has `at_s`,
`group_id`, `edge_node_id`, `births`, `window_s`, `limit`, and `since_s`,
the instant of the oldest NBIRTH of the window.
`counts(group_id, edge_node_id)` returns a `BirthRateCounts` with `births`
(every NBIRTH heard), `alarms`, and `in_alarm`.

Both monitors raise `ConnectionFaultError` for a limit or a window out of
range, for an instant that is not finite, for one before the last instant
taken, and for a topic too short to name an edge node. The gap monitor
holds its arrivals and its checks to one time order.

## Device clock (`device_clock`)

| Symbol                                   | What it is                                                          |
| ---------------------------------------- | ------------------------------------------------------------------- |
| `clock_trajectory(*, until_s, ...)`      | The offset of one clock from sim time over a run                    |
| `ClockTrajectory`                        | That offset: `pieces`, `steps`, `crossings`, `until_s`              |
| `ClockPiece`                             | One stretch: `start_s`, `offset_s`, `skew_ppm`, `epoch`             |
| `ClockStep`                              | One step: `at_s`, `step_s`, `epoch`, `cause`, `instance_id`         |
| `ToleranceCrossing`                      | The answer key of one fault: `auth_tolerance_s` and `crossed_s`     |
| `DeviceClock(clock, trajectory)`         | The clock an edge node believes, in the shape of the `Clock` port   |
| `ClockStamp`                             | What a clock gives one record: `device_ts` and `clock_epoch_id`     |
| `provision_skew_ppm(streams, device_id)` | One draw of `normal(0, 12)` parts per million                       |
| `clock_skew_stream(device_id)`           | `provision.device.<device_id>.clock_skew_ppm`                       |
| `clock_epoch_id(device_id, epoch)`       | `<device_id>:<epoch>`                                               |
| `ClockFaultError`                        | A `ValueError`: a clock, an instance, or an instant that is refused |
| `CLOCKDRIFT_FAULT_ID`                    | `F-DEV-CLOCKDRIFT`                                                  |
| `CLOCK_DRIFT_MODE_ID`                    | `clock_drift_ppm`                                                   |
| `CLOCK_STEP_MODE_ID`                     | `clock_step`                                                        |
| `SNTP_UNREACHABLE_MODE_ID`               | `sntp_unreachable`                                                  |
| `RESYNC_CAUSE`                           | `resync`, the `cause` of a step a resync made                       |
| `BASELINE_SKEW_SIGMA_PPM`                | `12.0`                                                              |

`clock_trajectory(*, until_s, skew_ppm=0.0, resync_interval_s=None, faults=())`
builds the trajectory of one clock from 0 s to `until_s`. `skew_ppm` is the
skew of the device, between -1,000,000 and 1,000,000. `resync_interval_s`
is the resync period of the node, counted from 0 s, and None is a node that
never resyncs. `faults` is a sequence of `FaultInstance`. The clock starts
with no offset, and an event at `until_s` itself is not taken.

A `clock_drift_ppm` instance gives `skew_ppm`. A `clock_step` instance
gives `jump_s`, a finite number that is not 0. Either may give
`resync_interval_s` and `auth_tolerance_s`, both above 0. A
`sntp_unreachable` instance gives no parameter of its own and may give
`auth_tolerance_s`. It raises
`ClockFaultError` for another mode, a parameter the mode does not take, an
onset before 0 s, two instances of one id, and two instances active at one
instant. An instance may start at the instant the one before it clears.

Events at one instant are taken in this order: a fault clears, the clock
resyncs, a fault starts. A resync of the node that falls from the onset to
the clear of an instance with its own `resync_interval_s`, or of a
`sntp_unreachable` instance, is not taken.

| Member of `ClockTrajectory` | What it returns                                                   |
| --------------------------- | ----------------------------------------------------------------- |
| `offset_s(at_s)`            | The clock minus sim time, seconds. At a step, the offset after it |
| `device_s(at_s)`            | What the clock reads, seconds                                     |
| `epoch(at_s)`               | The clock epoch. At a step, the epoch it opens                    |
| `steps`                     | Every resync and every step of a fault, in time order             |
| `crossings`                 | One `ToleranceCrossing` for each fault with a tolerance, by onset |

Each of the three methods raises `ClockFaultError` for an instant before
0 s or after `until_s`. `ToleranceCrossing.crossed_s` is the first instant,
from the onset to the clear or the end of the run, at which the size of the
offset is at least `auth_tolerance_s`, and None when there is none.

| Member of `DeviceClock` | What it returns                                                 |
| ----------------------- | --------------------------------------------------------------- |
| `now()`                 | The reading of `clock` moved by the offset, to the nearest tick |
| `timeout(duration)`     | `now()` plus `duration` ticks                                   |
| `tick_hz`               | The `tick_hz` of `clock`                                        |
| `offset_s()`            | The offset now, seconds, before rounding                        |
| `epoch()`               | The clock epoch now                                             |
| `clock`, `trajectory`   | What it was built from                                          |
| `stamp(device_id)`      | A `ClockStamp`: `now()` in seconds, and `<device_id>:<epoch>`   |

`now()` raises `ClockFaultError` for a reading before tick zero and for an
instant past the end of the trajectory.

### Clock monitors

| Symbol                                                             | What it is                                                          |
| ------------------------------------------------------------------ | ------------------------------------------------------------------- |
| `TimestampDeltaMonitor(*, lower_s, upper_s, epoch_ms=0, window=1)` | The timestamp-delta control chart, for each edge node               |
| `TimestampDeltaObservation`                                        | What the chart made of one arrival: `delta_s`, `charted_s`, `alarm` |
| `TimestampDeltaAlarm`                                              | The point left the limits: `delta_s`, `lower_s`, `upper_s`          |
| `TimestampDeltaCounts`                                             | `arrivals`, `outside`, `alarms`, `in_alarm`                         |
| `TimestampOrderMonitor()`                                          | The monotone-clock invariant on ingest order, for each edge node    |
| `TimestampOrderAlarm`                                              | A timestamp went back: `timestamp_ms`, `previous_ms`, `back_s`      |
| `TimestampOrderCounts`                                             | `arrivals`, `alarms`                                                |

`TimestampDeltaMonitor.observe(at_s, message)` returns a
`TimestampDeltaObservation`, or None for a STATE message, an NCMD, a DCMD,
and an NDEATH. `delta_s` is `at_s` less the payload timestamp, with
`epoch_ms` taken off the timestamp first. `charted_s` is the smallest
`delta_s` of the last `window` arrivals of the edge node, and it is the point
the chart holds to its limits. A point at a limit is inside it. Until the
window is full the lower limit alone applies. The arrival that takes the point
of an edge node outside the limits carries a `TimestampDeltaAlarm`, whose
`delta_s` is that point, and no other does until a point of that node is back
inside. It raises `ClockFaultError` for a window that is not a whole number of
1 or more. It also raises `ClockFaultError` for limits that are not finite or
not in order, for an arrival earlier than the one before it, and for a
topic with fewer than four levels.

`TimestampOrderMonitor.observe(at_s, message)` returns a
`TimestampOrderAlarm` when the payload timestamp is less than that of the
arrival before it from the same edge node, and None otherwise. Two equal
timestamps raise none. The four message types the chart does not judge are
not judged here, and are not the arrival the next one is held against.

`counts(group_id, edge_node_id)` on either monitor returns its counts for
one edge node, all zero for a node it has not heard.

Each alarm has `since_s`, the instant of the oldest observation it rests
on. For a `TimestampDeltaAlarm` below the lower limit that is `at_s`, since
one delta is enough, and above the upper limit it is the oldest arrival of the
window. For a `TimestampOrderAlarm` it is the instant the arrival before it
came.

## Fleet from a schedule (`scheduled_fleet`)

| Symbol                                                                                      | What it is                                                                                                    |
| ------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------- |
| `scheduled_fleet(catalog, group_id, placements, streams, *, clock, schedule, until_s, ...)` | The edge nodes of a fleet, each with the node faults a schedule lists for it                                  |
| `ScheduledFleet`                                                                            | The nodes of a run: `nodes`, `node`, `next_change_s`, `start`, `change`, `sample`, `flush`, `detectable_from` |
| `ScheduledEdgeNode`                                                                         | One node and its parts: `driver`, `clock`, `reorder`, `latency`, and the calls of the fleet for one node      |
| `CarriedMessage`                                                                            | One message as a listener past both paths has it                                                              |
| `CarriedStep`                                                                               | What one instant produced on one node: `edge_node_id`, `up`, `outcomes`, `carried`                            |
| `ScheduledFleetError`                                                                       | A fleet, or a call on one, that is refused. A `ValueError`                                                    |

`scheduled_fleet` takes `catalog`, `group_id`, `placements`, `streams`,
`epoch_ms`, `deadband`, and `servers` as `catalog_fleet` does, and gives
each device its sensor faults through it. `clock` is the clock of the run.
`until_s` is the end of the run: the clock of a node is not known past it,
and no down window starts at or after it. `skew_ppm` is the skew of every
clock or a mapping from edge node id to skew, and `None` draws each with
`provision_skew_ppm`. `resync_interval_s` is how often a node sets its
clock, and `None` is a fleet whose nodes never do. `median_s` and
`sigma_log` are those of the `LatencyPath` of every node.

For each edge node it builds a `DeviceClock` from the F-DEV-CLOCKDRIFT
instances of the node, a `DroppingEdgeNode` from the down windows of its
F-DEV-DROP and F-DEV-CRASHLOOP instances, a `ReorderPath` from its
F-NET-REORDER instances, and a `LatencyPath` named with the edge node id
from its F-NET-LATENCY instances. The will and the births a connection
fault causes are sent on the path with the stream
`fault_stream(fault_id, instance_id, "latency")`. It raises
`CatalogDeviceError` for what
`catalog_fleet` refuses, `ScheduledFleetError` when `skew_ppm` leaves an
edge node out or names one no placement is on, and the error of a part for
an instance the part refuses.

The caller owns the clock of the run. Before `start`, `change`, and
`sample` it sets that clock to the instant of the call.

- `start(at_s=0.0)` opens the first session of every node and returns the
  births that arrive, as `CarriedMessage`s.
- `next_change_s` is the next instant the connection of a node changes, or
  `None`. `change()` performs that change and returns what arrives of it:
  the will on a loss, the births on a return. Two nodes that change at one
  instant change in order of edge node id. It raises `ScheduledFleetError`
  when no connection changes again.
- `sample(contexts)` samples every node and returns one `CarriedStep` for
  each, in order of edge node id. `contexts` is one `SampleContext` for
  every device, or a mapping from device id to context, and a device id no
  node holds raises `ScheduledFleetError`. The messages of a node are sent
  at the latest instant its contexts name. A node with no connection takes
  its samples and sends none: its step has `up` false, outcomes that are
  `unsent`, and nothing carried, and its latency path skips one draw for
  each device that did not send.
- `flush(at_s=None)` releases every message a reorder path holds.
- `detectable_from()` maps the instance id of each node fault to the
  instant the run has shown it at, or to `None`. It is the
  `node_detectable_from` of `write_fault_run_files`.

A `CarriedMessage` has `position`, the place of the message in the order
its node sent it; `arrival`, its place in the order it arrived; `sent_s`;
`arrived_s`, the instant the reorder path released it plus the latency of
the path; `message`; `held_by`, the reorder instance that held it, or
`None`; `slowed_by`, the latency instance that slowed it, or `None`; and
`late`, whether a message sent later arrived before it.

The instant a fault shows at is the arrival of the first message that came
after one sent later than it (F-NET-REORDER), the arrival of the first
message the instance slowed (F-NET-LATENCY), the first loss of the
connection (F-DEV-DROP and F-DEV-CRASHLOOP), and the arrival of the first
message whose stamp is not the one the clock gives with the instance left
out, to a tick of the clock of the run (F-DEV-CLOCKDRIFT). An NDEATH is not
read for a clock fault.

## Listener (`listener`)

| Name                       | What it is                                                        |
| -------------------------- | ----------------------------------------------------------------- |
| `NodeListener`             | The node monitors for each edge node a listener hears             |
| `ListenerLimits`           | The limits of the monitors of one edge node                       |
| `NodeMonitors`             | The monitors of one edge node                                     |
| `NodeDetection`            | One alarm of a node monitor, as a detection a scorer reads        |
| `NodeAlarm`                | The union of the seven alarm types                                |
| `DETECTOR_MODE_GUESS`      | The mode each detector guesses, in the order a listener asks them |
| `REORDER_DETECTOR`         | `"reorder_rate_monitor"`                                          |
| `LATENCY_DETECTOR`         | `"latency_percentile_monitor"`                                    |
| `TIMESTAMP_DELTA_DETECTOR` | `"timestamp_delta_chart"`                                         |
| `ORDER_DETECTOR`           | `"timestamp_order_invariant"`                                     |
| `GAP_DETECTOR`             | `"message_gap_monitor"`                                           |
| `BIRTHS_DETECTOR`          | `"births_per_hour_chart"`                                         |
| `UPTIME_DETECTOR`          | `"uptime_monitor"`                                                |
| `ListenerError`            | A `ValueError` for a listener, or a call on one, that is refused  |

`ListenerLimits(reorder_window, reorder_rate, latency_window, latency_quantile, latency_limit_s, delta_lower_s, delta_upper_s, gap_limit_s, births_limit, births_window_s=3600.0, reorder_basis=ReorderBasis.SEQ, uptime_limit_s=None, delta_window=1)`
holds the arguments of the monitors. The monitor a limit goes to checks
it. A node whose limits give no `uptime_limit_s` has no uptime monitor.

`ListenerLimits.for_step(step_messages)` returns the same limits with
`delta_window` and `latency_window` sized for a node that sends that many
messages at once, so one late step raises neither monitor. It raises
`ListenerError` for a count below 1 and for a `latency_quantile` of 1.

`NodeMonitors` has `reorder`, `latency`, `delta`, `order`, `gap`, `births`,
and `uptime`, which is an `UptimeMonitor` or `None`.

`NodeListener(limits, *, epoch_ms=0)` takes one `ListenerLimits` for every
edge node, or a mapping from edge node id to the limits of that node. It
builds the monitors of each node a mapping names, so a limit a monitor
refuses raises the error of that monitor there. It raises `ListenerError`
for an empty mapping, for a key that is not an edge node id, for a value
that is not a `ListenerLimits`, and for an `epoch_ms` that is not a whole
number.

| Member                              | What it is                                                                 |
| ----------------------------------- | -------------------------------------------------------------------------- |
| `observe(at_s, message)`            | The detections one arrival raises, as a tuple                              |
| `check(at_s)`                       | The detections of the nodes silent too long at `at_s`, in order of node id |
| `observe_boot(record, *, group_id)` | The detection one boot record raises, as a tuple                           |
| `detections`                        | Every detection so far, in the order raised                                |
| `monitors(edge_node_id)`            | The `NodeMonitors` of one edge node                                        |
| `limits(edge_node_id)`              | The `ListenerLimits` of one edge node                                      |
| `edge_node_ids`                     | The edge nodes the listener holds monitors for, in order of id             |
| `epoch_ms`                          | The epoch the listener was built with                                      |

`observe` hands the message to the monitors of its edge node in the order
of `DETECTOR_MODE_GUESS`: reorder, latency, timestamp delta, timestamp
order, gap, births. A STATE message raises nothing. `observe` and `check`
raise `ListenerError` for an instant that is not finite, for a call earlier
than the one before it, for a topic with fewer than four levels, and for a
message of an edge node a mapping of limits does not name.

`observe_boot` hands a `BootRecord` to the uptime monitor of the edge node
its `device_id` names, at the `at_s` of the record. The detection it
returns has the detector id `uptime_monitor` and the `group_id` the caller
gave. It raises `ListenerError` for a record that is not a `BootRecord`,
for a `group_id` that is not a string with a character in it, for a node
with no uptime monitor, and for a record earlier than the call before it.

A `NodeDetection` has `sequence`, its place among the detections of the
listener from zero; `detector_id`; `group_id`; `edge_node_id`;
`mode_id_guess`; `since_s` and `at_s`, the `since_s` and `at_s` of the
alarm; and `alarm`. The detector id of a reorder monitor ends in its basis,
as `reorder_rate_monitor.seq`, and that of a latency monitor in its
percentile, as `latency_percentile_monitor.p90`.

`record()` returns the key fields `docs/design/iot-fleet.md` 4.6 lists for
`fleet.fault.detected.v1`: `detector_id`; `device_id`, the edge node;
`channel_id`, null; `mode_id_guess`; `evidence_window`, a mapping with
`start_sim_ts` and `end_sim_ts`; `detect_sim_ts`; and `confidence`, null.

## Counter rate (`counter_rate`)

| Symbol                                                           | What it is                                                         |
| ---------------------------------------------------------------- | ------------------------------------------------------------------ |
| `CounterRateMeter(*, rollover=None)`                             | Takes the readings of one register in time order                   |
| `CounterRate`                                                    | What two readings give: the counts gained and the rate             |
| `revolutions_per_minute(rate, *, counts_per_revolution)`         | The speed of a shaft from the counts its encoder gains in a second |
| `speed_step_rpm(interval_s, *, counts_per_revolution)`           | The change in speed one count more in the interval shows           |
| `register_stalled(rate, reported_rpm, *, counts_per_revolution)` | Whether the register gained nothing while the shaft turned         |
| `CounterRateError`                                               | A reading or a setting no rate can be taken from                   |

`CounterRateMeter.observe(at_s, count)` returns `None` for the first reading
and a `CounterRate` for each later one. `CounterRate` has `at_s`,
`interval_s`, `counts`, `rate` (counts a second), and `wrapped`. `rollover`
is the count at which the register goes back to zero. A count below the last
one is a gain across the rollover. `reset()` forgets the last reading.

`observe` raises `CounterRateError` for a count that is not a whole number,
is negative, or is at or above the rollover, for an instant that is not
finite or is not after the last one, and for a count below the last one on a
register with no rollover. A refused reading changes nothing.

`register_stalled` is true when `rate.counts` is zero and `reported_rpm` is
at least `speed_step_rpm` of the rate's interval. The three functions raise
`CounterRateError` for a number that is not finite, for a rate or a speed
below zero, and for an interval or a count of a turn that is not above zero.

The meter takes the register to wrap at most once between two readings.

## Package metadata

| Symbol        | What it is                                                             |
| ------------- | ---------------------------------------------------------------------- |
| `__version__` | The distribution version, read by the build so the two cannot disagree |

## Layering

`twinflow.sensors` sits in the `domain` layer. It imports `twinflow.kernel` for
the clock and `twinflow.config` for the namespace grammar, and nothing else from
the workspace. Both are below it. It imports no domain sibling, which
`tests/test_brick_isolated.py` asserts here and the workspace-wide
import-linter contract, so the defect fails in this package's own suite.

Devices return value objects rather than publishing. Wiring them to a transport
belongs above this layer.
