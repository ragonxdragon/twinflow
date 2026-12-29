"""`twinflow-evals mcp`: a scripted client's session against one recorded run.

The session the design names `e2e_mcp_session`: list the tools, call three
read tools, run a what-if at the shipped tier, be denied the next one when the
budget is spent, and be refused a write. Every producer is the recorded run's
own, so the what-if here is two real replications of the line.
"""

from __future__ import annotations

import http.client
import io
import json
import re
import subprocess
import sys
import types
from typing import Any

import pytest

from twinflow.evals.cli import main

META = {
    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
    "io.modelcontextprotocol/clientInfo": {"name": "scripted", "version": "0"},
    "io.modelcontextprotocol/clientCapabilities": {},
}
WINDOW = {"start_sim_ticks": 0, "end_sim_ticks": 3_600_000_000}
WHATIF = {
    "config_change": [{"op": "replace", "path": "/layout/stations/0/capacity", "value": 2}],
    "horizon": 3_600_000_000,
    "replications": 2,
    "seed": 1,
}


def call(request_id: int, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    return request(request_id, "tools/call", name=tool, arguments=arguments)


def request(request_id: int, method: str, **params: Any) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": method,
        "params": {**params, "_meta": META},
    }


SESSION = [
    request(1, "tools/list"),
    call(2, "query_metric", {"metric": "twin.throughput.units_per_hour", "time_window": WINDOW}),
    call(3, "get_findings", {"window": WINDOW}),
    call(4, "get_bottleneck", {"window": WINDOW}),
    call(5, "run_whatif", WHATIF),
    call(6, "run_whatif", WHATIF),
    call(7, "apply_change", {"decision_id": "d1"}),
    request(8, "resources/read", uri="twinflow://facility/config"),
    request(9, "resources/list"),
]


@pytest.fixture(scope="module")
def replies(repo_root, tmp_path_factory) -> dict[int, dict[str, Any]]:
    """Run the command once over the whole session, on stand-in streams."""
    sent = "".join(json.dumps(message) + "\n" for message in SESSION).encode("utf-8")
    written = io.BytesIO()
    argv = [
        "--root",
        str(repo_root),
        "mcp",
        "--sim-budget",
        "per_whatif=1",
        "--artifacts",
        str(tmp_path_factory.mktemp("mcp-artifacts")),
    ]
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(sys, "stdin", types.SimpleNamespace(buffer=io.BytesIO(sent)))
        patch.setattr(sys, "stdout", types.SimpleNamespace(buffer=written))
        assert main(argv) == 0
    lines = written.getvalue().splitlines()
    assert len(lines) == len(SESSION)
    return {reply["id"]: reply for reply in map(json.loads, lines)}


def test_the_session_lists_every_tool_the_recorded_run_has_a_producer_for(replies):
    assert [tool["name"] for tool in replies[1]["result"]["tools"]] == [
        "explain_finding",
        "get_bottleneck",
        "get_findings",
        "get_work_in_process",
        "query_metric",
        "run_capability_report",
        "run_whatif",
    ]


@pytest.mark.parametrize("request_id", [2, 3, 4])
def test_three_read_tools_answer_with_a_result_that_cites_its_ids(replies, request_id):
    result = replies[request_id]["result"]

    assert result["isError"] is False
    assert result["structuredContent"]["result_ids"]
    assert json.loads(result["content"][0]["text"]) == result["structuredContent"]


def test_a_what_if_runs_at_the_shipped_tier(replies):
    result = replies[5]["result"]

    assert result["isError"] is False
    assert result["structuredContent"]["replications"] == 2
    assert result["structuredContent"]["kpi_deltas"]


def test_the_next_what_if_is_denied_once_the_budget_is_spent(replies):
    result = replies[6]["result"]

    assert result["isError"] is True
    assert "per_whatif budget is spent" in result["content"][0]["text"]


def test_a_write_is_refused_because_no_write_tool_is_registered(replies):
    """`apply_change` is designed and not built, so the refusal is an unknown tool."""
    assert replies[7]["error"]["code"] == -32602
    assert replies[7]["error"]["message"].startswith("Unknown tool: apply_change")


def test_the_facility_config_reads_as_tainted_data(replies, repo_root):
    (content,) = replies[8]["result"]["contents"]
    envelope = json.loads(content["text"])
    profile = repo_root / "profiles" / "micro_fulfillment.yaml"

    assert envelope["tainted"] is True
    assert envelope["data"] == {"text": profile.read_text(encoding="utf-8")}


def test_the_recorded_run_has_a_transcript_a_client_can_find(replies):
    uris = [resource["uri"] for resource in replies[9]["result"]["resources"]]
    (transcript,) = (uri for uri in uris if uri.endswith("/transcript"))

    assert transcript.startswith("twinflow://run/")


def test_a_policy_the_server_refuses_exits_before_anything_is_served(repo_root, capsys):
    assert main(["--root", str(repo_root), "mcp", "--allow-write"]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "L3" in captured.err


def test_the_command_takes_every_policy_flag_the_server_declares_with_its_default():
    """The flags are declared twice so that building this parser loads no
    agent. This holds the two declarations to one meaning."""
    import argparse

    from twinflow.agent.mcp import add_policy_arguments, policy_from
    from twinflow.evals.cli import build_parser

    declared = argparse.ArgumentParser()
    add_policy_arguments(declared)
    flags = sorted(
        option for action in declared._actions for option in action.option_strings if option != "-h"
    )
    spelled = ["--tier", "L3", "--allow-write", "--no-simulate", "--sim-budget", "per_whatif=2"]
    spelled += ["--max-tool-calls", "5"]

    assert flags == [
        "--allow-write",
        "--help",
        "--max-tool-calls",
        "--no-simulate",
        "--sim-budget",
        "--tier",
    ]
    for argv in ([], spelled):
        here = build_parser().parse_args(["mcp", *argv])
        assert policy_from(here) == policy_from(declared.parse_args(argv))


@pytest.mark.parametrize("given", [["--http", "0"], ["--token-file", "absent"]])
def test_a_port_and_a_token_file_go_together(given, repo_root, capsys):
    assert main(["--root", str(repo_root), "mcp", *given]) == 2
    assert "go together" in capsys.readouterr().err


def test_a_token_that_is_too_short_stops_the_command_before_it_records(repo_root, tmp_path, capsys):
    token = tmp_path / "token"
    token.write_text("short", encoding="utf-8")
    argv = ["--root", str(repo_root), "mcp", "--http", "0", "--token-file", str(token)]

    assert main(argv) == 2
    assert "at least 32" in capsys.readouterr().err


def test_the_recorded_run_is_served_over_http_to_a_client_with_the_token(repo_root, tmp_path):
    """The command as a process: it names its address on stderr and then answers."""
    token = tmp_path / "token"
    token.write_text("0123456789abcdef" * 2, encoding="utf-8")
    argv = ["--root", str(repo_root), "mcp", "--http", "0", "--token-file", str(token)]
    code = f"from twinflow.evals.cli import main; raise SystemExit(main({argv!r}))"
    process = subprocess.Popen(
        [sys.executable, "-c", code], stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, text=True
    )
    try:
        assert process.stderr is not None
        named = (re.search(r"http://127\.0\.0\.1:(\d+)/mcp", line) for line in process.stderr)
        port = next(int(match[1]) for match in named if match)
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
        connection.request(
            "POST",
            "/mcp",
            json.dumps(request(1, "tools/list")),
            {
                "Authorization": f"Bearer {token.read_text(encoding='utf-8')}",
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                "MCP-Protocol-Version": "2026-07-28",
                "Mcp-Method": "tools/list",
            },
        )
        reply = json.loads(connection.getresponse().read())
        connection.close()
    finally:
        process.kill()
        process.communicate()

    assert "run_whatif" in [tool["name"] for tool in reply["result"]["tools"]]
