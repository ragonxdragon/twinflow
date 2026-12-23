"""The facility doctor: what is still the template's, and what no run carries.

The loader answers "does this file load". The doctor answers the two questions
that come after it for somebody describing their own building, and neither is
an error, so nothing else in the package would ever say them. Each test below
edits a fresh copy of the template the way an author would and reads the report
back.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from twinflow.config import (
    DEFAULT_TEMPLATE,
    NO_MODEL,
    OFF_TEMPLATE,
    SCHEMA_GAPS,
    STILL_DEFAULT,
    TEMPLATES,
    ConfigError,
    Severity,
    doctor,
    init_facility,
    load_facility,
    template_path,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
SCHEMA = REPO_ROOT / "schemas" / "config" / "facility" / "v1.json"


def _fresh(tmp_path: Path) -> Path:
    return init_facility(tmp_path / "facility.yaml")


def _edit(path: Path, old: str, new: str) -> None:
    """Replace one line of the file, and fail when that line is not there once."""
    text = path.read_text(encoding="utf-8")
    assert text.count(old) == 1, f"{old!r} occurs {text.count(old)} times"
    path.write_text(text.replace(old, new), encoding="utf-8")


def _append(path: Path, flow: str) -> None:
    """Add one flow, written in ahead of the comment block that closes the file."""
    anchor = "    station_id: putaway-01\n    arrival_rate_per_hour: 6\n"
    _edit(path, anchor, anchor + flow)


PICK_STATION = "    - id: pick-01\n      type: picking\n      zone: storage\n      capacity: 4\n"


# ------------------------------------------------------------------ templates


def test_every_template_is_a_shipped_profile_that_loads():
    assert DEFAULT_TEMPLATE in TEMPLATES
    for name in sorted(TEMPLATES):
        document, diagnostics = load_facility(template_path(name))
        assert document["version"] == "1"
        assert diagnostics == []


def test_an_unknown_template_is_refused_by_name():
    with pytest.raises(ValueError, match="micro"):
        template_path("mega")


def test_init_writes_the_template_and_the_copy_loads(tmp_path):
    target = _fresh(tmp_path)
    assert target.read_bytes() == template_path(DEFAULT_TEMPLATE).read_bytes()
    _document, diagnostics = load_facility(target, strict=True)
    assert diagnostics == []


def test_init_does_not_write_over_a_file_an_author_has_edited(tmp_path):
    target = _fresh(tmp_path)
    _edit(target, "capacity: 2", "capacity: 5")
    edited = target.read_bytes()
    with pytest.raises(FileExistsError):
        init_facility(target)
    assert target.read_bytes() == edited


# ---------------------------------------------------- still the template's value


def test_a_fresh_copy_reports_every_measured_value_as_the_templates(tmp_path):
    report = doctor(_fresh(tmp_path))
    assert {finding.code for finding in report.still_default} == {STILL_DEFAULT}
    assert [finding.message.split(" is still")[0] for finding in report.still_default] == [
        "facility.name",
        "facility.timezone",
        "run.horizon_seconds",
        "the capacity of station 'inbound-line-01'",
        "the capacity of station 'putaway-01'",
        "the arrival rate of flow 'inbound-receipts'",
        "the arrival rate of flow 'putaway'",
    ]
    assert report.off_template == ()
    assert report.no_model == ()


def test_a_finding_points_at_the_line_the_author_would_edit(tmp_path):
    target = _fresh(tmp_path)
    lines = target.read_text(encoding="utf-8").splitlines()
    for finding in doctor(target).still_default:
        assert finding.severity is Severity.WARNING
        assert finding.suggestion
        key = lines[finding.line - 1][finding.column - 1 :].split(":")[0]
        assert key in {"name", "timezone", "horizon_seconds", "capacity", "arrival_rate_per_hour"}


def test_a_measured_value_leaves_the_report(tmp_path):
    target = _fresh(tmp_path)
    _edit(target, "capacity: 2", "capacity: 5")
    _edit(target, "timezone: America/Chicago", "timezone: Europe/Dublin")
    still = [finding.message.split(" is still")[0] for finding in doctor(target).still_default]
    assert "the capacity of station 'putaway-01'" not in still
    assert "facility.timezone" not in still
    assert "the capacity of station 'inbound-line-01'" in still


def test_a_file_with_every_value_measured_reports_none(tmp_path):
    target = _fresh(tmp_path)
    _edit(target, "name: Micro-fulfillment center dc-01", "name: Northside receiving dock")
    _edit(target, "timezone: America/Chicago", "timezone: Europe/Dublin")
    _edit(target, "horizon_seconds: 28800", "horizon_seconds: 36000")
    _edit(target, "capacity: 1", "capacity: 2")
    _edit(target, "capacity: 2\n\nflows", "capacity: 3\n\nflows")
    text = target.read_text(encoding="utf-8")
    assert text.count("arrival_rate_per_hour: 6") == 2
    target.write_text(
        text.replace("arrival_rate_per_hour: 6", "arrival_rate_per_hour: 7.5"), encoding="utf-8"
    )
    report = doctor(target)
    assert report.still_default == ()
    assert report.findings == ()


# ------------------------------------------------------------ what no run carries


def test_a_station_the_template_lacks_is_reported_as_having_no_model(tmp_path):
    target = _fresh(tmp_path)
    _edit(target, "      capacity: 2\n", "      capacity: 2\n" + PICK_STATION)
    report = doctor(target)
    assert [finding.code for finding in report.no_model] == [NO_MODEL]
    assert "'pick-01'" in report.no_model[0].message
    assert "inbound-line-01, putaway-01" in report.no_model[0].message
    assert report.off_template == ()


def test_a_flow_into_a_station_with_no_model_is_reported_with_it(tmp_path):
    target = _fresh(tmp_path)
    _edit(target, "      capacity: 2\n", "      capacity: 2\n" + PICK_STATION)
    _append(target, "  - id: pick-orders\n    station_id: pick-01\n    arrival_rate_per_hour: 40\n")
    report = doctor(target)
    assert [finding.message.split(" takes")[0] for finding in report.no_model] == [
        "station 'pick-01'",
        "flow 'pick-orders'",
    ]
    assert report.off_template == ()


def test_a_missing_template_station_is_reported_as_off_the_line_the_twin_runs(tmp_path):
    target = _fresh(tmp_path)
    text = target.read_text(encoding="utf-8")
    text = text.replace("    - id: putaway-01\n", "    - id: reserve-01\n")
    text = text.replace("    station_id: putaway-01\n", "    station_id: reserve-01\n")
    target.write_text(text, encoding="utf-8")
    report = doctor(target)
    assert {finding.code for finding in report.off_template} == {OFF_TEMPLATE}
    messages = " | ".join(finding.message for finding in report.off_template)
    assert "needs station 'putaway-01'" in messages
    assert "flow 'putaway' feeds station 'reserve-01'" in messages
    assert [finding.message.split(" takes")[0] for finding in report.no_model] == [
        "station 'reserve-01'"
    ]


def test_a_retyped_template_station_is_reported(tmp_path):
    target = _fresh(tmp_path)
    _edit(target, "type: putaway", "type: sortation")
    report = doctor(target)
    assert len(report.off_template) == 1
    assert "typed 'sortation'" in report.off_template[0].message
    assert "'putaway'" in report.off_template[0].message


def test_a_second_flow_into_a_template_station_is_reported(tmp_path):
    target = _fresh(tmp_path)
    _append(
        target, "  - id: returns\n    station_id: inbound-line-01\n    arrival_rate_per_hour: 2\n"
    )
    report = doctor(target)
    assert len(report.off_template) == 1
    assert "flow 'returns' is a second flow into station 'inbound-line-01'" in (
        report.off_template[0].message
    )


def test_the_doctor_reads_only_a_file_that_loads(tmp_path):
    target = _fresh(tmp_path)
    _edit(target, "station_id: putaway-01", "station_id: putawya-01")
    with pytest.raises(ConfigError) as caught:
        doctor(target)
    assert "TF-C101" in {finding.code for finding in caught.value.diagnostics}


# ----------------------------------------------------------- what the schema lacks


def _property_names(node: object) -> set[str]:
    found: set[str] = set()
    if isinstance(node, dict):
        for name, child in node.get("properties", {}).items():
            found.add(name)
            found |= _property_names(child)
        for key in sorted(node):
            if key != "properties":
                found |= _property_names(node[key])
    elif isinstance(node, list):
        for child in node:
            found |= _property_names(child)
    return found


def test_the_gaps_are_reviewed_whenever_the_facility_schema_grows():
    """A tripwire. The gap list says what schema v1 has no member for, so a new
    member is the moment a row may have stopped being true. This fails on any
    new key, and passing it again means reading SCHEMA_GAPS against the schema.
    """
    schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
    assert _property_names(schema) == {
        "arrival_rate_per_hour",
        "capacity",
        "description",
        "facility",
        "flows",
        "horizon_seconds",
        "id",
        "layout",
        "name",
        "replication_index",
        "run",
        "seed",
        "station_id",
        "stations",
        "tick_hz",
        "timezone",
        "type",
        "version",
        "zone",
        "zones",
    }, "the facility schema changed: read SCHEMA_GAPS in doctor.py against it, then update this set"


def test_every_gap_names_what_is_missing_and_where_a_run_takes_it_from():
    assert SCHEMA_GAPS
    for gap in SCHEMA_GAPS:
        assert gap.quantity
        assert gap.declared_as
    assert len({gap.quantity for gap in SCHEMA_GAPS}) == len(SCHEMA_GAPS)


# ------------------------------------------------------------------ the report


def test_the_rendered_report_carries_every_section(tmp_path):
    target = _fresh(tmp_path)
    report = doctor(target)
    rendered = report.render(target.read_text(encoding="utf-8").splitlines())
    assert f"warning[{STILL_DEFAULT}]" in rendered
    assert "Still the micro template's value: 7" in rendered
    assert "Off the line the twin runs: none" in rendered
    assert "In this file and in no run: none" in rendered
    assert f"Not carried by facility schema v1: {len(SCHEMA_GAPS)}" in rendered
    for gap in SCHEMA_GAPS:
        assert gap.quantity in rendered
