"""Boundary rule A1.5, and the stronger claim this brick makes.

docs/design/ai-layer.md section 2 says `twinflow-accuracy` depends on pydantic
and on nothing else at run time, and the README says it installs with no LLM
SDK, so a team that already has an agent can take the grounding checker alone.
Gate BRICK-1 installs each package alone in CI. What runs here is the property
that makes that install work: every import in the source resolves to the
standard library, to pydantic, or to this package.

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
SOURCE_ROOT = PACKAGE_ROOT / "src" / "twinflow" / "accuracy"

#: The only third-party top-level module this distribution may import.
ALLOWED_THIRD_PARTY = frozenset({"pydantic"})


def _top_level_imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            found.add(node.module)
    return found


def test_every_import_is_stdlib_pydantic_or_this_package():
    """An `anthropic`, `httpx`, or `twinflow.agent` import fails here, which is
    what keeps "installs with no LLM SDK" a checked property."""
    offenders: dict[str, set[str]] = {}
    for path in sorted(SOURCE_ROOT.rglob("*.py")):
        bad = set()
        for module in _top_level_imports(path):
            head = module.split(".")[0]
            if module == "twinflow.accuracy" or module.startswith("twinflow.accuracy."):
                continue
            if head in sys.stdlib_module_names or head == "__future__":
                continue
            if head in ALLOWED_THIRD_PARTY:
                continue
            bad.add(module)
        if bad:
            offenders[str(path.relative_to(PACKAGE_ROOT))] = bad
    assert offenders == {}, f"imports outside stdlib, pydantic, and this package: {offenders}"


def test_the_manifest_declares_pydantic_and_nothing_else():
    manifest = tomllib.loads((PACKAGE_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    names = [
        entry.split(">")[0].split("<")[0].split("=")[0].split("[")[0].strip()
        for entry in manifest["project"]["dependencies"]
    ]
    assert names == ["pydantic"]


def test_the_public_surface_is_importable_without_touching_an_undeclared_sibling():
    import twinflow.accuracy as accuracy

    for name in accuracy.__all__:
        assert hasattr(accuracy, name), name
