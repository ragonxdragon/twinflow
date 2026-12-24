"""The package imports, and its declared surface is the surface it has."""


def test_package_imports_and_declares_a_version():
    import twinflow.fleet as fleet

    assert isinstance(fleet.__version__, str)
    assert fleet.__version__.count(".") == 2


def test_every_exported_name_is_defined_here():
    import twinflow.fleet as fleet

    assert [name for name in fleet.__all__ if not hasattr(fleet, name)] == []


def test_the_exported_names_are_sorted_and_unique():
    import twinflow.fleet as fleet

    assert list(fleet.__all__) == sorted(fleet.__all__)
    assert len(set(fleet.__all__)) == len(fleet.__all__)


def test_the_namespace_is_assembled_from_several_installed_wheels():
    import twinflow

    paths = [str(entry).replace("\\", "/") for entry in twinflow.__path__]
    assert any(p.endswith("twinflow-fleet/src/twinflow") for p in paths), paths
