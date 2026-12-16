#!/usr/bin/env python3
"""Record one shift and write it as a static site that plays in a browser.

    just demo-site
    uv run python scripts/demo/build_replay.py --out site/demo

The output is the shipped dashboard page, a `config.json` that points it at a
bundle, and the bundle: `replay.manifest.v1` and the event log in gzipped
chunks of canonical JSON. Any static host serves it, with no API behind it.

The manifest states only what this recording has. It carries no keyframes and no
agent turns, because nothing in this release produces them.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
from importlib.metadata import version
from pathlib import Path
from typing import Any

from serve_dashboard import DEFAULT_SPEED, SPEED_PRESETS, judge, record
from ten_minute_demo import EPOCH

from twinflow.dashboard import DashboardConfig, index_html
from twinflow.dashboard.app import CSP_TEMPLATE
from twinflow.schemas.log_invariants import canonical_bytes, in_total_order, pretty_json

#: One simulated hour of events to a chunk, so a longer recording grows in files
#: rather than in the size of one.
CHUNK_SECONDS = 3600

_CHARSET = '<meta charset="utf-8" />\n'

#: `frame-ancestors` is dropped because a browser ignores it in markup.
_POLICY = " ".join(CSP_TEMPLATE.format(api_origin="").replace(" ;", ";").split()).replace(
    "frame-ancestors 'none'; ", ""
)
POLICY_META = f'    <meta http-equiv="Content-Security-Policy" content="{_POLICY}" />\n'


def _page() -> str:
    page = index_html()
    if page.count(_CHARSET) != 1:
        raise RuntimeError("the dashboard page no longer declares its charset exactly once")
    return page.replace(_CHARSET, _CHARSET + POLICY_META)


def _write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def build(out: Path) -> dict[str, Any]:
    """Write the site to `out`, which must be absent or empty, and return the manifest."""
    if out.exists() and any(out.iterdir()):
        raise FileExistsError(f"{out} is not empty; remove it or name another directory")

    stage = record()
    historian, clock = stage.historian, stage.clock
    if historian is None or clock is None:
        raise RuntimeError("the recording beats finished without a historian and a clock")
    snapshot = historian.snapshot
    ticks = CHUNK_SECONDS * snapshot.tick_hz

    by_chunk: dict[int, list[bytes]] = {}
    for event in in_total_order(historian.replay()):
        line = canonical_bytes(event.model_dump(mode="json", exclude_none=True))
        by_chunk.setdefault(int(event.twinflowsimts) // ticks, []).append(line)

    chunks: list[dict[str, object]] = []
    for index, (hour, lines) in enumerate(sorted(by_chunk.items())):
        # mtime=0, because a timestamp in the header would differ between builds.
        data = gzip.compress(b"\n".join(lines) + b"\n", mtime=0)
        path = f"events/{index:04d}.ndjson.gz"
        _write(out / "replay" / path, data)
        chunks.append(
            {
                "path": path,
                "sim_time_range": [hour * CHUNK_SECONDS, (hour + 1) * CHUNK_SECONDS],
                "envelopes": len(lines),
                "bytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            }
        )

    report = judge(stage)
    findings = pretty_json(report).encode("utf-8")
    _write(out / "replay" / "findings.json", findings)

    manifest: dict[str, Any] = {
        "schema": "replay.manifest.v1",
        "run": {
            **snapshot.payload(),
            "log_hash": historian.hash(),
            "sim_epoch": EPOCH.isoformat(),
            "synthetic": "fully_synthetic",
            "twinflow_version": version("twinflow-dashboard"),
        },
        "counts": {
            "envelopes": len(historian),
            "findings": len(report["findings"]),
            "agent_turns": 0,
        },
        "chunks": chunks,
        "findings": {
            "path": "findings.json",
            "bytes": len(findings),
            "sha256": hashlib.sha256(findings).hexdigest(),
        },
        "keyframes": [],
    }
    _write(out / "replay" / "manifest.json", pretty_json(manifest).encode("utf-8"))

    config = DashboardConfig(
        mode="replay",
        run_id=stage.run_id,
        epoch=EPOCH,
        tick_hz=clock.tick_hz,
        speed_presets=SPEED_PRESETS,
        default_speed=DEFAULT_SPEED,
    ).bootstrap()
    del config["api_base_url"]
    config["bundle"] = "replay/manifest.json"
    _write(out / "config.json", pretty_json(config).encode("utf-8"))
    _write(out / "index.html", _page().encode("utf-8"))
    return manifest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Write one recorded shift as a static site.")
    parser.add_argument("--out", type=Path, default=Path("site/demo"), help="an empty directory")
    args = parser.parse_args(argv)

    run = build(args.out)["run"]
    size = sum(path.stat().st_size for path in args.out.rglob("*") if path.is_file())
    print(f"{args.out}: {size} bytes, log hash {run['log_hash']}")
    print(f"preview it with: uv run python -m http.server --directory {args.out.as_posix()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
