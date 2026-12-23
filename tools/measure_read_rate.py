#!/usr/bin/env python3
"""Measure read-rate control charts over a seeded fleet of portals against their geometry.

    uv run --no-sync python tools/measure_read_rate.py
    uv run --no-sync python tools/measure_read_rate.py --seed 20260813 --json

Behind `just measure-read-rate`, and the producer of the artifact
`tools/check_measured_claims.py` resolves the metric marker through. Gate
VAL-GATE-RF-002 is the claim, and `tests/test_read_rate_charts.py` runs it.

WHAT IS MEASURED
----------------
A fleet of portals is built from one seed. Each has its own antenna aim, tag
distance and tilt, conveyor speed, tag population, material in the way, and
noise floor, so each has its own read probability, and `twinflow.sensors`
computes that probability from the geometry alone.

Every portal then watches a shift of passes, drawn round by round from its own
random stream, and its read rate goes on a p-chart from `twinflow.lss`. The
chart's center line is the rate the portal was charted at. That is done at 30
seeds.

For each portal the read count has a seed-to-seed standard deviation, which is
measured here and not assumed. The gate asks that the mean charted count sits
within one such standard deviation of the count the geometry implies. The
number this tool publishes is the worst portal's gap, in those units. A value
under 1 is the gate holding at every portal.

THE WHAT-IF
-----------
Every portal's antenna is then re-aimed twice. First 40 degrees further off
the tag, then back onto the tag's bearing. Geometry predicts a direction for
each move, and the chart has to move the same way. A re-aim that changes the
geometric read probability by less than a hundredth is too small to chart and
is reported as such, not counted as agreement.

EVERY PORTAL IS ONE A SITE MAY SWITCH ON
----------------------------------------
A drawn transmit power above the limit of 47 CFR 15.247 for the antenna's gain
is turned down to that limit, through `twinflow.sensors.max_tx_power_dbm`.
Re-aiming an antenna changes neither its power nor its gain, so the what-ifs
stay inside the limit too.

WHY THE FLEET LEAVES OUT PORTALS THAT READ EVERYTHING
-----------------------------------------------------
A portal that reads every pass, or none, has no seed-to-seed spread, so "within
one standard deviation" has nothing to be within. The fleet is drawn until each
portal's read probability lies in a band that keeps the comparison meaningful.
The band is recorded in the artifact.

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
import statistics
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from twinflow.lss import ChartSpec, ControlChart
from twinflow.lss.errors import InsufficientDataError
from twinflow.rng import generator_for
from twinflow.sensors import (
    Antenna,
    Material,
    Orientation,
    PassRead,
    Propagation,
    ReadZone,
    TagModel,
    TagPose,
    Vec3,
    draw_passes,
    max_tx_power_dbm,
    read_probability,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
ARTIFACT_DIR = REPO_ROOT / "artifacts" / "measured"

METRIC = "read_rate_chart_max_deviation_sd"
TOOL = "tools/measure_read_rate.py"

#: The measurement scenario. A fixed identifier, so two runs of this tool are
#: comparable and a run under a changed scenario is visibly not.
SCENARIO = "SCN-READRATE-2"

#: Arbitrary, and fixed. Which value it is does not matter. That it never moves
#: without the artifact and the marker moving with it is the whole contract.
DEFAULT_SEED = 20260813

#: The gate names thirty seeds.
SEEDS = 30

#: Fleet scale, as WP-P3-04 has it: fifty devices.
PORTALS = 50

#: One shift of one portal: 25 chart points of 200 passes each. Twenty-five
#: subgroups is the baseline the LSS engine asks a phase I fit to have.
WINDOWS = 25
WINDOW_PASSES = 200

#: A portal is kept when its geometric read probability lies in this band.
P_BAND = (0.05, 0.995)

#: How far off the tag the first what-if turns the antenna.
REAIM_DEG = 40.0

#: A re-aim that moves the geometric read probability by less than this is too
#: small to chart.
DECISIVE_DELTA = 0.01

ANTENNA_HEIGHT_M = 1.5
TAG = TagModel(tag_type_id="inlay-a")


@dataclass(frozen=True)
class FleetPortal:
    """One portal of the fleet and the pass it watches."""

    zone: ReadZone
    pose: TagPose
    pallet_speed_mps: float
    tags_in_zone: int

    @property
    def portal_id(self) -> str:
        return self.zone.portal_id

    @property
    def azimuth_deg(self) -> float:
        return self.zone.antennas[0].boresight.azimuth_deg

    @property
    def tag_bearing_deg(self) -> float:
        """The azimuth of the tag as the antenna sees it."""
        span = self.pose.position_m - self.zone.antennas[0].position_m
        return math.degrees(math.atan2(span.y, span.x))

    def model(self) -> PassRead:
        return read_probability(
            self.zone,
            TAG,
            self.pose,
            pallet_speed_mps=self.pallet_speed_mps,
            tags_in_zone=self.tags_in_zone,
        )

    def aimed(self, azimuth_deg: float) -> FleetPortal:
        """This portal with its antenna turned to an azimuth."""
        antenna = self.zone.antennas[0]
        turned = dataclasses.replace(
            antenna,
            boresight=Orientation(azimuth_deg=azimuth_deg, elevation_deg=0.0),
        )
        return dataclasses.replace(self, zone=dataclasses.replace(self.zone, antennas=(turned,)))


def _draw_portal(rng: Any, portal_id: str) -> FleetPortal:
    materials = list(Material)
    antenna = Antenna(
        antenna_id=f"{portal_id}-a1",
        position_m=Vec3(0.0, 0.0, ANTENNA_HEIGHT_M),
        boresight=Orientation(azimuth_deg=float(rng.uniform(-25.0, 25.0))),
        peak_gain_dbi=float(rng.uniform(5.0, 8.0)),
        tx_power_dbm=float(rng.uniform(27.0, 30.0)),
        cable_loss_db=float(rng.uniform(0.5, 2.0)),
    )
    # A site may not switch on a reader above its band's limit, so a drawn
    # power above it is turned down to it.
    antenna = dataclasses.replace(
        antenna, tx_power_dbm=min(antenna.tx_power_dbm, max_tx_power_dbm(antenna))
    )
    zone = ReadZone(
        portal_id=portal_id,
        antennas=(antenna,),
        zone_length_m=float(rng.uniform(0.8, 2.0)),
        inventory_round_rate_hz=float(rng.uniform(20.0, 60.0)),
        noise_floor_dbm=float(rng.uniform(-90.0, -70.0)),
        propagation=Propagation(
            path_loss_exponent=float(rng.uniform(2.0, 2.6)),
            k_factor_db=float(rng.uniform(3.0, 9.0)),
        ),
    )
    pose = TagPose(
        position_m=Vec3(
            float(rng.uniform(4.0, 16.0)),
            float(rng.uniform(-2.0, 2.0)),
            float(rng.uniform(0.5, 2.2)),
        ),
        orientation=Orientation(
            azimuth_deg=float(rng.uniform(0.0, 360.0)),
            elevation_deg=90.0 - float(rng.uniform(0.0, 60.0)),
        ),
        occluding_material=materials[int(rng.integers(0, len(materials)))],
        depth_in_pallet=int(rng.integers(0, 3)),
    )
    return FleetPortal(
        zone=zone,
        pose=pose,
        pallet_speed_mps=float(rng.uniform(1.0, 5.0)),
        tags_in_zone=int(rng.integers(1, 41)),
    )


def build_fleet(*, seed: int, portals: int = PORTALS) -> tuple[FleetPortal, ...]:
    """The fleet of one seed. Each portal is redrawn until its read probability is in the band."""
    rng = generator_for("tools.read_rate.fleet", base_seed=seed)
    low, high = P_BAND
    fleet: list[FleetPortal] = []
    for index in range(portals):
        portal_id = f"portal-{index + 1:02d}"
        for _ in range(10_000):
            candidate = _draw_portal(rng, portal_id)
            if low <= candidate.model().p_read <= high:
                fleet.append(candidate)
                break
        else:
            raise RuntimeError(f"no geometry in the band was drawn for {portal_id}")
    return tuple(fleet)


def chart_shift(portal: FleetPortal, *, seed: int) -> tuple[float, int, bool]:
    """One shift of one portal at one seed: the charted rate, the read count, and whether it fit.

    A shift in which every window reads the same count has no variation, and
    the LSS engine refuses to put limits on it. Its rate is still its rate, the
    pooled proportion a p-chart's center line is, so that is what is returned,
    with the flag down. It happens to a portal re-aimed onto its tag, which
    then reads every pass.
    """
    rng = generator_for(f"sensor.rfid_read.{portal.portal_id}.rounds", base_seed=seed)
    rounds_read = draw_passes(rng, portal.model(), WINDOWS * WINDOW_PASSES)
    read = (rounds_read > 0).reshape(WINDOWS, WINDOW_PASSES).sum(axis=1)
    counts = [int(count) for count in read]
    chart = ControlChart(
        ChartSpec(chart_id=f"read-rate-{portal.portal_id}", chart_type="p", data_type="binary")
    )
    try:
        fit = chart.fit(counts, sizes=WINDOW_PASSES)
    except InsufficientDataError:
        return sum(counts) / (WINDOWS * WINDOW_PASSES), sum(counts), False
    return fit.center_line, sum(counts), True


def chart_over_seeds(portal: FleetPortal, seeds: list[int]) -> tuple[list[float], list[int], int]:
    """Charted rates, read counts, and how many shifts the chart put limits on."""
    shifts = [chart_shift(portal, seed=seed) for seed in seeds]
    return (
        [rate for rate, _, _ in shifts],
        [count for _, count, _ in shifts],
        sum(fitted for _, _, fitted in shifts),
    )


def _portal_row(portal: FleetPortal, seeds: list[int]) -> dict[str, Any]:
    passes = WINDOWS * WINDOW_PASSES
    rates, counts, fitted = chart_over_seeds(portal, seeds)
    geometric = portal.model().p_read
    spread = statistics.stdev(counts)
    gap = abs(statistics.fmean(counts) - geometric * passes)
    return {
        "portal_id": portal.portal_id,
        "geometric_read_probability": round(geometric, 6),
        "charted_read_rate": round(statistics.fmean(rates), 6),
        "implied_read_count": round(geometric * passes, 3),
        "mean_read_count": round(statistics.fmean(counts), 3),
        "sd_read_count": round(spread, 3),
        "deviation_sd": round(gap / spread, 4),
        "shifts_charted": fitted,
    }


def _reaim_row(
    name: str, before: FleetPortal, after: FleetPortal, seeds: list[int]
) -> dict[str, Any]:
    geometric = after.model().p_read - before.model().p_read
    charted = statistics.fmean(chart_over_seeds(after, seeds)[0]) - statistics.fmean(
        chart_over_seeds(before, seeds)[0]
    )
    decisive = abs(geometric) >= DECISIVE_DELTA
    return {
        "portal_id": before.portal_id,
        "whatif": name,
        "from_azimuth_deg": round(before.azimuth_deg, 3),
        "to_azimuth_deg": round(after.azimuth_deg, 3),
        "geometric_delta": round(geometric, 6),
        "charted_delta": round(charted, 6),
        "decisive": decisive,
        "agrees": decisive and (geometric > 0) == (charted > 0),
    }


def reaim_whatifs(portal: FleetPortal, seeds: list[int]) -> list[dict[str, Any]]:
    """Turn the antenna 40 degrees further off the tag, then back onto the tag's bearing."""
    offset = portal.azimuth_deg - portal.tag_bearing_deg
    away = portal.aimed(portal.azimuth_deg + math.copysign(REAIM_DEG, offset))
    onto = away.aimed(portal.tag_bearing_deg)
    return [
        _reaim_row("turn_away", portal, away, seeds),
        _reaim_row("turn_onto_tag", away, onto, seeds),
    ]


def run_id_for(*, seed: int, seeds: int, portals: int) -> str:
    """A run id that is a function of the run's inputs, so one seed is one run."""
    canonical = json.dumps(
        {
            "scenario": SCENARIO,
            "seed": seed,
            "seeds": seeds,
            "portals": portals,
            "windows": WINDOWS,
            "window_passes": WINDOW_PASSES,
            "band": P_BAND,
            "reaim_deg": REAIM_DEG,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    digest = hashlib.blake2b(canonical.encode("utf-8"), digest_size=6).hexdigest()
    return f"read-rate-{digest}"


def measure(*, seed: int = DEFAULT_SEED, seeds: int = SEEDS, portals: int = PORTALS) -> dict:
    """The whole measurement, as the record the artifact carries."""
    seed_list = [seed + index for index in range(seeds)]
    fleet = build_fleet(seed=seed, portals=portals)
    rows = [_portal_row(portal, seed_list) for portal in fleet]
    whatifs = [row for portal in fleet for row in reaim_whatifs(portal, seed_list)]
    decisive = [row for row in whatifs if row["decisive"]]
    return {
        "metric": METRIC,
        "value": round(max(row["deviation_sd"] for row in rows), 2),
        "unit": "seed-to-seed standard deviation of the read count",
        "seed": seed,
        "seeds": seed_list,
        "run_id": run_id_for(seed=seed, seeds=seeds, portals=portals),
        "tool": TOOL,
        "scenario": SCENARIO,
        "method": (
            "per portal, the gap between the mean read count charted on a p-chart over the "
            "seeds and the count the portal's geometry implies, divided by the seed-to-seed "
            "standard deviation of that count; the value is the largest gap in the fleet"
        ),
        "portals": portals,
        "windows": WINDOWS,
        "window_passes": WINDOW_PASSES,
        "read_probability_band": list(P_BAND),
        "fleet": rows,
        "reaim": {
            "turn_deg": REAIM_DEG,
            "decisive_delta": DECISIVE_DELTA,
            "whatifs": len(whatifs),
            "decisive": len(decisive),
            "agree": sum(row["agrees"] for row in decisive),
            "too_small_to_chart": len(whatifs) - len(decisive),
            "rows": whatifs,
        },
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
    reaim = record["reaim"]
    print(f"{record['metric']} = {record['value']} ({record['unit']})")
    print(f"{record['portals']} portals, {len(record['seeds'])} seeds, run id {record['run_id']}")
    print(
        f"re-aims: {reaim['agree']} of {reaim['decisive']} decisive moves charted in the "
        f"direction geometry predicts, {reaim['too_small_to_chart']} too small to chart"
    )
    print(f"wrote {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
