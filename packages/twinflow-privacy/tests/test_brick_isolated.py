"""Boundary rule A1.5, and the stronger claim this brick makes.

`twinflow-privacy` depends on the standard library and nothing else, so any
agent in any framework can put the boundary on its seams without taking a
model SDK or a validation library with it. Every import in the source has to
resolve to the standard library or to this package, and the manifest has to
declare no dependency at all.
"""

import ast
import sys
import tomllib
from pathlib import Path

import pytest

pytestmark = pytest.mark.brick_isolated

PACKAGE_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PACKAGE_ROOT / "src" / "twinflow" / "privacy"


def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            found.add(node.module)
    return found


def test_every_import_is_stdlib_or_this_package():
    offenders: dict[str, set[str]] = {}
    for path in sorted(SOURCE_ROOT.rglob("*.py")):
        bad = {
            m
            for m in _imports(path)
            if not (m == "twinflow.privacy" or m.startswith("twinflow.privacy."))
            and m.split(".")[0] not in sys.stdlib_module_names
            and m != "__future__"
        }
        if bad:
            offenders[str(path.relative_to(PACKAGE_ROOT))] = bad
    assert offenders == {}


def test_the_manifest_declares_no_dependency():
    manifest = tomllib.loads((PACKAGE_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert manifest["project"]["dependencies"] == []
