def test_package_imports_and_declares_a_version():
    import twinflow.lss as lss

    assert isinstance(lss.__version__, str)
    assert lss.__version__.count(".") == 2


def test_the_namespace_holds_this_package_beside_the_ones_it_depends_on():
    """PEP 420: twinflow/ is assembled from several installed wheels."""
    import twinflow

    paths = [str(entry).replace("\\", "/") for entry in twinflow.__path__]
    assert any(p.endswith("twinflow-lss/src/twinflow") for p in paths), paths
    assert any(p.endswith("twinflow-rng/src/twinflow") for p in paths), paths


def test_every_exported_name_is_defined_here():
    import twinflow.lss as lss

    undefined = [name for name in lss.__all__ if not hasattr(lss, name)]
    assert undefined == []


def test_the_public_surface_is_sorted_and_carries_the_version():
    import twinflow.lss as lss

    assert lss.__all__ == sorted(lss.__all__)
    assert "__version__" in lss.__all__


def test_every_module_surface_resolves():
    """Each public module lists only names it defines or re-exports on purpose."""
    import importlib

    modules = ("capability", "core", "errors", "findings", "hypothesis", "msa", "spc", "testing")
    for module in modules:
        loaded = importlib.import_module(f"twinflow.lss.{module}")
        assert all(hasattr(loaded, name) for name in loaded.__all__), module
