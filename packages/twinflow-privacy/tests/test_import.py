"""The package imports, and its declared surface is the surface it has."""


def test_package_imports_and_declares_a_version():
    import twinflow.privacy as privacy

    assert isinstance(privacy.__version__, str)
    assert privacy.__version__.count(".") == 2


def test_every_exported_name_is_defined_here():
    import twinflow.privacy as privacy

    assert [name for name in privacy.__all__ if not hasattr(privacy, name)] == []


def test_the_exported_names_are_sorted_and_unique():
    import twinflow.privacy as privacy

    assert list(privacy.__all__) == sorted(privacy.__all__)
    assert len(set(privacy.__all__)) == len(privacy.__all__)


def test_the_namespace_is_assembled_from_several_installed_wheels():
    import twinflow

    paths = [str(entry).replace("\\", "/") for entry in twinflow.__path__]
    assert any(p.endswith("twinflow-privacy/src/twinflow") for p in paths), paths
