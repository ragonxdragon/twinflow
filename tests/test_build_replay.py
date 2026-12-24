"""The hosted replay is the recorded run, readable by anyone who downloads it."""

from __future__ import annotations

import gzip
import hashlib
import importlib
import json
import re
import sys
from collections import Counter
from pathlib import Path

import pytest

from twinflow.dashboard import CSP_TEMPLATE, index_html
from twinflow.lss import CycleTimeStandard, cycle_time_findings
from twinflow.replay import POLICY_META, STATIC_POLICY, check
from twinflow.schemas.envelope import Envelope
from twinflow.schemas.log_invariants import log_hash
from twinflow.twin import window_metrics

DEMO_DIRECTORY = Path(__file__).resolve().parents[1] / "scripts" / "demo"


@pytest.fixture(scope="module")
def build_replay():
    sys.path.insert(0, str(DEMO_DIRECTORY))
    try:
        yield importlib.import_module("build_replay")
    finally:
        sys.path.remove(str(DEMO_DIRECTORY))
        for name in ("build_replay", "recorded_answers", "serve_dashboard", "ten_minute_demo"):
            sys.modules.pop(name, None)


@pytest.fixture(scope="module")
def site(build_replay, tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("site") / "replay"
    build_replay.build(out)
    return out


def _manifest(site: Path) -> dict:
    return json.loads((site / "bundle" / "manifest.json").read_text(encoding="utf-8"))


def _events(site: Path) -> list[Envelope]:
    lines: list[bytes] = []
    for chunk in _manifest(site)["chunks"]:
        lines += gzip.decompress((site / "bundle" / chunk["path"]).read_bytes()).splitlines()
    return [Envelope.model_validate_json(line) for line in lines]


def test_the_published_events_hash_to_the_published_log_hash(site: Path):
    """A reader can check the page against its own download, with no trust in
    the page: the bundle alone reproduces the hash it displays."""
    assert log_hash(_events(site)) == _manifest(site)["run"]["log_hash"]


def test_every_chunk_matches_the_size_count_and_hash_the_manifest_states(site: Path):
    manifest = _manifest(site)
    for chunk in manifest["chunks"]:
        data = (site / "bundle" / chunk["path"]).read_bytes()
        assert len(data) == chunk["bytes"]
        assert hashlib.sha256(data).hexdigest() == chunk["sha256"]
        assert len(gzip.decompress(data).splitlines()) == chunk["envelopes"]
    assert sum(c["envelopes"] for c in manifest["chunks"]) == manifest["counts"]["envelopes"]


def test_the_published_findings_follow_from_the_published_events(site: Path):
    """The page's claims can be recomputed from the download: the events, the
    standards each finding states, and the public chart rules."""
    manifest = _manifest(site)
    data = (site / "bundle" / manifest["findings"]["path"]).read_bytes()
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


def _transcript(site: Path) -> dict:
    return json.loads((site / "bundle" / "transcript.json").read_text(encoding="utf-8"))


def test_the_published_answers_agree_with_the_published_findings(site: Path):
    """The page shows a model's words. These are the facts those words have to
    match, counted here from the download and not from the transcript."""
    data = (site / "bundle" / "findings.json").read_text(encoding="utf-8")
    findings = json.loads(data)["findings"]
    turns = {turn["id"]: turn for turn in _transcript(site)["turns"]}
    assert len(turns) == _manifest(site)["counts"]["agent_turns"] == 4

    levels = Counter(f["severity"]["level"] for f in findings)
    stations = Counter(f["subject"]["value"] for f in findings)
    for level, count in levels.items():
        assert f"{count} {level}" in turns["severity"]["text"]
    assert stations.most_common(1)[0][0] in turns["severity"]["text"]

    [putaway] = [f for f in findings if f["subject"]["value"] == "putaway-01"]
    assert putaway["evidence"]["rule_id"] == "we.2"
    assert "two of three consecutive points" in turns["rule"]["text"]
    named = set(re.findall(r"plt-\d+", turns["pallets"]["text"]))
    assert named == set(putaway["evidence"]["case_ids"])


def test_the_published_bottleneck_answer_names_the_station_the_twin_names(site: Path, build_replay):
    """The answer is the twin's three detectors over the window the tool call
    names, recomputed here from the run and not read from the transcript."""
    answers = importlib.import_module("recorded_answers")
    stage = answers.record()
    turn = {t["id"]: t for t in _transcript(site)["turns"]}["bottleneck"]

    assert turn["status"] == "answered"
    [call] = turn["tool_calls"]
    assert call["tool"] == "get_bottleneck"
    assert call["verification"] == "verified"

    window = call["args"]["window"]
    report = window_metrics(
        stage.run,
        upstream=stage.spec.receiving.station_id,
        downstream=stage.spec.putaway.station_id,
        window=(window["start_sim_ticks"], window["end_sim_ticks"]),
    ).bottleneck
    headline = report.headline_resource[1]
    leaders = [
        ranking[0][0][1]
        for ranking in (
            report.by_active_period,
            report.by_blocking_starving,
            report.by_utilization,
        )
    ]
    assert f"The current bottleneck is {headline}" in turn["text"]
    assert f"{leaders.count(headline)} of 3 detectors name it" in turn["text"]


def test_the_page_says_the_answers_are_recorded_and_measure_nothing(site: Path):
    context = _transcript(site)["context"]
    assert context.startswith("These are recorded answers.")
    assert "No model runs here." in context
    assert "do not measure accuracy" in context


def test_the_page_names_a_refusal_only_when_a_recorded_turn_is_one(site: Path):
    transcript = _transcript(site)
    refused = any(turn["status"] == "abstained" for turn in transcript["turns"])
    assert ("refusal" in transcript["context"]) is refused


def test_a_changed_request_stops_the_build_and_never_calls_a_model(build_replay):
    answers = importlib.import_module("recorded_answers")
    stage = answers.record()
    cassette = answers.load_cassette()
    first = next(iter(cassette["responses"]))
    short = {k: v for k, v in cassette["responses"].items() if k != first}

    with pytest.raises(answers.CassetteMiss, match="just demo-answers"):
        answers.transcript(stage, answers.judge(stage), {"responses": short})


def test_a_response_no_question_used_is_refused(build_replay):
    answers = importlib.import_module("recorded_answers")
    stage = answers.record()
    responses = {**answers.load_cassette()["responses"], "0" * 64: {"content": "{}"}}

    with pytest.raises(ValueError, match="no question used"):
        answers.transcript(stage, answers.judge(stage), {"responses": responses})


def test_every_recorded_request_names_the_token_limit_the_model_was_given(build_replay):
    answers = importlib.import_module("recorded_answers")
    stage = answers.record()
    limits: list[int] = []

    class Watching(answers.CassetteTransport):
        def post_json(self, url, payload, *, timeout_s):
            limits.append(payload["options"]["num_predict"])
            return super().post_json(url, payload, timeout_s=timeout_s)

    answers.answer_all(stage, answers.judge(stage), Watching(answers.load_cassette()["responses"]))

    assert limits
    assert set(limits) == {answers.MAX_TOKENS}


def test_recording_sends_the_token_limit_the_request_names(build_replay, monkeypatch):
    answers = importlib.import_module("recorded_answers")
    sent: list[dict] = []

    class Reply:
        status = 200

        def read(self) -> bytes:
            return json.dumps({"choices": [{"message": {"content": "{}"}}]}).encode("utf-8")

    class Connection:
        def __init__(self, host, port, timeout):
            pass

        def request(self, method, path, body, headers):
            sent.append(json.loads(body))

        def getresponse(self):
            return Reply()

        def close(self):
            pass

    monkeypatch.setattr(answers, "HTTPConnection", Connection)
    payload = {
        "messages": [{"role": "user", "content": "q"}],
        "format": {"type": "object"},
        "options": {"temperature": 0.0, "seed": 0, "num_predict": 321},
    }

    answers.RecordingTransport("http://127.0.0.1:8080").post_json("", payload, timeout_s=1.0)

    assert [body["max_tokens"] for body in sent] == [321]


@pytest.mark.parametrize(
    "url", ["file://localhost/etc/passwd", "http://example.com", "https://127.0.0.1", "localhost"]
)
def test_recording_talks_only_to_http_on_this_machine(build_replay, url: str):
    answers = importlib.import_module("recorded_answers")
    with pytest.raises(ValueError, match="http address on this machine"):
        answers.RecordingTransport(url)


#: BG-DET-UI-1's exclusion list: the one file that holds wall-clock and
#: environment values, kept outside the manifest for exactly this reason.
NOT_DETERMINISTIC = {Path("bundle/provenance.json")}


def test_two_builds_are_byte_identical(build_replay, site: Path, tmp_path: Path):
    again = tmp_path / "replay"
    build_replay.build(again)

    def files(root: Path) -> dict[Path, bytes]:
        found = {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}
        return {path: data for path, data in found.items() if path not in NOT_DETERMINISTIC}

    assert files(site) == files(again)
    assert set(NOT_DETERMINISTIC) <= {p.relative_to(site) for p in site.rglob("*")}


def test_the_published_bundle_passes_its_own_check(site: Path):
    report = check(site / "bundle")

    assert report.ok, report.problems
    assert report.bytes_gz == _manifest(site)["budget"]["bytes_gz"]


def test_the_static_policy_is_the_served_policy_less_what_markup_cannot_carry():
    """twinflow-replay may not import the dashboard, so it states the policy
    itself, and this is where the two copies are held equal."""
    served = CSP_TEMPLATE.format(api_origin="").replace(" ;", ";")
    expected = " ".join(served.split()).replace("frame-ancestors 'none'; ", "")

    assert expected == STATIC_POLICY


def test_the_page_is_the_shipped_page_plus_one_policy_line(site: Path):
    """A static host sends no headers, so the policy travels in the markup. A
    second difference would be a fork of the dashboard."""
    published = (site / "index.html").read_text(encoding="utf-8")

    assert published.count(POLICY_META) == 1
    assert published.replace(POLICY_META, "") == index_html()


def test_the_policy_names_no_origin_but_the_page_itself():
    assert "connect-src 'self';" in POLICY_META
    assert "http" not in POLICY_META.replace("http-equiv", "")


def test_the_old_address_sends_a_reader_on(build_replay):
    page = build_replay.moved_page("../replay/")

    assert 'content="0; url=../replay/"' in page
    assert '<a href="../replay/">' in page
    assert "<script" not in page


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


def test_the_first_frame_harness_waits_for_the_mark_the_page_sets():
    """BG-LOAD-1 times the page to a User Timing mark. A rename on one side
    would leave the harness waiting for a mark nobody sets, until it times out."""
    harness = (DEMO_DIRECTORY / "first_frame.mjs").read_text(encoding="utf-8")
    page = index_html()

    assert 'TF.FIRST_FRAME_MARK = "tf-first-frame";' in page
    assert "performance.mark(TF.FIRST_FRAME_MARK)" in page
    assert 'const MARK = "tf-first-frame";' in harness
