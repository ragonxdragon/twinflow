"""The agent entry point: the three commands and the two refusals."""

from __future__ import annotations

import json

import pytest

from twinflow.agent import QUERY_METRIC, build_default_registry
from twinflow.agent.__main__ import EXIT_INVALID, EXIT_REFUSED, run

METRICS = "profiles/starter_dc.metrics.yaml"
CALL = {
    "metric": "twin.throughput.units_per_hour",
    "time_window": {"start_sim_ticks": 0, "end_sim_ticks": 3_600_000_000},
}


@pytest.fixture
def registry(repo_root):
    return build_default_registry(metrics_path=repo_root / METRICS)


def test_tools_lists_every_registered_tool_with_its_tier(registry):
    status, text = run(["tools"], registry)
    assert status == 0
    assert [tool["name"] for tool in json.loads(text)] == [QUERY_METRIC]
    assert json.loads(text)[0]["tier"] == "L1"


def test_schema_prints_the_schema_a_model_is_constrained_to(registry):
    status, text = run(["schema", QUERY_METRIC], registry)
    assert status == 0
    assert json.loads(text) == registry.json_schemas()[QUERY_METRIC]


def test_a_valid_call_prints_the_result_with_its_argument_digest(registry):
    status, text = run(["call", QUERY_METRIC, json.dumps(CALL)], registry)
    body = json.loads(text)
    assert status == 0
    assert body["tool"] == QUERY_METRIC
    assert body["args_sha256"] == registry.bind(QUERY_METRIC, CALL).args_sha256
    assert body["value"]["metric"]["id"] == CALL["metric"]


def test_an_invalid_argument_exits_without_running_the_tool(registry):
    status, text = run(["call", QUERY_METRIC, '{"metric": "x"}'], registry)
    assert status == EXIT_INVALID
    assert "time_window" in text


def test_malformed_json_is_an_invalid_argument_rather_than_a_crash(registry):
    status, _ = run(["call", QUERY_METRIC, "{not json"], registry)
    assert status == EXIT_INVALID


def test_the_exit_codes_are_distinct():
    assert EXIT_INVALID != EXIT_REFUSED != 0
