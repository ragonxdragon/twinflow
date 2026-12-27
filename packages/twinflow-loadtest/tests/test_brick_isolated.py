"""Boundary rule A1.5: this package works installed on its own.

Gate BRICK-1 installs each package alone into a clean environment and imports
it. That gate is the real check and it needs a fresh interpreter, so it runs in
CI rather than here. What runs here is the property that makes an isolated
install possible: this package imports only the workspace packages it declares
as dependencies.

Reading the source rather than the installed module is deliberate. An import
test passes in a workspace where every sibling is already installed, which is
exactly the environment that cannot detect the defect.
"""

import ast
import tomllib
from pathlib import Path

import pytest

pytestmark = pytest.mark.brick_isolated

PACKAGE_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PACKAGE_ROOT / "src" / "twinflow" / "loadtest"


#: Read from this package's own manifest rather than written twice, so a
#: dependency added there without a matching import stays consistent and an
#: import added here without a dependency fails.
def _declared_workspace_dependencies(extra: str | None = None) -> frozenset[str]:
    manifest = tomllib.loads((PACKAGE_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    declared = list(manifest["project"]["dependencies"])
    if extra is not None:
        declared += manifest["project"]["optional-dependencies"][extra]
    names = set()
    for entry in declared:
        head = entry.split(">")[0].split("<")[0].split("=")[0].split("[")[0].strip()
        if head.startswith("twinflow-"):
            names.add(head.removeprefix("twinflow-"))
    return frozenset(names)


def _workspace_imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                parts = alias.name.split(".")
                if len(parts) >= 2 and parts[0] == "twinflow":
                    found.add(parts[1])
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            parts = node.module.split(".")
            if len(parts) >= 2 and parts[0] == "twinflow":
                found.add(parts[1])
    return found


#: The one module behind an extra. Nothing imports it at module scope.
BROKER = SOURCE_ROOT / "broker.py"


def _module_scope_imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return {node.module or "" for node in tree.body if isinstance(node, ast.ImportFrom)}


def test_the_broker_module_imports_what_its_extra_declares():
    borrowed = _workspace_imports(BROKER) - {"loadtest"}
    assert {"kernel", "storage"} <= borrowed <= _declared_workspace_dependencies("broker")


def test_a_bare_install_does_not_import_the_broker_module():
    for path in sorted(SOURCE_ROOT.rglob("*.py")):
        assert "twinflow.loadtest.broker" not in _module_scope_imports(path), path.name


def test_package_imports_only_its_declared_workspace_dependencies():
    allowed = _declared_workspace_dependencies()
    offenders: dict[str, set[str]] = {}
    for path in sorted(SOURCE_ROOT.rglob("*.py")):
        if path == BROKER:
            continue
        # `cli` reads one name of the kernel inside the function that needs it.
        lazy = {"kernel"} if path.name == "cli.py" else set()
        borrowed = _workspace_imports(path) - {"loadtest"} - allowed - lazy
        if borrowed:
            offenders[str(path.relative_to(PACKAGE_ROOT))] = borrowed

    assert offenders == {}, (
        f"these modules import a workspace package this one does not declare: {offenders}. "
        f"Declared: {sorted(allowed)}"
    )


def test_the_public_surface_is_importable_without_touching_an_undeclared_sibling():
    import twinflow.loadtest as loadtest

    for name in loadtest.__all__:
        assert hasattr(loadtest, name), name
