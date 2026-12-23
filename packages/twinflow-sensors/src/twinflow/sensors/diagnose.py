"""A physics problem or a device problem: the rule that tells the two apart.

Requirement E46, section 5.25 of docs/design/iot-fleet.md. A portal's read
rate has fallen below the lower limit of its chart. Either something changed in
the air between the antenna and the tags, or something is wrong with the
reader, its cable, or its antenna port. The first is fixed by moving an
antenna or changing how a pallet is built. The second is fixed with a part.
Sending the wrong crew costs a visit.

The design names seven signals, and each one reads differently under the two
causes:

    signal                          physics problem           device problem
    read rate by tag orientation    drops in some bands       drops uniformly
    RSSI of successful reads        shifts                    unchanged
    read share by antenna port      shifts toward one port    uniform decline
    antenna VSWR                    unchanged                 rising
    pallet build or conveyor speed  strong correlation        none
    reader temperature, reboots     unchanged                 elevated
    neighboring portals' read rate  may rise                  unchanged

`evidence` reduces two windows of one portal, one from before the drop and one
from after it, to a number for each signal. `diagnose` turns the numbers into
a verdict. A signal nobody observed is `None` and takes no part.

The rule is a list, read from the top, and not a count of the seven rows:

    1. A VSWR that has risen on any port is a device problem.
    2. A reader that runs hot or has rebooted is a device problem.
    3. A read rate that moves with pallet build or conveyor speed is a
       physics problem.
    4. Otherwise the signals of the link vote: read rate by orientation, RSSI,
       and read share by port, each for the column of the table it matches,
       and the neighbors' read rate for physics where it rose. The larger
       side wins, and a tie or an empty vote is `Cause.UNDETERMINED`.

The order is deliberate. VSWR, temperature, and the reboot count are readings
of the hardware itself, so one of them out of range is direct evidence of a
failing part. A failing part does not know what is on the conveyor, so a drop
that arrives with a change of load is evidence of the other cause, and it is
read second because a part can fail on the day the load changes.

The signals of the link come last because a failing part changes the link
too. A connector that reflects power costs every tag the same decibels, the
marginal tags are the ones lost, and the read rate by orientation and the RSSI
then look the way a moved antenna makes them look.

Two rows of the table do not vote both ways. The table says a neighbor's read
rate may rise under a physics problem, so a neighbor that did not move matches
both columns and is left out of the vote. A drop that does not move with load
is what every case that reaches the last step has in common, so there it says
nothing. `Diagnosis.votes` still records the column each of the seven signals
matched, and `majority` is the plain count of them, so a caller can see a
verdict the count would have given the other way.

Every threshold below is this repository's assumption. None is a measurement
of a reader. `tools/measure_rf_diagnosis.py` scores the rule against faults
injected into the RF model with the cause recorded, and publishes the share it
gets right.

The rule answers which of two causes a known drop has. It does not decide
whether a portal has dropped: a caller runs it on a portal its chart has
already flagged.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import StrEnum

from twinflow.sensors.rf import MODELING_ASSUMPTION, PhysicalConstant, RfError

#: How far the relative drop of the worst orientation band must stand from that
#: of the best before the drop counts as confined to some bands.
ORIENTATION_SPREAD_THRESHOLD = PhysicalConstant(
    name="diagnosis_orientation_spread_threshold",
    value=0.15,
    unit="1",
    source=MODELING_ASSUMPTION,
)

#: A band with fewer passes than this in either window has no rate to compare.
MIN_BAND_PASSES = PhysicalConstant(
    name="diagnosis_min_band_passes", value=30.0, unit="1", source=MODELING_ASSUMPTION
)

#: How far the mean RSSI of successful reads must move, either way, to count as
#: a shift. A reader reports RSSI in whole decibels.
RSSI_SHIFT_THRESHOLD_DB = PhysicalConstant(
    name="diagnosis_rssi_shift_threshold", value=1.0, unit="dB", source=MODELING_ASSUMPTION
)

#: How much of the read share must move between ports to count as a shift.
PORT_SHARE_SHIFT_THRESHOLD = PhysicalConstant(
    name="diagnosis_port_share_shift_threshold",
    value=0.10,
    unit="1",
    source=MODELING_ASSUMPTION,
)

#: How far a port's VSWR must rise to count as rising. Three times the
#: accuracy the fleet design's sensor catalog gives the `antenna_vswr` channel.
VSWR_RISE_THRESHOLD = PhysicalConstant(
    name="diagnosis_vswr_rise_threshold", value=0.15, unit="1", source=MODELING_ASSUMPTION
)

#: The correlation of read rate with pallet build or conveyor speed, in
#: absolute value, from which the correlation counts as strong.
LOAD_CORRELATION_THRESHOLD = PhysicalConstant(
    name="diagnosis_load_correlation_threshold",
    value=0.5,
    unit="1",
    source=MODELING_ASSUMPTION,
)

#: How much hotter a reader must run to count as elevated.
TEMPERATURE_RISE_THRESHOLD_C = PhysicalConstant(
    name="diagnosis_temperature_rise_threshold",
    value=10.0,
    unit="Cel",
    source=MODELING_ASSUMPTION,
)

#: How many more reboots a window must hold to count as elevated.
REBOOT_RISE_THRESHOLD = PhysicalConstant(
    name="diagnosis_reboot_rise_threshold", value=1.0, unit="1", source=MODELING_ASSUMPTION
)

#: How far the neighbors' read rate of this portal's tags must rise to count.
NEIGHBOR_RISE_THRESHOLD = PhysicalConstant(
    name="diagnosis_neighbor_rise_threshold", value=0.02, unit="1", source=MODELING_ASSUMPTION
)

#: Every number the rule decides by.
DIAGNOSIS_CONSTANTS: tuple[PhysicalConstant, ...] = (
    ORIENTATION_SPREAD_THRESHOLD,
    MIN_BAND_PASSES,
    RSSI_SHIFT_THRESHOLD_DB,
    PORT_SHARE_SHIFT_THRESHOLD,
    VSWR_RISE_THRESHOLD,
    LOAD_CORRELATION_THRESHOLD,
    TEMPERATURE_RISE_THRESHOLD_C,
    REBOOT_RISE_THRESHOLD,
    NEIGHBOR_RISE_THRESHOLD,
)


class Cause(StrEnum):
    """What a drop in read rate is put down to."""

    PHYSICS = "physics"
    DEVICE = "device"
    UNDETERMINED = "undetermined"


class Signal(StrEnum):
    """The seven rows of the design's table, in its order."""

    ORIENTATION = "read_rate_by_orientation"
    RSSI = "rssi_of_successful_reads"
    PORT_SHARE = "read_share_by_port"
    VSWR = "antenna_vswr"
    LOAD = "load_correlation"
    READER_HEALTH = "reader_health"
    NEIGHBORS = "neighbor_read_rate"


#: The signals of the link, which vote in the rule's last step.
LINK_SIGNALS: tuple[Signal, ...] = (
    Signal.ORIENTATION,
    Signal.RSSI,
    Signal.PORT_SHARE,
    Signal.NEIGHBORS,
)

#: The signals that are readings of the hardware, which decide alone.
HARDWARE_SIGNALS: tuple[Signal, ...] = (Signal.VSWR, Signal.READER_HEALTH)


def vswr_from_reflection(reflection: float) -> float:
    """The standing-wave ratio on a line whose load reflects a share of the voltage.

    From the definition: the forward and reflected waves add to `1 + r` at a
    maximum and to `1 - r` at a minimum, and the ratio of the two is the VSWR.
    """
    if not 0.0 <= reflection < 1.0:
        raise RfError(f"a reflection coefficient lies in [0, 1) and {reflection} does not")
    return (1.0 + reflection) / (1.0 - reflection)


def reflection_from_vswr(vswr: float) -> float:
    """The share of the voltage a load reflects, from the standing-wave ratio it sets up."""
    if vswr < 1.0:
        raise RfError(f"a standing-wave ratio is at least 1 and {vswr} is not")
    return (vswr - 1.0) / (vswr + 1.0)


def mismatch_loss_db(reflection: float) -> float:
    """What a reflecting joint costs the power that goes through it, in decibels.

    Power goes as the square of voltage, so a joint that reflects a share `r`
    of the voltage passes `1 - r ** 2` of the power.
    """
    if not 0.0 <= reflection < 1.0:
        raise RfError(f"a reflection coefficient lies in [0, 1) and {reflection} does not")
    return -10.0 * math.log10(1.0 - reflection * reflection)


def correlation(xs: Sequence[float], ys: Sequence[float]) -> float | None:
    """The Pearson correlation of two series, or None where one of them never varies.

    The two spreads are rooted before they are multiplied. Their product can
    underflow to zero where neither of them is zero.
    """
    if len(xs) != len(ys):
        raise RfError(f"two series of {len(xs)} and {len(ys)} points have no correlation")
    if len(xs) < 2:
        return None
    mean_x = math.fsum(xs) / len(xs)
    mean_y = math.fsum(ys) / len(ys)
    spread_x = math.fsum((x - mean_x) ** 2 for x in xs)
    spread_y = math.fsum((y - mean_y) ** 2 for y in ys)
    scale = math.sqrt(spread_x) * math.sqrt(spread_y)
    if scale == 0.0:
        return None
    shared = math.fsum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys, strict=True))
    return max(-1.0, min(1.0, shared / scale))


@dataclass(frozen=True, slots=True)
class BandCount:
    """The tags of one orientation band over one window: how many passed, how many were read."""

    passes: int
    reads: int

    def __post_init__(self) -> None:
        if self.passes < 0 or not 0 <= self.reads <= self.passes:
            raise RfError(f"{self.reads} reads of {self.passes} passes is not a count of reads")

    @property
    def read_rate(self) -> float | None:
        return self.reads / self.passes if self.passes else None


@dataclass(frozen=True, slots=True)
class PortalWindow:
    """What one portal showed over one window of passes.

    Only the two counts are required. Every other field is `None`, or empty,
    where the portal does not report it, and the signal that needs it then
    takes no part in the rule.
    """

    #: One entry for each orientation band, in the same order in both windows.
    bands: tuple[BandCount, ...]
    #: Reads by antenna port, in the same order in both windows.
    port_reads: tuple[int, ...]
    rssi_mean_dbm: float | None = None
    #: One reading for each antenna port.
    vswr: tuple[float, ...] = ()
    reader_temperature_c: float | None = None
    reboots: int | None = None
    #: The rate at which neighboring portals read this portal's tags.
    neighbor_read_rate: float | None = None

    def __post_init__(self) -> None:
        if not self.bands:
            raise RfError("a window holds at least one orientation band")
        if any(count < 0 for count in self.port_reads):
            raise RfError("a port does not read a negative number of tags")
        if any(reading < 1.0 for reading in self.vswr):
            raise RfError("a standing-wave ratio is at least 1")
        if self.reboots is not None and self.reboots < 0:
            raise RfError("a reader does not reboot a negative number of times")
        if self.neighbor_read_rate is not None and not 0.0 <= self.neighbor_read_rate <= 1.0:
            raise RfError("a read rate lies between 0 and 1")

    @property
    def read_rate(self) -> float | None:
        passes = sum(band.passes for band in self.bands)
        return sum(band.reads for band in self.bands) / passes if passes else None


@dataclass(frozen=True, slots=True)
class PortalEvidence:
    """One number for each signal, from a window before a drop and a window after it."""

    #: The gap between the largest and the smallest relative drop in read rate
    #: over the orientation bands.
    orientation_spread: float | None = None
    #: The mean RSSI of successful reads after, less the mean before.
    rssi_shift_db: float | None = None
    #: Half the summed absolute change in read share over the ports: the share
    #: of reads that moved from one port to another.
    port_share_shift: float | None = None
    #: The largest rise in VSWR on any port.
    vswr_rise: float | None = None
    #: The correlation of read rate with pallet build or conveyor speed.
    load_correlation: float | None = None
    temperature_rise_c: float | None = None
    reboot_rise: int | None = None
    #: The rise in the rate at which neighbors read this portal's tags.
    neighbor_rate_rise: float | None = None


def _orientation_spread(reference: PortalWindow, suspect: PortalWindow) -> float | None:
    drops = []
    for before, after in zip(reference.bands, suspect.bands, strict=True):
        if min(before.passes, after.passes) < MIN_BAND_PASSES.value or before.reads == 0:
            continue
        drops.append(1.0 - (after.reads / after.passes) / (before.reads / before.passes))
    return max(drops) - min(drops) if len(drops) >= 2 else None


def _port_share_shift(reference: PortalWindow, suspect: PortalWindow) -> float | None:
    before, after = sum(reference.port_reads), sum(suspect.port_reads)
    if len(reference.port_reads) < 2 or before == 0 or after == 0:
        return None
    return 0.5 * math.fsum(
        abs(late / after - early / before)
        for early, late in zip(reference.port_reads, suspect.port_reads, strict=True)
    )


def evidence(
    reference: PortalWindow, suspect: PortalWindow, *, load_correlation: float | None = None
) -> PortalEvidence:
    """Reduce a window before a drop and a window after it to the seven signals.

    The correlation with pallet build or conveyor speed is the caller's to
    measure, pass by pass, and `correlation` computes it. The two windows hold
    counts, and a count carries no pass-by-pass record.
    """
    if len(reference.bands) != len(suspect.bands):
        raise RfError("the two windows count different orientation bands")
    if len(reference.port_reads) != len(suspect.port_reads):
        raise RfError("the two windows count different antenna ports")
    if len(reference.vswr) != len(suspect.vswr):
        raise RfError("the two windows read VSWR on different antenna ports")

    def difference(before: float | None, after: float | None) -> float | None:
        return None if before is None or after is None else after - before

    reboots = None
    if reference.reboots is not None and suspect.reboots is not None:
        reboots = suspect.reboots - reference.reboots
    return PortalEvidence(
        orientation_spread=_orientation_spread(reference, suspect),
        rssi_shift_db=difference(reference.rssi_mean_dbm, suspect.rssi_mean_dbm),
        port_share_shift=_port_share_shift(reference, suspect),
        vswr_rise=(
            max(late - early for early, late in zip(reference.vswr, suspect.vswr, strict=True))
            if reference.vswr
            else None
        ),
        load_correlation=load_correlation,
        temperature_rise_c=difference(reference.reader_temperature_c, suspect.reader_temperature_c),
        reboot_rise=reboots,
        neighbor_rate_rise=difference(reference.neighbor_read_rate, suspect.neighbor_read_rate),
    )


@dataclass(frozen=True, slots=True)
class Vote:
    """One signal, and the column of the design's table its reading matches."""

    signal: Signal
    #: `None` where the signal was not observed.
    cause: Cause | None


def _column(observed: bool, threshold_met: bool, met_means: Cause) -> Cause | None:
    if not observed:
        return None
    if threshold_met:
        return met_means
    return Cause.DEVICE if met_means is Cause.PHYSICS else Cause.PHYSICS


def votes(observed: PortalEvidence) -> tuple[Vote, ...]:
    """The column each of the seven signals matches, in the table's order.

    A neighbor whose read rate did not rise matches both columns, and its vote
    is `None`.
    """

    def at_least(value: float | None, threshold: PhysicalConstant, means: Cause) -> Cause | None:
        return _column(value is not None, value is not None and value >= threshold.value, means)

    rssi = None if observed.rssi_shift_db is None else abs(observed.rssi_shift_db)
    load = None if observed.load_correlation is None else abs(observed.load_correlation)
    hot = (
        observed.temperature_rise_c is not None
        and observed.temperature_rise_c >= TEMPERATURE_RISE_THRESHOLD_C.value
    )
    rebooting = (
        observed.reboot_rise is not None and observed.reboot_rise >= REBOOT_RISE_THRESHOLD.value
    )
    health_observed = observed.temperature_rise_c is not None or observed.reboot_rise is not None
    neighbors_rose = (
        observed.neighbor_rate_rise is not None
        and observed.neighbor_rate_rise >= NEIGHBOR_RISE_THRESHOLD.value
    )
    return (
        Vote(
            Signal.ORIENTATION,
            at_least(observed.orientation_spread, ORIENTATION_SPREAD_THRESHOLD, Cause.PHYSICS),
        ),
        Vote(Signal.RSSI, at_least(rssi, RSSI_SHIFT_THRESHOLD_DB, Cause.PHYSICS)),
        Vote(
            Signal.PORT_SHARE,
            at_least(observed.port_share_shift, PORT_SHARE_SHIFT_THRESHOLD, Cause.PHYSICS),
        ),
        Vote(Signal.VSWR, at_least(observed.vswr_rise, VSWR_RISE_THRESHOLD, Cause.DEVICE)),
        Vote(Signal.LOAD, at_least(load, LOAD_CORRELATION_THRESHOLD, Cause.PHYSICS)),
        Vote(Signal.READER_HEALTH, _column(health_observed, hot or rebooting, Cause.DEVICE)),
        Vote(Signal.NEIGHBORS, Cause.PHYSICS if neighbors_rose else None),
    )


def majority(cast: Sequence[Vote], among: Sequence[Signal] = tuple(Signal)) -> Cause:
    """The column most of the named signals match. A tie, or no vote, is undetermined."""
    counted = [vote.cause for vote in cast if vote.signal in among and vote.cause is not None]
    physics = counted.count(Cause.PHYSICS)
    device = counted.count(Cause.DEVICE)
    if physics > device:
        return Cause.PHYSICS
    if device > physics:
        return Cause.DEVICE
    return Cause.UNDETERMINED


@dataclass(frozen=True, slots=True)
class Diagnosis:
    """A verdict, the signals that decided it, and what every signal said."""

    cause: Cause
    #: The signals the verdict rests on: the one signal that decided alone, or
    #: the signals of the link that voted for the winning side.
    decided_by: tuple[Signal, ...]
    votes: tuple[Vote, ...] = field(default=())

    @property
    def majority(self) -> Cause:
        """What a plain count of the seven rows would have said."""
        return majority(self.votes)


def diagnose(observed: PortalEvidence) -> Diagnosis:
    """Put a portal's drop in read rate down to physics or to the device."""
    cast = votes(observed)
    by_signal = {vote.signal: vote.cause for vote in cast}
    for signal in HARDWARE_SIGNALS:
        if by_signal[signal] is Cause.DEVICE:
            return Diagnosis(cause=Cause.DEVICE, decided_by=(signal,), votes=cast)
    if by_signal[Signal.LOAD] is Cause.PHYSICS:
        return Diagnosis(cause=Cause.PHYSICS, decided_by=(Signal.LOAD,), votes=cast)
    cause = majority(cast, LINK_SIGNALS)
    decided_by = tuple(signal for signal in LINK_SIGNALS if by_signal[signal] is cause)
    return Diagnosis(cause=cause, decided_by=decided_by, votes=cast)
