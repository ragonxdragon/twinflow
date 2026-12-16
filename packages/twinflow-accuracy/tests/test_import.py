"""The package imports, and its declared surface is the surface it has."""


def test_package_imports_and_declares_a_version():
    import twinflow.accuracy as accuracy

    assert isinstance(accuracy.__version__, str)
    assert accuracy.__version__.count(".") == 2


def test_every_exported_name_is_defined_here():
    """Doctrine D-09 in miniature, and CI gate IMPORT-3 in full later."""
    import twinflow.accuracy as accuracy

    undefined = [name for name in accuracy.__all__ if not hasattr(accuracy, name)]
    assert undefined == []


def test_the_exported_names_are_sorted_and_unique():
    """A sorted __all__ makes a diff show what changed rather than where it
    landed, and a duplicate means two things claimed one name."""
    import twinflow.accuracy as accuracy

    assert list(accuracy.__all__) == sorted(accuracy.__all__)
    assert len(set(accuracy.__all__)) == len(accuracy.__all__)


def test_the_namespace_is_assembled_from_several_installed_wheels():
    """PEP 420 in action. If this distribution shipped a twinflow/__init__.py
    the namespace would collapse to one path and the rest would be invisible."""
    import twinflow

    paths = [str(entry).replace("\\", "/") for entry in twinflow.__path__]
    assert any(p.endswith("twinflow-accuracy/src/twinflow") for p in paths), paths
