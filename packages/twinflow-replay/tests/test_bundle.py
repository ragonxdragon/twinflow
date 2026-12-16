"""The bundle format of section 4.4, and `check` catching each way it breaks."""

from __future__ import annotations

import gzip
import json
from pathlib import Path

import pytest

from twinflow.replay import (
    MANIFEST_FILENAME,
    Bundle,
    BundleManifest,
    BundleTooLarge,
    ReplayError,
    build_bundle,
    check,
)
from twinflow.schemas.log_invariants import log_hash


@pytest.fixture
def events(fx):
    return fx.events


@pytest.fixture
def bundle(fx) -> Bundle:
    return build_bundle(fx.events(), fx.RUN, findings=fx.REPORT, horizon_seconds=7200)


@pytest.fixture
def written(bundle: Bundle, tmp_path: Path) -> Path:
    root = tmp_path / "bundle"
    bundle.write(root)
    return root


def test_chunks_split_on_sim_time_and_hold_every_envelope_once(bundle: Bundle, events):
    manifest = bundle.manifest
    assert [c.sim_time_range for c in manifest.chunks] == [(0, 3600), (3600, 7200)]
    assert sum(c.envelopes for c in manifest.chunks) == manifest.counts.envelopes == len(events())
    assert manifest.sim_time_range == (0, 7200)
    assert manifest.producers == ("device-agent", "sim")


def test_counts_are_counted_not_assumed(bundle: Bundle):
    counts = bundle.manifest.counts
    assert counts.findings == 2
    assert counts.devices == 2
    assert counts.frames == 0
    assert counts.agent_turns == 0
    assert counts.envelopes > counts.frames


def test_sequence_ranges_are_per_producer(bundle: Bundle):
    first = bundle.manifest.chunks[0]
    assert set(first.seq_ranges) == {"sim", "device-agent"}
    assert first.seq_ranges["sim"] == (0, 11)


def test_the_log_hash_is_the_events_own(bundle: Bundle, events):
    assert bundle.manifest.run.log_hash == log_hash(events())


def test_a_run_whose_stated_hash_disagrees_is_refused(fx):
    with pytest.raises(ReplayError, match="not the run it names"):
        build_bundle(fx.events(), {**fx.RUN, "log_hash": "00" * 32})


def test_the_budget_counts_every_file_and_the_manifest_itself(bundle: Bundle):
    total = 0
    for name, data in bundle.files.items():
        total += len(data) if name.endswith(".gz") else len(gzip.compress(data, 9, mtime=0))
    assert bundle.manifest.budget.bytes_gz == total


def test_a_bundle_over_budget_is_refused_with_a_per_file_breakdown(fx):
    with pytest.raises(BundleTooLarge, match=r"(?s)BG-BUNDLE-1.*events/0000\.ndjson\.gz"):
        build_bundle(fx.events(), fx.RUN, limit_bytes_gz=100)


def test_two_builds_are_byte_identical(bundle: Bundle, fx):
    again = build_bundle(
        fx.events(), fx.RUN, findings=fx.REPORT, chunk_seconds=3600, horizon_seconds=7200
    )
    assert dict(again.files) == dict(bundle.files)


def test_chunks_are_gzip_with_no_timestamp(bundle: Bundle):
    data = bundle.files[bundle.manifest.chunks[0].path]
    assert data[4:8] == b"\x00\x00\x00\x00"


def test_the_manifest_reads_back_as_written(written: Path, bundle: Bundle):
    assert Bundle.read(written).files == bundle.files
    raw = json.loads((written / MANIFEST_FILENAME).read_text(encoding="utf-8"))
    assert raw["schema"] == "replay.manifest.v1"
    assert BundleManifest.model_validate(raw) == bundle.manifest


def test_an_intact_bundle_passes(written: Path, events):
    report = check(written)
    assert report.ok, report.problems
    assert report.envelopes == len(events())


def test_a_changed_chunk_fails(written: Path, bundle: Bundle):
    path = written / bundle.manifest.chunks[1].path
    lines = gzip.decompress(path.read_bytes()).splitlines()
    path.write_bytes(gzip.compress(b"\n".join(lines[:-1]) + b"\n", mtime=0))

    report = check(written)
    assert not report.ok
    assert any("sha256" in problem for problem in report.problems)


def test_a_missing_chunk_fails(written: Path, bundle: Bundle):
    (written / bundle.manifest.chunks[0].path).unlink()

    report = check(written)
    assert any("not in the bundle" in problem for problem in report.problems)


def test_a_changed_findings_file_fails(written: Path):
    (written / "findings.json").write_text('{"findings": []}\n', encoding="utf-8")

    assert not check(written).ok


def test_a_stray_file_fails_strict_and_warns_lenient(written: Path):
    (written / "extra.txt").write_text("not vouched for", encoding="utf-8")

    assert not check(written).ok
    lenient = check(written, strict=False)
    assert lenient.ok
    assert any("extra.txt" in warning for warning in lenient.warnings)


def test_the_publish_sidecars_are_not_strays(written: Path):
    (written / "dataset_card.md").write_text("card", encoding="utf-8")
    (written / "provenance.json").write_text("{}", encoding="utf-8")

    assert check(written).ok


def test_a_directory_with_no_manifest_is_reported_not_raised(tmp_path: Path):
    report = check(tmp_path)
    assert not report.ok
    assert "manifest.json" in report.problems[0]


def test_writing_over_a_directory_that_holds_something_is_refused(bundle: Bundle, tmp_path: Path):
    (tmp_path / "keep.txt").write_text("not ours", encoding="utf-8")
    with pytest.raises(FileExistsError):
        bundle.write(tmp_path)


def test_an_envelope_past_the_horizon_is_refused(fx):
    late = [*fx.events(), fx.envelope(9000, 99, "twin.pallet_created", "plt-late")]
    with pytest.raises(ReplayError, match="past the horizon"):
        build_bundle(late, fx.RUN, horizon_seconds=7200)


TURNS = {"turns": [{"id": "why", "question": "Why?", "sim_time": 7200.0, "text": "Because."}]}


def test_a_transcript_is_named_counted_and_hashed(fx, tmp_path: Path):
    bundle = build_bundle(fx.events(), fx.RUN, transcript=TURNS, cassette={"responses": {}})
    manifest = bundle.manifest

    assert manifest.counts.agent_turns == 1
    assert [(q.id, q.text, q.turn_ids) for q in manifest.questions] == [("why", "Why?", ("why",))]
    bundle.write(tmp_path / "bundle")
    assert check(tmp_path / "bundle").ok

    edited = (tmp_path / "bundle" / "transcript.json").read_text(encoding="utf-8")
    (tmp_path / "bundle" / "transcript.json").write_text(
        edited.replace("Because.", "No idea."), encoding="utf-8"
    )
    report = check(tmp_path / "bundle")
    assert any("transcript.json" in problem for problem in report.problems)


def test_a_transcript_with_no_cassette_behind_it_is_refused(fx):
    with pytest.raises(ReplayError, match="travel together"):
        build_bundle(fx.events(), fx.RUN, transcript=TURNS)


def test_the_budget_settles_whatever_the_manifest_says(fx, tmp_path: Path):
    """Writing the total changes the compressed size it counts, and for some
    manifests no total states itself. A recording must not fail on that chance."""
    for index in range(300):
        run = {**fx.RUN, "profile": f"profile-{index * 7919}"}
        bundle = build_bundle(fx.events(), run, findings=fx.REPORT, horizon_seconds=7200)
        bundle.write(tmp_path / str(index))
        assert check(tmp_path / str(index)).ok
