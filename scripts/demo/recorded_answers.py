#!/usr/bin/env python3
"""The agent's recorded answers about the demo shift, and how they are recorded.

    uv run python scripts/demo/recorded_answers.py --refresh --url http://127.0.0.1:8080

A model's output is the one part of a recorded shift a seed does not govern, so
what the model returned is kept in `replay/cassette.json` and reviewed like
source (docs/design/dashboard-replay.md 5.10.1). `transcript` runs the shipped
answer pipeline over the recorded run with the model's side of every exchange
read from that file. The plan, the tool calls, and the grounding check all run
again on each build, so an answer whose numbers no longer match the run does not
ship.

A response is keyed by the whole request: the model, the prompt, the schema, and
the decoding options. A change to any of them is a miss, and a miss is an error.
Nothing here falls back to a live model. `--refresh` is the only path that calls
one, and it talks to a llama.cpp server on this machine.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from collections.abc import Mapping
from http.client import HTTPConnection
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from serve_dashboard import judge, record
from ten_minute_demo import Stage

from twinflow.agent import (
    AgentContext,
    Answer,
    AnswerPipeline,
    BottleneckReading,
    OllamaStructuredOutput,
    RunContext,
    TimeWindow,
    ToolError,
    build_default_registry,
)
from twinflow.schemas import canonical_json
from twinflow.schemas.log_invariants import pretty_json
from twinflow.twin import window_metrics

REPO_ROOT = Path(__file__).resolve().parents[2]
CASSETTE_PATH = REPO_ROOT / "replay" / "cassette.json"
METRICS_PATH = REPO_ROOT / "profiles" / "micro_fulfillment.metrics.yaml"

#: The model that answered, as the request names it.
MODEL = "qwen3.5-4b-q4_k_m"

#: Long enough for a small model on a CPU to finish one response.
REFRESH_TIMEOUT_S = 900.0

#: The most tokens one response may take. A model that has not closed its JSON
#: by then is rambling. The pipeline's request carries this limit, so the limit
#: is part of the key a response is stored under.
MAX_TOKENS = 700

QUESTIONS: tuple[tuple[str, str], ...] = (
    (
        "severity",
        "How many findings did this run raise at each severity, and which station has the most?",
    ),
    ("rule", "Why was the putaway station flagged?"),
    ("pallets", "Which pallets were behind the putaway finding?"),
    ("bottleneck", "What is the current bottleneck and how confident are you?"),
)

#: What the page prints above the answers.
CONTEXT = (
    "These are recorded answers. A small language model, Qwen3.5 4B, answered each question "
    "once on one computer, and this page plays the answers back. No model runs here. The "
    "answers cover the whole shift, including findings the playhead has not reached. The "
    "questions were picked to show answers and a refusal, so they do not measure accuracy."
)


class CassetteMiss(RuntimeError):
    """The pipeline made a request the cassette holds no response for."""


def request_key(payload: Mapping[str, Any]) -> str:
    return hashlib.sha256(canonical_json(dict(payload)).encode("utf-8")).hexdigest()


class CassetteTransport:
    """The model's side of every exchange, read from the cassette."""

    def __init__(self, responses: Mapping[str, Mapping[str, str]]) -> None:
        self.responses = responses
        self.question = ""
        self.used: set[str] = set()

    def post_json(
        self, url: str, payload: Mapping[str, Any], *, timeout_s: float
    ) -> Mapping[str, Any]:
        key = request_key(payload)
        if key not in self.responses:
            raise CassetteMiss(
                f"{CASSETTE_PATH.name} holds no response {key[:16]} for {self.question!r}. The "
                f"prompt, a tool schema, or the run has changed since it was recorded. Record "
                f"it again with `just demo-answers`, and read the diff"
            )
        self.used.add(key)
        return {"message": {"content": self.responses[key]["content"]}}


class RecordingTransport:
    """The same seam, answered by a llama.cpp server on loopback and kept."""

    def __init__(self, base_url: str) -> None:
        parts = urlsplit(base_url)
        if parts.scheme != "http" or parts.hostname not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError(f"{base_url} is not an http address on this machine")
        self.host, self.port = parts.hostname, parts.port or 80
        self.question = ""
        self.responses: dict[str, dict[str, str]] = {}

    def post_json(
        self, url: str, payload: Mapping[str, Any], *, timeout_s: float
    ) -> Mapping[str, Any]:
        body = {
            "messages": payload["messages"],
            "temperature": payload["options"]["temperature"],
            "seed": payload["options"]["seed"],
            "max_tokens": payload["options"]["num_predict"],
            "chat_template_kwargs": {"enable_thinking": False},
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": "answer", "strict": True, "schema": payload["format"]},
            },
        }
        connection = HTTPConnection(self.host, self.port, timeout=REFRESH_TIMEOUT_S)
        try:
            connection.request(
                "POST",
                "/v1/chat/completions",
                json.dumps(body).encode("utf-8"),
                {"Content-Type": "application/json"},
            )
            response = connection.getresponse()
            raw = response.read()
        finally:
            connection.close()
        if response.status != 200:
            raise RuntimeError(f"the model server answered {response.status}: {raw[:300]!r}")
        content = json.loads(raw)["choices"][0]["message"]["content"]
        self.responses[request_key(payload)] = {"question": self.question, "content": content}
        return {"message": {"content": content}}


class StageFindings:
    """The run's findings behind `FindingsSource`, held to the window asked for."""

    def __init__(self, report: Mapping[str, Any], tick_hz: int) -> None:
        self._findings = report["findings"]
        self._tick_hz = tick_hz

    def findings(self, window: TimeWindow | None) -> list[dict[str, Any]]:
        if window is None:
            return list(self._findings)
        return [
            f
            for f in self._findings
            if window.start_sim_ticks
            <= round(f["detected_sim_time"] * self._tick_hz)
            < window.end_sim_ticks
        ]


class StageBottleneck:
    """The twin's three bottleneck detectors over the run, behind `BottleneckSource`."""

    def __init__(self, stage: Stage) -> None:
        if stage.run is None or stage.spec is None:
            raise RuntimeError("the recording beats finished without a station run")
        self._run = stage.run
        self._upstream = stage.spec.receiving.station_id
        self._downstream = stage.spec.putaway.station_id

    def bottleneck(self, window: TimeWindow) -> BottleneckReading:
        start, end = window.start_sim_ticks, window.end_sim_ticks
        if end > self._run.end_tick:
            raise ToolError(
                f"the window [{start}, {end}) ends after the run does, at tick {self._run.end_tick}"
            )
        report = window_metrics(
            self._run, upstream=self._upstream, downstream=self._downstream, window=(start, end)
        ).bottleneck
        return BottleneckReading.from_rankings(
            active_period=[(resource[1], score) for resource, score in report.by_active_period],
            blocking_starving=[
                (resource[1], score) for resource, score in report.by_blocking_starving
            ],
            utilization=[(resource[1], score) for resource, score in report.by_utilization],
            bottleneck=report.headline_resource[1],
            rationale=report.headline_rationale,
        )


def _turn(question_id: str, sim_time: float, answer: Answer) -> dict[str, Any]:
    """What the page shows of one answer, and what a reader needs to check it."""
    return {
        "id": question_id,
        "question": answer.question,
        "sim_time": sim_time,
        "status": answer.status,
        "text": answer.text,
        "abstain_reason": answer.abstain_reason,
        "abstain_detail": answer.abstain_detail,
        "data_needed": list(answer.data_needed),
        "numbers": [n.model_dump(mode="json") for n in answer.numbers],
        "tool_calls": [
            c.model_dump(mode="json", include={"tool", "args", "result_id", "verification"})
            for c in answer.tool_calls
        ],
        "model": answer.model,
    }


def answer_all(
    stage: Stage, report: Mapping[str, Any], transport: CassetteTransport | RecordingTransport
) -> dict[str, Any]:
    """Ask every question about the recorded run and return the transcript."""
    historian = stage.historian
    if historian is None:
        raise RuntimeError("the recording beats finished without a historian")
    snapshot = historian.snapshot
    found = report["findings"]
    pipeline = AnswerPipeline(
        registry=build_default_registry(
            metrics_path=METRICS_PATH,
            findings=StageFindings(report, snapshot.tick_hz),
            bottleneck=StageBottleneck(stage),
        ),
        adapter=OllamaStructuredOutput(
            model_name=MODEL, transport=transport, num_predict=MAX_TOKENS
        ),
        run=RunContext(
            window=TimeWindow(start_sim_ticks=0, end_sim_ticks=snapshot.horizon_ticks),
            tick_hz=snapshot.tick_hz,
            finding_kinds=tuple(sorted({f["kind"] for f in found})),
            subsystems=tuple(sorted({f["producer_id"].split(".")[0] for f in found})),
            case_noun="pallet",
        ),
        model_label=f"local:{MODEL}",
        context=AgentContext.load(),
    )
    end = snapshot.horizon_ticks / snapshot.tick_hz
    turns = []
    for question_id, text in QUESTIONS:
        transport.question = text
        turns.append(_turn(question_id, end, pipeline(text)))
    return {"context": CONTEXT, "turns": turns}


def load_cassette(path: Path = CASSETTE_PATH) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def transcript(
    stage: Stage, report: Mapping[str, Any], cassette: Mapping[str, Any]
) -> dict[str, Any]:
    """The transcript the cassette resolves to, with no model called.

    A response no question used is refused. It would be published with the bundle
    and describe an answer the page does not show.
    """
    transport = CassetteTransport(cassette["responses"])
    answers = answer_all(stage, report, transport)
    unused = sorted(set(transport.responses) - transport.used)
    if unused:
        raise ValueError(f"the cassette holds responses no question used: {unused}")
    return answers


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--refresh", action="store_true", help="ask a live model and record it")
    parser.add_argument("--url", default="http://127.0.0.1:8080", help="the llama.cpp server")
    args = parser.parse_args(argv)

    stage = record()
    report = judge(stage)
    if args.refresh:
        transport = RecordingTransport(args.url)
        answers = answer_all(stage, report, transport)
        CASSETTE_PATH.parent.mkdir(exist_ok=True)
        CASSETTE_PATH.write_text(
            pretty_json({"model": MODEL, "responses": transport.responses}),
            encoding="utf-8",
            newline="\n",
        )
    else:
        answers = transcript(stage, report, load_cassette())
    for turn in answers["turns"]:
        print(f"{turn['question']}\n  {turn['status']}: {turn['text'] or turn['abstain_detail']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
