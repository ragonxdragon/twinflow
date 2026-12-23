"""VG-IOT-12 of docs/design/iot-fleet.md: the throughput of a Gen2 frame against its size.

The claim is that a frame reads at most about 1 / e of its slots, and reads
best when its size is within one Q step of the population. The design document
attributes the figure to Schoute, 1983, a paper that was not retrieved, so this
file also holds the sweep to the expression that counting gives, which needs no
citation: T / L * (1 - 1 / L) ** (T - 1).

`tools/measure_gen2_throughput.py` is the measurement, and this file runs it.
The gate as section 5.22 words it asks for a maximum within 0.010 of 0.368.
That holds where the population is large. One tag in one slot is read every
time, so the bound is applied at 512 tags, the largest population of the sweep,
and every smaller one is held to the counting expression instead.

What falsifies it: a maximum at 512 tags outside 0.358 to 0.378, a best frame
more than one Q step from its population, a point of the sweep off the counting
expression, or a standard error above 0.010, which is the gate failing its own
precondition.
"""

from __future__ import annotations

import importlib.util
import json
import math
import sys
from pathlib import Path

import pytest

from twinflow.rng import generator_for
from twinflow.sensors import best_q, expected_frame_throughput, frame_outcome

REPO_ROOT = Path(__file__).resolve().parents[1]
TOOL = REPO_ROOT / "tools" / "measure_gen2_throughput.py"
ARTIFACT = REPO_ROOT / "artifacts" / "measured" / "gen2_frame_max_throughput.json"


def _load():
    spec = importlib.util.spec_from_file_location("measure_gen2_throughput", TOOL)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


tool = _load()


@pytest.fixture(scope="module")
def record() -> dict:
    return tool.measure()


# ------------------------------------------------------------- the gate


def test_the_sweep_is_the_one_the_gate_names(record):
    assert record["q_values"] == list(range(10))
    assert record["max_tags"] == 512
    assert record["replications"] == 200
    assert record["closed_form"]["points"] == 10 * 512


def test_the_noise_floor_is_measured_and_is_under_the_tolerance(record):
    """The gate's own precondition: a maximum known no better than 0.010 proves nothing."""
    assert 0 < record["standard_error"] <= 0.010


def test_the_maximum_at_the_largest_population_is_one_over_e(record):
    assert record["at"] == {"tags": 512, "q": 9}
    assert record["reference"]["limit"] == round(1 / math.e, 6)
    assert 0.358 <= record["value"] <= 0.378
    assert abs(record["value"] - record["reference"]["limit"]) <= 0.010


def test_every_population_reads_best_within_one_q_step_of_its_size(record):
    best = record["best_frames"]
    assert best["populations"] == 512
    assert best["within_one_q_step"] == 512


def test_every_point_of_the_sweep_sits_on_the_counting_expression(record):
    assert record["closed_form"]["outside"] == []


def test_a_population_between_two_frame_sizes_reads_below_one_over_e(record):
    """A frame is a power of two, so the best frame of an awkward population is a poor fit."""
    lowest = record["best_frames"]["lowest"]
    assert lowest["throughput"] < 0.358
    assert lowest["tags"] not in {1 << q for q in range(10)}
    expected = expected_frame_throughput(lowest["tags"], best_q(lowest["tags"], q_max=9))
    assert lowest["throughput"] == pytest.approx(expected, abs=5 * lowest["standard_error"])


def test_small_matched_frames_read_above_one_over_e(record):
    """One over e is where a matched frame tends, not a ceiling on it."""
    rows = {row["tags"]: row for row in record["matched_frames"]}
    assert rows[1]["throughput"] == rows[1]["expected"] == 1.0
    assert rows[2]["expected"] == 0.5
    assert rows[4]["throughput"] > 0.378
    for row in record["matched_frames"]:
        allowed = 5 * row["standard_error"] + 1e-6
        assert abs(row["throughput"] - row["expected"]) <= allowed, row


# ------------------------------------------------------------- the Q loop


def test_the_q_loop_reads_every_population_it_is_given(record):
    loop = record["q_loop"]
    assert [row["tags"] for row in loop["rows"]] == [5, 40, 200]
    assert all(row["complete"] == loop["runs"] == 100 for row in loop["rows"])


def test_the_q_loop_spends_more_slots_on_a_larger_population(record):
    slots = [row["mean_slots"] for row in record["q_loop"]["rows"]]
    assert slots == sorted(slots)
    assert slots[1] > 4 * slots[0]


def test_the_q_loop_does_not_beat_the_frame_it_cannot_see(record):
    """A reader that guesses the population reads no better than one that knows it."""
    for row in record["q_loop"]["rows"]:
        assert 0.25 < row["mean_throughput"] < 0.378, row
        assert row["mean_slots_per_tag"] > math.e - 0.1, row


# ------------------------------------------------------------- the tool itself


def test_the_tool_counts_a_frame_the_way_the_package_does():
    """The sweep counts frames with an array. The package counts them one slot at a time."""
    for q, tags in ((0, 3), (3, 8), (5, 40), (9, 500)):
        name = f"rf.collision.check-q{q}.slot"
        counted = tool.frame_singles(generator_for(name, base_seed=11), q, tags, 1)
        frame = frame_outcome(generator_for(name, base_seed=11), tags, q)
        assert [int(count) for count in counted] == [frame.single]


def test_the_step_rule_is_a_factor_of_two_either_way():
    assert tool.within_one_q_step(1, 0)
    assert tool.within_one_q_step(2, 0)
    assert not tool.within_one_q_step(3, 0)
    assert tool.within_one_q_step(256, 9)
    assert not tool.within_one_q_step(255, 9)


def test_one_seed_is_one_run(record):
    assert record["run_id"] == tool.run_id_for(seed=tool.DEFAULT_SEED)
    assert record["run_id"] != tool.run_id_for(seed=tool.DEFAULT_SEED + 1)
    assert record["seed"] == tool.DEFAULT_SEED


def test_the_published_artifact_is_this_codes_output(record):
    """The number in the README cannot outlive a change to the slot draw."""
    assert json.loads(ARTIFACT.read_text(encoding="utf-8")) == json.loads(json.dumps(record))


def test_the_cli_writes_the_artifact_it_prints(record, tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(tool, "measure", lambda *, seed: record)
    out = tmp_path / "throughput.json"
    assert tool.main(["--out", str(out)]) == 0
    printed = capsys.readouterr().out
    written = json.loads(out.read_text(encoding="utf-8"))
    assert written["metric"] == "gen2_frame_max_throughput"
    assert f"{written['metric']} = {written['value']}" in printed
    assert written["run_id"] in printed


def test_a_negative_seed_is_a_bad_argument():
    with pytest.raises(SystemExit) as raised:
        tool.main(["--seed", "-1"])
    assert raised.value.code == 2
