---
title: twinflow-sensors
description: A UHF RFID portal, a temperature sensor, and the Sparkplug B session that publishes them onto an ISA-95 unified namespace.
topic_type: concept
audience: contributors
---

# twinflow-sensors

Two simulated field devices and the Sparkplug B session that carries them.
Every topic string is generated from the facility model, every payload is
derived from one metric model, and nothing here reads a wall clock or draws
unseeded randomness.

The six-level addressing itself lives in `twinflow-config`, which owns the
facility model that ARCHITECTURE.md section 5 makes the namespace a projection
of. `PortalReader.publish` and `TemperatureSensor.publish` return
`(UnsPath, value)` pairs built from that grammar, and `SparkplugIds` here maps
one of those addresses onto `group_id`, `edge_node_id`, and `device_id`.

## Install

```bash
pip install twinflow-sensors
```

## Use

One portal, one temperature sensor, one edge node, and the messages a
subscriber would actually see:

```python
from twinflow.kernel import SimClock, SimInstant
from twinflow.sensors import (
    DataType,
    EdgeNodeSession,
    MetricSpec,
    PortalReader,
    ReaderConfig,
    TagRead,
)

clock = SimClock(tick_hz=1_000)
portal = PortalReader(
    config=ReaderConfig(sensitivity_dbm=-70, silence_threshold_ticks=30_000, epc_prefix="3034257B"),
    uns_prefix=("twinflow", "dc-01", "receiving", "inbound-line-01", "portal-03"),
)

portal.observe(
    TagRead(
        epc="3034257BF400B78000000001",
        sim_ts=SimInstant(0),
        antenna_port=2,
        rssi_dbm=-54,
        phase_deg=131.5,
        read_count=284,
    ),
    now=SimInstant(0),
)

session = EdgeNodeSession(
    group_id="twinflow:dc-01:receiving",
    edge_node_id="inbound-line-01",
    clock=clock,
    devices={
        "portal-03": tuple(
            MetricSpec(name=name, datatype=DataType.Float, unit="1")
            for name in portal.metric_specs()
        )
    },
)

will = session.connect()      # register this as the MQTT Last Will, then CONNECT
session.node_birth()          # NBIRTH, seq 0
session.device_birth("portal-03")  # DBIRTH, the alias table
ddata = session.device_data("portal-03", {"read_rate": 0.9861})
```

`ddata` carries the alias and the value and no metric name. The mirror is
derived from that same message, so the two namespaces cannot disagree:

```python
session.mirror_records(ddata)[0].topic
# 'twinflow/dc-01/receiving/inbound-line-01/portal-03/read_rate'
```

## The portal is an inventory, not an event stream

A UHF portal reader speaking EPC Gen2 does not hand you one event per tag. It
hands you an inventory of reads, and one tag sitting in a read zone produces
hundreds of them per interval across several antennas. Modeling it as one
event per tag is not a simplification of the same device, it is a different
device, and every read-rate statistic computed downstream is then wrong.

So `TagRead` carries a `read_count`, aggregation is keyed by **(EPC, antenna)**,
and four rules follow that were each a shipped defect before they were code:

| Rule                                                                                                  | The defect it prevents                                                                                   |
| ----------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------- |
| The running mean weights an arriving sample by its `read_count`, not by one                           | A 300-read batch counted as one observation drags the mean toward whichever antenna reported least often |
| An empty EPC prefix filter is refused at construction                                                 | An empty prefix matches every tag, so it silently disables filtering and nothing fails at the time       |
| At the cap only **new** EPCs are dropped, tracked ones keep updating, and the drop count is published | Silent data loss. The loss is not the defect; the silence is                                             |
| Unreachable and silent are two faults, never one                                                      | A reader that answers every health check while reading nothing looks perfect on a dashboard              |

The silence threshold is a constructor argument with no default. How long a
portal may legitimately read nothing is a property of the dock it hangs over: a
receiving door that sees four trailers a shift is quiet for hours with nothing
wrong, and a sortation induct quiet for thirty seconds has already stopped the
line. A default here would be a number pretending to be a fact.

## The read zone and its link budget

`PortalReader` aggregates the reads a portal produced. Whether a tag is read at
all is settled before that, by two radio links. A passive tag has no battery,
so the reader's carrier has to deliver enough power to wake its chip. The tag's
reflection then has to reach the reader above the reader's noise floor.

`rf` is that budget, term for term from `docs/design/iot-fleet.md` 5.21.
`read_zone` fills it in from a portal's geometry and turns it into the chance
that a passing tag is read.

```python
from twinflow.sensors import (
    Antenna,
    Orientation,
    ReadZone,
    TagModel,
    TagPose,
    Vec3,
    read_probability,
)

portal = ReadZone(
    portal_id="dock-3",
    antennas=(
        Antenna(
            antenna_id="a1",
            position_m=Vec3(0.0, 0.0, 1.5),
            boresight=Orientation(azimuth_deg=0.0),
            peak_gain_dbi=6.0,
            tx_power_dbm=30.0,
            cable_loss_db=1.0,
        ),
    ),
    zone_length_m=1.2,
    inventory_round_rate_hz=20.0,
)
tag = TagModel(tag_type_id="inlay-a")
far_and_upright = TagPose(
    position_m=Vec3(14.0, 0.0, 1.5),
    orientation=Orientation(azimuth_deg=0.0, elevation_deg=90.0),
)

fast = read_probability(portal, tag, far_and_upright, pallet_speed_mps=6.0)
slow = read_probability(portal, tag, far_and_upright, pallet_speed_mps=1.5)
assert slow.p_read > fast.p_read  # more dwell is more rounds
fast.miss_cause                   # MissCause.OUT_OF_RANGE
```

Three decisions shape the model.

Fading is a probability and not a draw. The channel is redrawn every inventory
round, which is why more rounds help. The chance that one round closes both
links is computed in closed form, so `read_probability` returns the same number
on every machine with no seed. A caller that needs individual reads samples a
pass with `draw_reads`, through an injected generator.

Other tags cost rounds. A round is one frame of `2 ** Q` slots, and a tag is
heard only in a slot no other tag picked. A forty-case pallet reads worse than
a five-case pallet at the same speed for that reason, with the same antennas
and the same power.

A miss carries its cause. `MissCause` names the first thing the pass ran out
of, in the order the terms enter the budget.

| Cause              | What failed                                                         |
| ------------------ | ------------------------------------------------------------------- |
| `SPEED`            | The dwell held no round, or too few on a link that closes           |
| `COLLISION`        | Other tags took the rounds the dwell held                           |
| `OUT_OF_RANGE`     | The link is open with the tag turned ideally and nothing in the way |
| `ORIENTATION_NULL` | The link closes only with the tag turned toward the antenna         |
| `OCCLUSION`        | The link closes only with the material taken away                   |
| `INTERFERENCE`     | The link closes only at a quiet reader's noise floor                |

Every physical number is a `PhysicalConstant` that names its source, and
`RF_CONSTANTS` lists them all. A number with no publication behind it carries
the sentence `repo-defined modeling assumption, not a measurement`. The
occlusion losses are the plain case. They claim an ordering, air below
cardboard below liquid below metal, and they do not claim a magnitude.

Gate VAL-GATE-RF-001 holds the model to the Friis transmission formula. Its
test computes received power a second way, in watts, at twenty geometries, and
allows a relative error of 1e-9. It also sweeps distance and tag tilt and
refuses a read probability that rises with either.

Gate VAL-GATE-RF-002 takes the model to a fleet. `tools/measure_read_rate.py`
builds fifty portals from one seed, each with its own geometry. It draws a
shift of passes for each portal at thirty seeds and puts the read rate on a
p-chart. The charted read count is then compared with the count the geometry
implies. The worst portal sits
<!--METRIC:read_rate_chart_max_deviation_sd@v0.4.0-->0.5<!--/METRIC-->
seed-to-seed standard deviations of its read count away, and the gate allows
one. Each antenna is then turned away from its tag and back onto it, and the
chart moves the way the geometry predicts on every turn.

### The inventory round

A reader does not hear every tag in every round. It opens a frame of `2 ** Q`
slots and each tag loads a slot at random. A tag is read only in a slot it has
to itself. `gen2` models that round. `load_slots` is the draw, `frame_outcome`
counts one frame, and `expected_frame_throughput` is the share of slots that
counting predicts will read a tag.

The reader is not told how many tags are in the zone. `QLoop` is the adaptation
loop of Annex D of the Gen2 standard, as section 5.22 of
`docs/design/iot-fleet.md` records it. A fractional Q falls after an empty
slot, holds after a read, and rises after a collision. `run_inventory` walks a
population through the loop slot by slot and reports the slots it cost.

`tools/measure_gen2_throughput.py` draws two hundred frames at every Q from
zero to nine and at every population up to 512 tags. At 512 tags the best
frame reads
<!--METRIC:gen2_frame_max_throughput@v0.4.0-->0.37<!--/METRIC-->
of its slots. A frame matched to a large population tends to `1 / e` of its
slots, and the design document attributes that maximum to Schoute. At every
population the best frame lies within one Q step of the tag count. Every point
of the sweep also agrees with the expression that counting gives, which needs
no citation.

`1 / e` is a limit and not a ceiling. One tag in one slot is read every time. A
frame is also a power of two, so a population between two frame sizes reads
below the limit at either. The artifact carries both effects.

Three rules in `gen2` are the model's own and are not quoted from the standard.
A tie in `round(Qfp)` rounds up. A tag that collided sits out until the next
Query or QueryAdjust. A reader whose frame has run out of slots opens the next
frame at the Q it holds.

`read_probability` does not call the loop. It thins a reader's rounds at one
fixed Q, which is the opening Q unless the caller names another.

### Cross-reads

A cross-read is a tag at one portal that the next portal reads. The read is
genuine. The tag answered and the reader heard it, so deduplication cannot
remove it. The pallet is at the wrong door.

`cross_read` gets it from the geometry. A `DockScene` holds neighboring portals
in one frame of coordinates. `portal_hearings` computes the same link budget
from every portal's antennas to one tag, and marks each result with the portal
the tag is at. A neighbor has the tag in the air for as long as the tag dwells
in its own zone. `cross_read_candidates` lists the neighbors that can read it.

Four mitigations are changes to the scene, and the tag stays where it is.

| Mitigation                | How the scene changes                                   |
| ------------------------- | ------------------------------------------------------- |
| Lower the transmit power  | `with_antenna(portal_id, antenna_id, tx_power_dbm=...)` |
| Re-aim the antenna        | `with_antenna(portal_id, antenna_id, boresight=...)`    |
| Shield between two doors  | `with_shield(Shield(between=...))`                      |
| Gate on a presence signal | `with_presence_gate(portal_id, share_on)`               |

A shield attenuates both links between a portal's antennas and a tag at the
other portal. Its loss is the occlusion loss of its material, which is a
modeling assumption.

A presence gate accepts a portal's reads only while that portal's own presence
signal is on. A pallet holds its own portal's signal on, so the gate costs a
true read nothing. A neighbor's reader hears the tag as often as before, and
the read is accepted with the chance the neighbor's gate is open. The model
takes the gate to be open or shut for a whole pass.

The tests hold each mitigation to the same two results. The neighbor's chance
of an accepted read falls. The tag's own portal reads it as often as before.

### Regulatory ceilings

The link budget computes a read for an antenna at any power. `regulatory` says
whether a site may switch that antenna on. Each regulation states its ceiling
in its own quantity, and a `RegulatoryLimit` carries the quantity beside the
number.

| Band         | Ceiling                              | Quantity                    |
| ------------ | ------------------------------------ | --------------------------- |
| `us_902_928` | 1 W, with antenna gain at most 6 dBi | Peak conducted output power |
| `eu_865_868` | 33 dBm                               | Effective radiated power    |
| `eu_915_921` | 36 dBm                               | Effective radiated power    |

The first row is 47 CFR 15.247(b)(2) and (b)(4), read in the eCFR on
2026-12-23. Above 6 dBi of antenna gain the conducted power comes down decibel
for decibel. The model takes a reader to hop over at least 50 channels, which
is the case the 1 W limit covers.

The other two rows are ETSI EN 302 208 V3.3.1 as section 3.7 of
`docs/design/iot-fleet.md` records it. The standard also couples beam-width to
radiated power, so an antenna can meet the ceiling and still be refused. The
standard was not read again for this module.

Effective radiated power is the power supplied to the antenna times its gain
relative to a half-wave dipole, the definition in 47 CFR 2.1. The dipole's gain
over an isotropic antenna is derived and not quoted. The test suite integrates
the dipole's pattern to get it.

`check_antenna` returns a `Compliance` that names each breach.
`require_compliant` refuses a portal with any breach. `max_tx_power_dbm` is the
most conducted power a reader may feed an antenna as it is configured.

Gate VG-IOT-04 of the design document holds the module to a second copy of the
clauses. The test transcribes them again and works out legality in watts and
milliwatts. It then compares that verdict with the module's for each antenna
configuration of a grid over the three bands.

A dipole counts as a beam of 360 degrees however it is mounted. A horizontally
mounted dipole at high power can be refused here where the clause allows it.

### Antenna placement

A portal that misses reads has three fixes: move or re-aim the antenna, drive
it harder, or slow the conveyor. Each fix costs something different.
`placement` puts a number on each.

A `PlacementProblem` names one antenna of one portal in a `DockScene` and the
tag poses the portal must read. It also names the space a search may move in:
the antenna's position, its aim, its transmit power, and the conveyor's speed.
`evaluate` measures a setting three ways.

| Measure         | What it is                                                  |
| --------------- | ----------------------------------------------------------- |
| Read rate       | The mean chance a pose is read at its own portal            |
| Cross-read rate | The mean chance a tag is read at a portal it is not at      |
| Throughput cost | The share of the conveyor's speed that the setting gives up |

A cross-read runs both ways, and the rate counts both. A neighbor can read one
of this portal's tags. This portal can read a tag that sits at a neighbor,
which is what the antenna's aim and power decide.

`search` draws settings from the space with one injected generator and
evaluates each. It stops at a count of trials and never at a time, so one seed
returns the same candidates in the same order on any machine. The regulatory
ceiling is a hard constraint. A sampled power above the ceiling is turned down
to it.

`PlacementResult.front` holds the candidates that no other candidate beats on
all three measures. A choice among them is a preference, and `Weights` states
one outright.

The four what-ifs of the design are functions: `whatif_reaim_antenna`,
`whatif_set_power`, `whatif_add_antenna`, and `whatif_set_conveyor_speed`. Each
returns a read-rate delta, a cross-read delta, and a throughput-cost delta.

A what-if also carries the chance each pose is read before the change and
after it. `sample_read_rates` turns those into read-rate samples of both arms.
Each pass draws one uniform, and both arms read the same draw, so the
difference between the two samples of a replication is the change. A
hypothesis test runs on those samples. This package imports no statistics
engine, so the caller runs the test.

The agent calls the four what-ifs through its `run_rf_whatif` tool.
`scripts/demo/rf_whatif.py` holds the runner that joins the two packages.

The sampler of the search is uniform over the space. The design names a
different sampler from an optional dependency, and that sampler is not here.
The what-ifs carry no downstream throughput from the twin and no hardware
cost.

### A physics problem or a device problem

A portal's read rate has fallen under the lower limit of its chart. Either the
air between the antenna and the tags changed, or a part of the reader is
failing. A moved antenna or a new pallet build fixes the first. A new part
fixes the second. `diagnose` says which.

The design gives seven signals, and each reads differently under the two
causes.

| Signal                         | Physics problem        | Device problem  |
| ------------------------------ | ---------------------- | --------------- |
| Read rate by tag orientation   | Drops in some bands    | Drops uniformly |
| RSSI of successful reads       | Shifts                 | Unchanged       |
| Read share by antenna port     | Shifts toward one port | Uniform decline |
| Antenna VSWR                   | Unchanged              | Rising          |
| Pallet build or conveyor speed | Strong correlation     | None            |
| Reader temperature, reboots    | Unchanged              | Elevated        |
| Neighbors' read rate           | May rise               | Unchanged       |

`evidence` reduces a window from before the drop and a window from after it to
one number for each signal. `diagnose` reads the numbers as a list, from the
top.

1. A VSWR that has risen on any port is a device problem.
2. A reader that runs hot or has rebooted is a device problem.
3. A read rate that moves with pallet build or conveyor speed is a physics
   problem.
4. Otherwise the signals of the link vote, and a tie is `undetermined`.

The list is ordered because a failing part changes the link too. A connector
that reflects power costs every tag the same decibels. The marginal tags are
the ones lost, and the orientation bands and the RSSI then look the way a
moved antenna makes them look. The VSWR is the one reading that differs.

`tools/measure_rf_diagnosis.py` scores the rule. It draws a working dock door
and injects one of ten faults with the cause recorded. It asks the rule about
every door whose chart flags the drop. The share of flagged doors put down to
the injected cause is
<!--METRIC:rf_diagnosis_accuracy@v0.4.0-->0.81<!--/METRIC-->.

| Fault injected         | Cause   | Flagged | Right |
| ---------------------- | ------- | ------- | ----- |
| `antenna_knocked`      | Physics | 42      | 29    |
| `pallet_build_changed` | Physics | 60      | 57    |
| `conveyor_sped_up`     | Physics | 43      | 42    |
| `rf_noise_raised`      | Physics | 60      | 51    |
| `tag_stock_changed`    | Physics | 59      | 47    |
| `connector_degraded`   | Device  | 34      | 34    |
| `cable_lossy`          | Device  | 49      | 7     |
| `reader_overheating`   | Device  | 36      | 36    |
| `reboot_loop`          | Device  | 60      | 60    |
| `reader_degraded`      | Device  | 39      | 29    |

The rule is right on 392 of 482 flagged doors. A plain count of the seven rows
is right on 367.

The rule's miss is `cable_lossy`, a cable that loses power and reflects none.
It costs every tag the same decibels and moves no hardware reading. The model
gives the rule nothing that tells it from a tag stock that needs more power.

The score is a score on this repository's model. The faults and their ranges
are assumptions, no reader was measured, and the injection sets the
temperature and reboot readings of the two reader faults. Every threshold of
the rule is an assumption too, and `DIAGNOSIS_CONSTANTS` lists them. The order
of the list was settled on seed 20260814. The score is from seed 20260813.

The rule does not decide whether a portal has dropped. A caller runs it on a
portal its chart has flagged.

Nothing in `read_zone` calls `regulatory`, so an `Antenna` can still be built
at a power no regulation allows.
Reads are not yet events on the wire with their ground truth beside them.
Nothing connects a `ReadZone` to `PortalReader` either. The demo's portal
draws its read rate from a scaled beta distribution, through
`PortalReader.draw_read_rate`.

### A fault takes the read rate of a portal down

`docs/design/variability-and-faults.md` C.4 has a fault class for a portal
whose read rate degrades, F-DEV-READRATE, with the parameters `delta_rate`
and `ramp_h`. `DegradedPortal` applies its mode, `degraded_read_rate`, to
the passes of one portal.

```python
from twinflow.sensors import (
    DEGRADED_READ_RATE_MODE_ID,
    DegradedPortal,
    FaultInstance,
    draw_reads,
    read_probability,
)

model = read_probability(zone, tag, pose, pallet_speed_mps=2.0)
fault = FaultInstance(
    "F-DEV-READRATE.0001",
    DEGRADED_READ_RATE_MODE_ID,
    144_000.0,
    None,
    (("delta_rate", 0.10), ("ramp_h", 0.0)),
)
portal = DegradedPortal("portal-02", model, [fault], streams)

seen = portal.observe(at_s, draw_reads(rng, model))
seen.reads  # what the portal reports, and 0 is a miss
seen.clean_reads, seen.true_rate, seen.instance_ids  # the answer key
```

The caller draws each pass from the stream of the portal, as it does with
no fault. A pass that read is lost with the chance that takes the read rate
down by the fall of the instance, and a pass that missed stays a miss. The
fall is `delta_rate` times the share of `ramp_h` hours gone since the
onset, and `delta_rate` from the end of the ramp. A `ramp_h` of 0 is a
step.

The fault takes no draw of the portal, which is rule R6 of C.1. Each active
instance takes one draw a pass from
`fault.F-DEV-READRATE.<instance>.progression`, whether the pass read or
not. The clean passes of a portal are the same with the fault and without
it, and `clean_reads` holds them.

`portal.true_rate(at_s)` is the true read rate series C.4 asks the ground
truth for, and `portal.ground_truth()` has one record an instance.
`portal.detectable_from(instance_id, subgroup_passes=200)` is the instant
of C.3: the earliest instant the fall of the instance is three standard
deviations of the share of passes read in a chart point of that many
passes, or `None` when it never is.

`packages/twinflow-sensors/tests/test_read_rate_fault.py` holds one day at
seed 11: 4,000 passes of a portal that reads 0.875 of them, with a step of
0.2 after the first 2,000. Of the 2,000 passes after the onset 1,733 read
clean and the fault takes 367, so 0.683 of them read against a true rate
of 0.675.

`tests/test_read_rate_detection.py`, at the root of the repository, puts
the detector C.4 names on a fleet: a p-chart per portal, from
`twinflow.lss`, with the Nelson rules. Six portals run 97 hours. A chart
point is one hour of 200 passes, and each chart is fitted to the first 25
hours. The portals are the first six `tools/measure_read_rate.py` draws at
seed 11.

| Portal      | Clean rate | Fault                                   | First low finding                | Detectable by the answer key |
| ----------- | ---------- | --------------------------------------- | -------------------------------- | ---------------------------- |
| `portal-02` | 0.9195     | step of 0.10 at hour 40                 | hour 40, a point under the limit | hour 40                      |
| `portal-01` | 0.5126     | ramp of 0.20 over 24 hours from hour 30 | hour 41, two rules               | 153,806 s, in hour 42        |
| `portal-05` | 0.5133     | step of 0.05 at hour 40                 | hour 45, a point under the limit | never                        |
| `portal-03` | 0.3832     | none                                    | none                             |                              |
| `portal-04` | 0.3576     | none                                    | none                             |                              |
| `portal-06` | 0.2541     | none                                    | none                             |                              |

The step is found in the first hour after its onset, and its point is
plotted 3,582 s after the onset. Over the last day 0.8233 of the passes of
that portal read, against a true rate of 0.8195. No portal without a fault
raises a finding. The same fleet with no fault raises one low finding in
432 chart points: six points in a row that each fall, on `portal-01`.

The ramp is found before the answer key calls it detectable. At hour 41
two of three points are beyond two deviations and one is beyond three,
while the ramp has taken 0.1 off the rate and three deviations of a point
are 0.106. `twinflow.fleet.MttdAccountant` reads an alarm before the
detectable instant as leakage. At its default it raises on the alarm of
the ramp, 2,624 s early, and with leakage recorded it counts the ramp as
missed.

The step of 0.05 is under three deviations of a point, so its answer key
has no detectable instant. The chart finds it all the same: a point under
the limit at hour 45, two of three beyond two deviations at hour 47, four
of five beyond one at hour 55, and nine in a row under the center line at
hour 57. An injected fault of the fleet package needs a detectable
instant, so the accountant has no fault to match and scores the alarm a
false positive. Both cases are open question 9.22 of
`docs/design/iot-fleet.md`.

Five things here are modeling assumptions. `delta_rate` is a difference of
two read probabilities, where 3.1 of the fleet design writes the mode with
a ratio, `p_multiplier`. The ramp is a straight line. A lost pass reports
no read at all. The falls of two instances on one pass add and the rate
stops at zero. And the detectable instant is taken against a chart point
of a count of passes the caller gives, since a read is one Bernoulli
outcome with no noise term. The cadence of the root test, a pass every
18 s, is that test's own.

Not built: a fault schedule entry for the mode, since no portal entry
ships in the catalog. A read event on the wire. The link between this
fault and `diagnose`: the module reports a count of reads a pass, and none
of the seven signals that function takes.

## Absent is not zero

A value that could not be read is omitted from the published payload. It is
never published as a zero.

That distinction is load-bearing downstream. A read rate of `0.0` means every
expected tag was missed. A read rate of `None` means nothing passed the portal,
so the ratio has no denominator at all. Written as the same number, a p-chart
cannot tell a broken portal from a quiet hour, and the second will eventually
be investigated as the first.

## The temperature sensor refuses rather than clamps

The raw reading is published beside anything derived from it, the unit lives in
the parameter name (`motor_temp_c` cannot be misread as Fahrenheit), and a
reading outside the physical plausibility band is refused instead of clamped.

Refused means something specific here. The raw value is still published
unmodified, because a thermocouple reading -270 C after a junction failure _is_
the signature a detector has to catch, and clamping it produces a number
indistinguishable from a warm motor. What is refused is its use: the reading is
marked bad, produces no derived value, and never enters the EWMA state. A
detector reading the raw stream sees the excursion; a KPI reading the derived
stream is not quietly poisoned by it.

## The motor vibration channel keeps an answer key

`vibration` plays a conveyor motor's vibration RMS in windows. The reading
follows the twin state: one level while the motor runs, a lower one while it
idles. `BearingFault` adds the F-MECH-BEARING ramp, and `ground_truth` returns
the time the clean level reaches the alarm limit. A predictive maintenance
method is scored against that time and is never handed it. The levels and the
noise are modeling assumptions this repository defines.

## The sensor catalog is checked at load

A sensor type is one YAML entry in `catalog/sensors/{category}.yaml`. The
entry names the channels the type publishes, the signal model of each channel,
the ways the type fails, and the capabilities it unlocks.
`catalog/capabilities.yaml` lists every capability an entry may name, with the
code that realizes it and the test that proves it. A type whose reading no
code consumes has no capability to name, and an entry with none does not load.

```python
from twinflow.sensors import load_sensor_catalog

catalog = load_sensor_catalog("catalog/sensors")
entry = catalog.entry("vibration_velocity_iso")
entry.channels[0].noise.get("sigma")  # 0.15
entry.attaches_to.matches("receiving.inbound-line-01.conveyor-02.motor")  # True
```

`load_sensor_catalog` raises `twinflow.config.ConfigError` when a file breaks
its schema or a rule. The error carries every finding in every file, each with
the line and column of the YAML it is about:

```text
error[TF-C504]: vibration_velocity_iso unlocks 'bearing_time_to_treshold', which the registry does not list
  --> catalog/sensors/industrial_equipment.yaml:20:7
    |
 20 |     - bearing_time_to_treshold
    |       ^ did you mean 'bearing_time_to_threshold'?
    |

error[TF-C509]: vibration_velocity_iso.velocity_rms has warn_limit 5 at or above alarm_limit 4.5
  --> catalog/sensors/industrial_equipment.yaml:50:40
    |
 50 |       degradation: { kind: fault_only, alarm_limit: 4.5, warn_limit: 5.0 }
    |                                        ^ order the limits as warn_limit < alarm_limit < trip_limit
    |
```

The load has two stages. The shape of each file is held against its published
schema, `schemas/config/sensor_catalog/v1.json` or
`schemas/config/sensor_capabilities/v1.json`, where an unknown key is an error.
The rules below span two keys, two entries, or two files, so a schema cannot
state them.

| Code      | Rule                                                                    |
| --------- | ----------------------------------------------------------------------- |
| `TF-C501` | An entry lives in the file of its own category                          |
| `TF-C502` | `type_id` is unique across every category file                          |
| `TF-C503` | A channel id, a mode id, and a capability id are unique in scope        |
| `TF-C504` | Every `capability_unlocks` id resolves in the registry                  |
| `TF-C505` | Every capability names `realised_by` or `proven_by`                     |
| `TF-C506` | A drift of `kind: none` carries a `why`                                 |
| `TF-C507` | An `msa` block declares both sigmas, or carries an `msa_note`           |
| `TF-C508` | `(attaches_to, uns_parameter)` is unique across the catalog             |
| `TF-C509` | `warn_limit < alarm_limit < trip_limit`, all inside `range`             |
| `TF-C510` | An entry with a numeric limit carries a `limit_source`                  |
| `TF-C511` | An entry has a failure mode or a device fault                           |
| `TF-C512` | A failure mode targets a channel of its own entry                       |
| `TF-C513` | A `catalog_id` is an id of the fault catalog                            |
| `TF-C514` | `status: planned` loads only with `allow_status_planned`                |
| `TF-C515` | `phase` is one of the phases the caller passes                          |
| `TF-C516` | A periodic publish policy has an interval, and an event policy has none |

The catalog ships three entries, because they are the three types whose
signal a module here produces and whose reading other code consumes.

`vibration_velocity_iso` states the defaults of `VibrationChannelConfig`, and
`tests/test_sensor_catalog.py` fails when the two differ. `MotorVibration`
does not read the catalog. It keeps its own defaults, and the same test holds
the entry, sampled by the model of its kind, equal to `MotorVibration` in
every window.

`rtd_pt100` states the lag, the noise, and the drift of the "Thermocouple /
RTD" row of `docs/design/variability-and-faults.md` B.11. The test reads that
row from the document and fails when the entry differs. It then samples the
entry for 30 days and hands every sample to `TemperatureSensor`, which accepts
each one. `TemperatureSensor` does not read the catalog either. It takes the
reading its caller hands it.

`rotary_encoder_incremental` states the 1024 pulses a turn of row 8 of
`docs/design/sensor-catalog.md` B.1 in its two channels, a register of pulses
and a shaft speed. `tests/test_encoder_entry.py` reads that row and holds the
entry to it, and takes the shaft speed back out of the register with
`CounterRateMeter`, which a section below describes.

The same test imports the code each capability names and finds the test each
one cites.

What the load does not check:

- A unit is checked for presence. It is not checked against the UCUM code
  list, which is not in the tree.
- A signal-model kind is one of the twelve the design names. The load carries
  its parameters unread. The model of the kind checks them when a channel is
  bound.
- The `kind` of a failure mode is a name. The load carries it and the mode's
  parameters unread. A `FaultInjector` resolves the kind and checks the
  parameters when it is built.
- `attaches_to` is checked against the selector grammar. It is not resolved
  against a facility profile.
- `TF-C508` compares the selector text. Two different selectors that select
  the same resource are not found.

## A catalog channel is sampled by the model of its kind

`bind_channel` looks up the signal-model kind a channel names, hands the
channel to the model registered for that kind, and returns a `BoundChannel`.
Nothing in that chain knows the sensor type, so a new type that reuses a kind
is a catalog entry and no code.

```python
from twinflow.rng import generator_for
from twinflow.sensors import SampleContext, bind_channel, load_sensor_catalog, noise_stream

entry = load_sensor_catalog("catalog/sensors").entry("vibration_velocity_iso")
channel = bind_channel(entry, "velocity_rms")
rng = generator_for(noise_stream(channel.channel, "conv-02-motor"), base_seed=7)

channel.sample(SampleContext(at_s=0.0, state="idle"), rng)
# ChannelSample(at_s=0.0, level=0.2, clean_value=0.35295929456464536, unit='mm/s')
channel.sample(SampleContext(at_s=900.0, state="running"), rng)
# ChannelSample(at_s=900.0, level=2.0, clean_value=2.1408473329458744, unit='mm/s')
```

A model returns the noise-free `level` at one instant, from the time and from
what the twin reports in the `SampleContext`. The bound channel adds the unit
offset of its device, the drift, and the noise, and returns each term beside
their sum. `level`, `unit_offset`, and `drift` are ground truth and a detector
does not read them. `clean_value` is the reading before any fault is applied.

Four of the twelve kinds have a model:

| Kind              | Level                                                 | Baseline                                                       | Parameters                           |
| ----------------- | ----------------------------------------------------- | -------------------------------------------------------------- | ------------------------------------ |
| `steady_state`    | The baseline, with no dynamics                        | `{kind: constant, value}`                                      | none                                 |
| `duty_cycled`     | The level of the twin state, approached with settling | `{kind: by_state, <state>: level}`                             | `settling_s`, default 0              |
| `first_order_lag` | `dx/dt = (x_env - x) / tau + k * load`                | `{kind: constant, value}` or `{kind: environment}`             | `tau_s`, `gain_per_load` default 0   |
| `counter`         | A register that accumulates a rate and wraps          | `{kind: constant, value}` or `{kind: by_state, <state>: rate}` | `rollover`, `start`, `rate_per_load` |

A `counter` channel is a register, such as the pulse count of an encoder or
the energy register of a meter. Its baseline is a rate, in units of the
channel a second, and `rate_per_load` adds a rate for each unit of load. The
level is the whole counts accumulated since the first sample, each the size
of the channel's `resolution`, starting at `start` and wrapping to zero at
`rollover`. A channel with no `rollover` does not wrap.

```yaml
resolution: 1
signal_model:
  kind: counter
  params: { rollover: 1000 }
  baseline: { kind: by_state, running: 300.0, idle: 0.0 }
  noise: { kind: none }
drift: { kind: none, why: "a register does not drift" }
```

Sampled once a second while its motor runs, that channel reads 0, 300, 600,
900, 200. The rate of the later sample holds over the gap that ends at it,
as it does for the two kinds with dynamics. A register never goes down
except where it wraps, so a counter channel that declares noise, a drift, or
a `unit_offset_sigma` is refused at bind, and so is one with no
`resolution`, a negative rate, or a `rollover` that is not a whole number of
counts. The design gives the kind as a "monotone non-decreasing accumulator
with rollover" (`docs/design/iot-fleet.md` 3.2) and no more, so the rate,
the hold, and the size of a count are assumptions of this package. The count
is kept in a float, which holds every whole number up to 2^53, so a
`rollover` above 2^53 counts is refused, and a register with no rollover is
refused once it passes that many.

The noise block and the drift block are read by the bound channel, so they
serve every kind:

| Block | Form                                          | What it adds                                                                 |
| ----- | --------------------------------------------- | ---------------------------------------------------------------------------- |
| noise | `{kind: gaussian, sigma}`                     | One independent normal draw per sample                                       |
| noise | `{kind: ar1, phi, sigma}`                     | `n[k] = phi * n[k-1] + e[k]`, with `e` normal of standard deviation `sigma`  |
| noise | `{kind: none}`                                | Nothing, and no draw                                                         |
| drift | `{kind: wiener, per_day, sigma_per_sqrt_day}` | A slope of `per_day` with a random walk on it, both zero at the first sample |
| drift | `{kind: none, why}`                           | Nothing, and no draw                                                         |

The two families are `ar1` and `wiener` of
`docs/design/variability-and-faults.md` B.1. The first AR(1) value is drawn
from the stationary distribution, of variance `sigma^2 / (1 - phi^2)`, so a
series has no warm-up. The increment of the walk over a gap is normal with
variance `sigma_per_sqrt_day^2` times the gap in days, so the spread of the
drift at an instant does not depend on the sample period. The sign of the
slope is drawn per device: it is the sign of the first draw of the drift
stream.

A channel that drifts draws from two streams, and `sample` takes a generator
for each:

```python
from twinflow.sensors import drift_stream

entry = load_sensor_catalog("catalog/sensors").entry("rtd_pt100")
channel = bind_channel(entry, "temperature")
noise = generator_for(noise_stream(channel.channel, "conv-02-motor"), base_seed=7)
drift = generator_for(drift_stream(channel.channel, "conv-02-motor"), base_seed=7)

channel.sample(SampleContext(at_s=0.0, environment=18.0), noise, drift)
# ChannelSample(at_s=0.0, level=18.0, clean_value=18.084018649475798, unit='Cel', drift=0.0)
channel.sample(SampleContext(at_s=30 * 86400.0, environment=18.0), noise, drift)
# ChannelSample(at_s=2592000.0, level=18.0, clean_value=17.372470758062374, unit='Cel', drift=-0.5684905878662394)
```

`sample` refuses a channel that drifts when no drift generator is given. A
channel with no drift takes no drift draw.

A channel may declare `unit_offset_sigma` in its `signal_model` block: the
standard deviation of the offset one device carries for its whole life. The
offset is drawn once per device, before any sample, and `bind_channel` takes
it:

```python
from twinflow.sensors import provision_unit_offsets, unit_offset_stream

rng = generator_for(unit_offset_stream("probe-007"), base_seed=7)
offsets = provision_unit_offsets(entry, rng)
channel = bind_channel(entry, "temperature", unit_offset=offsets["temperature"])
```

`provision_unit_offsets` takes one draw per channel in the order the entry
declares them, whether or not a channel declares a sigma, so giving one
channel a sigma leaves the offset of every other channel where it was.
`bind_channel` refuses a channel that declares a sigma when no offset is
given, and an offset for a channel that declares none.
`tests/test_sensor_gauge_bias.py` samples 400 devices this way and hands the
readings to `twinflow.lss.bias_study`, whose interval holds the offset each
device was provisioned with.

`BoundChannel.quantize(value)` rounds a value to the nearest multiple of the
channel's `resolution`, and to the even multiple on a tie. The arithmetic is
decimal, so 0.3 on a grid of 0.1 is 0.3. `sample` does not round. The design
rounds after the fault transforms, which act on the sample, so the caller
rounds what it publishes. Nothing is clipped to `range`.

`duty_cycled` and `first_order_lag` step exactly. Between two samples the
state, the load, and the environment are taken as constant at the values of
the later sample, and the level moves by the closed-form solution over the
gap. Two steps of half a gap land where one step of the whole gap does, so
the series does not depend on the sample period.

A model refuses a parameter it does not read, by name, when the channel is
bound. A misspelled `settling_s` cannot leave a channel on the default.

The parameter names are this package's. The design says a kind's parameters
are validated by its model and does not list them.

Not built: the other eight kinds, the other noise and drift families of B.1,
and the entry-point group for a model outside this repository.
No shipped entry declares a `unit_offset_sigma` or a
`resolution`, because the design fixes no value for either. `bind_channel` refuses
a channel that declares a noise or a drift of another kind, or a degradation
rate, so no channel is sampled without a term its entry declares. A model
registers through `register_signal_model`.

## A fault changes what a channel reports

A catalog entry declares failure modes, and each names a `kind`. A
`FaultInjector` looks the kind up in a registry, the way `bind_channel` looks
up a signal-model kind, and applies the instances of a schedule to the
samples of one channel:

```python
from twinflow.sensors import FaultInjector, FaultInstance

samples = channel.series(
    [SampleContext(at_s=hour * 3600.0, environment=18.0) for hour in range(3)], noise, drift
)
fault = FaultInstance(
    "F-DEV-STUCK.0001",
    "held_at_rail",
    onset_s=3600.0,
    clear_s=7200.0,
    params=(("stuck_value", 850.0),),
)

FaultInjector(entry, "temperature", [fault]).series(samples)[1]
# ObservedSample(at_s=3600.0, observed_value=850.0, unit='Cel', clean_value=17.941302299052982,
#                fault_tags=('stuck_at:held_at_rail',), fault_instance_ids=('F-DEV-STUCK.0001',))
```

`observed_value` is what the device reports. `clean_value`, `fault_tags`, and
`fault_instance_ids` are the answer key: they go to a ground-truth store and
do not travel with the reading. A fault is active from its `onset_s` and is
no longer active at its `clear_s`.

Five kinds have a transform. The parameters carry the names
`docs/design/variability-and-faults.md` C.4 gives the fault class:

| Kind          | Fault class     | Parameters                                         | What the device reports                                             |
| ------------- | --------------- | -------------------------------------------------- | ------------------------------------------------------------------- |
| `drift`       | `F-DEV-DRIFT`   | `drift_rate_per_day`, `sigma_per_sqrt_day`, `sign` | The value plus a slope from the onset, a random walk, or both       |
| `stuck_at`    | `F-DEV-STUCK`   | `mode`, `stuck_value`                              | One held value: the last one, a fixed one, a rail, or not-a-number  |
| `calibration` | `F-DEV-CALIB`   | `gain_error`, `offset_error`                       | The value times `1 + gain_error`, plus `offset_error`               |
| `noise_up`    | `F-DEV-NOISEUP` | `sigma_multiplier`, `duty_cycle`, `burst_len_mean` | The value with the noise term of the sample scaled                  |
| `dropout`     | `F-DEV-DROP`    | `probability`, `burst_len_mean`                    | Nothing, always or with the probability: `observed_value` is `None` |

The parameters of an instance are the `params` the mode declares with the
instance's own laid over them. A parameter a transform does not read is
refused by name when the injector is built, and so is a mode whose kind has
no transform.

A dropout and a noise rise can be intermittent. `probability` and
`duty_cycle` are the share of active samples the fault acts on, and both
default to 1. Below 1, each sample is decided alone unless the mode gives a
`burst_len_mean`. With one, the samples acted on come in runs of that mean
length, and the share over a long run stays the same. A loose connector
drops readings in runs, and a gap detector that passes on scattered single
drops can still miss or over-count runs, so the two are different tests of
it.

```yaml
- mode_id: read_dropout
  catalog_id: F-DEV-DROP
  kind: dropout
  target_channel: value
  params: { probability: 0.2, burst_len_mean: 4 }
```

| `params` of a dropout over 40,000 samples | Samples dropped | Runs  | Mean run | Longest run |
| ----------------------------------------- | --------------- | ----- | -------- | ----------- |
| `probability: 0.2, burst_len_mean: 4`     | 8,131 (20.3%)   | 1,982 | 4.10     | 28          |
| `probability: 0.2`                        | 7,972 (19.9%)   | 6,378 | 1.25     | 7           |

Both rows are one seed each, measured by `tests/test_faults.py`. A run of
mean `m` at a share `f` starts with probability `f / (m * (1 - f))` and
continues with probability `1 - 1 / m`. A share above `m / (m + 1)` is
refused, because no start probability reaches it. The answer key tags every
sample the instance is active on, including the ones a draw left alone.

A transform takes no draw from the noise stream or the drift stream of the
channel, so the clean series is the same with a fault and without one. That
is what lets a test compare a faulted arm with a healthy arm reading for
reading. A random walk and an intermittent dropout or noise rise draw from the
stream of their instance, `fault_stream(catalog_id, instance_id)`, and the
injector refuses to build without that generator. The stream of instance
`F-DEV-DRIFT.0003` is `fault.F-DEV-DRIFT.0003.progression`.

When several faults are active on one sample, their transforms run in the
order the entry declares the modes, each on the value the one before it
returned. A dropped sample stays dropped, and every active transform still
takes its draw.

`tests/test_sensor_fault_detection.py` holds the three modes `rtd_pt100`
declares against a detector each, on devices sampled from the shipped entry:

- On one device, a reading held at 850 C for a day is refused by
  `TemperatureSensor` in each of its 24 hours, and the smoothed value
  afterwards is the one a sensor that never saw those hours holds.
- On each of 20 devices, a drift of 0.5 C a day that starts after a ten-day
  baseline begins a run of nine readings above the center line of an
  individuals chart within 36 hours. In the last five of the ten days that
  follow, every reading is above the upper control limit.
- On one device, a gain error of 2% is the slope of
  `twinflow.lss.linearity_study` over five reference temperatures, within
  three standard errors.

The healthy arm of the drift test signals too. On 13 of the 20 devices a
healthy probe puts a point beyond a control limit in the same ten days, by
chance and by the drift the entry declares for a healthy probe. A single
point beyond a limit does not separate a faulted probe from a healthy one on
this channel. Where the readings stay does: no healthy device has more than 3
of its last 120 readings above the upper limit.

`FaultInjector.detectable_from(instance_id)` is the earliest instant the
effect of one instance is beyond three noise standard deviations of the
channel, which is the `detectable_from` of the fault catalog's ground-truth
record. A slope gets there at `3 * sigma / drift_rate_per_day` days after its
onset. A held value and a calibration loss are measured against the `level`
the caller passes, and are detectable at the onset or never. A held last
value and a noise rise never move the level that far, and the answer is
`None`.

A register that holds its last count is different. It has no noise, and it
shows once the count under it moves, which waits for the shaft to turn. Give
`contexts`, the context of each sample of the channel, and the instant is the
first sample whose true count is not the one held:

```python
truth = schedule.ground_truth(catalog, contexts={("enc-01", "pulse_count"): contexts})
```

`tests/test_sensor_fault_scoring.py`, at the root of the repository, stops
the register of the shipped encoder twice. Stopped in the idle hours, it is
detectable two hours later, when the shaft turns. Stopped while the shaft
turns, it is detectable at the onset. The stalled-register check finds each
at that instant, and the accountant scores both as found.

The instant is where the effect alone clears the noise on one reading, and a
chart rule that reads a run of readings signals sooner. In the drift test
above the instant is 50.4 hours after the onset. The run of nine above the
center line is complete a median 25 hours after the onset, and the first
point above the upper limit comes at a median 29 hours.
`twinflow.fleet.MttdAccountant` reads a detection before the instant as
leakage: at its default setting it raises on these alarms, and with leakage
recorded it counts the run rule as having detected none of the 20 faults.
The test holds those figures. Which side moves is open question 9.22 of
`docs/design/iot-fleet.md`.

A detector that sees a fault may not know which mode it is.
`sensor_mode_compatibility(catalog)` gives the rule this package scores by: a
guess stands for every mode of its fault class in the catalog. A guess that
is no mode takes the class its caller gives:

```python
from twinflow.sensors import sensor_mode_compatibility

rule = sensor_mode_compatibility(catalog, {"held_value": "F-DEV-STUCK"})
# rule["held_value"] == ("held_at_rail", "register_stalled")
```

The rule is a modeling assumption of this package, the one
`node_mode_compatibility` makes for the faults of an edge node. No sensor type
of the shipped catalog declares two modes of one class, so on one device the
rule changes the score only of a guess that is no mode.
`tests/test_sensor_fault_scoring.py`, at the root of the repository, scores
two faulted probes by a check on the plausibility band that guesses
`held_value`. With no rule both alarms are false positives. With the rule the
held probe is found, and the probe with an offset is still a miss, because an
offset is of another class.

Not built: the faults of a device or a network, which act on a session and
not on a sample. A fault that changes the
twin, such as the bearing wear of the
vibration entry, is not a transform: `MotorVibration` applies it. A transform
registers through `register_fault_mode`.

## A device publishes a sample when it says something

A device samples a channel on a cadence and does not publish every sample. The
deadband is the last step of the chain, after the faults and the rounding: a
sample goes out when the value moved past a band, or when the channel has been
silent for as long as its heartbeat allows. A sample held back is counted.

```python
from twinflow.sensors import DeadbandFilter, DeadbandPolicy

policy = DeadbandPolicy.from_mapping(
    {"kind": "absolute", "value": 1.0, "max_publish_interval_s": 180}
)
deadband = DeadbandFilter(policy)
samples = [(0.0, 20.0), (60.0, 20.4), (120.0, 20.8), (180.0, 21.2),
           (240.0, 21.3), (300.0, 21.3), (360.0, 21.3)]
for at_s, value in samples:
    decision = deadband.offer(at_s, value)
    decision.at_s, decision.value, decision.published, decision.reason
# (0.0, 20.0, True, 'first')
# (60.0, 20.4, False, 'inside_band')
# (120.0, 20.8, False, 'inside_band')
# (180.0, 21.2, True, 'change')
# (240.0, 21.3, False, 'inside_band')
# (300.0, 21.3, False, 'inside_band')
# (360.0, 21.3, True, 'interval')
deadband.counters
# BufferCounters(generated=7, published=3, dropped=0, buffered=0, deadbanded=4)
deadband.counters.balanced, deadband.counters.suppression_rate
# (True, 0.5714285714285714)
```

The value at 180 s is 1.2 from the last one published, though it is 0.4 from
the sample before it. The comparison is with the last value published. Against
the last sample, a channel creeping by less than the band is never published
and its drift never leaves the device.

| Kind       | `value` is                                        | Published when                         |
| ---------- | ------------------------------------------------- | -------------------------------------- |
| `none`     | not read                                          | always                                 |
| `absolute` | a width in the unit of the channel                | the value is more than the width away  |
| `percent`  | a percentage of the span of the channel's `range` | the value is more than that share away |

`BufferCounters` carries the five terms of the design's INV-SF-1:
`generated == published + dropped + buffered + deadbanded`. The filter moves
three of them. `dropped` and `buffered` belong to store-and-forward, which is
not built, and stay at zero. A decision carries the value of a suppressed
sample, so the caller can still write it to the ground-truth stream.

The suppression rate is measured and not read off the configuration. On one
healthy `rtd_pt100` in still air at 18 C, sampled hourly for 90 days with one
seed, with a heartbeat of six hours:

| Band, in multiples of the 0.35 C noise | Samples | Published | Suppressed |
| -------------------------------------- | ------- | --------- | ---------- |
| 1                                      | 2,160   | 1,057     | 51.1%      |
| 2                                      | 2,160   | 543       | 74.9%      |
| 3                                      | 2,160   | 402       | 81.4%      |

`tests/test_deadband.py` holds those counts. The design's default heartbeat is
60 s. Both shipped channels sample less often than that, so at the default a
sample is due every time and nothing is suppressed, which the same file
asserts.

Four rules are this package's and not the design's. A move of exactly the band
is suppressed. A percent band is a percentage of the span of the channel's
`range`, and `deadband_for` refuses one on a channel that declares no range,
which is both shipped channels. A change between a number and not-a-number is
always published. A sample the device did not report is not offered.

Not built: store-and-forward, the aggregation of tier 1, the configuration
block that names a default policy, and the event that publishes the counters.

## The faults of a run are fixed before the clock starts

A fault schedule is every fault instance of a run: which device, which
failure mode of its catalog entry, when the effect starts and ends, and with
what parameters. Nothing samples a fault arrival while the run is under way,
so scheduling a fault cannot move a draw of the twin
(`docs/design/variability-and-faults.md` C.2). A schedule comes from a file
or from a seed, and both end in the same artifact.

An explicit schedule is a YAML file that lists the instances:

```yaml
format: 1
faults:
  - instance_id: F-DEV-DRIFT.0001
    device_id: conv-00-motor
    type_id: rtd_pt100
    mode_id: excess_drift
    onset_s: 864000
    params: { drift_rate_per_day: 0.5 }
  - instance_id: F-DEV-STUCK.0001
    device_id: conv-01-motor
    type_id: rtd_pt100
    mode_id: held_at_rail
    onset_s: 432000
    clear_s: 518400
    params: { stuck_value: 850.0 }
```

```python
from twinflow.sensors import load_fault_schedule

schedule = load_fault_schedule("drift.yaml", catalog)
schedule.for_device("conv-00-motor")
# (FaultInstance(instance_id='F-DEV-DRIFT.0001', mode_id='excess_drift', onset_s=864000.0,
#                clear_s=None, params=(('drift_rate_per_day', 0.5),)),)
```

`for_device` returns the instances a `FaultInjector` of any channel of that
device takes. The load holds the file against its published schema,
`schemas/config/sensor_fault_schedule/v1.json`, and then against the catalog.
It reports every finding at once, each with its line:

| Code      | What the load refuses                                                          |
| --------- | ------------------------------------------------------------------------------ |
| `TF-C520` | Two faults with one `instance_id`                                              |
| `TF-C521` | A `type_id` that is not an entry of the catalog                                |
| `TF-C522` | A `mode_id` the entry does not declare                                         |
| `TF-C523` | An `instance_id` that is not the `catalog_id` of its mode, a dot, and a serial |
| `TF-C524` | A `clear_s` at or before `onset_s`, or a time that is not finite               |
| `TF-C525` | A kind with no transform, or a parameter the transform does not read           |
| `TF-C526` | An onset inside the baseline window, unless the file opts in                   |
| `TF-C527` | A device the caller's fleet does not hold, or holds as another type            |

A control chart is fitted on a baseline window, and a fault inside that
window widens the limits it is meant to cross. Pass the end of the window as
`baseline_until_s` and the load refuses an earlier onset:

```text
error[TF-C526]: F-DEV-STUCK.0001 starts at 432000 s, inside the baseline window that ends at 864000 s
  --> drift.yaml:13:5
    |
 13 |     onset_s: 432000
    |     ^ move the onset past the window, or set faults_in_baseline: true
    |
   = a chart fitted on a window that holds a fault has limits the fault widened
```

A scenario that studies a contaminated baseline sets
`faults_in_baseline: true` at the top of the file.

A sampled schedule draws each onset from the `hazard` a failure mode
declares, with the generator of the one stream `schedule.faults`:

```python
from twinflow.rng import generator_for
from twinflow.sensors import FAULT_SCHEDULE_STREAM, materialize_fault_schedule

rng = generator_for(FAULT_SCHEDULE_STREAM, base_seed=seed)
schedule = materialize_fault_schedule(
    catalog, {"conv-00-motor": "rtd_pt100"}, rng, start_s=864000.0, horizon_s=31536000.0
)
```

A hazard is the distribution of the time from `start_s` to the onset:
`{ kind: exponential, mtbf_hours }` or `{ kind: weibull, shape, scale_hours }`.
Sampling takes one draw for each device and each mode with a hazard, whether
or not the onset falls before the horizon, so a longer horizon keeps every
fault of a shorter one under the same id. A sampled fault does not clear and
carries the parameters its mode declares. A mode with no hazard is never
sampled. No shipped entry declares a hazard, because no source for a failure
rate is in the tree, so the shipped catalog samples an empty schedule.

`schedule.to_json()` is the artifact: one line of JSON with sorted keys, in
the shape of the explicit file. `schedule.digest()` is its SHA-256.
`load_fault_schedule` reads the artifact back to an equal schedule with an
equal digest, which is how a replay carries a schedule forward unchanged.
The order a file lists its faults in does not reach the artifact.

`schedule.ground_truth(catalog)` is the answer key of the schedule: one
`FaultGroundTruth` for each fault, with the fields
`docs/design/iot-fleet.md` 4.6 gives `iot.fault.injected.v1`, the end of the
fault, and whether it was listed or sampled.

```python
truth = schedule.ground_truth(catalog, levels={("conv-01-motor", "temperature"): 18.0})
truth[1].as_record()
# {'fault_id': 'F-DEV-DRIFT', 'instance_id': 'F-DEV-DRIFT.0001', 'device_id': 'conv-00-motor',
#  'channel_id': 'temperature', 'mode_id': 'excess_drift', 'catalog_id': 'F-DEV-DRIFT',
#  'params': {'drift_rate_per_day': 0.5}, 'inject_sim_ts': 864000.0,
#  'detectable_from_sim_ts': 1045440.0, 'clear_sim_ts': None, 'schedule_source': 'explicit'}
```

`detectable_from_sim_ts` is the instant `detectable_instant` computes, the one
`FaultInjector.detectable_from` returns, and is `None` for a fault whose
effect never clears the noise. A held value and a calibration loss are
measured against the level of their channel, so the schedule above, which
holds a rail value on `conv-01-motor`, is given the level of that channel
and refuses to answer without it. The record is the answer
key: it belongs beside a run, and never in a reading, a topic, or a table a
detector reads. `tests/test_sensor_fault_detection.py` builds the
`twinflow.fleet.InjectedFault` of each of 20 scheduled drifts from it.

`write_fault_run_files`, below, writes the artifact and the answer key into
a run directory.

Not built: nothing hashes the artifact into a run manifest, no
`iot.fault.injected.v1` event is published, and a sampled fault has no
repair time.

### The faults of an edge node are in the same file

A fault that acts on an edge node as a whole is listed under `node_faults`,
with the edge node where a sensor fault has a device and a type:

```yaml
format: 1
faults: []
node_faults:
  - instance_id: F-NET-LATENCY.0001
    edge_node_id: line-01
    mode_id: uplink_latency_inflation
    onset_s: 21600
    clear_s: 32400
    params: { median_multiplier: 4.0, sigma_log_delta: 0.3 }
  - instance_id: F-DEV-CLOCKDRIFT.0001
    edge_node_id: line-01
    mode_id: clock_step
    onset_s: 43200
    clear_s: 46800
    params: { jump_s: 45 }
  - instance_id: F-DEV-DROP.0001
    edge_node_id: line-02
    mode_id: link_flap
    onset_s: 57600
    clear_s: 64800
    params: { mean_up_s: 1800, mean_down_s: 600 }
```

`NODE_FAULT_MODES` lists the nine modes that are built:

| Mode                       | Fault class      | Acts on    | Taken by           |
| -------------------------- | ---------------- | ---------- | ------------------ |
| `out_of_order_delivery`    | F-NET-REORDER    | order      | `ReorderPath`      |
| `uplink_latency_inflation` | F-NET-LATENCY    | latency    | `LatencyPath`      |
| `link_flap`                | F-DEV-DROP       | connection | `down_windows`     |
| `watchdog_reset`           | F-DEV-CRASHLOOP  | connection | `down_windows`     |
| `panic_loop`               | F-DEV-CRASHLOOP  | connection | `down_windows`     |
| `heap_leak`                | F-DEV-CRASHLOOP  | connection | `down_windows`     |
| `clock_drift_ppm`          | F-DEV-CLOCKDRIFT | clock      | `clock_trajectory` |
| `clock_step`               | F-DEV-CLOCKDRIFT | clock      | `clock_trajectory` |
| `sntp_unreachable`         | F-DEV-CLOCKDRIFT | clock      | `clock_trajectory` |

A detector guesses one mode, and a fault class can have three.
`node_mode_compatibility()` gives the rule this package scores by: a guess
stands for every mode of its fault class. Its result is the
`compatible_modes` the `MttdAccountant` of `twinflow.fleet` takes. A guess
that is not one of the nine modes, such as the `crash_loop` of the fleet's
crash loop rule, takes the class its caller gives:

```python
from twinflow.sensors import CRASHLOOP_FAULT_ID, node_mode_compatibility

rule = node_mode_compatibility({"crash_loop": CRASHLOOP_FAULT_ID})
# rule["crash_loop"] == ("heap_leak", "panic_loop", "watchdog_reset")
# rule["clock_drift_ppm"] == ("clock_step", "sntp_unreachable")
```

The rule is a modeling assumption of this package: section 5.13 of the
fleet design names "a mode compatibility rule" and gives none.
`tests/test_fault_event_schemas.py`, at the root of the repository, scores
one day both ways. With no rule, three of its nine detections are true
positives. With the rule four are, two faults are missed, and each of the
other five detections is a second alarm on a fault already found.

`schedule.for_node` returns the instances of one edge node, and of one
fault class when the caller names it, which is what the module of the class
takes:

```python
from twinflow.sensors import CLOCKDRIFT_FAULT_ID, LATENCY_FAULT_ID, LatencyPath, clock_trajectory

schedule = load_fault_schedule("two_nodes.yaml", catalog, edge_nodes=["line-01", "line-02"])
path = LatencyPath("line-01", streams, faults=schedule.for_node("line-01", LATENCY_FAULT_ID))
clock = clock_trajectory(until_s=86400.0, faults=schedule.for_node("line-01", CLOCKDRIFT_FAULT_ID))
```

The load holds a node fault to TF-C520, TF-C523, TF-C524, and TF-C526 of
the table above, and to four rules of its own:

| Code      | What the load refuses                                                     |
| --------- | ------------------------------------------------------------------------- |
| `TF-C528` | A `mode_id` that is not a node fault mode that is built                   |
| `TF-C529` | An instance or a parameter the module of the mode refuses                 |
| `TF-C530` | An edge node the caller's fleet does not hold                             |
| `TF-C531` | Two instances on one part of one edge node that are active at one instant |

TF-C529 runs the check the module of the mode makes before it runs an
instance, so a schedule that loads is one each module takes. One fault at a
time acts on a part of a node, and a second may start at the instant the
first clears. The two connection classes share a part, because a node
driven through its down windows refuses two windows that overlap.

`packages/twinflow-sensors/tests/test_scheduled_node_run.py` runs a day of
the file above at seed 11, with six vibration sensors below each node and a
resync every hour. The run from the file is the run from the same instances
written in code, message for message. What the listener of each node finds:

| Node      | Monitor               | Clean day    | Day of the file                                                     |
| --------- | --------------------- | ------------ | ------------------------------------------------------------------- |
| `line-01` | Latency monitor       | no alarm     | one alarm, at the first message of the slow uplink                  |
| `line-01` | Timestamp-delta chart | one alarm    | that alarm, one at the clock step, and eight during the slow uplink |
| `line-02` | Latency monitor       | one alarm    | that alarm                                                          |
| `line-02` | Timestamp-delta chart | three alarms | those three alarms                                                  |

Two findings are in that table. A slow uplink moves the timestamp-delta
chart of a node whose clock is right: the delta of an arrival is the
latency of the path less the offset of the clock, and the chart alarms
eight times in the three hours the uplink is slow. And the limits of the
chart and the objective of the latency monitor are those fitted on a clean
day of `line-01`. They do not hold a clean day of `line-02`, whose clock
and uplink are its own.

On `line-02` the listener hears the will of the node at 57,600 s and its
births at 58,405.053 s. The six readings of the one step inside that window
are sampled and numbered, and are not sent. Every other message of the day
arrives when it does on the clean day, so the alarms of the two days are
the same.

The artifact carries `node_faults` when the schedule holds one and not
otherwise. A node fault is never sampled, since no catalog entry declares a
hazard for one. `schedule_labels` names the node faults of a schedule as it
names its sensor faults, and `catalog_fleet` refuses a node fault on an
edge node no placement is on.

`schedule.node_ground_truth` is the answer key of the node faults. The
instant a sensor fault is detectable from is computed from its parameters.
The instant a node fault shows at depends on the messages of the run, so
the call takes it for each instance, after the run. A fleet built by
`scheduled_fleet`, below, keeps those instants as it runs:

```python
truth = schedule.node_ground_truth(
    {
        "F-NET-LATENCY.0001": 21600.031,
        "F-DEV-CLOCKDRIFT.0001": 43200.017,
        "F-DEV-DROP.0001": 57600.0,
    }
)
truth[0].as_record()
# {'fault_id': 'F-NET-LATENCY', 'instance_id': 'F-NET-LATENCY.0001', 'device_id': 'line-01',
#  'channel_id': None, 'mode_id': 'uplink_latency_inflation', 'catalog_id': 'F-NET-LATENCY',
#  'params': {'median_multiplier': 4.0, 'sigma_log_delta': 0.3}, 'inject_sim_ts': 21600.0,
#  'detectable_from_sim_ts': 21600.031, 'clear_sim_ts': 32400.0, 'schedule_source': 'explicit'}
```

A record carries the edge node as its `device_id` and no `channel_id`. The
three instants above are the ones the day of the file shows: the arrival of
the first message the slow uplink acted on, the arrival of the first
message the clock stamped differently, and the first loss of the link. An
instance with no entry is refused, and `None` is the entry of a fault the
run does not show. `write_fault_run_files` takes the same mapping as
`node_detectable_from` and writes the records of the sensor faults and the
node faults in one order, by onset and then by instance id.

Not built for node faults: the whole-device modes of
`docs/design/iot-fleet.md` 5.12 that have no code. A reorder path that
releases a held message on its own after a time. A fleet from a schedule
whose nodes wait for a primary host application.

### One call builds the fleet of a schedule

`scheduled_fleet` builds the parts of every edge node from the node faults
of a schedule, and puts them in the order a message meets them:

| Part               | Built from                             | What it does to a message                 |
| ------------------ | -------------------------------------- | ----------------------------------------- |
| `DeviceClock`      | the skew of the node, F-DEV-CLOCKDRIFT | stamps it with the time the node believes |
| `DroppingEdgeNode` | F-DEV-DROP, F-DEV-CRASHLOOP            | sends it only while the node is connected |
| `ReorderPath`      | F-NET-REORDER                          | may hold it behind later messages         |
| `LatencyPath`      | F-NET-LATENCY                          | delivers it after a latency               |

The devices take their sensor faults from the same schedule, as
`catalog_fleet` gives them. The caller owns the clock of the run and walks
the run in time order:

```python
from twinflow.kernel import SimClock, SimInstant
from twinflow.sensors import SampleContext, scheduled_fleet, write_fault_run_files

run = SimClock(tick_hz=1_000)
fleet = scheduled_fleet(
    catalog,
    "twinflow:dc-01:conveyance",
    placements,
    streams,
    clock=run,
    schedule=schedule,
    until_s=86400.0,
    resync_interval_s=3600.0,
)
heard = list(fleet.start())
for step in range(1, 97):
    at_s = step * 900.0
    while fleet.next_change_s is not None and fleet.next_change_s <= at_s:
        run.advance_to(SimInstant(int(fleet.next_change_s * 1_000)))
        heard.extend(fleet.change())
    run.advance_to(SimInstant(int(at_s * 1_000)))
    for taken in fleet.sample(SampleContext(at_s=at_s, state="running", environment=18.0)):
        heard.extend(taken.carried)
    heard.extend(fleet.flush())

write_fault_run_files(run_dir, schedule, catalog, node_detectable_from=fleet.detectable_from())
```

A `CarriedMessage` is one message as a listener past both paths has it:
its place in the order the node sent it, its place in the order it arrived,
the instant of each, the reorder instance that held it, and the latency
instance that slowed it. `fleet.sample` returns a `CarriedStep` for each
node, with the outcomes of the samples, which hold their answer key, and
the messages that arrived.

The fleet keeps the instant the run shows each node fault at, which is the
`detectable_from_sim_ts` of the answer key:

| Fault class      | The instant the run shows it at                                               |
| ---------------- | ----------------------------------------------------------------------------- |
| F-NET-REORDER    | The arrival of the first message that came after a message sent later than it |
| F-NET-LATENCY    | The arrival of the first message the instance slowed                          |
| F-DEV-DROP       | The first loss of the connection                                              |
| F-DEV-CRASHLOOP  | The first crash                                                               |
| F-DEV-CLOCKDRIFT | The arrival of the first message whose stamp the instance moved by a tick     |

A stamp is judged at the send, against the stamp the same clock gives with
the instance left out. The will of a lost connection is not judged, since
the session stamped it when it connected. A fault the run has not shown has
`None`, and so does a fault it never shows.

`packages/twinflow-sensors/tests/test_scheduled_node_run.py` builds the day
of the file above both ways. The fleet built in one call hears the day the
parts wired by hand hear, message for message, and keeps the three instants
that test reads off a second, clean day.

`packages/twinflow-sensors/tests/test_scheduled_fleet.py` runs a day of two
nodes of three vibration sensors at seed 11, with a fault on every part of
the first node. The instants the fleet keeps:

| Instance                | Fault                                              | Shown after its onset |
| ----------------------- | -------------------------------------------------- | --------------------- |
| `F-NET-REORDER.0001`    | Four messages in ten held, by at most two          | 0.018 s               |
| `F-NET-LATENCY.0001`    | Median latency times four                          | 0.028 s               |
| `F-DEV-CRASHLOOP.0001`  | A crash every 1,200 s                              | 5.321 s               |
| `F-DEV-DROP.0001`       | A link that flaps, on the second node              | 0 s                   |
| `F-DEV-CLOCKDRIFT.0001` | A clock 400 parts per million fast                 | 900.005 s             |
| `F-DEV-CLOCKDRIFT.0002` | A clock told to run at the skew it has             | never                 |
| `F-NET-REORDER.0002`    | A reorder window that is over before the next send | never                 |

The fast clock is right at its onset, so the first stamp it moves is the
one of the next sample. The two faults that never show leave the day
unchanged: the run with them is the run without them, message for message.

The reorder path holds a message until later ones are sent, and the caller
flushes it. In that day the path holds six messages, and one of them is the
last message of its step. Flushed at the end of the step it arrives in its
place, 11 ms after it was sent. Not flushed, it waits 900.023 s for the
sends of the next step and arrives behind the first of them, and the day
has five messages out of order where the flushed day has four.

### A day of every node class, scored from its own answer key

`tests/test_scheduled_fleet_scoring.py` runs a day of two nodes of six
vibration sensors from a schedule file with one fault of each of the five
node classes. It writes the run directory with the instants of the fleet,
reads `ground_truth/faults.jsonl` back as the `InjectedFault` records of
`twinflow.fleet`, and scores the detections of one `NodeListener` with one
`MttdAccountant`. The limits of the timestamp-delta chart are fitted on a
clean day of each node. Leakage is fatal in that test, so an alarm inside
the window of a fault and before the instant the fleet gives would raise.

| Fault                                   | Detected by           | After it shows |
| --------------------------------------- | --------------------- | -------------- |
| Reorder on `line-01`, hours 2 to 5      | Reorder rate monitor  | 1,800.01 s     |
| Slow uplink on `line-01`, hours 6 to 9  | Latency monitor       | 0.423 s        |
| Clock step on `line-01`, hour 12        | Timestamp-delta chart | 0 s            |
| Link flap on `line-02`, hours 6 to 12   | Message gap monitor   | 900 s          |
| Crash loop on `line-02`, hours 16 to 18 | Births-per-hour chart | 1,231.072 s    |

Every fault is detected by the monitor of its class. The day raises 18
alarms, and the accountant scores 13 of them as false positives:

- Eight are the timestamp-delta chart of `line-01` while its uplink is slow
  and its clock is right.
- One is the message gap monitor at the second window of the flapping link.
  The accountant gives a fault one alarm, and the alarm of the first window
  took it.
- Four are the alarms a clean day of the same fleet raises under limits
  fitted on that day, at the instants it raises them: three from the two
  charts and one from the latency monitor.

No fault of the day moves the draw of a message it does not act on, so a
message no fault acted on arrives when it does on the clean day.

### One listener runs the six monitors

Six of the detectors `docs/design/variability-and-faults.md` C.4 names for
the node fault classes are built, each in the module of its class. A
`NodeListener` holds the six for each edge node it hears, with limits the
caller gives for that node:

| Detector                     | Monitor                 | Fault class      | Mode it guesses            |
| ---------------------------- | ----------------------- | ---------------- | -------------------------- |
| `reorder_rate_monitor`       | `ReorderMonitor`        | F-NET-REORDER    | `out_of_order_delivery`    |
| `latency_percentile_monitor` | `LatencyMonitor`        | F-NET-LATENCY    | `uplink_latency_inflation` |
| `timestamp_delta_chart`      | `TimestampDeltaMonitor` | F-DEV-CLOCKDRIFT | `clock_drift_ppm`          |
| `timestamp_order_invariant`  | `TimestampOrderMonitor` | F-DEV-CLOCKDRIFT | `clock_drift_ppm`          |
| `message_gap_monitor`        | `MessageGapMonitor`     | F-DEV-DROP       | `link_flap`                |
| `births_per_hour_chart`      | `BirthRateMonitor`      | F-DEV-CRASHLOOP  | `watchdog_reset`           |

```python
from twinflow.sensors import ListenerLimits, NodeListener

limits = ListenerLimits(
    reorder_window=4,
    reorder_rate=0.5,
    latency_window=4,
    latency_quantile=0.5,
    latency_limit_s=0.1,
    delta_lower_s=-0.5,
    delta_upper_s=0.5,
    gap_limit_s=100.0,
    births_limit=2,
)
listener = NodeListener(limits, epoch_ms=1_767_225_600_000)
listener.observe(10.0, message)  # every arrival, in time order
(found,) = listener.check(130.0)  # on the caller's schedule: is a node silent?
found.record()
# {'detector_id': 'message_gap_monitor', 'device_id': 'line-01', 'channel_id': None,
#  'mode_id_guess': 'link_flap',
#  'evidence_window': {'start_sim_ts': 10.0, 'end_sim_ts': 130.0},
#  'detect_sim_ts': 130.0, 'confidence': None}
```

`observe` hands one arrival to the six monitors of its edge node and
returns a `NodeDetection` for each alarm. One arrival can raise several: a
message stamped 1,500 s before it arrives, 600 s before the message ahead
of it, and 900 s after its node was last heard raises the chart, the order
invariant, and the gap monitor, in that order. `limits` may be a mapping
from edge node id to `ListenerLimits`, and then each node is held to its
own and a message of a node the mapping leaves out is refused.

`record` returns the key fields `docs/design/iot-fleet.md` 4.6 lists for
`fleet.fault.detected.v1`. It holds no answer key: `mode_id_guess` is the
mode the detector is built for. Three things in it are modeling
assumptions of this package. The design names `evidence_window` and gives
it no shape, and here it is the stretch from the oldest observation the
alarm rests on to the alarm. The design names `confidence` and no rule for
it, and a limit that was crossed gives none, so the field is null. And the
`device_id` is the edge node, with a null `channel_id`, as in the
answer-key record of a node fault.

`tests/test_scheduled_fleet_scoring.py` hears the day above with one
listener, with the chart limits of each node, and scores the record of each
of its 18 detections. The evidence of the five that are true positives:

| Fault       | Detector                         | Evidence starts | Alarm        |
| ----------- | -------------------------------- | --------------- | ------------ |
| Reorder     | `reorder_rate_monitor.seq`       | 4,500.023 s     | 9,000.026 s  |
| Slow uplink | `latency_percentile_monitor.p90` | 17,100.029 s    | 21,600.455 s |
| Link flap   | `message_gap_monitor`            | 20,700.025 s    | 22,500 s     |
| Clock step  | `timestamp_delta_chart`          | 43,200.017 s    | 43,200.017 s |
| Crash loop  | `births_per_hour_chart`          | 57,660.974 s    | 58,847.035 s |

A window of 30 arrivals is five steps of six sensors, so each of the two
window monitors rests on 4,500 s of arrivals, and that stretch starts
before the fault shows. The gap alarm rests on the silence, from the last
message before the loss. The chart judges one point, and the births chart
counts from the first birth after the first crash.

Not built: the event envelope and its id, so a detection has its place
among the detections of its listener and no `event_id`. The other detectors
C.4 names for these classes. The subject has a registered schema,
`schemas/fleet/fault_detected/v1.json`.

A seventh detector reads the boot records of a node and no arrival. A node
has it when its limits give `uptime_limit_s`, and the caller hands each
boot record over in the same time order as the arrivals:

```python
from dataclasses import replace

listener = NodeListener(replace(limits, uptime_limit_s=3_600.0))
found = listener.observe_boot(boot, group_id="twinflow:dc-01:conveyance")
```

| Detector         | Monitor         | Fault class     | Mode it guesses  |
| ---------------- | --------------- | --------------- | ---------------- |
| `uptime_monitor` | `UptimeMonitor` | F-DEV-CRASHLOOP | `watchdog_reset` |

A boot record has no topic, so the caller names the group of the node. The
record reaches the listener at the instant of its boot, which is a modeling
assumption: no path of this package carries one. A boot record of a node
with no `uptime_limit_s` is refused. The section on the boot record has the
monitor and what it measures.

### No fault changes the draws of a stream that is not its own

Rule R6 of `docs/design/variability-and-faults.md` C.1 has a fault change a
sample, replace a value, or gate a publish, and never take the draws of a
subsystem. What a fault draws comes from a stream named
`fault.<fault_id>.<serial>.<quantity>`. The design names the check
`draw_counts_invariant_under_faults`: the draw count of every stream is the
same with and without every fault, one at a time and together.

`packages/twinflow-sensors/tests/test_draw_counts_invariant.py` counts the
draws of a day of two nodes at seed 11, each with three vibration sensors
and one temperature probe. A clean day draws from 22 streams. The test runs
the day with each of eight faults alone and with the eight together:

| Fault                                         | Draws from its own streams                            |
| --------------------------------------------- | ----------------------------------------------------- |
| Drift, calibration loss, a held value         | none                                                  |
| A clock 400 parts per million fast            | none                                                  |
| Reorder, two hours                            | 33                                                    |
| Slow uplink, two hours at a duty cycle of 0.5 | 26                                                    |
| Crash loop, six crashes                       | 6 for the jitter, 36 for the latency of what it sends |
| Link flap, one window                         | 2 for the window, 6 for the latency of what it sends  |

On each of those nine days the count of every one of the 22 streams is its
count on the clean day. Two things follow, and the test holds both. Each of
the 624 samples of the day measures what it measures on the clean day, and
what a sensor reports differs only on the two probes a sensor fault acts
on. And a reading both days sent arrives at the same instant on both.

A connection fault is where the rule does work. A node that is down takes
its samples and sends none, and its latency path skips the draw of each
message it did not send. The will and the births the fault causes draw
their latency from `fault.<fault_id>.<serial>.latency`. The test carries
the same day with neither rule, and the count moves: the stream of the
first path takes 353 draws where the clean day takes 317, and the stream of
the second takes 320.

## A sample becomes a reading and an answer key

An `ObservedSample` holds what the device reports and, beside it, the value
before any fault and the faults that were active. The two halves go to
different places, so `records` takes them apart
(`docs/design/iot-fleet.md` 4.4). Below, `series` is ten days of hourly
samples of `conv-01-motor` under the schedule above, in still air at 18 C
with base seed 3, as `FaultInjector.series` returns them. Sample 120 is the
first hour of the held value.

```python
from twinflow.sensors import ground_truth_record, reading_record

observed = series[120]
reading = reading_record(
    observed,
    device_id="conv-01-motor",
    channel_id="temperature",
    uns_path="twinflow/dc-01/receiving/inbound-line-01/conv-01-motor/temperature_c",
    seq=120,
)
# {'device_id': 'conv-01-motor', 'channel_id': 'temperature',
#  'uns_path': 'twinflow/dc-01/receiving/inbound-line-01/conv-01-motor/temperature_c',
#  'observed_value': 850.0, 'unit': 'Cel', 'quality': 'good', 'device_ts': 432000.0, 'seq': 120}

truth = ground_truth_record(observed, device_id="conv-01-motor", channel_id="temperature", seq=120)
# {'device_id': 'conv-01-motor', 'channel_id': 'temperature', 'device_ts': 432000.0, 'seq': 120,
#  'disposition': 'published', 'clean_value': 18.378862435845537,
#  'fault_tags': ['stuck_at:held_at_rail'], 'fault_instance_ids': ['F-DEV-STUCK.0001']}
```

The reading is the payload of `twinflow.telemetry.sensor_reading` and
validates against `schemas/telemetry/sensor_reading/v1.json`. It holds no
field of the answer key. Its `quality` says only whether a value was read. A
value that is not finite is published as null with the quality `bad`, and
any other value is `good`, so the 850 C above is `good` here. The
plausibility band that marks it bad belongs to `TemperatureSensor`. A sample
the device did not report makes no reading, and `reading_record` refuses it.

One answer-key record is written for each sample generated, so the answer
key has no gap where the telemetry has one:

| `disposition` | What became of the sample            | `seq`                     |
| ------------- | ------------------------------------ | ------------------------- |
| `published`   | The device published a reading of it | The `seq` of that reading |
| `deadbanded`  | The deadband held it back            | null                      |
| `dropped`     | A dropout removed it                 | null                      |
| `unsent`      | Its edge node had no connection      | The `seq` it was numbered |

A record whose disposition contradicts its sample is refused: a `dropped`
sample is the one with no reported value, and a `seq` is on a `published`
or an `unsent` sample and on no other. The pair is joined by the device,
the channel, and the `seq`. The
design joins it by `reading_event_id`, the id of an event envelope, and
nothing at this layer makes an envelope.

`label_leaks` is the check behind rule R7 of
`docs/design/variability-and-faults.md`: nothing a detector reads holds a
fault label. It walks a mapping, a list, a tuple, or a dataclass to any
depth and returns each place the answer key shows. A leak is a field named
as the answer key is named (`ANSWER_KEY_FIELDS`), or a string that holds a
fault instance id or a fault class id of the run.

```python
from twinflow.sensors import label_leaks, schedule_labels

labels = schedule_labels(schedule)
# ('F-DEV-DRIFT', 'F-DEV-DRIFT.0001', 'F-DEV-STUCK', 'F-DEV-STUCK.0001')
label_leaks(reading, labels=labels)
# ()
label_leaks(truth, labels=labels)
# ('field clean_value at $.clean_value',
#  'field fault_instance_ids at $.fault_instance_ids',
#  'label F-DEV-STUCK at $.fault_instance_ids[0]',
#  'label F-DEV-STUCK.0001 at $.fault_instance_ids[0]',
#  'field fault_tags at $.fault_tags')
```

`test_no_label_leakage` in `tests/test_records.py` runs the check over the
readings of a faulted `rtd_pt100`, the Sparkplug messages that carry them,
and the mirror records of those messages, and finds nothing. It then runs
the same check over the answer key of the same series, where it finds the
labels, so the check cannot pass by finding nothing anywhere.

`write_fault_run_files` writes the two fault files of a run directory:

```python
from twinflow.sensors import read_fault_ground_truth, write_fault_run_files

files = write_fault_run_files(
    "runs/run_0001", schedule, catalog, levels={("conv-01-motor", "temperature"): 18.0}
)
files.faults                                # 2
files.schedule_sha256 == schedule.digest()  # True
[record["instance_id"] for record in read_fault_ground_truth("runs/run_0001")]
# ['F-DEV-STUCK.0001', 'F-DEV-DRIFT.0001']
```

`runs/run_0001/fault_schedule.json` holds the bytes of `schedule.to_json()`,
and `load_fault_schedule` reads it back to an equal schedule.
`runs/run_0001/ground_truth/faults.jsonl` holds one line for each fault, the
`as_record()` of its `FaultGroundTruth` with sorted keys. The answer key is
built before either file is written, so a schedule it cannot be built for
leaves the directory as it was. A run directory is written once, and a file
that is already there is refused. `read_fault_ground_truth` is for the
harness that scores a detector, and a detector never calls it.

Not built: the event envelope and the subject that carry a reading; the
fields of a reading that a gateway or a buffer fills (`ingest_ts`,
`clock_epoch_id`, `sparkplug_alias`, `replayed`, `buffer_latency_s`); the
quality `uncertain`; the ground-truth Delta root and the agent session of
`docs/design/iot-fleet.md` 5.12; `ground_truth/rul.parquet`; and the run
manifest that records the two digests.

## A catalog device runs the chain in order

The sections above each build one step: a channel is sampled, a fault
changes what it reports, the value is rounded, a deadband decides whether it
is published, and the sample becomes a reading and an answer key. A
`CatalogDevice` is one device of one catalog entry at one address, and it
runs those steps in the order `docs/design/iot-fleet.md` 5.2 gives them.

```python
from twinflow.rng import generator_for
from twinflow.sensors import (
    CatalogDevice, DeadbandKind, DeadbandPolicy, FaultInstance, SampleContext, SparkplugIds,
)

ids = SparkplugIds(
    group_id="twinflow:dc-01:receiving", edge_node_id="inbound-line-01", device_id="conv-01-motor"
)
device = CatalogDevice(
    catalog.entry("rtd_pt100"),
    ids,
    lambda stream: generator_for(stream, base_seed=7),
    faults=[
        FaultInstance(
            "F-DEV-STUCK.0001", "held_at_rail", 432000.0, clear_s=518400.0,
            params=(("stuck_value", 850.0),),
        )
    ],
    deadband=DeadbandPolicy(DeadbandKind.ABSOLUTE, 0.35, 21600.0),
)
device.metric_specs
# (MetricSpec(name='motor_temp_c', datatype=<DataType.Float: 9>, unit='Cel', ...),)
device.uns_path("temperature").topic
# 'twinflow/dc-01/receiving/inbound-line-01/conv-01-motor/motor_temp_c'
```

The third argument returns the generator of a named stream. The device asks
for each stream once, by name: the unit offsets of the device, the noise of
each channel, the drift of a channel that drifts, and one stream for each
fault instance. For the device above those are
`provision.device.conv-01-motor.unit_offset`,
`sensor.temperature.conv-01-motor.noise`,
`sensor.temperature.conv-01-motor.drift`, and
`fault.F-DEV-STUCK.0001.progression`. A fault never draws from a channel's
stream, so a device with a fault and one without report the same clean
values, and a test holds that.

`sample` takes one sample of each channel and returns a `ChannelOutcome` for
each:

```python
device.sample(SampleContext(at_s=0.0, environment=18.0))
(outcome,) = device.sample(SampleContext(at_s=3600.0, environment=18.0))
outcome.disposition, outcome.decision.reason
# (<Disposition.DEADBANDED: 'deadbanded'>, 'inside_band')
outcome.reading
# None
outcome.ground_truth
# {'device_id': 'conv-01-motor', 'channel_id': 'temperature', 'device_ts': 3600.0, 'seq': None,
#  'disposition': 'deadbanded', 'clean_value': 17.797773030347983, 'fault_tags': [],
#  'fault_instance_ids': []}
```

The order is fixed, and each step has a test:

| Step | What happens                                                          | What it leaves alone                      |
| ---- | --------------------------------------------------------------------- | ----------------------------------------- |
| 2    | The model gives the level. The unit offset, drift and noise are added | Nothing of a fault is in the clean value  |
| 3    | The active faults change the value, in the order of their modes       | The clean value and the channel's streams |
| 4    | The reported value is rounded to the channel's `resolution`           | The clean value, which is not rounded     |
| 5    | The deadband publishes the sample or holds it back                    | A dropped sample, which is never offered  |

A published sample is numbered from zero on its channel, and the number is
the `seq` of its reading and of its answer-key record. `device.counters` is
the `BufferCounters` every channel of the device moves, and
`device.dropouts` counts the samples a dropout removed, which are in none of
its counts. Before a sample is taken the device checks that no due channel
is asked to go back in time, so a refused instant takes no draw.

`sample(ctx, connected=False)` is the sample of a device whose edge node
has no connection. The sample is taken, filtered and numbered as at any
other instant. A sample the deadband lets through makes no reading, and its
outcome is `unsent`. The counters hold it as dropped, and `device.unsent`
counts them.

`ddata` hands the readings of one instant to an edge node session:

```python
edge = EdgeNodeSession(
    group_id=ids.group_id,
    edge_node_id=ids.edge_node_id,
    clock=clock,
    devices={device.device_id: device.metric_specs},
)
edge.connect()
edge.node_birth()
edge.device_birth(device.device_id)
message = device.ddata(edge, device.sample(SampleContext(at_s=7200.0, environment=18.0)))
```

`message` is the DDATA of the samples that were published, and is `None`
when none was. Over ten days of hourly samples at 18 C, a device built as
above generates 240 samples, publishes 114 of them in 114 DDATA messages,
and holds 126 back. The first hour of the held value is published
as 850.0 with the `seq` 61. A test carries such a run through an
`EdgeNodeSession` to a `HostAppSession`: the host holds the last reading
under the metric `motor_temp_c`, and `label_leaks` finds no fault label in
the readings, the messages, the mirror records, or what the host holds.

A channel is published as `Float`, as `Double`, or as one of the eight
whole-number datatypes from `Int8` to `UInt64`.
`docs/design/sensor-catalog.md` D.3.2 gives a monotone counter `UInt64` and
a count in a window `UInt32`. A whole-number channel declares a `resolution`
that is a whole number, so the rounding of step 4 leaves a whole number, and
its reading and its Sparkplug metric carry an `int`. A value the datatype
cannot carry, a negative one on an unsigned channel or one past its width,
raises `CatalogDeviceError` when it is sampled. Nothing wraps it or holds it
at a limit.

Not built: step 1 of 5.2, which reads the state of the twin through
`attaches_to`, so the caller gives each `SampleContext`. No coroutine runs
on the sim clock: the caller steps it, and `device.due(at_s)` names the
channels whose interval has come round. A channel whose datatype is not a
number, such as `Boolean`, `String`, or an array, is refused. A fault that
changes the twin and not the reading, such as `bearing_wear`, is refused. A
reading is not clipped to `range`. The
`quality` of a reading does not reach the Sparkplug metric.

## A register's rate gives the speed of a shaft

A counter channel publishes a running total, and a register of a fixed width
goes back to zero when it is full. `CounterRateMeter` takes the readings of
one register in time order and gives the counts gained between two of them,
across a rollover when the register went through one.

```python
from twinflow.sensors import CounterRateMeter, register_stalled, revolutions_per_minute

meter = CounterRateMeter(rollover=2**32)
meter.observe(0.0, 4_294_950_000)  # the first reading gives no rate
rate = meter.observe(60.0, 74_864)  # the register went through 2^32

rate.counts, rate.rate, rate.wrapped
# (92160, 1536.0, True)
revolutions_per_minute(rate.rate, counts_per_revolution=1024)
# 90.0
register_stalled(rate, 90.0, counts_per_revolution=1024)
# False
```

`speed_step_rpm(interval_s, counts_per_revolution=)` is the change in speed
that one count more in the interval shows, which is 60 over the counts of a
turn times the interval. A speed taken from counts is a whole number of
these steps. The step is the same at every speed, so it is a larger share of
a slow speed, which is how row 8 of `docs/design/sensor-catalog.md` B.1
describes the encoder.

`register_stalled` is true for a register that gained nothing over an
interval in which the reported speed gives at least one count. It tells
nothing while the shaft stands still.

The meter assumes the register wraps at most once between two readings. Two
readings do not say how many times it wrapped, so a gain of a whole rollover
or more reads low. A register with no rollover that reads lower than it did
is refused, and `reset()` starts a new interval for a register that was
reset.

The shipped entry `rotary_encoder_incremental` is the type this serves. Its
`pulse_count` channel is a `counter` published as `UInt64` that wraps at
2^32, and its `speed` channel is the shaft speed in turns a minute.
`tests/test_encoder_entry.py` runs a device of the entry for 45 days, through
one wrap of the register, and the speed the meter takes from the register
equals the speed channel in every interval. The same file stops the register
with the entry's `register_stalled` failure mode, and the check finds it in
the first interval the shaft turns.

Not built: the index pulse, slip against it, the direction of rotation, and
missed counts, which row 8 lists. The `stuck_at` fault holds what the
register reports while the count under it goes on, so a register that starts
again shows the counts of the whole stop in one interval. A real register
that stopped counting does not get them back.

## An edge node hosts catalog devices

A Sparkplug edge node is one MQTT client session, and a device is a logical
child of it with no session of its own (`docs/design/iot-fleet.md` 3.3). A
`CatalogEdgeNode` is that pair for devices built from the catalog. Its
session is born with the metrics its devices declare, so a birth
certificate and a data message cannot name different metrics.

`catalog_fleet` builds the nodes of a fleet from placements: which device is
of which catalog type, below which edge node. A `SensorFaultSchedule` passed
as `schedule` gives each device its faults.

```python
from twinflow.kernel import SimClock, SimInstant
from twinflow.rng import generator_for
from twinflow.sensors import DevicePlacement, SampleContext, catalog_fleet

placements = [
    DevicePlacement("line-01-m01-temp", "rtd_pt100", "line-01"),
    DevicePlacement("line-01-m01-vib", "vibration_velocity_iso", "line-01"),
    DevicePlacement("line-02-m01-temp", "rtd_pt100", "line-02"),
]
clock = SimClock(tick_hz=1_000)
nodes = catalog_fleet(
    catalog,
    "twinflow:dc-01:conveyance",
    placements,
    lambda stream: generator_for(stream, base_seed=11),
    clock=clock,
)
for node in nodes:
    node.session.connect()
    births = node.births()  # the NBIRTH, then each DBIRTH in order of device id

for step in range(97):  # one day, a step every 900 s
    at_s = step * 900.0
    clock.advance_to(SimInstant(int(at_s * 1_000)))
    for node in nodes:
        taken = node.sample(SampleContext(at_s=at_s, state="running", environment=18.0))
        taken.messages  # one DDATA for each device that published
        taken.outcomes  # (device_id, ChannelOutcome) of every sample taken
```

`node.sample` asks each device which of its channels are due and samples
those. `CatalogDevice.due(at_s)` is that question: a channel with a periodic
`publish_policy` is due at the first instant, and then once its `interval_s`
has passed since its last sample. Above, the probe is sampled every hour and
the vibration channel every 900 s, from one loop.

A node samples only while its session is born, which `session.is_born`
says. Store and forward is not built, so a sample taken with the session
down would have nowhere to go, and the node refuses the step before any
draw. A device id is unique in the fleet. A scheduled fault names a device
the fleet holds, as the type it holds it as, or `catalog_fleet` refuses the
schedule with the instance named.

`tests/test_edge_node.py` runs fifty devices of two of the shipped types, 25
temperature probes and 25 vibration sensors, below five edge nodes for one
day. The schedule gives one probe a drift and holds another at a rail for
six hours. The probes carry a deadband of 0.35 C with a six-hour heartbeat.

| Count over the day                            | Value |
| --------------------------------------------- | ----- |
| Samples generated                             | 3,050 |
| Samples published                             | 2,749 |
| Samples the deadband held back, all on probes | 301   |
| NBIRTH, DBIRTH and DDATA messages             | 2,804 |

Every message is delivered to a `HostAppSession`. The host ends the day
holding five nodes and fifty devices online, each with the last reading its
device published. The two faults act on their devices and on no other.
`label_leaks` finds no fault label in the messages, the mirror records, or
the state of the host. A second run of the same seed publishes the same
messages in the same order, and a run of another seed does not.

`test_catalog_entry_needs_no_code` writes a type into a catalog at run time,
builds a fleet of one device of it, and reads its first reading from the
mirror topic `twinflow/dc-01/conveyance/line-03/pump-07-flow/flow_l_min`.
No module is imported between the load and the reading.

Not built: the `EdgeNodeSpec` of 3.3 and the facility file a fleet is read
from. Store and forward. The node metrics of a session, such as
`sf_dropped_records`. The faults of a device or a network, which act on the
session, except the out-of-order delivery of `ReorderPath`. Seven of the
eight catalog categories have no file, so the fifty devices are of the two
types that ship.

## A path delivers the messages of a node out of order

The fault mapping table of `docs/design/iot-fleet.md` 5.12 lists
`out_of_order_delivery` as the mode of fault class F-NET-REORDER, and
`docs/design/variability-and-faults.md` C.4 gives the class two parameters,
`reorder_p` and `max_displacement`. A `ReorderPath` is that fault. It stands
between one edge node and whoever hears it: `send` takes each message in the
order the node publishes it, and returns the messages that arrive, in the
order they arrive.

```python
from twinflow.rng import generator_for
from twinflow.sensors import FaultInstance, ReorderPath

fault = FaultInstance(
    "F-NET-REORDER.0001",
    "out_of_order_delivery",
    onset_s=6 * 3600.0,
    clear_s=18 * 3600.0,
    params=(("max_displacement", 2), ("reorder_p", 0.4)),
)
path = ReorderPath([fault], lambda stream: generator_for(stream, base_seed=11))

for message in taken.messages:  # the DDATA of one step of an edge node
    for delivery in path.send(at_s, message):
        host.receive(delivery.message)
for delivery in path.flush():  # what is still held, at the end of the step
    host.receive(delivery.message)

path.ground_truth()  # one record a message that arrived out of order
```

While no fault acts, a message arrives as it is sent and the path takes no
draw. While a fault acts, one draw holds the message with probability
`reorder_p`, and a second draw gives a held message a displacement from 1 to
`max_displacement`. A message held at position `p` with displacement `d`
arrives straight after the message at position `p + d` is sent. A message is
late by at most `max_displacement` arrivals. These mechanics are an
assumption of the module: C.4 names the two parameters and fixes neither the
distribution of the displacement nor its unit.

The path changes order and nothing else. A `DeliveredMessage` carries the very
message that was sent, so no fault label can reach a listener. The answer
key is kept apart: `ground_truth()` lists each message that arrived after
one sent later than it, with the instance that held it, its place in the
send order, its topic, and its `seq`. A held message that no later message
overtook arrived in order and has no record. The draws come from the stream
`fault.F-NET-REORDER.0001.progression`, named for the instance.

`tests/test_transport.py` runs one edge node of six vibration sensors for a
day through a path to a `HostAppSession`, with the fault above acting from
hour 6 to hour 18. A clean path carries 589 messages over the day.

| Run                                               | Messages sent | Out of order | Rebirth requests |
| ------------------------------------------------- | ------------- | ------------ | ---------------- |
| Held messages flushed each step, 2 s host timeout | 589           | 63           | 0                |
| Held messages carried to the next step            | 736           | 130          | 21               |
| Flushed each step, host timeout of 0              | 932           | 166          | 49               |

In the first run the host waits for each late message inside its reorder
timeout, asks for no rebirth, and ends the day holding exactly what a host
on a clean path holds. In the second a held message arrives 900 s late, the
timeout runs out, and the host asks the node to be born again. In the third
the host asks at the first message out of order. In both of those the node
answers with a rebirth, which is why more messages are sent, and the host
ends the day with every device online at the reading a clean path leaves.

### A monitor tells it from the arrivals

C.4 names two detectors for the class: a monotone source timestamp counter
and a reorder rate monitor. A `ReorderMonitor` is both. It reads what a
listener has, the topic, the `seq`, and the source timestamp of each message
in the order they arrive, and it reads no answer key.

```python
from twinflow.sensors import ReorderBasis, ReorderMonitor

monitor = ReorderMonitor(basis=ReorderBasis.SEQ, window=30, alarm_rate=0.1)

for delivery in path.send(at_s, message):
    seen = monitor.observe(delivery.arrived_s, delivery.message)
    seen.behind_seq  # the seq is behind one already taken from the node
    seen.behind_timestamp  # the source timestamp went backwards
    seen.alarm  # a ReorderAlarm when the share of the window reaches the limit

monitor.counts("twinflow:dc-01:conveyance", "line-01")
```

For each edge node the monitor keeps two counts. One is of arrivals whose
source timestamp is before one already taken, which is the counter C.4
names. The other is of arrivals whose `seq` is behind one already taken
since the node's last NBIRTH. The rate monitor is the share of the last
`window` arrivals that `basis` calls out of order. Once a window is full it
raises one alarm when the share reaches `alarm_rate`, and no other until the
share has fallen below it. C.4 gives the monitor no window and no limit, so
the caller gives both.

`tests/test_reorder_monitor.py` puts the monitor on the far side of the path
for the day above, with no host and so no rebirth.

| Run                                    | Out of order, answer key | Behind by `seq` | Behind by timestamp |
| -------------------------------------- | ------------------------ | --------------- | ------------------- |
| Held messages flushed each step        | 63                       | 63              | 0                   |
| Held messages carried to the next step | 87                       | 87              | 27                  |

The `seq` count names the same messages as the answer key in both runs. The
timestamp counter is right about each message it counts and misses the
rest: an edge node stamps every message of one instant with one timestamp,
so two of them that change places show no timestamp going backwards. Flushed
at the end of its step, a late message is overtaken only by messages of its
own instant, and the counter reads zero.

`tests/test_reorder_detection.py`, at the root of the repository, hands the
alarms to the accountant of `twinflow.fleet`, which scores time to detect.
With a window of 30 arrivals and a limit of 0.1, the monitor on the `seq`
basis alarms at hour 6.5, which is 1,800 s after the first message out of
order arrives. That alarm is a true positive. The share dips below the limit
once while the fault acts, and a second alarm follows at hour 14. The
accountant gives a fault one alarm and scores the second a false positive,
though it falls inside the fault. A clean day raises no alarm. On the
timestamp basis the same fault raises no alarm and is scored a miss.

F-NET-REDELIVER acts on QoS 1 traffic, which here is the mirror. "The mirror
goes out at least once, and is read once" below has it.

Not built: F-NET-BROKER and F-NET-BUFOVERFLOW.
A path that keeps the order of one topic while it
changes the order between topics. A monitor that follows `seq` across a
rebirth it did not see, or tells a message more than 127 behind.

## A path gives every message a latency

`LatencyPath` stands between one edge node and whoever hears it, as
`ReorderPath` does, and changes when a message arrives and not the order.
The latency of a message is `median_s * exp(sigma_log * Z)` for one standard
normal draw `Z`. The defaults are the publish-to-historian row of
`docs/design/variability-and-faults.md` B.3: a median of 15 ms and a
`sigma_log` of 0.7.

```python
from twinflow.rng import generator_for
from twinflow.sensors import (
    LATENCY_MODE_ID,
    FaultInstance,
    LatencyPath,
    Message,
    MessageType,
    Payload,
)

fault = FaultInstance(
    "F-NET-LATENCY.0001",
    LATENCY_MODE_ID,
    6 * 3600.0,
    18 * 3600.0,
    (("median_multiplier", 4.0), ("sigma_log_delta", 0.3)),
)
path = LatencyPath(
    "line-01", lambda stream: generator_for(stream, base_seed=11), faults=[fault]
)
topic = "spBv1.0/twinflow:dc-01:conveyance/DDATA/line-01/m01-vib"
message = Message(topic, MessageType.DDATA, Payload(0, (), 0), 0, False)

before = path.send(5 * 3600.0, message)
during = path.send(7 * 3600.0, message)
before.instance_id, round(before.arrived_s - before.sent_s, 4)
# (None, 0.0152)
during.instance_id, round(during.arrived_s - during.sent_s, 4)
# ('F-NET-LATENCY.0001', 0.0387)
path.ground_truth()[0]["positions"]
# (1,)
```

`faults` are the instances of the fault class F-NET-LATENCY, whose mode is
`uplink_latency_inflation`. An instance multiplies the median by
`median_multiplier` and adds `sigma_log_delta` to the `sigma_log` of the
messages it acts on. `duty_cycle` is the share of its sends it acts on, and
is 1 when it is not given.

`ramp_h` is the hours the onset takes, and is 0 when it is not given, which
is a step. Over a ramp the fault grows on a straight line. At the share `s`
of the ramp gone, the median is multiplied by
`1 + s * (median_multiplier - 1)` and `s * sigma_log_delta` is added to the
`sigma_log`. From the end of the ramp the instance has its two parameters.
A send at the onset of a ramp is at a share of 0, so the instance does not
act on it.

```python
slow_start = FaultInstance(
    "F-NET-LATENCY.0001",
    LATENCY_MODE_ID,
    6 * 3600.0,
    18 * 3600.0,
    (("median_multiplier", 4.0), ("ramp_h", 2.0), ("sigma_log_delta", 0.3)),
)
```

Every send takes one draw from the stream `telemetry.ingest.<entity_id>.latency`,
with a fault or without one. A fault scales that draw and takes none of its
own for the latency, so a run with a fault and a run without give each
message the same draw, and the two are compared message by message. Only a
`duty_cycle` below 1 draws from the stream of the instance, once for each
send in its window, at any share of a ramp. So a run with a ramp and a run
with a step take the same draws.

Two calls keep that stream where a clean run has it. `send(at_s, message,
stream=name)` draws the latency of a message a fault caused from the stream
named, and `skip(count)` takes the draws of messages a node did not send.

A message never arrives before one sent earlier, so a slow message holds
back the ones behind it. That is a modeling assumption of this package, as
are the two other choices. A `duty_cycle` decides each send alone. And the
ramp is a straight line whose length is in `ramp_h`: C.4 gives the onset of
the class as a ramp or intermittent and names no parameter for the length,
and `ramp_h` is the name the fault tables give the ramp of three other
classes.

`packages/twinflow-sensors/tests/test_latency_path.py` holds the figures
below, at seed 11.

- Over 20,000 sends a second apart, the median latency is 14.87 ms, the mean
  19.04 ms, and the 99th percentile 77.4 ms.
- C.4 says of this fault that the mean may move less than the 99th
  percentile. An instance with a `median_multiplier` of 1 and a
  `sigma_log_delta` of 0.3 leaves the median where it was (a ratio of
  0.996), raises the mean by a factor of 1.289, and raises the 99th
  percentile by a factor of 2.02. The closed forms give 1.290 and 2.010.
- A day of six vibration sensors below one node sends 583 messages to a
  host. An instance with a `median_multiplier` of 4 and a `sigma_log_delta`
  of 0.3 acts on the 288 sent from hour 6 to hour 18. Their median latency
  is 154.4 ms, against 29.1 ms for the same 288 messages on a day with no
  fault. The other 295 arrive at the same instant on both days. The host
  hears every message in order, asks for no rebirth, and ends the day
  holding what it holds on the day with no fault.

The 29.1 ms is above the 15 ms median because the node sends six messages at
one instant, and each waits for the one before it: on the day with no fault,
359 of the 583 arrivals are held to the arrival before them.

`path.ground_truth()` gives one record an instance: its window, its three
parameters, the hours of its ramp, the median and the `sigma_log` it has
from the end of the ramp, and the place in the send order of each message
it acted on. A delivery carries the message that was sent and no label.

### A monitor tells a slow uplink from the arrivals

C.4 names two detectors for the class: a latency SLO chart and a percentile
monitor. A `LatencyMonitor` is both. It reads what a listener has, the topic
and the source timestamp of each message and the instant it arrives, and it
reads no answer key. The latency of an arrival is that instant less the
source timestamp.

```python
from twinflow.sensors import LatencyMonitor

monitor = LatencyMonitor(window=30, quantile=0.9, limit_s=0.150)

delivery = path.send(at_s, message)
seen = monitor.observe(delivery.arrived_s, delivery.message)
seen.latency_s  # the arrival less the source timestamp
seen.percentile_s  # the 90th percentile of the window, by nearest rank
seen.within  # the share of the window at or under the limit
seen.alarm  # a LatencyAlarm when the percentile goes over the limit

monitor.counts("twinflow:dc-01:conveyance", "line-01")
```

For each edge node the monitor keeps the last `window` latencies and reads
them two ways. The percentile monitor reads their `quantile` by nearest
rank: the least of them that a share `quantile` of the window is at or
under. The SLO chart reads the share of them at or under `limit_s`. Both
hold the window to one objective, that a share `quantile` of the arrivals
have a latency of at most `limit_s`. The percentile is over the limit
exactly when the share within the limit is below `quantile`, so the two
raise one alarm. Once a window is full the monitor raises it when the
percentile goes over the limit, and raises no other until the percentile is
back at or under it. C.4 gives the detectors no window, no percentile, and
no limit, so the caller gives all three.

Size the window by the messages a node sends in a step. They leave together,
and one slow message holds back those behind it, so a whole step can be late at
once. A window of 30 at a `quantile` of 0.9 lets three arrivals be late, and one
held step of six raises the alarm. A window of 60 lets six be late.
`tests/test_clean_scenario.py`, at the root of the repository, runs two nodes of
six sensors for 30 days with no fault: 10 alarms with a window of 30, each from
one held step, and none with a window of 60.

`ListenerLimits.for_step(6)` returns the limits of a node with both windows
sized this way: a `delta_window` of 7 and a `latency_window` of 60 for six
messages a step. Use it unless a slow uplink has to be found fast.

The longer window is slower. `tests/test_scheduled_fleet_scoring.py` slows one
uplink for six hours at each of ten seeds, with the limit at 150 ms:

| Fault                   | Window | Found    | Mean wait from the onset |
| ----------------------- | ------ | -------- | ------------------------ |
| multiplier 4, delta 0.3 | 30     | 10 of 10 | 720 s                    |
| multiplier 4, delta 0.3 | 60     | 10 of 10 | 1,890 s                  |
| multiplier 2, delta 0   | 30     | 4 of 10  | 11,250 s                 |
| multiplier 2, delta 0   | 60     | 2 of 10  | 17,100 s                 |

The mean is over the runs that found the fault.

The monitor takes the edge node and the listener to read one clock, as they
do in the simulator. It is a modeling assumption: a source clock that is off
moves every latency by the offset.

`packages/twinflow-sensors/tests/test_latency_monitor.py` sends 20,000
messages a second apart through a path, at seed 11, to two monitors with a
window of 500 arrivals. One reads the median against a limit of 20 ms, and
the other reads the 99th percentile against a limit of 150 ms. The fault
acts from second 5,000 to second 15,000.

| Run                                          | Median monitor            | 99th percentile monitor   |
| -------------------------------------------- | ------------------------- | ------------------------- |
| No fault                                     | no alarm, at most 16.6 ms | no alarm, at most 98.5 ms |
| `median_multiplier` 1, `sigma_log_delta` 0.6 | no alarm, at most 17.2 ms | alarm 96.4 s after onset  |
| `median_multiplier` 4, `sigma_log_delta` 0   | alarm 124.0 s after onset | alarm 60.2 s after onset  |

The second row is the signature C.4 gives the class. A fault of the tail
alone leaves the median where it was, and a monitor of the median has
nothing to alarm on.

The same two faults with a ramp, in seconds from the onset to each alarm:

| Fault                   | `ramp_h` | Median monitor        | 99th percentile monitor        |
| ----------------------- | -------- | --------------------- | ------------------------------ |
| multiplier 1, delta 0.6 | 0.5      | no alarm              | 913.2                          |
| multiplier 1, delta 0.6 | 2        | no alarm              | 3,463.2, and three more alarms |
| multiplier 4, delta 0   | 0.5      | 473.0                 | 768.2                          |
| multiplier 4, delta 0   | 2        | 885.0, and three more | 2,627.2, and two more          |

A step of the median is caught by the tail monitor first, and a ramp of it
by the median monitor first. Under a ramp of two hours the percentile of a
window climbs through its limit slowly: it goes over, comes back under, and
goes over again, so a monitor alarms more than once on one fault.

`tests/test_latency_detection.py`, at the root of the repository, hands the
alarms to the accountant of `twinflow.fleet` for the day of six sensors
above, with the fault from hour 6 to hour 18. With a window of 30 arrivals,
the monitor holds nine arrivals in ten to 150 ms. The first slowed message
arrives 31 ms after the onset, and the alarm follows 0.423 s after that: the
six messages of the onset step wait on one another, and four of them take
longer than the limit. It is the one alarm of the day and a true positive.
A clean day raises no alarm. A monitor of the median at the same limit
first alarms 6,300 s after the fault could be seen. It alarms five times,
and the accountant gives the fault one alarm and scores the other four as
false positives.

The same file runs the day with a ramp on the fault. The six messages of
the onset step are not acted on, so the fault acts on 282 messages, and
with a ramp of two hours the first slowed one arrives 900.016 s after the
onset. The instant the fault
is detectable from is that arrival, as for a step, though the message is
slowed by little. So the time to detect of a ramp holds the wait for the
fault to grow.

| `ramp_h` | Alarms, seconds after the onset | Scored                            | Time to detect |
| -------- | ------------------------------- | --------------------------------- | -------------- |
| 0        | 0.455                           | a true positive                   | 0.423 s        |
| 2        | 5,400.495                       | a true positive                   | 4,500.479 s    |
| 4        | 7,200.267 and 12,600.227        | a true positive, a false positive | 6,300.253 s    |

The time to detect is from the first slowed message. The accountant also gives
the mean from the onset, `mttd_from_onset_mean_s`, which for one fault is the
first alarm of its row.

A ramp of two hours is caught three quarters of the way up, and one of four
hours half way up. No alarm comes before the fault could be seen.

Not built: an instant a ramp is detectable from that waits for the fault to
be of a size a monitor can see, which C.3 asks for. A ramp that is not a
straight line. A monitor that corrects for a source clock that is off.

### The two paths chain

A `ReorderPath` and a `LatencyPath` stand in a row with no code between
them. Each delivery of the first is sent through the second at the instant
the first released it.

```python
for held in reorder_path.send(at_s, message):
    arrived = latency_path.send(held.arrived_s, held.message)
```

`packages/twinflow-sensors/tests/test_transport_chain.py` runs the day of
six sensors through both, at seed 11, with the two faults and the two
monitors of the sections above.

| Day           | Out of order | Slowed | Reorder alarms       | Latency alarms         |
| ------------- | ------------ | ------ | -------------------- | ---------------------- |
| No fault      | 0            | 0      | none                 | none                   |
| Reorder fault | 63           | 0      | hour 6.5 and hour 14 | none                   |
| Latency fault | 0            | 288    | none                 | one, in the onset step |
| Both faults   | 63           | 288    | hour 6.5 and hour 14 | one, in the onset step |

With both faults, each monitor reads what it reads of its own fault alone.
Latency moves an arrival and not its place, so the same messages are out of
order. The latency path draws once a send, and the messages of one step
carry one timestamp, so the latencies of a step are the same set whichever
message takes which. Each path keeps its own answer key.

A message the reorder path holds is late by the hold. Flushed at the end of
its step, a held message is released at the instant it was sent, and a
listener reads no latency in it. Carried to the next step, it waits a
quarter of an hour. On the day with the reorder fault alone and nothing
flushed, 33 messages do, and the latency monitor alarms seven times with no
latency fault acting.

## An edge node loses its connection

Two fault classes of `docs/design/variability-and-faults.md` C.4 take the
connection of an edge node away. F-DEV-DROP is a device that loses its
connection: a sample gap, an NDEATH from the will, and no NBIRTH until the
node returns. F-DEV-CRASHLOOP is a device that reboots over and over: an
NBIRTH after each boot, with a `bdSeq` that goes up on each CONNECT and
starts again after 255.

`down_windows` turns one instance into the stretches its edge node has no
connection. It runs before the clock starts, and every draw the instance
takes is taken there.

```python
from twinflow.rng import generator_for
from twinflow.sensors import (
    LINK_FLAP_MODE_ID,
    WATCHDOG_RESET_MODE_ID,
    FaultInstance,
    down_windows,
)


def streams(stream):
    return generator_for(stream, base_seed=11)


flap = FaultInstance(
    "F-DEV-DROP.0001",
    LINK_FLAP_MODE_ID,
    6 * 3600.0,
    18 * 3600.0,
    (("mean_down_s", 1800.0), ("mean_up_s", 3600.0)),
)
windows = down_windows(flap, streams, until_s=24 * 3600.0)
[(round(window.down_s), round(window.up_s)) for window in windows]
# [(21600, 24015), (38179, 41101), (45158, 45398),
#  (51612, 53006), (55565, 57832), (58077, 60639)]

loop = FaultInstance(
    "F-DEV-CRASHLOOP.0001",
    WATCHDOG_RESET_MODE_ID,
    0.0,
    None,
    (("boot_time_s", 45.0), ("crash_period_s", 600.0), ("jitter_s", 30.0)),
)
crashes = down_windows(loop, streams, until_s=1800.0)
[(round(window.down_s), round(window.up_s)) for window in crashes]
# [(16, 61), (622, 667), (1202, 1247)]
```

A `link_flap` instance is F-DEV-DROP. The node loses its connection at the
onset, stays down for an exponential time with the mean `mean_down_s`, stays
up for one with the mean `mean_up_s`, and so on until the instance clears. A
`watchdog_reset` instance is F-DEV-CRASHLOOP. Crash `k` falls at the onset
plus `k` times `crash_period_s`, plus a jitter from zero to `jitter_s`, and
the node is back `boot_time_s` later. No window starts at or after
`until_s`, and a window still open when its instance clears ends there.

A `DroppingEdgeNode` drives one `CatalogEdgeNode` through the windows. The
caller owns the clock, sets it to `next_change_s`, and calls `change`.

```python
from twinflow.sensors import DroppingEdgeNode

driver = DroppingEdgeNode(node, windows)
heard = list(driver.start())  # the NBIRTH and each DBIRTH

while driver.next_change_s is not None and driver.next_change_s <= at_s:
    clock.advance_to(SimInstant(int(driver.next_change_s * 1_000)))
    change = driver.change()
    change.up  # False for a loss, True for a return
    heard.extend(change.messages)

taken = driver.sample(context)  # a step with no message while the node is down
driver.ground_truth()
```

On a loss the session closes with nothing published, and `change` hands
back the will the session registered at its last CONNECT. That will is the
NDEATH a server publishes for the node, and it carries the `bdSeq` of the
NBIRTH before it. On a return the node connects again, which takes the next
`bdSeq`, and `change` hands back its birth certificates. While the node is
down `sample` takes every sample that is due and sends none: the step has
no message, each outcome is `unsent`, and `step.unsent` counts the devices
with one. Nothing here stores a sample for later.

`packages/twinflow-sensors/tests/test_connection_faults.py` holds the
figures below, at seed 11.

- Over 30 days, a link with a `mean_up_s` of 3,600 and a `mean_down_s` of
  300 is down for 691 windows that last 292.2 s on average. That is 7.79% of
  the month, where the two means give 7.69%.
- A day of six vibration sensors below one node, sampled each quarter of an
  hour, with the link of the example above. The six windows cover 13 of the
  96 steps. A host application hears 498 DDATA where a clean day has 576,
  and 6 NDEATH, 7 NBIRTH, and 42 DBIRTH. It marks the node offline at each
  death and online at each birth, ignores no death, asks for no rebirth, and
  ends the day holding `bdSeq` 6.
- A crash loop of 300 crashes, with the parameters of the example above.
  The node connects 301 times. Its NBIRTH carry `bdSeq` 0 to 255 and then 0
  again, and each NDEATH carries the `bdSeq` of the NBIRTH before it. The
  host ignores no death and ends holding 44, which is 300 less 256.

The last figure is the behavior row VG-VAR-10 of the design's validation
table names. The row stays `PENDING`: the test runs on the session model
with no broker, and the test delivers the will.

A sample a node does not send takes its draw all the same. Rule R6 of
`docs/design/variability-and-faults.md` C.1 has a fault gate a publish and
never change the draws a stream takes. On the day above, every DDATA the
host hears carries the metrics of the clean day's DDATA of that instant,
and the 78 the node did not send are in its counters as dropped.

Six things here are modeling assumptions of this package, and the section
on the boot record below lists four more. The design's
mapping table lists five modes and three classes in its dropped connections
row and does not pair them, and `link_flap` is taken as a mode of
F-DEV-DROP. A link that flaps is down from the onset of its instance. The
jitter of a crash is uniform. The will is published at the instant the
connection is lost, with no wait for a server to notice. A window still
open when its instance clears ends at the clear. A node in a crash loop
samples through its boot time as a node with a lost link does, where a
device that is restarting may take no sample at all.

Not built: `n_devices` and `correlated`, the two parameters that spread one
F-DEV-DROP instance over a fleet. The step onset of F-DEV-DROP. The
configuration a reboot resets, since a node has none. The deadband memory
of a device, which a reboot would lose and the driver keeps. A node with a
primary host application.

### A node that reboots keeps a boot record

`docs/design/iot-fleet.md` 5.9 has a device report at every boot why it
reset, and 4.3 lists the key fields of that record. A `BootLog` keeps the
counts of one device, and a `BootRecord` is one boot.

```python
from twinflow.sensors import BootLog, ResetReason

log = BootLog("line-01")
log.boot(0.0, ResetReason.POWERON)
for crash in range(1, 6):
    at_s = 100.0 * crash
    boot = log.boot(at_s, ResetReason.TASK_WDT, reset_at_s=at_s - 20.0)

boot.boot_count  # 6
boot.uptime_before_reset_s  # 80.0
boot.crash_loop_count  # 1
log.in_crash_loop  # True
boot.record()["reset_reason"]  # "task_wdt"
```

`ResetReason` has the sixteen reasons 5.9 lists. The log counts the boots
from 1, the boots whose reason is `brownout`, and the crash loops the
device has entered. The rule of a crash loop is the one 5.9 gives the
fleet: at least `crash_loop_threshold` boots with a reason of the fault set
inside `crash_loop_window_s`. The defaults are those of the `crash_loop`
block of 6.4: five boots, 600 s, and the reasons `panic`, `int_wdt`,
`task_wdt`, `wdt`, `brownout`, and `cpu_lockup`. `record()` is a mapping
with the eleven key fields of 4.3. Its `ota_pending_verify` is null, its
`free_heap_min_bytes` is what the caller gave the boot, or null, and its
firmware version, firmware hash, and OTA slot are what the caller gave the
log, or null.

A `DroppingEdgeNode` keeps a log for its node. `start(at_s)` is a boot with
the reason `poweron`. The return from a `watchdog_reset` window is a boot
with the reason `task_wdt`: the reset is the start of the window, the boot
is its end, and `change().boot` is the record. The return of a link that
flapped is no boot, since the node kept running. `driver.boots` holds the
records so far, and `DroppingEdgeNode(node, windows, boot_log=log)` counts
in a log the caller built.

`packages/twinflow-sensors/tests/test_connection_faults.py` holds the
figures below, at seed 11.

- The crash loop of 300 crashes above, with a period of 600 s. The node
  boots 301 times and is up for between 15.963 s and 580.853 s before each
  reset. Its `crash_loop_count` stays 0: crashes 600 s apart are never five
  inside 600 s.
- A crash every 100 s with a boot of 20 s and a jitter of 10 s, from hour 6
  to hour 7. The node crashes 36 times and counts one crash loop, at its
  sixth boot, 423.947 s after the onset.
- A crash every 150 s with a boot of 45 s and a jitter of 30 s, over the
  same hour. Four periods are the 600 s of the window, so the jitter of
  each crash decides whether the window holds four fault boots or five. The
  node enters a crash loop four times in one fault, at its boots 6, 9, 16,
  and 18.

`tests/test_crash_loop_forensics.py`, at the root of the repository, hands
the boots to `twinflow.fleet`. It runs a day of two nodes from
`scheduled_fleet`. The node `line-01` has the loop of 100 s from hour 6 to
hour 7, and `line-02` has a loop of 600 s from hour 12 to hour 18. Each
boot record becomes an `iot.device.boot.v1` event of the fleet package, 74
in the day. The test gives each event a firmware version, a firmware hash,
and an OTA slot, which the event needs and a node of this package does not
have. The registry of the fleet ends the day holding 37 boots for each
node, one crash loop for `line-01`, and none for `line-02`.

`CrashLoopDetector` of `twinflow.fleet` holds the same rule on the fleet
side. It raises one signal in the day, for `line-01` at 22,023.947 s, on
five fault boots since 21,625.321 s. That is the boot the node counts its
own loop at.

An `UptimeMonitor` is the uptime monitor C.4 names for the class. It reads
the boot records and no answer key.

```python
from twinflow.sensors import UptimeMonitor

uptimes = UptimeMonitor(limit_s=3_600.0)
seen = uptimes.observe(boot)
seen.short  # the boot reports an uptime under the limit
seen.alarm  # an UptimeAlarm at the first short boot of a run of them
```

A boot that reports an uptime under `limit_s` is short. The first short
boot raises one alarm, and no other is raised until a boot of the device
reports an uptime at or over the limit. A boot that reports no uptime is
not short. C.4 gives the monitor no rule and no limit, so the rule is a
modeling assumption of this package and the caller gives the limit.

The test scores the rule, the births chart, and the uptime monitor with
the accountant of the fleet, from the answer key the run wrote. A fault
shows at its first crash.

| Detector                               | Loop of 100 s on `line-01`      | Loop of 600 s on `line-02`        |
| -------------------------------------- | ------------------------------- | --------------------------------- |
| Rule of 5.9 on the boot records        | 418.626 s after the fault shows | missed                            |
| Births chart, limit two births an hour | 215.374 s after the fault shows | 1,233.635 s after the fault shows |
| Uptime monitor, limit one hour         | 121.97 s after the fault shows  | 637.818 s after the fault shows   |

The rule finds a loop only when five crashes fit inside 600 s. C.4 gives
F-DEV-CRASHLOOP the parameter `crash_period_s` and sets no value for it, so
a loop slower than the rule is a fault of the class that the rule does not
raise. The births chart raises both, and it is ahead of the rule on the
fast loop, since three births in an hour come before five boots do.

The uptime monitor is the first of the three on both loops. It alarms at
the third boot of each node, the second after a crash: the first crash ends
an uptime of hours, and the second ends one of 81.97 s on `line-01` and of
547.818 s on `line-02`. No detector of the three raises an alarm that no
fault answers. The day has no node that restarts for another reason, such
as an update, and such a restart inside an hour of a boot would raise the
monitor.

Four things here are modeling assumptions. 4.3 names `crash_loop_count`
and no rule for it: it rises by one at the boot that makes the rule true
when the boot before it did not. A boot with a reason outside the fault set
does not count toward the rule and does not end a loop. A crash of
`watchdog_reset` reports `task_wdt`, one of the three watchdog reasons of
5.9. And `uptime_before_reset_s` is null on the first boot of a log.

The list of reasons is the list of 5.9. The ESP-IDF page that section
takes it from was not read for this module, and VG-IOT-13, which holds the
list to that page, is not run.

Not built: a message that carries the boot record, so a caller reads
`driver.boots` and hands the records to a monitor. The brownout model of
5.9, so no node here reports a
`brownout` reset, and `brownout_crash_loop`, the crash loop mode of 5.12
that needs it. The section below has the two modes that report a heap
figure.

### A panic loop reports a heap figure, and a leak makes it fall

5.12 lists `panic_loop` and `heap_leak` among the crash loop modes of
F-DEV-CRASHLOOP. 5.9 tells the two apart by `free_heap_min_bytes`, the
low-water mark of the heap a boot reports: flat across the boots of a code
defect, and falling across the boots of a leak. Both modes crash as
`watchdog_reset` does, on the same three parameters, and each boot after a
crash reports the reason `panic`.

```python
from twinflow.sensors import HEAP_LEAK_MODE_ID, FaultInstance, down_windows

leak = FaultInstance(
    "F-DEV-CRASHLOOP.0001",
    HEAP_LEAK_MODE_ID,
    0.0,
    None,
    (
        ("boot_time_s", 45.0),
        ("crash_period_s", 600.0),
        ("free_heap_min_bytes", 40_000),
        ("heap_drop_bytes", 2_000),
        ("heap_jitter_bytes", 0),
        ("jitter_s", 0.0),
    ),
)
[window.free_heap_min_bytes for window in down_windows(leak, streams, until_s=2400.0)]
# [40000, 38000, 36000, 34000]
```

| Parameter             | Mode        | What it is                                                   |
| --------------------- | ----------- | ------------------------------------------------------------ |
| `free_heap_min_bytes` | both        | The figure the first crash reports, at least 0               |
| `heap_jitter_bytes`   | both        | Half the width of a uniform draw each crash adds, at least 0 |
| `heap_drop_bytes`     | `heap_leak` | The fall from one crash to the next, above 0                 |

Crash `k`, counted from 0, reports `free_heap_min_bytes` less `k` times
`heap_drop_bytes`, plus a draw between minus and plus `heap_jitter_bytes`,
as a whole number of bytes and never under zero. The draw is one a crash
from `fault_stream("F-DEV-CRASHLOOP", instance_id, "heap")`, and none when
the jitter is 0. The crashes take their own draws from the stream a
`watchdog_reset` instance uses, so the three modes of one instance crash at
the same instants.

`DownWindow.free_heap_min_bytes` holds the figure, and is `None` for a
window of `watchdog_reset` or `link_flap`. A `DroppingEdgeNode` hands it to
`BootLog.boot(at_s, reason, reset_at_s=..., free_heap_min_bytes=...)`, and
the `BootRecord` and its `record()` carry it.

`packages/twinflow-sensors/tests/test_connection_faults.py` holds the
figures below, at seed 11.

- A panic loop of ten crashes with a `heap_jitter_bytes` of 500 reports
  figures from 39,568 to 40,420 bytes.
- A leak of the same instance reports the same ten figures, each less
  2,000 bytes for every crash before it.
- A leak with a period of 100 s enters the crash loop of the boot rule at
  its sixth boot, at 22,023.947 s, the boot and the instant of the
  watchdog loop above.

`tests/test_heap_exhaustion_forensics.py`, at the root of the repository,
hands the boots of both modes to the heap exhaustion rule of
`twinflow.fleet`. The README of that package has what the rule finds.

Five things here are modeling assumptions. The design names the two modes
and gives neither a parameter past the three of the class: the three heap
parameters are this module's. The scatter is uniform. The figure does not
fall under zero. The fall is the same at every crash and no allocator is
modeled, so nothing here says why a low-water mark would fall from one
boot to the next. And both modes report `panic`: 5.9 gives that reason
for heap exhaustion, and gives `panic_loop` none.

Not built: `brownout_crash_loop`, the fourth crash loop mode of 5.12,
which needs the brownout model of 5.9.

### Two monitors tell a silent node and a node born too often

C.4 names a fleet-health heartbeat timeout and a message-gap monitor for
F-DEV-DROP, and a births-per-hour chart, an uptime monitor, and a
configuration compliance audit for F-DEV-CRASHLOOP. `MessageGapMonitor` and
`BirthRateMonitor` are the second and the third of those five. Each reads
the arrivals a listener has and no answer key. The fourth is the
`UptimeMonitor` of the section above, which reads boot records.

```python
from twinflow.sensors import BirthRateMonitor, MessageGapMonitor

gaps = MessageGapMonitor(limit_s=1_350.0)
births = BirthRateMonitor(limit=2)

for message in heard:
    gaps.observe(at_s, message)  # a MessageGapAlarm when it ends a long silence
    born = births.observe(at_s, message)  # None for anything but an NBIRTH
    born.births  # the NBIRTH messages of the node in the last hour
    born.alarm  # a BirthRateAlarm when the count goes over the limit

gaps.check(at_s)  # the alarms of the nodes silent for longer than the limit
```

The gap monitor keeps the instant of the last message heard from each edge
node. A silence longer than `limit_s` raises one alarm, at the first `check`
that finds it, or at the arrival that ends it when no check came first. A
silence shows only as time passes, so the caller calls `check` on its own
schedule and an alarm is as late as that schedule makes it. An NDEATH is not
a message from the node, since a server publishes it from the will, so it
ends no silence and raises no alarm.

The births chart counts the NBIRTH messages of each edge node that arrived
in the last `window_s`, an hour unless the caller gives another. It raises
one alarm when the count goes over `limit`, and no other until an NBIRTH
finds the count back at or under it. C.4 gives neither monitor a limit, so
the caller gives both.

`tests/test_connection_detection.py`, at the root of the repository, runs
both on the day of six sensors above and hands the alarms to the accountant
of `twinflow.fleet`. The gap monitor has a limit of 1,350 s, one and a half
steps, and is checked once a step. The births chart has a limit of two
births an hour.

| Day                                | Gap monitor                            | Births chart                            |
| ---------------------------------- | -------------------------------------- | --------------------------------------- |
| Clean                              | no alarm                               | no alarm                                |
| Link that flaps, hour 6 to hour 18 | first alarm 900 s after the first drop | no alarm                                |
| Crash loop, hour 6 to hour 12      | no alarm                               | one alarm 1,231 s after the first crash |

Each monitor catches its own fault and misses the other. A boot of 45 s is
no silence to a monitor with a limit of 1,350 s, and the link comes back six
times in twelve hours and never three times in one.

On the day of the flapping link the gap monitor alarms five times for six
windows. The third window lasts 239 s and falls between two steps, so
nothing shows. The fourth opens and closes between two checks, and its alarm
comes with the birth that ends it. The accountant gives a fault one alarm:
it scores the first a true positive and the four that follow as false
positives, though each falls inside a window of the fault.

Not built: the fleet-health heartbeat timeout, which is a part of fleet
health. The configuration compliance audit, since a node has no
configuration.

## The clock of an edge node drifts

A payload carries the time its edge node believes, and that clock is not
the clock of the run. `docs/design/variability-and-faults.md` B.11 gives a
device clock a skew drawn once from `normal(0, 12)` parts per million, and
C.4 makes F-DEV-CLOCKDRIFT an extreme value of the same mechanism: a clock
that gains or loses until a resync steps it back.

`clock_trajectory` turns a skew, a resync period, and the clock faults of
one node into the offset of its clock from sim time. It runs before the
clock starts and takes no draw. The one draw of a clock is its skew, which
`provision_skew_ppm` takes.

```python
from twinflow.kernel import SimClock, SimInstant
from twinflow.rng import generator_for
from twinflow.sensors import (
    CLOCK_DRIFT_MODE_ID,
    DeviceClock,
    FaultInstance,
    clock_trajectory,
    provision_skew_ppm,
)


def streams(stream):
    return generator_for(stream, base_seed=11)


skew_ppm = provision_skew_ppm(streams, "line-01")
fault = FaultInstance(
    "F-DEV-CLOCKDRIFT.0001",
    CLOCK_DRIFT_MODE_ID,
    6 * 3600.0,
    12 * 3600.0,
    (("skew_ppm", 5000.0), ("resync_interval_s", 7200.0), ("auth_tolerance_s", 30.0)),
)
trajectory = clock_trajectory(
    until_s=86400.0, skew_ppm=skew_ppm, resync_interval_s=3600.0, faults=[fault]
)
print(round(skew_ppm, 3))
print([(step.at_s / 3600, round(step.step_s, 3)) for step in trajectory.steps[4:9]])
print(round(trajectory.crossings[0].crossed_s, 2))

run = SimClock(tick_hz=1_000)
believed = DeviceClock(run, trajectory)
run.advance_to(SimInstant(7 * 3600 * 1_000))
print(int(run.now()), int(believed.now()), believed.epoch())
```

```text
18.864
[(5.0, -0.068), (8.0, -36.068), (10.0, -36.0), (12.0, -36.0), (13.0, -0.068)]
27586.42
25200000 25218068 5
```

The clock of `line-01` gains 18.864 parts per million, which is 68 ms
between two hourly resyncs. From hour 6 it gains 5,000 parts per million and
resyncs every two hours, so each resync takes 36 s out. The first one, at
hour 8, also takes out the 68 ms the clock gained in the hour before the
onset. The offset reaches the tolerance of 30 s at 27,586.42 s, which is
5,986.42 s after the onset. That instant is the answer key C.4 asks for.

| Mode               | Parameter  | What it does to the clock                                                                   |
| ------------------ | ---------- | ------------------------------------------------------------------------------------------- |
| `clock_drift_ppm`  | `skew_ppm` | Sets the skew from the onset to the clear, in place of the device's                         |
| `clock_step`       | `jump_s`   | Steps the clock once at the onset, and the next resync takes it out                         |
| `sntp_unreachable` | none       | Takes no resync from the onset to the clear, so the clock runs on at the skew of the device |

The first two modes may give `resync_interval_s`, the resync period of the
node while the instance is active, counted from the onset. Each of the
three may give `auth_tolerance_s`, and the trajectory then holds the instant
the size of the offset first reaches it, or None when a resync, the clear,
or the end of the run comes first.

A node that cannot reach its time server keeps the skew it has. With a
`sntp_unreachable` instance from hour 6 to hour 18, the clock of `line-01`
goes thirteen hours with no resync, since the one at the instant of the
onset is not taken. It is 883 ms ahead when the resync at the clear takes
that out.

Every resync and every step of a fault opens the next clock epoch, which is
the `clock_epoch_id` of `docs/design/iot-fleet.md` 4.4. A change of skew
opens none. Inside one epoch the reading never goes back.

A `DeviceClock` lays a trajectory over the clock of the run. It has the
members of the `Clock` port, so an `EdgeNodeSession` takes it and stamps
its payloads with the believed time. `catalog_fleet` takes a clock for each
edge node, so one node drifts and the next does not. A `DeviceClock` is not
a `Clock` by contract: at the resync of a clock that ran fast its reading
goes back, which the port forbids.

Over 2,000 clocks at seed 11 the skews have a mean of -0.204 parts per
million and a standard deviation of 12.05.

Not built: the `wiener` term of B.11, which the design gives no size. The
mode `rtc_corrupt`. The backoff of an SNTP client: after the clear of a
`sntp_unreachable` instance the node takes its next resync on its own
period. A residual at a resync. The
time gate, and anything a token or a certificate does with the clock, so
`auth_tolerance_s` is read for the answer key alone. The
`iot.device.clock.v1` event.

### A record carries the time its node believes

`docs/design/iot-fleet.md` 4.4 gives a reading two fields for a clock that
drifts: `device_ts`, the device's own clock, and `clock_epoch_id`, the
stretch between two resyncs. An edge node whose clock is a `DeviceClock`
writes both. `DeviceClock.stamp(device_id)` returns the time the clock
reads now and the clock epoch under the id of the device, and the node
hands that stamp to each device it samples.

```python
stamp = believed.stamp("m01-vib")
# ClockStamp(device_ts=904.5, clock_epoch_id="m01-vib:0")
reading = reading_record(
    observed, device_id="m01-vib", channel_id="velocity", uns_path=path, seq=0, stamp=stamp
)
```

The time of the stamp is the timestamp the session writes on the DDATA at
that instant, so the record and the message agree. The answer-key record of
the sample takes the same stamp and adds `sim_ts`, the sim time the sample
was taken at: how far the clock was off is part of the answer key and is
in no reading. The model is still sampled at sim time. A clock that is off
moves what a record says and not what was measured.

A node on the clock of the run stamps nothing, and its records carry sim
time and no `clock_epoch_id`.

`reading_order_key` is the key 4.4 orders the readings of one channel by:
the device, the clock epoch, and the device time. Two things make it more
than a sort on `device_ts`:

- A clock stepped back reads one time twice. On a day with a step back of
  1,800 s at hour 6 and a resync at hour 12, the 96 readings of one sensor
  carry 94 distinct times, and a sort on the time alone puts them out of
  the order they were taken in. The key keeps that order.
- A `clock_epoch_id` is text that ends in a count. As text, epoch 10 sorts
  straight after epoch 1. The key reads the count as a number.

`packages/twinflow-sensors/tests/test_clock_records.py` holds these, and
holds INV-CLK-1 and INV-CLK-2 of the design over drawn clocks: `device_ts`
never goes back inside one clock epoch, and a step between two readings
puts them in two epochs.

Not built: `ingest_ts`, `replayed`, and `buffer_latency_s`, which a gateway
and a buffer write. INV-CLK-3, which is about a record held through an
outage. A `clock_epoch_id` on the JSON mirror, which no Sparkplug message
gives the gateway.

### Two monitors tell a clock that is off from the arrivals

C.4 names three detectors for F-DEV-CLOCKDRIFT: a timestamp-delta control
chart, an auth-failure rate chart, and the monotone-clock invariant on
ingest order. `TimestampDeltaMonitor` is the first and
`TimestampOrderMonitor` the third. Each reads the topic and the source
timestamp of a message and the instant it arrives, and no answer key.

```python
from twinflow.sensors import TimestampDeltaMonitor, TimestampOrderMonitor

chart = TimestampDeltaMonitor(lower_s=-0.0775, upper_s=0.0931, epoch_ms=EPOCH_MS)
order = TimestampOrderMonitor()
for delivery in deliveries:
    seen = chart.observe(delivery.arrived_s, delivery.message)
    back = order.observe(delivery.arrived_s, delivery.message)
```

The delta of an arrival is its instant less its source timestamp: the
latency of the path less the offset of the clock. The chart raises one alarm
when the delta of an edge node leaves its two limits, and no other until a
delta is back inside. The order monitor raises one alarm for each message
stamped before the message that arrived ahead of it from the same node.

The caller gives the limits. `tests/test_clock_detection.py` sets them as a
control chart does, from a clean day: six vibration sensors below one node
at seed 11, a clock with the skew its seed draws, a resync every hour, and
the latency path. The individuals chart of `twinflow.lss` sets the limits
from the deltas of the first day, and the monitors read the second.

| Limits from the first day      | Lower    | Upper   | Clean second day              |
| ------------------------------ | -------- | ------- | ----------------------------- |
| Moving range, the usual method | -20.2 ms | 35.8 ms | 198 of 582 outside, 53 alarms |
| Standard deviation of the day  | -77.5 ms | 93.1 ms | none outside, no alarm        |

Limits from the moving range are too tight for a clean clock. The six
messages of a step carry one timestamp, so most moving ranges are the gap
between two latencies, and the offset of a healthy clock goes from zero to
68 ms and back each hour. The rows below use the second pair of limits.

| Fault on the second day, hour 6 to hour 18 | Timestamp-delta chart                            | Order monitor             |
| ------------------------------------------ | ------------------------------------------------ | ------------------------- |
| None                                       | no alarm                                         | no alarm                  |
| Skew of 200 parts per million              | alarms at the first message it stamps            | no alarm                  |
| Skew of -200 parts per million             | the same, above the upper limit                  | no alarm                  |
| Skew of 60 parts per million               | alarms 900 s after that message                  | no alarm                  |
| Step of 45 s, forward or back              | one alarm, at the message of the onset           | no alarm                  |
| Step back of 1,800 s                       | one alarm, at the message of the onset           | one alarm, 900.051 s back |
| No time server                             | alarms 1,800 s after the first message it stamps | no alarm                  |

With a skew of 200 parts per million the chart alarms twelve times, once an
hour: each resync brings the delta back inside the limits and the next
quarter of an hour takes it out. The accountant of `twinflow.fleet` gives a
fault one alarm. It scores the first a true positive and the eleven that
follow as false positives, though each falls while the fault acts.

A skew of 5,000 parts per million with a tolerance of 30 s reaches the
tolerance 5,986 s after its onset. The chart alarms 5,086 s before that.

A node with no time server keeps the 18.864 parts per million of its
device. The first message it stamps differently is the message of the
onset, since a clean node resyncs at that instant. The chart alarms 1,800 s
later, when the clock is 102 ms ahead. It alarms twice more in the half
hour that follows, while the offset is near the limit and one long latency
brings a delta back inside. One missed resync is enough for the chart: an
instance that clears after an hour raises two alarms. With a tolerance of
half a second the offset reaches the tolerance 22,905 s after the onset,
which is 21,105 s after the first alarm.

A path that slows moves the chart too, with a clock that is right. The path
can only add to a delta, and it adds a different amount to each message, while
the clock moves every delta alike. `window` has the chart plot the smallest
delta of the last arrivals in place of each one. A step of a node sends its
readings together, and one slow message holds back those behind it, so a window
one longer than the messages of a step keeps one blocked step from an alarm.
`ListenerLimits` takes it as `delta_window`. The default is 1.

`tests/test_scheduled_fleet_scoring.py` compares the two on two nodes of six
sensors, over ten seeds of a clean day and of a day with one fault of each node
class:

| Window | Chart alarms, ten days with faults | Chart alarms, ten clean days | Clock step found within a step |
| ------ | ---------------------------------- | ---------------------------- | ------------------------------ |
| 1      | 122                                | 48                           | 9 of 10                        |
| 7      | 31                                 | 0                            | 10 of 10                       |

Over 30 clean days of the same two nodes, under limits fitted on the day before,
the chart alarms 100 times with a window of 1 and not at all with a window of 7.
`tests/test_clean_scenario.py` holds both counts.

The window has a price. A clock that jumps 45 s back is found 900 s later than
with a window of 1, since the window has to fill with its messages. A clock
that jumps 45 s ahead is found at the same message.

The chart does not say which mode it caught. The test tells the accountant
that a guess of `clock_drift_ppm` may stand for `clock_step` and for
`sntp_unreachable`. Without that word a fault of either mode is scored a
miss and each of its alarms a false positive.

Three signatures are shared with other faults, and no monitor here tells
them apart:

- A reorder fault that carries a message to the next step sends a
  timestamp back with a true clock. On the day of
  `packages/twinflow-sensors/tests/test_clock_monitors.py` the order
  monitor alarms 26 times.
- A clock that loses 200 parts per million reads as a slow uplink. The
  latency monitor alarms once on it with no latency fault acting, and stays
  silent on a clock that gains as much.
- The delta is latency less offset, so a latency fault moves the chart as
  well. A slow uplink of four times the median raises eight alarms on the
  chart in three hours, with a clock that is right. The figure is from
  `packages/twinflow-sensors/tests/test_scheduled_node_run.py`.

Not built: the auth-failure rate chart, since nothing mints a token or
checks a certificate. Limits the chart sets for itself. A rule past a point
outside the limits.

## Three records are published payloads

Three of the records this package makes have a schema under `schemas/`,
beside the one of the reading. Each lists the key fields
`docs/design/iot-fleet.md` gives its event, and `schemas/registry.yaml`
names all three.

| Record                               | Schema                                 | Event of the design       |
| ------------------------------------ | -------------------------------------- | ------------------------- |
| `BootRecord.record()`                | `schemas/iot/device_boot/v1.json`      | `iot.device.boot.v1`      |
| `FaultGroundTruth.injected_record()` | `schemas/iot/fault_injected/v1.json`   | `iot.fault.injected.v1`   |
| `NodeDetection.record()`             | `schemas/fleet/fault_detected/v1.json` | `fleet.fault.detected.v1` |

Every key of a record is present on every record, and a figure nobody
reported is null. A schema refuses an unknown key.

`FaultGroundTruth.as_record()` is the row a run directory holds, and it is
not the event: it has the end of the fault and where the instance came
from as well. `injected_record()` leaves those two out.

A `BootLog` refuses a firmware hash that is not 64 lowercase hexadecimal
characters, an OTA slot that is not `a` or `b`, and an empty firmware
version, so that no record it makes is one the schema refuses.

`tests/test_fault_event_schemas.py`, at the root of the repository, runs
one day of two edge nodes with a sensor fault and five node faults, and
holds that every boot record, every injected record, and every detection
record of the day is one its schema takes.

A schema can not say three things, and the test holds them for the records
of that day: a fault shows no earlier than it starts, an evidence window
ends no earlier than it starts, and an alarm comes no earlier than its
window ends.

Not built: the event envelope of each, and a message that carries one. A
schema for `iot.fault.cleared.v1`: the design names `cleared_by` and gives
it no values. The other subjects section 4.10 of the fleet design counts,
and the test INV-SCH-1 that counts them.

## Determinism

Two runs at one seed are byte-identical, and the properties that make that true
are structural rather than conventions:

- The clock is injected. `SimClock` is passed in and read through `now()`;
  nothing here can reach a wall clock.
- The bit generator is injected. `twinflow.rng.generator_for` is the only
  sanctioned way to build one, and this package only ever receives it.
- No collection whose iteration order reaches an emitted value is a set. Alias
  assignment sorts metric names byte-wise over their UTF-8 encoding, and
  inventory aggregates are emitted in sorted order, so a second process with a
  different `PYTHONHASHSEED` produces the same alias table and the same payload.
- The read rate is drawn from a **scaled beta**, whose support already is
  `[0, 1]`. A clamped normal would pile probability mass exactly on 1.0, and a
  portal that reads every tag on a measurable fraction of windows would be an
  artifact of the sampler rather than a property of the dock.

## Sparkplug B

The session implements the v3.0.0 statements ARCHITECTURE.md section 5.1 and
`docs/design/iot-fleet.md` 5.4 restate: the topic form, NBIRTH with `bdSeq` at
`seq` 0, DBIRTH establishing the alias table, NDATA and DDATA by alias with the
name excluded, NDEATH registered as the will at CONNECT, DDEATH below a live
node, and `seq` wrapping to zero after 255.

`wire` encodes a payload as protobuf, from the schema the specification
prints. A data message leaves the datatype off its metrics, so the codec is
given the datatype each alias was born with:
`encode_payload(message.payload, datatypes=session.datatypes())` on the edge
node, and `decode_payload(wire, datatypes=host.datatypes(group_id, edge_node_id))`
on the host. A birth carries its datatypes and needs no table.

The package is not certified. Gates VAL-GATE-SPARK-001 and
VAL-GATE-SPARK-002 name the Eclipse Technology Compatibility Kit as their
arbiter and that suite has not been run against this code. [API.md](API.md)
states exactly what is claimed and what is still owed, because a package that
implies conformance it has not demonstrated is worse than one that claims
nothing.

### The host application hears the edge nodes

`HostAppSession` is the other end of the session: the Sparkplug Host
Application. It says whether it is online with STATE messages, keeps the state
of each edge node and device from what they publish, checks the order of what
it hears, and asks for a rebirth when it cannot trust what it holds. Like the
edge node session it holds no MQTT client. Each method returns what a client
would send, and `receive` takes what a client was delivered.

```python
from twinflow.kernel import SimClock, SimInstant
from twinflow.sensors import DataType, EdgeNodeSession, HostAppSession, MetricSpec

EPOCH_MS = 1_767_225_600_000  # 2026-01-01T00:00:00Z
clock = SimClock(tick_hz=1_000)

host = HostAppSession(host_id="scada-01", clock=clock, epoch_ms=EPOCH_MS)
connect = host.connect()
connect.will.topic, connect.will.payload
# ('spBv1.0/STATE/scada-01', b'{"online":false,"timestamp":1767225600000}')
host.subscribe()
# ('spBv1.0/STATE/scada-01', 'spBv1.0/#')
host.birth().payload
# b'{"online":true,"timestamp":1767225600000}'
```

The session runs in the order the specification gives, and a step out of order
raises. The will is the death certificate, stamped with the instant of the
CONNECT. The birth is the first message the host publishes, and it repeats the
timestamp of the will. When the host is delivered a STATE on its own topic that
says it is offline, `receive_state` returns the birth to publish again.

```python
edge = EdgeNodeSession(
    group_id="twinflow:dc-01:receiving",
    edge_node_id="inbound-line-01",
    clock=clock,
    devices={"portal-03": (MetricSpec(name="read_rate", datatype=DataType.Float, unit="1"),)},
    epoch_ms=EPOCH_MS,
)
edge.connect()
for message in (edge.node_birth(), edge.device_birth("portal-03")):
    host.receive(message)

lost = edge.device_data("portal-03", {"read_rate": 0.91})
late = edge.device_data("portal-03", {"read_rate": 0.97})
host.receive(late)                       # () : held, not processed
node = host.node("twinflow:dc-01:receiving", "inbound-line-01")
node.held, node.reorder_deadline - EPOCH_MS
# (1, 2000)

clock.advance_to(SimInstant(2_000))
(request,) = host.poll()
request.topic, [(m.name, m.value) for m in request.payload.metrics]
# ('spBv1.0/twinflow:dc-01:receiving/NCMD/inbound-line-01', [('Node Control/Rebirth', True)])
```

A message that is not the next one by `seq` is held and starts the reorder
timer. If the missing message arrives inside the timeout, the held ones are
taken in order and the timer stops. If the timer runs out, `poll` or the next
`receive` returns one rebirth request, and what the node sends before its next
NBIRTH is dropped. The host never processes a message out of order, which the
specification leaves to the application. The two-second default is a choice of
this package: the specification asks for a timeout that can be configured and
fixes no value.

The host also asks for a rebirth when a message arrives for a node it holds no
NBIRTH for, for a device it holds no DBIRTH for, or naming a metric or an alias
no birth declared.

What it keeps follows the deaths it hears:

| Message                                        | What the host does                                                      | Dated by                |
| ---------------------------------------------- | ----------------------------------------------------------------------- | ----------------------- |
| NDEATH with the `bdSeq` of the NBIRTH it holds | Node and its devices go offline; the metrics of their births go `STALE` | The host's own clock    |
| NDEATH with another `bdSeq`, or a second one   | Nothing changes                                                         | Not applied             |
| DDEATH                                         | That device goes offline; the metrics of its DBIRTH go `STALE`          | The payload's timestamp |

An NDEATH is dated by the host because a broker may have published it on the
node's behalf, long after the node wrote it. A DDEATH is dated by its payload
because the edge node wrote it when the device was lost.

```python
command = host.device_command(
    "twinflow:dc-01:receiving", "inbound-line-01", "portal-03", {"read_rate": 1.0}
)
command.topic, command.qos, command.retain, command.payload.seq
# ('spBv1.0/twinflow:dc-01:receiving/DCMD/inbound-line-01/portal-03', 0, False, None)

clock.advance_to(SimInstant(9_000))
host.disconnect().payload
# b'{"online":false,"timestamp":1767225609000}'
```

A command writes metrics a birth declared, with a value the datatype of the
metric can hold. A name the birth did not declare is refused, which is stricter
than the specification, where it is a SHOULD. A disconnect hands back the death
to publish first and marks every metric the host holds stale.

Gate VAL-GATE-SPARK-002 names the Eclipse compatibility kit, host application
profile, as its arbiter, and that kit has not been run against this session.
`run_host_application_conformance()` rules on 80 of the 87 host application
assertions of the table and all 80 hold. The other seven need a live MQTT
client, a second MQTT server, or a view of the whole infrastructure.

### The gateway mirrors the namespace in plain JSON

A subscriber needs the birth certificates of an edge node to read its data
messages. The mirror is the same readings on the plain ISA-95 topics, one
retained JSON record for each metric, for a client that has a topic filter
and nothing else. `docs/design/iot-fleet.md` 4.2 has the site gateway publish
it. The gateway is a host application, so it runs a `HostAppSession`, and a
`NamespaceMirror` makes the records of each message the session applies:

```python
from twinflow.sensors import HostAppSession, NamespaceMirror

mirror = NamespaceMirror(clock=clock, epoch_ms=EPOCH_MS)

def publish(update):
    for record in mirror.records(update):
        client.publish(record.topic, record.wire, record.qos, record.retain)

gateway = HostAppSession(
    host_id="site-gateway", clock=clock, epoch_ms=EPOCH_MS, on_update=publish
)
```

A reading makes this record, which `schemas/iot/uns_mirror/v1.json` publishes:

```json
{
    "uns_path": "twinflow/dc-01/receiving/inbound-line-01/portal-03/read_rate",
    "value": 0.987,
    "unit": "1",
    "quality": "good",
    "device_ts": 4.5,
    "ingest_ts": 4.538,
    "device_id": "portal-03",
    "edge_node_id": "inbound-line-01",
    "stale_after_s": 300.0,
    "seq": 3
}
```

| What the gateway hears | What it publishes                                                       |
| ---------------------- | ----------------------------------------------------------------------- |
| DDATA                  | One record for each metric                                              |
| DBIRTH                 | One record for each metric with a value, and none for a null            |
| DDEATH                 | A null value with the quality `bad` for every metric of the device      |
| NDEATH                 | The same for each device of the node that was online                    |
| NBIRTH, NDATA          | Nothing: a node metric has no equipment level and so no six-level topic |

The host session puts the messages of a node in order and ignores the will of
an earlier session. A late reading never overwrites a newer one, and a
reading that was retained when a device died does not outlive it.
`EdgeNodeSession.mirror_records` renders the same records at the edge node,
for a deployment that wants the mirror there.

A metric a foreign edge node names in a way the ISA-95 grammar refuses makes
no record and is counted in `unmirrored`.

Not built: the `uns.mirror` block of the facility file, so its settings are
arguments. What a gateway that loses its own connection does to the topics it
retained, which is what `stale_after_s` is for.

### The mirror goes out at least once, and is read once

The mirror is published at QoS 1. When the connection drops, the publisher
cannot tell a lost message from a lost acknowledgement, so it sends the
message again and a subscriber may have it twice. That is fault class
F-NET-REDELIVER, and a `RedeliveryPath` is the connection under it:

```python
from twinflow.sensors import FaultInstance, MirrorReader, RedeliveryPath

fault = FaultInstance(
    "F-NET-REDELIVER.0001",
    "mqtt_redelivery",
    onset_s=6 * 3600.0,
    clear_s=18 * 3600.0,
    params=(("redeliver_fraction", 0.5),),
)
path = RedeliveryPath([fault])
reader = MirrorReader()

copies = [path.send(at_s, record) for record in mirror.records(update)]
copies.extend(path.reconnect(at_s))  # the connection drops and is back
for copy in copies:
    if reader.take(copy.record.topic, copy.record.wire, dup=copy.dup):
        ...  # a record not seen before

path.ground_truth()  # one record a message that was sent again
reader.counts        # taken, repeats, flagged
```

While the fault acts, a reconnect sends the last `redeliver_fraction` of the
messages in flight again, in order, each with the packet identifier it had
and the DUP flag set. The path takes no draw. They are the last ones because
a receiver acknowledges in the order it received, so a retained topic holds
after a reconnect what it held before it.

The reader remembers the last 64 records it took and refuses one it holds. It
does not go by the packet identifier, which comes round again after 65,535
messages, or by the DUP flag, which says that the sender tried before and not
that the first try arrived.

`tests/test_mirror_qos.py`, at the root of the repository, runs a day of two
edge nodes through a gateway whose connection drops on each hour. The fault
acts from hour 6 to hour 18 with a `redeliver_fraction` of 0.5.

| Figure of the day                      | At QoS 0 | At QoS 1 | At QoS 1, no fault |
| -------------------------------------- | -------- | -------- | ------------------ |
| Mirror records published               | 588      | 588      | 588                |
| Of them, records of a device that died | 6        | 6        | 6                  |
| Copies sent again                      | 0        | 268      | 0                  |

Read through a `MirrorReader`, the first two make event logs with one hash.
Without the reader the historian refuses the first repeat.

Not built: the fault in a fault schedule file, which holds no fault of a
gateway. A message whose first copy was lost. A broker between the gateway
and its subscribers.

### The edge node waits for its primary host

An edge node given a `primary_host_id` publishes no birth until that host
application says it is online, and leaves the server when the host says it is
offline. Without the wait a node keeps publishing to a server nobody that
commands it is reading, and its readings are lost while it believes they are
delivered. `servers` is the connection list the node walks when it leaves:
labels the caller maps to brokers.

```python
from twinflow.kernel import SimClock, SimInstant
from twinflow.sensors import DataType, EdgeNodeSession, HostAppSession, MetricSpec

EPOCH_MS = 1_767_225_600_000  # 2026-01-01T00:00:00Z
clock = SimClock(tick_hz=1_000)

edge = EdgeNodeSession(
    group_id="twinflow:dc-01:receiving",
    edge_node_id="inbound-line-01",
    clock=clock,
    devices={"portal-03": (MetricSpec(name="read_rate", datatype=DataType.Float, unit="1"),)},
    epoch_ms=EPOCH_MS,
    primary_host_id="scada-01",
    servers=("mqtt-a", "mqtt-b"),
)
edge.connect()
edge.server, edge.state_subscription
# ('mqtt-a', 'spBv1.0/STATE/scada-01')
edge.node_birth()
# RuntimeError: primary host 'scada-01' has not said it is online on 'mqtt-a'; subscribe to
# 'spBv1.0/STATE/scada-01' and hand its STATE message to receive_state() before the birth

host = HostAppSession(host_id="scada-01", clock=clock, epoch_ms=EPOCH_MS)
will = host.connect().will
host.subscribe()
birth = host.birth()
edge.receive_state(birth.topic, birth.payload)
# ()
edge.primary_host_online
# True
[m.message_type.value for m in (edge.node_birth(), edge.device_birth("portal-03"))]
# ['NBIRTH', 'DBIRTH']
```

The host's death certificate is its will, so the server publishes it when the
host drops off. The edge node answers with its own NDEATH and closes, and its
next `connect()` opens the next server of the list.

```python
clock.advance_to(SimInstant(9_000))
left = edge.receive_state(will.topic, will.payload)
[(m.message_type.value, m.topic) for m in left]
# [('NDEATH', 'spBv1.0/twinflow:dc-01:receiving/NDEATH/inbound-line-01')]
edge.is_connected, edge.server, edge.server_walks
# (False, 'mqtt-b', 1)
```

A host that reconnects stamps a new time, and the will of its earlier session
can arrive after the new birth. That death carries the older timestamp, so the
edge node counts it and stays.

```python
edge.connect()
edge.receive_state(birth.topic, birth.payload)
stale = b'{"online":false,"timestamp":1767225599000}'
edge.receive_state(birth.topic, stale), edge.is_connected, edge.ignored_states
# ((), True, 1)
```

| STATE message of the primary host | Compared against                       | Taken when | What the edge node does            |
| --------------------------------- | -------------------------------------- | ---------- | ---------------------------------- |
| `online` true                     | the newest STATE this server delivered | not older  | may publish its births             |
| `online` false                    | the last online STATE of this server   | not older  | publishes NDEATH, closes, walks on |
| either, first heard on a server   | nothing                                | always     | as its flag says                   |
| not the JSON a STATE carries      | nothing                                | never      | counts it in `ignored_states`      |

Four choices are this package's and not the specification's. The timestamps
are kept for each server apart, because a host stamps each server with the
time it connected there, and on one server that is the same as one memory. A
node that leaves before any NBIRTH publishes no NDEATH, because a birth is the
first message a node publishes. The walk goes around the list and back to its
first server. A rebirth request is held like a birth.

`run_edge_node_conformance()` rules on the eleven edge-node assertions of the
Primary Host and all eleven hold, which brings the edge-node count to 156 of
201. That is this repository's own table and not the compatibility kit.

Not built: a live MQTT client for either session, which is also what would
move a node off a server it cannot reach, and a Primary Host that holds
sessions with several MQTT servers at once.

The public symbols are listed in [API.md](API.md).
