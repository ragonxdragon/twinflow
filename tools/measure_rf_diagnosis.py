#!/usr/bin/env python3
"""Score the physics-versus-device rule against faults injected with their cause recorded.

    uv run --no-sync python tools/measure_rf_diagnosis.py
    uv run --no-sync python tools/measure_rf_diagnosis.py --seed 20260813 --json

Behind `just measure-rf-diagnosis`, and the producer of the artifact
`tools/check_measured_claims.py` resolves the metric marker through.
`tests/test_rf_diagnosis.py` runs it.

WHAT IS MEASURED
----------------
A dock door with one or two antennas and a neighboring door is drawn from one
seed. It watches a window of pallets while it works. One fault is then
injected, and it watches a second window. Where the read rate of the second
window is under the lower limit of a p-chart set by the first, the door is
flagged, and `twinflow.sensors.diagnose` is asked for the cause.

The number this tool publishes is the share of flagged doors whose verdict is
the cause that was injected. An undetermined verdict counts as wrong.

THE FAULTS
----------
Five are physics problems: the air between the antenna and the tags changed.

    antenna_knocked        an antenna is turned 25 to 60 degrees off its aim
    pallet_build_changed   the product is now liquid, one layer deeper
    conveyor_sped_up       the line runs 1.5 to 3 times as fast
    rf_noise_raised        the reader's noise floor rises 8 to 20 dB
    tag_stock_changed      the tags need 3 to 8 dB more power to wake

Five are device problems: a part of the reader is failing.

    connector_degraded     one port's joint reflects 30 to 80 percent of the voltage
    cable_lossy            one port's cable loses 3 to 8 dB more, with no reflection
    reader_overheating     the reader runs 15 to 30 Cel hotter and gives 20 to 50
                           percent of its rounds
    reboot_loop            the reader reboots 3 to 20 times and is down for 20 to
                           60 percent of passes
    reader_degraded        every round reads with 40 to 70 percent of its chance,
                           and no hardware channel moves

Every range above is this repository's assumption about what a fault looks
like. None is a failure rate or a field measurement.

WHAT THE RULE IS GIVEN
----------------------
What a reader and the twin would hold for the two windows, drawn from the RF
model and not read off the injection:

    read counts by tag orientation band, from each tag's sampled passes
    read counts by antenna port, from each port's sampled rounds
    the mean RSSI of the sampled reads, in whole decibels a read
    the VSWR of each port, one noisy reading a window
    the reader's temperature, one noisy reading a window, and its reboot count
    the neighbor's sampled reads of this door's tags
    the correlation, chart point by chart point over both windows, of read
    rate with conveyor speed and with pallet build

The VSWR of a reflecting joint and the power the joint costs both follow from
its reflection coefficient, so the hardware channel and the lost reads of that
fault are one cause and not two settings. A reader has a benign reboot in a
window now and then, and its temperature moves with the building's.

WHAT THE SCORE DOES NOT SAY
---------------------------
The faults are injected into this repository's model, and the temperature and
reboot channels of the two reader faults are set by the injection. The score
says how the rule does on the model's faults. It is not an accuracy on a real
dock, and no reader was measured.

Within a window every pallet has one build, and conveyor speed varies by 3
percent. A dock that mixes builds has a correlation of read rate with build
before any fault, and the rule's load signal is not scored on one.

The order of the rule's list was settled on seed 20260814: which signals
decide alone, and that a neighbor's read rate votes one way only. The
thresholds were not moved. The published score is from seed 20260813, which
the rule was first run on after that.

EXIT CODES
----------
    0  measured; the artifact was written
    2  a bad argument
"""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import math
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from twinflow.rng import generator_for
from twinflow.sensors import (
    Antenna,
    BandCount,
    Cause,
    DockScene,
    Material,
    Orientation,
    PortalWindow,
    Propagation,
    ReadZone,
    Signal,
    TagModel,
    TagPose,
    Vec3,
    correlation,
    diagnose,
    evidence,
    link_terms,
    majority,
    max_tx_power_dbm,
    mismatch_loss_db,
    portal_hearings,
    reflection_from_vswr,
    vswr_from_reflection,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
ARTIFACT_DIR = REPO_ROOT / "artifacts" / "measured"

METRIC = "rf_diagnosis_accuracy"
TOOL = "tools/measure_rf_diagnosis.py"

#: The measurement scenario. A fixed identifier, so two runs of this tool are
#: comparable and a run under a changed scenario is visibly not.
SCENARIO = "SCN-RFDIAG-1"

#: Arbitrary, and fixed. Which value it is does not matter. That it never moves
#: without the artifact and the marker moving with it is the whole contract.
DEFAULT_SEED = 20260813

#: Doors drawn for each kind of fault.
CASES_PER_FAULT = 60

#: One window: this many pallets, each of this many tags.
WINDOW_PASSES = 200
PALLET_TAGS = 12

#: A point on the door's chart is this many pallets, so a window is ten points.
CHART_POINT_PASSES = 20

#: A door is kept when it reads at least this share of its tags while it works.
MIN_WORKING_READ_RATE = 0.6

#: Conveyor speed varies pass to pass by this share of its setting.
SPEED_JITTER = 0.03
SPEED_LEVELS = (1.0 - SPEED_JITTER, 1.0, 1.0 + SPEED_JITTER)

#: Tags are banded by the angle of their dipole to the lane, in three bands of
#: 30 degrees. A tag end-on to the antenna is in the first band.
ORIENTATION_BANDS = 3

#: The `antenna_vswr` channel of the fleet design's sensor catalog: a baseline
#: of 1.25 and a reading noise of 0.02.
VSWR_BASELINE = 1.25
VSWR_NOISE_SD = 0.02

#: A reader's temperature reading: one degree of noise, and a building that is
#: up to three degrees warmer or cooler from one window to the next.
TEMPERATURE_NOISE_SD_C = 1.0
AMBIENT_SWING_C = 3.0

#: The chance a window holds one reboot that no fault caused.
BENIGN_REBOOT_CHANCE = 0.03

DOOR = "door"
NEIGHBOR = "neighbor"
LANE = Vec3(1.0, 0.0, 0.0)


@dataclass(frozen=True)
class Conditions:
    """A door as it stands over one window: its scene, its load, and its hardware."""

    scene: DockScene
    tag: TagModel
    poses: tuple[TagPose, ...]
    speed_mps: float
    #: Which pallet build the window's pallets are.
    build: int
    #: The true VSWR of each port.
    vswr: tuple[float, ...]
    temperature_c: float
    #: Reboots a fault causes over the window.
    fault_reboots: int = 0
    #: The share of passes the reader is down for.
    downtime: float = 0.0
    #: What every round's chance of a read is multiplied by.
    round_multiplier: float = 1.0

    @property
    def zone(self) -> ReadZone:
        return self.scene.zone(DOOR)


@dataclass(frozen=True)
class Observation:
    """What one window showed, and the pass-by-pass record the load signal needs."""

    window: PortalWindow
    pass_read_rates: tuple[float, ...]
    pass_speeds: tuple[float, ...]
    pass_builds: tuple[int, ...]


def orientation_band(pose: TagPose) -> int:
    """Which 30-degree band a tag's dipole is in, from end-on to the lane to broadside."""
    cosine = min(1.0, abs(pose.orientation.unit().dot(LANE)))
    angle = math.degrees(math.acos(cosine))
    return min(ORIENTATION_BANDS - 1, int(angle // (90.0 / ORIENTATION_BANDS)))


def _antenna(rng: Any, antenna_id: str, position: Vec3, azimuth_deg: float) -> Antenna:
    antenna = Antenna(
        antenna_id=antenna_id,
        position_m=position,
        boresight=Orientation(azimuth_deg=azimuth_deg),
        peak_gain_dbi=float(rng.uniform(5.0, 8.0)),
        tx_power_dbm=float(rng.uniform(27.0, 30.0)),
        cable_loss_db=float(rng.uniform(0.5, 2.0)),
    )
    # A site may not switch on a reader above its band's limit.
    return dataclasses.replace(
        antenna, tx_power_dbm=min(antenna.tx_power_dbm, max_tx_power_dbm(antenna))
    )


def _draw_conditions(rng: Any) -> Conditions:
    ports = int(rng.integers(1, 3))
    antennas = [
        _antenna(
            rng,
            f"{DOOR}-a1",
            Vec3(0.0, float(rng.uniform(-0.5, 0.5)), 1.5),
            float(rng.uniform(-15.0, 15.0)),
        )
    ]
    if ports == 2:
        antennas.append(
            _antenna(
                rng,
                f"{DOOR}-a2",
                Vec3(0.0, float(rng.uniform(-0.5, 0.5)), 2.3),
                float(rng.uniform(-15.0, 15.0)),
            )
        )
    propagation = Propagation(
        path_loss_exponent=float(rng.uniform(2.0, 2.4)),
        k_factor_db=float(rng.uniform(3.0, 9.0)),
    )
    door = ReadZone(
        portal_id=DOOR,
        antennas=tuple(antennas),
        zone_length_m=float(rng.uniform(0.8, 2.0)),
        inventory_round_rate_hz=float(rng.uniform(30.0, 60.0)),
        noise_floor_dbm=float(rng.uniform(-90.0, -75.0)),
        propagation=propagation,
    )
    gap = float(rng.uniform(3.0, 6.0))
    neighbor = ReadZone(
        portal_id=NEIGHBOR,
        antennas=(_antenna(rng, f"{NEIGHBOR}-a1", Vec3(0.0, gap, 1.5), 0.0),),
        zone_length_m=door.zone_length_m,
        inventory_round_rate_hz=door.inventory_round_rate_hz,
        noise_floor_dbm=door.noise_floor_dbm,
        propagation=propagation,
    )
    materials = (Material.NONE, Material.CARDBOARD)
    poses = tuple(
        TagPose(
            position_m=Vec3(
                float(rng.uniform(3.0, 7.0)),
                float(rng.uniform(-0.8, 0.8)),
                float(rng.uniform(0.4, 2.0)),
            ),
            orientation=Orientation(
                azimuth_deg=float(rng.uniform(0.0, 360.0)),
                elevation_deg=float(rng.uniform(0.0, 90.0)),
            ),
            occluding_material=materials[int(rng.integers(0, len(materials)))],
            depth_in_pallet=int(rng.integers(0, 3)),
        )
        for _ in range(PALLET_TAGS)
    )
    return Conditions(
        scene=DockScene(zones=(door, neighbor)),
        tag=TagModel(tag_type_id="inlay-a"),
        poses=poses,
        speed_mps=float(rng.uniform(0.8, 2.5)),
        build=0,
        vswr=tuple(VSWR_BASELINE for _ in range(ports)),
        temperature_c=float(rng.uniform(30.0, 45.0)),
    )


@dataclass(frozen=True)
class _Tables:
    """The model's numbers for one window, by speed level and tag."""

    #: Rounds each port spends on a tag, shape (levels, tags, ports).
    rounds: np.ndarray
    #: The chance one of those rounds reads the tag, same shape.
    p_round: np.ndarray
    #: The RSSI of a read, in whole decibels, shape (tags, ports).
    rssi_dbm: np.ndarray
    #: The chance the neighbor reads the tag on a pass, shape (levels, tags).
    p_neighbor: np.ndarray


def _tables(conditions: Conditions) -> _Tables:
    zone = conditions.zone
    ports = len(zone.antennas)
    rounds = np.zeros((len(SPEED_LEVELS), PALLET_TAGS, ports), dtype=np.int64)
    p_round = np.zeros((len(SPEED_LEVELS), PALLET_TAGS, ports))
    p_neighbor = np.zeros((len(SPEED_LEVELS), PALLET_TAGS))
    rssi = np.zeros((PALLET_TAGS, ports))
    for index, pose in enumerate(conditions.poses):
        for port, antenna in enumerate(zone.antennas):
            rssi[index, port] = round(
                link_terms(zone, antenna, conditions.tag, pose).reader_power_dbm
            )
        for level, factor in enumerate(SPEED_LEVELS):
            own, other = portal_hearings(
                conditions.scene,
                conditions.tag,
                pose,
                at_portal=DOOR,
                pallet_speed_mps=conditions.speed_mps * factor,
                tags_in_zone={DOOR: PALLET_TAGS},
            )
            rounds[level, index] = own.model.antenna_rounds
            p_round[level, index] = own.model.p_round
            p_neighbor[level, index] = other.p_read
    return _Tables(
        rounds=rounds,
        p_round=np.clip(p_round * conditions.round_multiplier, 0.0, 1.0),
        rssi_dbm=rssi,
        p_neighbor=p_neighbor,
    )


def observe(conditions: Conditions, rng: Any) -> Observation:
    """One window of a door, sampled from the model."""
    tables = _tables(conditions)
    levels = rng.integers(0, len(SPEED_LEVELS), size=WINDOW_PASSES)
    up = rng.random(WINDOW_PASSES) >= conditions.downtime
    read_rounds = rng.binomial(tables.rounds[levels], tables.p_round[levels])
    read_rounds = read_rounds * up[:, None, None]
    tag_read = read_rounds.sum(axis=2) > 0
    neighbor_read = rng.random((WINDOW_PASSES, PALLET_TAGS)) < tables.p_neighbor[levels]

    bands = [orientation_band(pose) for pose in conditions.poses]
    band_counts = []
    for band in range(ORIENTATION_BANDS):
        members = [index for index, held in enumerate(bands) if held == band]
        band_counts.append(
            BandCount(
                passes=WINDOW_PASSES * len(members),
                reads=int(tag_read[:, members].sum()),
            )
        )
    by_link = read_rounds.sum(axis=0)
    total = int(by_link.sum())
    reboots = conditions.fault_reboots + int(rng.random() < BENIGN_REBOOT_CHANCE)
    window = PortalWindow(
        bands=tuple(band_counts),
        port_reads=tuple(int(count) for count in by_link.sum(axis=0)),
        rssi_mean_dbm=float((by_link * tables.rssi_dbm).sum() / total) if total else None,
        vswr=tuple(
            max(1.0, true + float(rng.normal(0.0, VSWR_NOISE_SD))) for true in conditions.vswr
        ),
        reader_temperature_c=conditions.temperature_c
        + float(rng.normal(0.0, TEMPERATURE_NOISE_SD_C)),
        reboots=reboots,
        neighbor_read_rate=float(neighbor_read.mean()),
    )
    return Observation(
        window=window,
        pass_read_rates=tuple(float(rate) for rate in tag_read.mean(axis=1)),
        pass_speeds=tuple(conditions.speed_mps * SPEED_LEVELS[int(level)] for level in levels),
        pass_builds=tuple(conditions.build for _ in range(WINDOW_PASSES)),
    )


# ------------------------------------------------------------------- the faults


def _with_antenna(conditions: Conditions, port: int, **changes: Any) -> Conditions:
    antenna = conditions.zone.antennas[port]
    scene = conditions.scene.with_antenna(DOOR, antenna.antenna_id, **changes)
    return dataclasses.replace(conditions, scene=scene)


def _with_zone(conditions: Conditions, **changes: Any) -> Conditions:
    zone = dataclasses.replace(conditions.zone, **changes)
    return dataclasses.replace(conditions, scene=conditions.scene.with_zone(zone))


def _port(conditions: Conditions, rng: Any) -> int:
    return int(rng.integers(0, len(conditions.zone.antennas)))


def antenna_knocked(conditions: Conditions, rng: Any) -> Conditions:
    port = _port(conditions, rng)
    turn = float(rng.uniform(25.0, 60.0)) * (1.0 if rng.random() < 0.5 else -1.0)
    boresight = conditions.zone.antennas[port].boresight
    return _with_antenna(
        conditions,
        port,
        boresight=dataclasses.replace(boresight, azimuth_deg=boresight.azimuth_deg + turn),
    )


def pallet_build_changed(conditions: Conditions, rng: Any) -> Conditions:
    del rng
    poses = tuple(
        dataclasses.replace(
            pose, occluding_material=Material.LIQUID, depth_in_pallet=pose.depth_in_pallet + 1
        )
        for pose in conditions.poses
    )
    return dataclasses.replace(conditions, poses=poses, build=1)


def conveyor_sped_up(conditions: Conditions, rng: Any) -> Conditions:
    return dataclasses.replace(
        conditions, speed_mps=conditions.speed_mps * float(rng.uniform(1.5, 3.0))
    )


def rf_noise_raised(conditions: Conditions, rng: Any) -> Conditions:
    return _with_zone(
        conditions, noise_floor_dbm=conditions.zone.noise_floor_dbm + float(rng.uniform(8.0, 20.0))
    )


def tag_stock_changed(conditions: Conditions, rng: Any) -> Conditions:
    tag = dataclasses.replace(
        conditions.tag,
        sensitivity_dbm=conditions.tag.sensitivity_dbm + float(rng.uniform(3.0, 8.0)),
    )
    return dataclasses.replace(conditions, tag=tag)


def connector_degraded(conditions: Conditions, rng: Any) -> Conditions:
    port = _port(conditions, rng)
    reflection = float(rng.uniform(0.3, 0.8))
    working = mismatch_loss_db(reflection_from_vswr(conditions.vswr[port]))
    antenna = conditions.zone.antennas[port]
    changed = _with_antenna(
        conditions,
        port,
        cable_loss_db=antenna.cable_loss_db + mismatch_loss_db(reflection) - working,
    )
    vswr = list(conditions.vswr)
    vswr[port] = vswr_from_reflection(reflection)
    return dataclasses.replace(changed, vswr=tuple(vswr))


def cable_lossy(conditions: Conditions, rng: Any) -> Conditions:
    port = _port(conditions, rng)
    antenna = conditions.zone.antennas[port]
    return _with_antenna(
        conditions, port, cable_loss_db=antenna.cable_loss_db + float(rng.uniform(3.0, 8.0))
    )


def reader_overheating(conditions: Conditions, rng: Any) -> Conditions:
    hotter = dataclasses.replace(
        conditions, temperature_c=conditions.temperature_c + float(rng.uniform(15.0, 30.0))
    )
    return _with_zone(
        hotter,
        inventory_round_rate_hz=conditions.zone.inventory_round_rate_hz
        * float(rng.uniform(0.2, 0.5)),
    )


def reboot_loop(conditions: Conditions, rng: Any) -> Conditions:
    return dataclasses.replace(
        conditions,
        fault_reboots=int(rng.integers(3, 21)),
        downtime=float(rng.uniform(0.2, 0.6)),
    )


def reader_degraded(conditions: Conditions, rng: Any) -> Conditions:
    return dataclasses.replace(conditions, round_multiplier=float(rng.uniform(0.4, 0.7)))


Fault = Callable[[Conditions, Any], Conditions]

#: Every fault and the cause it is recorded with, in a fixed order.
FAULTS: tuple[tuple[str, Cause, Fault], ...] = (
    ("antenna_knocked", Cause.PHYSICS, antenna_knocked),
    ("pallet_build_changed", Cause.PHYSICS, pallet_build_changed),
    ("conveyor_sped_up", Cause.PHYSICS, conveyor_sped_up),
    ("rf_noise_raised", Cause.PHYSICS, rf_noise_raised),
    ("tag_stock_changed", Cause.PHYSICS, tag_stock_changed),
    ("connector_degraded", Cause.DEVICE, connector_degraded),
    ("cable_lossy", Cause.DEVICE, cable_lossy),
    ("reader_overheating", Cause.DEVICE, reader_overheating),
    ("reboot_loop", Cause.DEVICE, reboot_loop),
    ("reader_degraded", Cause.DEVICE, reader_degraded),
)


# ---------------------------------------------------------------------- one case


def lower_control_limit(read_rate: float, observations: int) -> float:
    """The lower three-sigma limit of a p-chart at one subgroup size."""
    return read_rate - 3.0 * math.sqrt(read_rate * (1.0 - read_rate) / observations)


def _chart_points(passes: Any) -> list[float]:
    """The mean of each run of passes that makes one point on the chart."""
    return [
        math.fsum(passes[start : start + CHART_POINT_PASSES]) / CHART_POINT_PASSES
        for start in range(0, len(passes), CHART_POINT_PASSES)
    ]


def load_correlation(reference: Observation, suspect: Observation) -> float | None:
    """The stronger of the two correlations of read rate with load, over both windows."""
    rates = _chart_points(reference.pass_read_rates + suspect.pass_read_rates)
    speeds = _chart_points(reference.pass_speeds + suspect.pass_speeds)
    builds = _chart_points([float(build) for build in reference.pass_builds + suspect.pass_builds])
    found = [
        abs(value)
        for value in (correlation(rates, speeds), correlation(rates, builds))
        if value is not None
    ]
    return max(found) if found else None


def run_case(kind: str, cause: Cause, fault: Fault, index: int, *, seed: int) -> dict[str, Any]:
    """Draw a working door, inject one fault, and ask the rule for the cause."""
    stream = f"tools.rf_diagnosis.{kind}.{index:03d}"
    draw = generator_for(f"{stream}.door", base_seed=seed)
    for _ in range(10_000):
        working = _draw_conditions(draw)
        reference = observe(working, generator_for(f"{stream}.reference", base_seed=seed))
        rate = reference.window.read_rate
        if rate is not None and MIN_WORKING_READ_RATE <= rate < 1.0:
            break
    else:
        raise RuntimeError(f"no working door was drawn for {stream}")

    faulted = fault(working, generator_for(f"{stream}.fault", base_seed=seed))
    ambient = generator_for(f"{stream}.ambient", base_seed=seed)
    faulted = dataclasses.replace(
        faulted,
        temperature_c=faulted.temperature_c
        + float(ambient.uniform(-AMBIENT_SWING_C, AMBIENT_SWING_C)),
    )
    suspect = observe(faulted, generator_for(f"{stream}.suspect", base_seed=seed))

    before = reference.window.read_rate or 0.0
    after = suspect.window.read_rate or 0.0
    flagged = after < lower_control_limit(before, WINDOW_PASSES * PALLET_TAGS)
    observed = evidence(
        reference.window,
        suspect.window,
        load_correlation=load_correlation(reference, suspect),
    )
    verdict = diagnose(observed)
    return {
        "fault": kind,
        "injected": cause.value,
        "ports": len(working.zone.antennas),
        "read_rate_before": round(before, 4),
        "read_rate_after": round(after, 4),
        "flagged": bool(flagged),
        "verdict": verdict.cause.value,
        "majority": majority(verdict.votes).value,
        "decided_by": [signal.value for signal in verdict.decided_by],
        "votes": {
            vote.signal.value: None if vote.cause is None else vote.cause.value
            for vote in verdict.votes
        },
    }


# ------------------------------------------------------------------- the record


def _share(right: int, of: int) -> float | None:
    return round(right / of, 4) if of else None


def _fault_row(kind: str, cause: Cause, cases: list[dict[str, Any]]) -> dict[str, Any]:
    flagged = [case for case in cases if case["flagged"]]
    verdicts = [case["verdict"] for case in flagged]
    return {
        "fault": kind,
        "injected": cause.value,
        "cases": len(cases),
        "flagged": len(flagged),
        "physics": verdicts.count(Cause.PHYSICS.value),
        "device": verdicts.count(Cause.DEVICE.value),
        "undetermined": verdicts.count(Cause.UNDETERMINED.value),
        "accuracy": _share(verdicts.count(cause.value), len(flagged)),
    }


def _signal_row(signal: Signal, flagged: list[dict[str, Any]]) -> dict[str, Any]:
    cast = [case for case in flagged if case["votes"][signal.value] is not None]
    return {
        "signal": signal.value,
        "observed": len(cast),
        "matched_injected_cause": sum(
            case["votes"][signal.value] == case["injected"] for case in cast
        ),
        "share": _share(
            sum(case["votes"][signal.value] == case["injected"] for case in cast), len(cast)
        ),
    }


def run_id_for(*, seed: int, cases_per_fault: int) -> str:
    """A run id that is a function of the run's inputs, so one seed is one run."""
    canonical = json.dumps(
        {
            "scenario": SCENARIO,
            "seed": seed,
            "cases_per_fault": cases_per_fault,
            "window_passes": WINDOW_PASSES,
            "pallet_tags": PALLET_TAGS,
            "chart_point_passes": CHART_POINT_PASSES,
            "faults": [kind for kind, _, _ in FAULTS],
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    digest = hashlib.blake2b(canonical.encode("utf-8"), digest_size=6).hexdigest()
    return f"rf-diagnosis-{digest}"


def measure(*, seed: int = DEFAULT_SEED, cases_per_fault: int = CASES_PER_FAULT) -> dict:
    """The whole measurement, as the record the artifact carries."""
    cases = [
        run_case(kind, cause, fault, index, seed=seed)
        for kind, cause, fault in FAULTS
        for index in range(cases_per_fault)
    ]
    flagged = [case for case in cases if case["flagged"]]
    right = sum(case["verdict"] == case["injected"] for case in flagged)
    majority_right = sum(case["majority"] == case["injected"] for case in flagged)
    by_cause = {
        cause.value: _share(
            sum(
                case["verdict"] == case["injected"]
                for case in flagged
                if case["injected"] == cause.value
            ),
            sum(case["injected"] == cause.value for case in flagged),
        )
        for cause in (Cause.PHYSICS, Cause.DEVICE)
    }
    return {
        "metric": METRIC,
        "value": round(right / len(flagged), 2),
        "unit": "share of flagged injected faults put down to the injected cause",
        "seed": seed,
        "run_id": run_id_for(seed=seed, cases_per_fault=cases_per_fault),
        "tool": TOOL,
        "scenario": SCENARIO,
        "method": (
            "a working door is drawn and watched for a window, one fault is injected with "
            "its cause recorded, and the door is watched for a second window; where the "
            "second read rate is under the p-chart lower limit of the first, the rule is "
            "given what the two windows showed, and its verdict is compared with the cause"
        ),
        "cases_per_fault": cases_per_fault,
        "window_passes": WINDOW_PASSES,
        "pallet_tags": PALLET_TAGS,
        "cases": len(cases),
        "flagged": len(flagged),
        "right": right,
        "accuracy_by_cause": by_cause,
        "plain_majority_of_seven_rows": {
            "right": majority_right,
            "accuracy": _share(majority_right, len(flagged)),
        },
        "faults": [
            _fault_row(kind, cause, [case for case in cases if case["fault"] == kind])
            for kind, cause, _ in FAULTS
        ],
        "signals": [_signal_row(signal, flagged) for signal in Signal],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument(
        "--out",
        type=Path,
        default=ARTIFACT_DIR / f"{METRIC}.json",
        help="where the measurement artifact is written",
    )
    parser.add_argument("--json", action="store_true", help="print the record as JSON")
    args = parser.parse_args(argv)
    if args.seed < 0:
        parser.error(f"--seed must not be negative, got {args.seed}")

    record = measure(seed=args.seed)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    if args.json:
        print(json.dumps(record, indent=2, sort_keys=True))
        return 0
    print(f"{record['metric']} = {record['value']} ({record['unit']})")
    print(
        f"{record['right']} of {record['flagged']} flagged, of {record['cases']} injected, "
        f"run id {record['run_id']}"
    )
    for row in record["faults"]:
        print(
            f"  {row['fault']:<22} {row['injected']:<8} flagged {row['flagged']:>3} "
            f"physics {row['physics']:>3} device {row['device']:>3} "
            f"undetermined {row['undetermined']:>3}"
        )
    for row in record["signals"]:
        print(
            f"  {row['signal']:<26} matched the cause in {row['matched_injected_cause']} "
            f"of {row['observed']}"
        )
    plain = record["plain_majority_of_seven_rows"]
    print(f"a plain count of the seven rows gets {plain['right']} of {record['flagged']} right")
    print(f"wrote {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
