#!/usr/bin/env python3
"""Record one shift and write it as a static site that plays in a browser.

    just demo-site
    uv run python scripts/demo/build_replay.py --out site/replay

The run is the one the scripted demo asserts on, from the same beats at the
same seed. `twinflow.replay.record` lays it out as a `replay.manifest.v1`
bundle and measures it against `BG-BUNDLE-1`; `twinflow.replay.publish` writes
the shipped dashboard page, a `config.json` that points it at the bundle, the
bundle, its dataset card, and its provenance. Any static host serves it, with no
API behind it.

`--moved-from DIR` also writes a page at DIR that sends a reader on to the
site, so a link to where the replay used to live keeps working.
"""

from __future__ import annotations

import argparse
import os
from collections.abc import AsyncIterator
from importlib.metadata import version
from pathlib import Path
from typing import Any

from recorded_answers import load_cassette, transcript
from serve_dashboard import DEFAULT_SPEED, SPEED_PRESETS, judge, record
from ten_minute_demo import EPOCH, Stage

from twinflow.dashboard import DashboardConfig
from twinflow.replay import Bundle, ReplayConfig, check, publish
from twinflow.replay import record as record_bundle
from twinflow.schemas import Envelope
from twinflow.schemas.log_invariants import in_total_order

#: One simulated hour of events to a chunk, so a longer recording grows in files
#: rather than in the size of one.
CHUNK_SECONDS = 3600

#: Where the published site is served under the Pages origin.
BASE_PATH = "/twinflow/replay/"


class DemoRunner:
    """The scripted demo's recorded run, behind the `SimRunner` protocol.

    The beats run once, in the constructor, and `run` replays the historian.
    The seed and horizon are the beats' own, so a request for any other seed is
    refused rather than answered with this run under the wrong label.
    """

    def __init__(self, stage: Stage) -> None:
        if stage.historian is None or stage.clock is None:
            raise RuntimeError("the recording beats finished without a historian and a clock")
        self.stage = stage
        self.snapshot = stage.historian.snapshot

    def run(self, *, seed: int, config: Path, until_sim_seconds: float) -> AsyncIterator[Envelope]:
        if seed != self.snapshot.seed:
            raise ValueError(f"this runner records seed {self.snapshot.seed}, not {seed}")
        historian = self.stage.historian
        assert historian is not None

        async def stream() -> AsyncIterator[Envelope]:
            for event in in_total_order(historian.replay()):
                yield event

        return stream()


def replay_config(runner: DemoRunner) -> ReplayConfig:
    snapshot = runner.snapshot
    historian = runner.stage.historian
    assert historian is not None
    return ReplayConfig(
        seed=snapshot.seed,
        config=Path(snapshot.profile),
        until_sim_seconds=snapshot.horizon_ticks / snapshot.tick_hz,
        run={
            **snapshot.payload(),
            "log_hash": historian.hash(),
            "sim_epoch": EPOCH.isoformat(),
            "synthetic": "fully_synthetic",
            "twinflow_version": version("twinflow-replay"),
        },
        chunk_seconds=CHUNK_SECONDS,
    )


def viewer_config(stage: Stage) -> dict[str, Any]:
    clock = stage.clock
    assert clock is not None
    config = DashboardConfig(
        mode="replay",
        run_id=stage.run_id,
        epoch=EPOCH,
        tick_hz=clock.tick_hz,
        speed_presets=SPEED_PRESETS,
        default_speed=DEFAULT_SPEED,
    ).bootstrap()
    del config["api_base_url"]
    return config


def record_demo() -> tuple[Stage, Bundle]:
    """Run the demo's beats and lay the run out as a bundle.

    The agent's answers are resolved from the committed cassette through the
    answer pipeline, so a build needs no model and a stale answer stops it.
    """
    stage = record()
    runner = DemoRunner(stage)
    report, cassette = judge(stage), load_cassette()
    return stage, record_bundle(
        replay_config(runner),
        runner,
        findings=report,
        transcript=transcript(stage, report, cassette),
        cassette=cassette,
    )


def build(out: Path) -> dict[str, Any]:
    """Write the site to `out`, which must be absent or empty, and return the manifest."""
    if out.exists() and any(out.iterdir()):
        raise FileExistsError(f"{out} is not empty; remove it or name another directory")
    stage, bundle = record_demo()
    publish(bundle, out, base_path=BASE_PATH, viewer_config=viewer_config(stage))
    report = check(out / "bundle")
    if not report.ok:
        raise RuntimeError("the published bundle failed its check:\n" + "\n".join(report.problems))
    return bundle.manifest.model_dump(mode="json", by_alias=True, exclude_none=True)


def moved_page(target: str) -> str:
    """A page that sends a reader on to `target`, with no script."""
    return (
        "<!doctype html>\n"
        '<html lang="en">\n'
        "  <head>\n"
        '    <meta charset="utf-8" />\n'
        '    <meta http-equiv="Content-Security-Policy" content="default-src \'none\'" />\n'
        f'    <meta http-equiv="refresh" content="0; url={target}" />\n'
        "    <title>The recorded shift has moved</title>\n"
        "  </head>\n"
        "  <body>\n"
        f'    <p>The recorded shift has moved to <a href="{target}">{target}</a>.</p>\n'
        "  </body>\n"
        "</html>\n"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Write one recorded shift as a static site.")
    parser.add_argument("--out", type=Path, default=Path("site/replay"), help="an empty directory")
    parser.add_argument(
        "--moved-from", type=Path, default=None, help="also write a page here that links to --out"
    )
    args = parser.parse_args(argv)

    manifest = build(args.out)
    if args.moved_from is not None:
        args.moved_from.mkdir(parents=True, exist_ok=True)
        target = os.path.relpath(args.out, args.moved_from).replace(os.sep, "/") + "/"
        (args.moved_from / "index.html").write_text(moved_page(target), encoding="utf-8")

    run, budget = manifest["run"], manifest["budget"]
    print(f"{args.out}: log hash {run['log_hash']}, {budget['bytes_gz']} bytes gzipped")
    print(f"preview it with: uv run python -m http.server --directory {args.out.as_posix()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
