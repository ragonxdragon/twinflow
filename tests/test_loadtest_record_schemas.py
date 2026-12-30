"""The two `repo.loadtest` schemas, held to the design and to the records of committed curves.

The schemas are hand-written. This file holds their fields to
docs/design/repo-craft.md, and holds every record the package makes from
`benchmarks/` to them.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, cast

import jsonschema
import pytest
import yaml

from twinflow.loadtest import (
    CRITERIA,
    STAGES,
    HardwareProfile,
    LoadSample,
    ScalingReport,
    read_baseline,
    sample_records,
    summary_records,
)

ROOT = Path(__file__).resolve().parents[1]
SUBJECTS = ("repo/loadtest_sample", "repo/loadtest_summary")
SAMPLE, SUMMARY = (
    json.loads((ROOT / "schemas" / subject / "v1.json").read_text(encoding="utf-8"))
    for subject in SUBJECTS
)
CURVES = sorted((ROOT / "benchmarks").glob("c*/*.json"))
DESIGN = (ROOT / "docs/design/repo-craft.md").read_text(encoding="utf-8")


def refused(payload: dict[str, Any], schema: dict[str, Any]) -> bool:
    return not jsonschema.Draft202012Validator(schema).is_valid(payload)


def without(payload: dict[str, Any], key: str) -> dict[str, Any]:
    return {name: value for name, value in payload.items() if name != key}


def design_fields(name: str) -> str:
    """The shape cell of one row of the record table in section 4."""
    row = next(line for line in DESIGN.splitlines() if line.startswith(f"| `{name}` "))
    return row.split("|")[4]


@pytest.mark.parametrize(("subject", "schema"), [(SUBJECTS[0], SAMPLE), (SUBJECTS[1], SUMMARY)])
def test_the_registry_declares_each_subject_at_the_tag_of_its_phase(
    subject: str, schema: dict[str, Any]
) -> None:
    registry = yaml.safe_load((ROOT / "schemas/registry.yaml").read_text(encoding="utf-8"))
    roadmap = yaml.safe_load((ROOT / "roadmap.yaml").read_text(encoding="utf-8"))
    package = next(each for each in roadmap["work_packages"] if each["id"] == "WP-P3-15")
    entry = registry["subjects"][subject]
    (version,) = entry["versions"]

    assert entry["owner"] == "twinflow-loadtest"
    assert (version["file"], version["status"]) == (f"{subject}/v1.json", "current")
    assert version["since"] == schema["x-twinflow-since"] == package["release"].lstrip("v")
    assert schema["$schema"] == registry["dialect"]
    assert schema["$id"] == f"twinflow:schemas/{subject}/v1.json"
    jsonschema.Draft202012Validator.check_schema(schema)


def test_a_sample_has_the_fields_of_the_model_and_of_the_design() -> None:
    added = set(re.findall(r"[a-z_]{3,}", design_fields("repo.loadtest.sample").split("plus")[1]))
    fields = set(SAMPLE["properties"])
    assert added == {"hardware_profile", "topology", "broker", "seed", "container_digests"}
    assert fields == set(LoadSample.model_fields) | added | {"run_id"}
    assert SAMPLE["required"] == list(SAMPLE["properties"])
    assert tuple(SAMPLE["properties"]["backpressure"]["properties"]) == STAGES
    for schema in (SAMPLE, SUMMARY):
        hardware = schema["properties"]["hardware_profile"]
        assert hardware["required"] == list(HardwareProfile.model_fields)
        assert hardware == SAMPLE["properties"]["hardware_profile"]


def test_a_summary_has_the_fields_of_the_design() -> None:
    cell = design_fields("repo.loadtest.summary").strip().strip("`")
    knee = SUMMARY["properties"]["knee"]
    named = cell.replace("knee{" + ",".join(knee["properties"]) + "}", "knee")
    assert named.split(", ") == list(SUMMARY["properties"]) == SUMMARY["required"]
    assert knee["required"] == list(knee["properties"])
    assert tuple(knee["properties"]["criterion"]["enum"]) == CRITERIA
    assert knee["properties"]["binding_resource"]["enum"] == [*STAGES, None]


@pytest.mark.parametrize("path", CURVES, ids=lambda path: path.stem)
def test_every_record_of_a_committed_curve_is_one_its_schema_takes(path: Path) -> None:
    """The committed curves measured no queue, no buffer, and no broker process."""
    curve = ScalingReport.from_json(path)
    samples = sample_records(curve, run_id="run-1")
    assert len(samples) == len(curve.samples)
    for record in samples:
        jsonschema.validate(record, SAMPLE)
        for name in (
            "ingest_queue_depth_max", "buffer_bytes_max", "broker_cpu_pct", "broker_rss_mb",
        ):  # fmt: skip
            assert record[name] is None, name
        assert str(record["broker"]).endswith(
            "@" + cast(dict, record["container_digests"])["broker"]
        )

    summaries = summary_records(
        curve,
        run_id="run-1",
        samples_ref="samples.jsonl",
        baseline=read_baseline(ROOT / "benchmarks" / "baseline.json"),
        baseline_ref="benchmarks/baseline.json",
    )
    for record in summaries:
        jsonschema.validate(record, SUMMARY)


def test_what_the_schemas_refuse() -> None:
    curve = ScalingReport.from_json(CURVES[0])
    sample = sample_records(curve, run_id="run-1")[0]
    summary = summary_records(curve, run_id="run-1", samples_ref="samples.jsonl")[0]
    for payload, schema in ((sample, SAMPLE), (summary, SUMMARY)):
        assert not refused(payload, schema)
        for key in payload:
            assert refused(without(payload, key), schema), key
        assert refused({**payload, "sim_ts": 1}, schema)
        assert refused({**payload, "run_id": ""}, schema)
    measured = {"broker_cpu_pct": 140.0, "broker_rss_mb": 8.0, "ingest_queue_depth_max": 0}
    assert not refused({**sample, **measured}, SAMPLE)
    for change in (
        {"broker_cpu_pct": -1.0},
        {"shed_total": None},
        {"backpressure": {"disk": 1}},
        {"container_digests": {"broker": "latest"}},
    ):
        assert refused({**sample, **change}, SAMPLE), change
