"""The package imports, and its declared surface is the surface it has."""


def test_package_imports_and_declares_a_version():
    import twinflow.loadtest as loadtest

    assert isinstance(loadtest.__version__, str)
    assert loadtest.__version__.count(".") == 2


def test_every_exported_name_is_defined_here():
    import twinflow.loadtest as loadtest

    assert [name for name in loadtest.__all__ if not hasattr(loadtest, name)] == []


def test_the_exported_names_are_sorted_and_unique():
    import twinflow.loadtest as loadtest

    assert list(loadtest.__all__) == sorted(loadtest.__all__)
    assert len(set(loadtest.__all__)) == len(loadtest.__all__)


def test_the_namespace_is_assembled_from_several_installed_wheels():
    import twinflow

    paths = [str(entry).replace("\\", "/") for entry in twinflow.__path__]
    assert any(p.endswith("twinflow-loadtest/src/twinflow") for p in paths), paths
