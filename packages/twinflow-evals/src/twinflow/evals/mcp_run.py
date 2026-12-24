"""`twinflow-evals mcp`: one recorded run's tools, served over MCP on stdio.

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
from pathlib import Path

from twinflow.agent.mcp import McpServer, policy_from, serve_stdio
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
) -> int:
    """Record the run, then answer MCP messages on stdio until stdin ends.

    `variant` and `seed` default to the first of each the suite spec names.
    A policy the server refuses exits 2 with the reason on stderr and serves
    nothing.
    """
    base = Path(root)
    spec = SuiteSpec.load(base / spec_path)
    try:
        policy = policy_from(policy_args)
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
    serve_stdio(McpServer(registry, policy=policy, facility_path=base / spec.facility_profile))
    return 0


__all__ = ["serve_recorded_run"]
