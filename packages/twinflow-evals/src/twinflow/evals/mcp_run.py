"""`twinflow-evals mcp`: one recorded run's tools, served over MCP.

The agent's own entry point, `python -m twinflow.agent.mcp`, reaches
`query_metric` alone, because the other producers live in packages the agent
may not import. This module is the composition that has them: it records one
run of the suite's line and hands `twinflow.agent.mcp.McpServer` the registry
`twinflow-evals ask` answers from, with the run's facility profile as the
facility config resource.
"""

from __future__ import annotations

import argparse
import contextlib
import sys
import tempfile
from collections.abc import Iterable
from pathlib import Path

from twinflow.agent.mcp import McpServer, policy_from, serve_stdio
from twinflow.agent.mcp_http import read_token, serve_http
from twinflow.agent.tools import DirectoryArtifactSink
from twinflow.evals.generate import SuiteSpec
from twinflow.evals.recorded import RecordedRun, recorded_registry

EXIT_REFUSED_POLICY = 2


def serve_recorded_run(
    root: Path | str,
    *,
    spec_path: Path | str,
    variant: str | None,
    seed: int | None,
    artifacts_dir: Path | str | None,
    policy_args: argparse.Namespace,
    http_port: int | None = None,
    token_file: Path | str | None = None,
    allowed_hosts: Iterable[str] = (),
) -> int:
    """Record the run, then answer MCP messages on stdio until stdin ends.

    With `http_port` the messages come over HTTP on that loopback port, from a
    client that holds the token in `token_file`, until the process is
    interrupted.

    `variant` and `seed` default to the first of each the suite spec names.
    A policy the server refuses exits 2 with the reason on stderr and serves
    nothing.
    """
    base = Path(root)
    spec = SuiteSpec.load(base / spec_path)
    try:
        policy = policy_from(policy_args)
        if (http_port is None) != (token_file is None):
            raise ValueError("--http and --token-file go together")
        token = None if token_file is None else read_token(token_file)
    except ValueError as error:
        sys.stderr.write(f"{error}\n")
        return EXIT_REFUSED_POLICY
    # The protocol allows nothing on stdout that is not a message, so whatever
    # recording the run prints goes to stderr.
    with contextlib.redirect_stdout(sys.stderr):
        recorded = RecordedRun.record(
            base,
            variant=variant or spec.variants[0].id,
            seed=seed if seed is not None else spec.seeds[0],
            spec_path=spec_path,
        )
        artifacts = artifacts_dir or tempfile.mkdtemp(prefix="twinflow-mcp-artifacts-")
        registry = recorded_registry(recorded, artifacts=DirectoryArtifactSink(artifacts))
    server = McpServer(
        registry,
        policy=policy,
        facility_path=base / spec.facility_profile,
        run_id=recorded.run.run_id,
    )
    if http_port is None or token is None:
        serve_stdio(server)
        return 0
    try:
        serve_http(server, token=token, port=http_port, allowed_hosts=allowed_hosts)
    except (ValueError, OverflowError, OSError) as error:
        sys.stderr.write(f"{error}\n")
        return EXIT_REFUSED_POLICY
    return 0


__all__ = ["serve_recorded_run"]
