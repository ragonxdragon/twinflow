"""`record` through a runner, and `publish` through a viewer provider."""

from __future__ import annotations

import importlib
import json
from importlib.metadata import EntryPoint
from pathlib import Path

import pytest

from twinflow.replay import (
    NO_RUNNER,
    NO_VIEWER,
    POLICY_META,
    ReplayConfig,
    ReplayError,
    check,
    installed_runner,
    publish,
    record,
)

publish_module = importlib.import_module("twinflow.replay.publish")
record_module = importlib.import_module("twinflow.replay.record")


def test_record_asks_the_runner_for_the_configured_run(config: ReplayConfig, fx):
    runner = fx.FakeRunner()
    bundle = record(config, runner, findings=fx.REPORT)

    assert runner.asked == {"seed": 7, "config": Path("fixture.yaml"), "until": 7200}
    assert bundle.manifest.run.seed == 7
    assert bundle.manifest.counts.envelopes == len(fx.events())


def test_a_run_stating_another_seed_is_refused(config: ReplayConfig, fx):
    other = config.model_copy(update={"run": {**config.run, "seed": 8}})
    with pytest.raises(ReplayError, match="seed 8"):
        record(other, fx.FakeRunner())


def test_a_runner_that_overruns_the_horizon_is_refused(config: ReplayConfig, fx):
    late = [*fx.events(), fx.envelope(7201, 99, "twin.pallet_created", "plt-late")]
    with pytest.raises(ReplayError, match="past 7200"):
        record(config, fx.FakeRunner(late))


def test_no_runner_installed_is_a_named_failure(monkeypatch):
    monkeypatch.setattr(record_module, "entry_points", lambda group: [])
    with pytest.raises(ReplayError, match=NO_RUNNER):
        installed_runner()


def test_no_viewer_installed_is_a_named_failure(monkeypatch, config, tmp_path: Path, fx):
    monkeypatch.setattr(publish_module, "entry_points", lambda group: [])
    bundle = record(config, fx.FakeRunner())
    with pytest.raises(ReplayError) as raised:
        publish(bundle, tmp_path / "site")
    assert str(raised.value) == NO_VIEWER


def _viewer(tmp_path: Path, monkeypatch) -> None:
    assets = tmp_path / "assets"
    assets.mkdir()
    (assets / "index.html").write_text(
        '<!doctype html>\n<html>\n  <head>\n    <meta charset="utf-8" />\n  </head>\n</html>\n',
        encoding="utf-8",
    )
    point = EntryPoint(name="dashboard", value="pathlib:Path", group="twinflow.viewer_assets")
    monkeypatch.setattr(publish_module, "entry_points", lambda group: [point])
    monkeypatch.setattr(EntryPoint, "load", lambda self: lambda: assets)


def test_publish_writes_the_site_tree(monkeypatch, config, tmp_path: Path, fx):
    _viewer(tmp_path, monkeypatch)
    out = tmp_path / "site"
    bundle = record(config, fx.FakeRunner(), findings=fx.REPORT)
    publish(bundle, out, base_path="/twinflow/replay/", viewer_config={"api_base_url": "x"})

    page = (out / "index.html").read_text(encoding="utf-8")
    assert page.count(POLICY_META) == 1
    config_json = json.loads((out / "config.json").read_text(encoding="utf-8"))
    assert config_json["bundle"] == "bundle/manifest.json"
    assert "api_base_url" not in config_json
    assert (out / ".nojekyll").is_file()
    card = (out / "bundle" / "dataset_card.md").read_text(encoding="utf-8")
    assert "fully_synthetic" in card
    assert "/twinflow/replay/" in card
    provenance = json.loads((out / "bundle" / "provenance.json").read_text(encoding="utf-8"))
    assert {"generated_at", "packages", "commit", "base_path"} <= set(provenance)
    assert check(out / "bundle").ok


def test_a_base_path_without_slashes_is_refused(config, tmp_path: Path, fx):
    with pytest.raises(ReplayError, match="slash"):
        publish(record(config, fx.FakeRunner()), tmp_path / "site", base_path="replay")
