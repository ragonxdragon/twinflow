"""The E1 replay measurements: a record from the real source, or a refusal."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

TOOL = Path(__file__).resolve().parents[1] / "tools" / "measure_replay.py"


@pytest.fixture(scope="module")
def measure():
    spec = importlib.util.spec_from_file_location("measure_replay", TOOL)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def observation(tmp_path: Path, **changes) -> Path:
    seen = {
        "url": "https://ragonxdragon.github.io/twinflow/replay/",
        "cpu_throttling_rate": 4,
        "samples_seconds": [1.0, 1.2, 1.1, 1.4, 1.0, 1.3, 1.2, 1.1, 1.0, 1.5],
        "run_id": "fixture-run",
        "seed": 7,
        "log_hash": "00",
        "commit": "abc",
        "ci_run_url": "https://github.com/ragonxdragon/twinflow/actions/runs/1",
    }
    seen.update(changes)
    path = tmp_path / "first-frame.json"
    path.write_text(json.dumps(seen), encoding="utf-8")
    return path


def test_a_deployed_observation_becomes_a_median_with_its_run(measure, tmp_path: Path):
    record = measure.first_frame(observation(tmp_path))

    assert record["value"] == 1.15
    assert record["unit"] == "second"
    assert {"seed", "run_id", "tool", "commit"} <= set(record)
    assert (measure.REPO_ROOT / record["tool"]).is_file()


@pytest.mark.parametrize(
    "changes",
    [
        {"url": "http://127.0.0.1:8000/replay/"},
        {"cpu_throttling_rate": 1},
        {"samples_seconds": [1.0, 1.1]},
        {"commit": None},
    ],
    ids=["local server", "unthrottled", "too few loads", "no commit"],
)
def test_an_observation_that_is_not_the_gate_measurement_is_refused(
    measure, tmp_path: Path, changes
):
    with pytest.raises(SystemExit) as raised:
        measure.first_frame(observation(tmp_path, **changes))
    assert raised.value.code == 2


def test_parity_refuses_while_no_governed_metric_has_an_expression(measure, monkeypatch):
    monkeypatch.setattr(measure, "_built_manifest", lambda: ({}, ["manifest.json"]))
    with pytest.raises(measure.Unmeasurable) as raised:
        measure.query_parity()
    assert any("expression" in item for item in raised.value.missing)


def test_grounding_refuses_a_bundle_with_no_transcript(measure, monkeypatch):
    manifest = {"counts": {"agent_turns": 0}}
    monkeypatch.setattr(measure, "_built_manifest", lambda: (manifest, []))
    with pytest.raises(measure.Unmeasurable) as raised:
        measure.grounding()
    assert any("no agent turn" in item for item in raised.value.missing)
