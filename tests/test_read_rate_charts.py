"""Gate VAL-GATE-RF-002: read-rate control charts at fleet scale, against each portal's geometry.

The gate has two clauses. A portal's charted read rate reproduces the read
probability its geometry implies, to within the seed-to-seed standard deviation
of the read count, measured over 30 seeds and published. And a portal whose
antenna is re-aimed in a what-if moves its charted rate in the direction the
geometry predicts.

`tools/measure_read_rate.py` is the measurement, and this file runs it. Three
things are held here that the tool alone cannot hold. The gate's tolerance is
applied to every portal and not to the fleet's average. The what-ifs are checked
to be the moves they claim to be, so "the chart agreed with geometry" cannot be
true of a re-aim that went nowhere. And the committed artifact is this code's
output, so the published number cannot outlive a change to the model.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

from twinflow.sensors import check_zone

REPO_ROOT = Path(__file__).resolve().parents[1]
TOOL = REPO_ROOT / "tools" / "measure_read_rate.py"
ARTIFACT = REPO_ROOT / "artifacts" / "measured" / "read_rate_chart_max_deviation_sd.json"


def _load():
    spec = importlib.util.spec_from_file_location("measure_read_rate", TOOL)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    # Registered before execution: the module's dataclasses resolve their string
    # annotations through sys.modules.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


tool = _load()


@pytest.fixture(scope="module")
def record() -> dict:
    return tool.measure()


# ------------------------------------------------------------- the first clause


def test_the_measurement_is_the_one_the_gate_names(record):
    assert len(record["seeds"]) == 30
    assert len(set(record["seeds"])) == 30
    assert record["portals"] == len(record["fleet"]) == 50
    assert len({row["portal_id"] for row in record["fleet"]}) == 50


def test_every_portal_charts_within_one_seed_to_seed_standard_deviation(record):
    for row in record["fleet"]:
        gap = abs(row["mean_read_count"] - row["implied_read_count"])
        assert row["sd_read_count"] > 0, row["portal_id"]
        assert gap <= row["sd_read_count"], row
    assert record["value"] == round(max(row["deviation_sd"] for row in record["fleet"]), 2)
    assert record["value"] <= 1.0


def test_every_shift_of_the_fleet_was_put_on_a_chart(record):
    """A rate taken off a chart the LSS engine refused to fit would not be a charted rate."""
    assert all(row["shifts_charted"] == 30 for row in record["fleet"])


def test_the_fleet_spans_portals_that_read_badly_and_portals_that_read_well(record):
    """One standard deviation is easy to hold on fifty copies of one portal."""
    low, high = record["read_probability_band"]
    chances = sorted(row["geometric_read_probability"] for row in record["fleet"])
    assert low <= chances[0] and chances[-1] <= high
    assert chances[0] < 0.2
    assert chances[-1] > 0.9
    assert len(set(chances)) == 50


def test_every_portal_of_the_fleet_is_one_a_site_may_switch_on():
    """A read rate measured on readers above the regulatory limit would describe no real dock."""
    fleet = tool.build_fleet(seed=tool.DEFAULT_SEED)
    assert len(fleet) == 50
    for portal in fleet:
        turned = portal.aimed(portal.azimuth_deg + tool.REAIM_DEG)
        for zone in (portal.zone, turned.zone):
            assert all(verdict.compliant for verdict in check_zone(zone)), portal.portal_id
    at_the_limit = [portal for portal in fleet if check_zone(portal.zone)[0].headroom_db < 1e-9]
    assert at_the_limit, "no portal was turned down, so the cap was never exercised"


def test_the_charted_rate_is_the_read_count_over_the_passes(record):
    passes = record["windows"] * record["window_passes"]
    for row in record["fleet"]:
        assert row["charted_read_rate"] == pytest.approx(row["mean_read_count"] / passes, abs=1e-6)


# ------------------------------------------------------------ the second clause


def test_every_re_aim_moves_the_chart_the_way_geometry_predicts(record):
    reaim = record["reaim"]
    assert reaim["whatifs"] == 100
    assert reaim["decisive"] >= 90
    assert reaim["agree"] == reaim["decisive"]
    for row in reaim["rows"]:
        if row["decisive"]:
            assert (row["charted_delta"] > 0) == (row["geometric_delta"] > 0), row
        else:
            assert not row["agrees"]


def test_the_two_what_ifs_are_the_moves_they_claim_to_be(record):
    """Turning away costs reads in the geometry, and turning onto the tag gives them back."""
    by_name: dict[str, list[dict]] = {"turn_away": [], "turn_onto_tag": []}
    for row in record["reaim"]["rows"]:
        by_name[row["whatif"]].append(row)
    assert len(by_name["turn_away"]) == len(by_name["turn_onto_tag"]) == 50
    assert all(row["geometric_delta"] < 0 for row in by_name["turn_away"])
    assert all(row["geometric_delta"] > 0 for row in by_name["turn_onto_tag"])
    for away in by_name["turn_away"]:
        turned = abs(away["to_azimuth_deg"] - away["from_azimuth_deg"])
        assert turned == pytest.approx(40.0, abs=1e-3)


def test_a_re_aim_too_small_to_chart_is_not_counted_as_agreement():
    portal = tool.build_fleet(seed=tool.DEFAULT_SEED, portals=1)[0]
    nudged = portal.aimed(portal.azimuth_deg + 0.01)
    row = tool._reaim_row("nudge", portal, nudged, [tool.DEFAULT_SEED, tool.DEFAULT_SEED + 1])
    assert abs(row["geometric_delta"]) < tool.DECISIVE_DELTA
    assert row["decisive"] is False
    assert row["agrees"] is False


# -------------------------------------------------------------- the publication


def test_the_committed_artifact_is_what_this_code_measures(record):
    published = json.loads(ARTIFACT.read_text(encoding="utf-8"))
    assert published["value"] == record["value"]
    assert published["run_id"] == record["run_id"]
    assert published["seed"] == record["seed"]
    assert published["tool"] == "tools/measure_read_rate.py"
    assert published["reaim"]["agree"] == record["reaim"]["agree"]
    for was, now in zip(published["fleet"], record["fleet"], strict=True):
        assert was["portal_id"] == now["portal_id"]
        for key in ("geometric_read_probability", "mean_read_count", "sd_read_count"):
            assert was[key] == pytest.approx(now[key], abs=1e-6), (was["portal_id"], key)


def test_one_seed_is_one_measurement_and_another_seed_is_another():
    first = tool.measure(seed=7, seeds=3, portals=4)
    again = tool.measure(seed=7, seeds=3, portals=4)
    other = tool.measure(seed=8, seeds=3, portals=4)
    assert first == again
    assert first["run_id"] != other["run_id"]
    assert first["fleet"] != other["fleet"]


def test_the_tool_writes_the_record_it_measured(record, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(tool, "measure", lambda **_: record)
    out = tmp_path / "nested" / "read_rate.json"

    assert tool.main(["--out", str(out)]) == 0

    assert json.loads(out.read_text(encoding="utf-8")) == record
    printed = capsys.readouterr().out
    assert f"{tool.METRIC} = {record['value']}" in printed
    assert "100 of 100 decisive moves" in printed


def test_a_negative_seed_is_refused():
    with pytest.raises(SystemExit) as stopped:
        tool.main(["--seed", "-1"])
    assert stopped.value.code == 2
