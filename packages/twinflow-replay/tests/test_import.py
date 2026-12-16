"""The public surface: every exported name resolves, and section 2.2 is there."""


def test_every_exported_name_is_defined_here():
    """Doctrine D-09: a name in `__all__` resolves in this package."""
    import twinflow.replay as replay

    undefined = [name for name in replay.__all__ if not hasattr(replay, name)]
    assert undefined == []
    assert replay.__version__.count(".") == 2


def test_the_contract_names_of_section_2_2_are_public():
    import twinflow.replay as replay

    for name in ("record", "check", "publish", "ReplayConfig", "Bundle", "BundleManifest"):
        assert name in replay.__all__, name
    assert "CheckReport" in replay.__all__
