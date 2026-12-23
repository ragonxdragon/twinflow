#!/usr/bin/env python3
"""The design's antenna question, answered with numbers through the agent's tool.

    uv run python scripts/demo/rf_whatif.py

"Dock 3 misses four percent of reads: add an antenna, re-aim the existing one,
or slow the conveyor" is the example section 5.24 of docs/design/iot-fleet.md
gives. This script builds a dock whose portal misses about that share, asks the
agent's `run_rf_whatif` tool for each of the three changes and for more power,
and prints what each one does.

`DockWhatIf` is the `RfWhatIfRunner` behind the tool. It holds a dock scene and
the tag poses each portal has to read. For one call it applies the change with
the RF model of `twinflow.sensors`, samples the read rate of both arms on
common random numbers, and hands the samples to the hypothesis engine of
`twinflow.lss`.

The design asks for the test through an event round trip (section 5.30), so
that the RF model never imports the statistics engine. No event bus port
exists yet. The runner calls the engine directly from here, above both
packages, and neither package imports the other.

The dock is a modeling assumption: one knocked antenna six meters from a pallet
of five tags, the fifth of them two cases deep in cardboard. No site was
measured to set it.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
from collections.abc import Mapping
from decimal import Decimal
from pathlib import Path
from typing import Any

from twinflow.agent import (
    RUN_RF_WHATIF,
    AutonomyTier,
    RfWhatIfRequest,
    RfWhatIfResult,
    ToolError,
    ToolRegistry,
    build_default_registry,
)
from twinflow.evals.recorded import verdict_payload
from twinflow.lss import compare
from twinflow.lss.errors import LssError
from twinflow.rng import generator_for
from twinflow.sensors import (
    Antenna,
    DockScene,
    Evaluation,
    Material,
    Orientation,
    PlacementProblem,
    ReadZone,
    RfError,
    Span,
    TagModel,
    TagPose,
    Vec3,
    WhatIf,
    sample_read_rates,
    whatif_add_antenna,
    whatif_reaim_antenna,
    whatif_set_conveyor_speed,
    whatif_set_power,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
METRICS_PATH = REPO_ROOT / "profiles" / "micro_fulfillment.metrics.yaml"

PORTAL = "dock3-portal-a"
NEIGHBOR = "dock4-portal-a"
ANTENNA = f"{PORTAL}-a1"

#: The conveyor's speed past both portals, in meters a second.
LINE_SPEED_MPS = 2.0

#: The stream the pass draws of one portal's what-ifs come from.
PASS_STREAM = "whatif.rf.{portal_id}.passes"

#: The sample every candidate is tested on, so the candidates share their draws.
SAMPLE = {"replications": 30, "passes": 200, "seed": 20260813}


def _decimal(value: float) -> Decimal:
    """Through repr, so 0.1 arrives as 0.1 and not as its binary approximation."""
    return Decimal(repr(float(value)))


def _set(value: Decimal | None) -> float:
    """A setting the change reads. The args model refuses a call that leaves one out."""
    if value is None:
        raise RfError("the call left out a setting its change reads")
    return float(value)


def _levels(before: float, after: float) -> dict[str, Decimal]:
    was, now = _decimal(before), _decimal(after)
    return {"before": was, "after": now, "delta": now - was}


class DockWhatIf:
    """`RfWhatIfRunner` over a dock scene, the RF model, and the hypothesis engine.

    `poses` maps a portal to the tag poses it has to read. The poses of every
    other portal are the foreign tags of a call, so a change that reaches a
    neighbor's pallet shows as a cross-read.
    """

    def __init__(
        self,
        scene: DockScene,
        *,
        tag: TagModel,
        poses: Mapping[str, tuple[TagPose, ...]],
        pallet_speed_mps: float,
    ) -> None:
        self._scene = scene
        self._tag = tag
        self._poses = dict(poses)
        self._speed = pallet_speed_mps

    def run(self, request: RfWhatIfRequest) -> dict[str, Any]:
        try:
            whatif = self.whatif(request)
            rng = generator_for(
                PASS_STREAM.format(portal_id=request.portal_id), base_seed=request.seed
            )
            samples = sample_read_rates(
                rng, whatif, replications=request.replications, passes=request.passes
            )
        except RfError as error:
            raise ToolError(f"the RF model refused: {error}") from None
        payload: dict[str, Any] = {
            "read_rate": _levels(whatif.before.read_rate, whatif.after.read_rate),
            "cross_read_rate": _levels(whatif.before.cross_read_rate, whatif.after.cross_read_rate),
            "throughput_cost": _levels(whatif.before.throughput_cost, whatif.after.throughput_cost),
            "compliant": whatif.compliant,
            "replications": request.replications,
            "passes": request.passes,
            "seed": request.seed,
        }
        if samples.before == samples.after:
            return {
                **payload,
                "test": None,
                "test_note": (
                    f"every one of the {request.replications} replications read the same "
                    f"share of its {request.passes} passes in both arms, so there is no "
                    f"variance to test"
                ),
            }
        stream = PASS_STREAM.format(portal_id=request.portal_id)
        try:
            result = compare(
                list(samples.after),
                list(samples.before),
                crn_integrity={stream: (samples.draws, samples.draws)},
            )
        except (LssError, ValueError, ArithmeticError) as error:
            raise ToolError(f"the hypothesis engine refused: {error}") from None
        return {**payload, "test": verdict_payload(result), "test_note": None}

    def whatif(self, request: RfWhatIfRequest) -> WhatIf:
        """The change the call names, priced by the RF model."""
        zone = self._scene.zone(request.portal_id)
        if request.change == "add_antenna":
            first = zone.antennas[0]
            added = dataclasses.replace(
                first,
                antenna_id=str(request.antenna_id),
                position_m=Vec3(_set(request.x_m), _set(request.y_m), _set(request.z_m)),
                boresight=Orientation(
                    azimuth_deg=_set(request.azimuth_deg),
                    elevation_deg=_set(request.elevation_deg),
                ),
                tx_power_dbm=_set(request.tx_power_dbm),
            )
            return whatif_add_antenna(self.problem(request.portal_id, first.antenna_id), added)
        if request.change == "set_conveyor_speed":
            problem = self.problem(request.portal_id, zone.antennas[0].antenna_id)
            return whatif_set_conveyor_speed(problem, _set(request.speed_mps))
        problem = self.problem(request.portal_id, str(request.antenna_id))
        if request.change == "set_power":
            return whatif_set_power(problem, _set(request.tx_power_dbm))
        held = problem.antenna().boresight
        aim = Orientation(
            azimuth_deg=held.azimuth_deg
            if request.azimuth_deg is None
            else float(request.azimuth_deg),
            elevation_deg=held.elevation_deg
            if request.elevation_deg is None
            else float(request.elevation_deg),
        )
        return whatif_reaim_antenna(problem, aim)

    def problem(self, portal_id: str, antenna_id: str) -> PlacementProblem:
        """One antenna of one portal as the scene has it, with nothing left to search."""
        zone = self._scene.zone(portal_id)
        if portal_id not in self._poses:
            raise RfError(f"no tag poses are held for portal {portal_id!r}")
        antenna = next((held for held in zone.antennas if held.antenna_id == antenna_id), None)
        if antenna is None:
            raise RfError(f"portal {portal_id!r} has no antenna {antenna_id!r}")
        return PlacementProblem(
            scene=self._scene,
            portal_id=portal_id,
            antenna_id=antenna_id,
            tag=self._tag,
            poses=self._poses[portal_id],
            pallet_speed_mps=self._speed,
            x_m=Span.fixed(antenna.position_m.x),
            y_m=Span.fixed(antenna.position_m.y),
            z_m=Span.fixed(antenna.position_m.z),
            azimuth_deg=Span.fixed(antenna.boresight.azimuth_deg),
            elevation_deg=Span.fixed(antenna.boresight.elevation_deg),
            tx_power_dbm=Span.fixed(antenna.tx_power_dbm),
            foreign_poses=tuple(
                (other, pose)
                for other, poses in sorted(self._poses.items())
                if other != portal_id
                for pose in poses
            ),
        )

    def baseline(self, portal_id: str) -> Evaluation:
        """What the portal does as the scene stands."""
        problem = self.problem(portal_id, self._scene.zone(portal_id).antennas[0].antenna_id)
        return whatif_set_conveyor_speed(problem, self._speed).before


# --------------------------------------------------------------------------
# the dock of the design's example
# --------------------------------------------------------------------------

#: How far the portals stand apart along the dock wall, in meters.
DOOR_GAP_M = 9.0

#: A pallet's tags: where each sits from its door, how it is turned, and what it
#: sits behind. The fifth is two cases deep in cardboard.
PALLET = (
    (6.0, 0.3, 0.6, 90.0, 0.0, Material.NONE, 0),
    (6.0, -0.3, 1.0, 90.0, 0.0, Material.NONE, 0),
    (6.0, 0.0, 1.4, 90.0, 0.0, Material.NONE, 0),
    (6.0, 0.4, 1.8, 90.0, 0.0, Material.NONE, 0),
    (6.3, -0.2, 1.2, 90.0, 30.0, Material.CARDBOARD, 2),
)


def _portal(portal_id: str, y_m: float, azimuth_deg: float, power_dbm: float) -> ReadZone:
    antenna = Antenna(
        antenna_id=f"{portal_id}-a1",
        position_m=Vec3(0.0, y_m, 1.5),
        boresight=Orientation(azimuth_deg=azimuth_deg),
        peak_gain_dbi=6.0,
        tx_power_dbm=power_dbm,
        cable_loss_db=1.0,
    )
    return ReadZone(
        portal_id=portal_id,
        antennas=(antenna,),
        zone_length_m=1.2,
        inventory_round_rate_hz=40.0,
    )


def _pallet_at(y_m: float) -> tuple[TagPose, ...]:
    return tuple(
        TagPose(
            position_m=Vec3(x, y + y_m, z),
            orientation=Orientation(azimuth_deg=azimuth, elevation_deg=elevation),
            occluding_material=material,
            depth_in_pallet=depth,
        )
        for x, y, z, azimuth, elevation, material, depth in PALLET
    )


def dock_three() -> DockWhatIf:
    """Dock 3 with its antenna knocked 40 degrees off the pallet, and dock 4 beside it."""
    scene = DockScene(
        zones=(_portal(PORTAL, 0.0, -40.0, 24.0), _portal(NEIGHBOR, DOOR_GAP_M, 0.0, 30.0))
    )
    return DockWhatIf(
        scene,
        tag=TagModel(tag_type_id="inlay-a"),
        poses={PORTAL: _pallet_at(0.0), NEIGHBOR: _pallet_at(DOOR_GAP_M)},
        pallet_speed_mps=LINE_SPEED_MPS,
    )


#: The candidates, in the order the design's sentence names them, and more power.
CANDIDATES: tuple[tuple[str, dict[str, Any]], ...] = (
    (
        "add an antenna",
        {
            "change": "add_antenna",
            "antenna_id": f"{PORTAL}-a2",
            "x_m": 0,
            "y_m": 0,
            "z_m": "2.2",
            "azimuth_deg": 0,
            "elevation_deg": -10,
            "tx_power_dbm": 24,
        },
    ),
    ("re-aim the antenna", {"change": "reaim_antenna", "antenna_id": ANTENNA, "azimuth_deg": 0}),
    ("slow the conveyor", {"change": "set_conveyor_speed", "speed_mps": "1.0"}),
    ("raise the power", {"change": "set_power", "antenna_id": ANTENNA, "tx_power_dbm": 30}),
)


def registry_for(runner: DockWhatIf) -> ToolRegistry:
    return build_default_registry(metrics_path=METRICS_PATH, rf_whatif=runner)


def ask(registry: ToolRegistry, settings: Mapping[str, Any]) -> RfWhatIfResult:
    """One candidate through the tool, as the agent's executor calls it."""
    call = registry.bind(RUN_RF_WHATIF, {"portal_id": PORTAL, **settings, **SAMPLE})
    value = registry.invoke(call, tier=AutonomyTier.L1).value
    assert isinstance(value, RfWhatIfResult)
    return value


def candidates() -> list[tuple[str, RfWhatIfResult]]:
    registry = registry_for(dock_three())
    return [(label, ask(registry, settings)) for label, settings in CANDIDATES]


def _row(label: str, result: RfWhatIfResult) -> dict[str, Any]:
    test = result.test
    return {
        "candidate": label,
        "change": result.change,
        "read_rate_before": float(result.read_rate.before),
        "read_rate_after": float(result.read_rate.after),
        "read_rate_delta": float(result.read_rate.delta),
        "cross_read_delta": float(result.cross_read_rate.delta),
        "throughput_cost_delta": float(result.throughput_cost.delta),
        "compliant": result.compliant,
        "test": None if test is None else test.test,
        "p_value": None if test is None else test.p_value,
        "decision": result.test_note if test is None else test.decision,
        "not_reported": list(result.not_reported),
    }


def render(rows: list[dict[str, Any]]) -> str:
    lines = [
        f"{PORTAL} reads {rows[0]['read_rate_before']:.1%} of tag passes as it stands.",
        "",
        f"{'candidate':<20}{'read rate':>10}{'change':>9}{'cross-read':>12}"
        f"{'speed lost':>12}{'lawful':>8}  test",
    ]
    for row in rows:
        verdict = (
            "no test: the samples did not differ"
            if row["test"] is None
            else f"{row['test']}, p = {row['p_value']:.2g}, {row['decision']}"
        )
        lines.append(
            f"{row['candidate']:<20}{row['read_rate_after']:>10.1%}"
            f"{row['read_rate_delta']:>+9.1%}{row['cross_read_delta']:>+12.1%}"
            f"{row['throughput_cost_delta']:>+12.0%}{'yes' if row['compliant'] else 'no':>8}"
            f"  {verdict}"
        )
    lines.append("")
    lines.append(f"Not reported by any producer yet: {', '.join(rows[0]['not_reported'])}.")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--json", action="store_true", help="print the rows as JSON")
    args = parser.parse_args(argv)
    rows = [_row(label, result) for label, result in candidates()]
    print(json.dumps(rows, indent=2) if args.json else render(rows))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
