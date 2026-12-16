#!/usr/bin/env python3
"""Record one shift and open it in the dashboard.

    just dashboard
    uv run python scripts/demo/serve_dashboard.py

The run is the one the scripted demo asserts on: the same beats build it, from
the same profile at the same seed, so the log hash on the page is the hash
`just demo` prints. It is served the way the garage tier serves it, by two
processes' worth of surface on two ports, with the browser reading the REST API
across origins.
"""

from __future__ import annotations

import argparse
import threading
from typing import Any

import uvicorn
from ten_minute_demo import (
    EPOCH,
    Stage,
    beat_config,
    beat_determinism,
    beat_namespace,
    beat_sensors,
    beat_sparkplug,
    beat_storage,
    beat_twin,
)

from twinflow.api import create_api
from twinflow.dashboard import DashboardConfig, create_app
from twinflow.lss import CycleTimeStandard, cycle_time_findings

#: The beats that produce a recorded run, in the order the demo performs them.
RECORDING_BEATS = (
    beat_config,
    beat_namespace,
    beat_twin,
    beat_determinism,
    beat_sensors,
    beat_sparkplug,
    beat_storage,
)

#: Faster than the package defaults, because a shift is eight simulated hours
#: and 60x would play it for eight minutes.
SPEED_PRESETS = (0.0, 1.0, 60.0, 300.0, 600.0, 1800.0)
DEFAULT_SPEED = 600.0


def record() -> Stage:
    stage = Stage()
    for beat in RECORDING_BEATS:
        beat(stage)
    return stage


#: The demo's line never changes speed, so the page has to say what a finding on
#: it means. Without this sentence a reader would take each one for a fault.
CONTEXT = (
    "Each finding is a Western Electric rule that fired on cycle time, charted against the "
    "time the model declares. Nothing in this run changed the process, so these are the false "
    "alarms the rules raise on a healthy line."
)


def judge(stage: Stage) -> dict[str, Any]:
    """The recorded run's findings, as the API serves them and the bundle carries them."""
    historian, spec = stage.historian, stage.spec
    if historian is None or spec is None:
        raise RuntimeError("the recording beats finished without a historian and a line spec")
    standards: dict[str, CycleTimeStandard] = {}
    for station in (spec.receiving, spec.putaway):
        service = station.service_time
        if service.family != "lognormal" or service.shape is None:
            raise RuntimeError(f"{station.station_id} is not lognormal, so no chart here fits it")
        standards[station.station_id] = CycleTimeStandard(service.scale_s, service.shape)
    found = cycle_time_findings(
        historian.replay(), standards, run_id=stage.run_id, tick_hz=spec.tick_hz
    )
    return {"context": CONTEXT, "findings": [f.model_dump(mode="json") for f in found]}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Record one shift and open it in the dashboard.")
    parser.add_argument("--port", type=int, default=8080, help="the dashboard's port")
    parser.add_argument("--api-port", type=int, default=8000, help="the REST API's port")
    args = parser.parse_args(argv)

    stage = record()
    historian, clock = stage.historian, stage.clock
    if historian is None or clock is None:
        raise RuntimeError("the recording beats finished without a historian and a clock")

    api = create_api(
        runs={stage.run_id: historian},
        clock=clock,
        findings={stage.run_id: judge(stage)},
        browser_origins=tuple(f"http://{host}:{args.port}" for host in ("127.0.0.1", "localhost")),
    )
    config = DashboardConfig(
        port=args.port,
        api_base_url=f"http://127.0.0.1:{args.api_port}",
        run_id=stage.run_id,
        epoch=EPOCH,
        tick_hz=clock.tick_hz,
        speed_presets=SPEED_PRESETS,
        default_speed=DEFAULT_SPEED,
    )
    threading.Thread(
        target=uvicorn.Server(
            uvicorn.Config(api, host="127.0.0.1", port=args.api_port, log_level="warning")
        ).run,
        daemon=True,
    ).start()

    print(f"{len(historian)} events recorded, log hash {historian.hash()}")
    print(f"dashboard: http://127.0.0.1:{args.port}   (Ctrl+C stops it)", flush=True)
    uvicorn.run(
        create_app(config, clock=lambda: int(clock.now())),
        host="127.0.0.1",
        port=args.port,
        log_level="warning",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
