"""The hosted replay is the recorded run, readable by anyone who downloads it."""

from __future__ import annotations

import gzip
import hashlib
import importlib
import json
import sys
from pathlib import Path

import pytest

from twinflow.dashboard import index_html
from twinflow.lss import CycleTimeStandard, cycle_time_findings
from twinflow.schemas.envelope import Envelope
from twinflow.schemas.log_invariants import log_hash

DEMO_DIRECTORY = Path(__file__).resolve().parents[1] / "scripts" / "demo"


@pytest.fixture(scope="module")
def build_replay():
    sys.path.insert(0, str(DEMO_DIRECTORY))
    try:
        yield importlib.import_module("build_replay")
    finally:
        sys.path.remove(str(DEMO_DIRECTORY))
        for name in ("build_replay", "serve_dashboard", "ten_minute_demo"):
            sys.modules.pop(name, None)


@pytest.fixture(scope="module")
def site(build_replay, tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("replay") / "demo"
    build_replay.build(out)
    return out


def _manifest(site: Path) -> dict:
    return json.loads((site / "replay" / "manifest.json").read_text(encoding="utf-8"))


def _events(site: Path) -> list[Envelope]:
    lines: list[bytes] = []
    for chunk in _manifest(site)["chunks"]:
        lines += gzip.decompress((site / "replay" / chunk["path"]).read_bytes()).splitlines()
    return [Envelope.model_validate_json(line) for line in lines]


def test_the_published_events_hash_to_the_published_log_hash(site: Path):
    """A reader can check the page against its own download, with no trust in
    the page: the bundle alone reproduces the hash it displays."""
    assert log_hash(_events(site)) == _manifest(site)["run"]["log_hash"]


def test_every_chunk_matches_the_size_count_and_hash_the_manifest_states(site: Path):
    manifest = _manifest(site)
    for chunk in manifest["chunks"]:
        data = (site / "replay" / chunk["path"]).read_bytes()
        assert len(data) == chunk["bytes"]
        assert hashlib.sha256(data).hexdigest() == chunk["sha256"]
        assert len(gzip.decompress(data).splitlines()) == chunk["envelopes"]
    assert sum(c["envelopes"] for c in manifest["chunks"]) == manifest["counts"]["envelopes"]


def test_the_published_findings_follow_from_the_published_events(site: Path):
    """The page's claims can be recomputed from the download: the events, the
    standards each finding states, and the public chart rules."""
    manifest = _manifest(site)
    data = (site / "replay" / manifest["findings"]["path"]).read_bytes()
    findings = json.loads(data)["findings"]
    standards = {
        f["subject"]["value"]: CycleTimeStandard(**f["evidence"]["standard"]) for f in findings
    }

    assert hashlib.sha256(data).hexdigest() == manifest["findings"]["sha256"]
    assert len(findings) == manifest["counts"]["findings"] > 0
    run = manifest["run"]
    again = cycle_time_findings(
        _events(site), standards, run_id=run["run_id"], tick_hz=run["tick_hz"]
    )
    assert [f.model_dump(mode="json") for f in again] == findings


def test_two_builds_are_byte_identical(build_replay, site: Path, tmp_path: Path):
    again = tmp_path / "demo"
    build_replay.build(again)

    first = {p.relative_to(site): p.read_bytes() for p in site.rglob("*") if p.is_file()}
    second = {p.relative_to(again): p.read_bytes() for p in again.rglob("*") if p.is_file()}
    assert first == second


def test_the_page_is_the_shipped_page_plus_one_policy_line(build_replay, site: Path):
    """A static host sends no headers, so the policy travels in the markup. A
    second difference would be a fork of the dashboard."""
    published = (site / "index.html").read_text(encoding="utf-8")

    assert published.count(build_replay.POLICY_META) == 1
    assert published.replace(build_replay.POLICY_META, "") == index_html()


def test_the_policy_names_no_origin_but_the_page_itself(build_replay):
    assert "connect-src 'self';" in build_replay.POLICY_META
    assert "http" not in build_replay.POLICY_META.replace("http-equiv", "")


def test_the_page_is_told_to_read_the_bundle(site: Path):
    config = json.loads((site / "config.json").read_text(encoding="utf-8"))

    assert (site / config["bundle"]).is_file()
    assert config["mode"] == "replay"
    assert "api_base_url" not in config


def test_a_directory_that_holds_something_else_is_refused(build_replay, tmp_path: Path):
    (tmp_path / "keep.txt").write_text("not ours", encoding="utf-8")

    with pytest.raises(FileExistsError):
        build_replay.build(tmp_path)
    assert (tmp_path / "keep.txt").read_text(encoding="utf-8") == "not ours"
