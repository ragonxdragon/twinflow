"""Boundary rule 2.5 of docs/design/dashboard-replay.md, read off the source.

`twinflow-replay` depends on `twinflow-schemas` and pydantic and on nothing
else, so a reader who wants the bundle format and `check` installs it alone.
The dashboard and the simulator are reached through entry points, never
imported. Gate BRICK-1 installs each package alone in CI; what runs here is the
property that makes that install work: every import in the source resolves to
the standard library, to pydantic, to `twinflow.schemas`, or to this package.

Reading the source rather than the installed module is deliberate. An import
test passes in a workspace where every sibling is installed, which is exactly
the environment that cannot detect the defect.
"""

import ast
import sys
import tomllib
from pathlib import Path

import pytest

pytestmark = pytest.mark.brick_isolated

PACKAGE_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PACKAGE_ROOT / "src" / "twinflow" / "replay"

ALLOWED_THIRD_PARTY = frozenset({"pydantic"})
ALLOWED_SIBLINGS = ("twinflow.schemas",)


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


def test_every_import_is_stdlib_pydantic_schemas_or_this_package():
    """A `twinflow.dashboard` or `twinflow.twin` import fails here, which is
    what keeps "check needs no simulator and no viewer" a checked property."""
    offenders: dict[str, set[str]] = {}
    for path in sorted(SOURCE_ROOT.rglob("*.py")):
        bad = set()
        for module in _top_level_imports(path):
            head = module.split(".")[0]
            if module == "twinflow.replay" or module.startswith("twinflow.replay."):
                continue
            if any(module == s or module.startswith(s + ".") for s in ALLOWED_SIBLINGS):
                continue
            if head in sys.stdlib_module_names or head == "__future__":
                continue
            if head in ALLOWED_THIRD_PARTY:
                continue
            bad.add(module)
        if bad:
            offenders[str(path.relative_to(PACKAGE_ROOT))] = bad
    assert offenders == {}, f"imports outside the declared dependencies: {offenders}"


def test_the_manifest_declares_exactly_the_two_section_2_2_names():
    manifest = tomllib.loads((PACKAGE_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    names = [
        entry.split(">")[0].split("<")[0].split("=")[0].split("[")[0].strip()
        for entry in manifest["project"]["dependencies"]
    ]
    assert names == ["pydantic", "twinflow-schemas"]
