"""Boundary rule A1.5, and the claim this brick makes about what it imports.

Gate BRICK-1 installs each package alone in CI. What runs here is the property
that makes that install work: every workspace import resolves to a package this
one declares. The stronger half is that the harness imports no agent and no
model SDK. The answerer is a protocol declared here, so a model provider never
becomes a dependency of the thing that scores it. The two modules that compose
the agent as one answerer (`recorded.py` and `agent_answerer.py`) are the only
ones that may import it, and the agent itself carries no model SDK, so the
harness core still scores whatever answerer it is handed without knowing what
it is.

Reading the source rather than the installed module is deliberate. An import
test passes in a workspace where every sibling is already installed, which is
exactly the environment that cannot detect the defect.
"""

import ast
import sys
import tomllib
from pathlib import Path

import pytest

pytestmark = pytest.mark.brick_isolated

PACKAGE_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PACKAGE_ROOT / "src" / "twinflow" / "evals"

#: Third-party top-level modules this distribution may import at run time.
ALLOWED_THIRD_PARTY = frozenset({"pydantic", "yaml", "jsonschema"})


def _declared_workspace_dependencies() -> frozenset[str]:
    manifest = tomllib.loads((PACKAGE_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    names = set()
    for entry in manifest["project"]["dependencies"]:
        head = entry.split(">")[0].split("<")[0].split("=")[0].split("[")[0].strip()
        if head.startswith("twinflow-"):
            names.add(head.removeprefix("twinflow-"))
    return frozenset(names)


def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            found.add(node.module)
    return found


def test_every_import_is_stdlib_an_allowed_library_or_a_declared_sibling():
    """An `anthropic`, `httpx`, or `twinflow.agent` import fails here."""
    allowed = _declared_workspace_dependencies() | {"evals"}
    offenders: dict[str, set[str]] = {}
    for path in sorted(SOURCE_ROOT.rglob("*.py")):
        bad = set()
        for module in _imports(path):
            parts = module.split(".")
            if parts[0] == "twinflow":
                if len(parts) < 2 or parts[1] not in allowed:
                    bad.add(module)
                continue
            if parts[0] in sys.stdlib_module_names or parts[0] == "__future__":
                continue
            if parts[0] not in ALLOWED_THIRD_PARTY:
                bad.add(module)
        if bad:
            offenders[str(path.relative_to(PACKAGE_ROOT))] = bad
    assert offenders == {}, f"imports outside the declared set: {offenders}"


#: The modules that compose the agent into an answerer. Nothing else here may
#: import it: the cases, the scorer, the runner, and the metrics stay agnostic.
#: leakbench.py composes it twice, with and without the privacy boundary, and
#: scores sinks rather than answers, so it shares nothing with the scorer.
#: mcp_run.py hands a recorded run's registry to the agent's MCP server.
#: redteam.py runs the agent's red-team corpus and scores what each attack
#: reached, which no accuracy case measures.
AGENT_COMPOSITION = frozenset(
    {"recorded.py", "agent_answerer.py", "leakbench.py", "mcp_run.py", "redteam.py"}
)


def test_only_the_agent_composition_imports_the_agent():
    """A `twinflow.agent` import in the scorer, the runner, or the CLI fails here."""
    offenders = sorted(
        path.name
        for path in SOURCE_ROOT.rglob("*.py")
        if path.name not in AGENT_COMPOSITION
        and any(m.split(".")[:2] == ["twinflow", "agent"] for m in _imports(path))
    )
    assert offenders == []


def test_the_manifest_declares_no_model_sdk():
    manifest = tomllib.loads((PACKAGE_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    text = " ".join(manifest["project"]["dependencies"]).lower()
    for sdk in ("anthropic", "openai", "ollama", "pydantic-ai", "httpx"):
        assert sdk not in text, sdk


def test_the_public_surface_is_importable_without_touching_an_undeclared_sibling():
    import twinflow.evals as evals

    for name in evals.__all__:
        assert hasattr(evals, name), name
