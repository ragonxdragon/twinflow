"""The hosted model path (ARCH-5, WP-P2-13).

The claim under test is the one the local path makes: the schema is in every
request, the answer is validated against the full model, and nothing
unvalidated is ever returned. Added here, because this path carries a secret:
the API key reaches the header and nowhere else.

No test opens a connection. The transport is injected, and the suite asserts
what reached the wire.
"""

from __future__ import annotations

import ast
import json
import sys
import urllib.error
import urllib.request
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from twinflow.agent import hosted
from twinflow.agent.cost import DEFAULT_PRICE_BOOK, CostMeter, PriceBook, TokenUsage
from twinflow.agent.hosted import (
    ANTHROPIC_VERSION,
    DEFAULT_API_KEY_ENV,
    DEFAULT_HOSTED_MODEL,
    AnthropicStructuredOutput,
    HostedConstraintNotHonored,
    HostedModelError,
    HostedModelRefused,
    HostedModelUnavailable,
    HostedOutputTruncated,
    MissingApiKey,
    SchemaNotExpressible,
    UrllibHttpsTransport,
    hosted_schema,
    usage_from_response,
)
from twinflow.agent.tools import (
    QUERY_METRIC,
    MetricSelection,
    StructuredOutputAdapter,
    ToolCall,
    build_default_registry,
)

METRICS = "profiles/starter_dc.metrics.yaml"
KEY = "sk-test-0000-not-a-real-key"
ENV = {DEFAULT_API_KEY_ENV: KEY}

VALID = {
    "metric": "twin.throughput.units_per_hour",
    "time_window": {"start_sim_ticks": 0, "end_sim_ticks": 10},
}

#: Shaped right, wrong by the governed grammar, and wrong by a bound the
#: narrowed schema no longer carries (a negative tick).
SHAPED_BUT_INVALID = {
    "metric": "twin.throughput.units_per_hour",
    "time_window": {"start_sim_ticks": -5, "end_sim_ticks": 10},
}


def message(text: str | None, *, stop_reason: str = "end_turn", **extra: Any) -> dict[str, Any]:
    content: list[dict[str, Any]] = [{"type": "thinking", "thinking": ""}]
    if text is not None:
        content.append({"type": "text", "text": text})
    body = {
        "id": "msg_fake",
        "type": "message",
        "role": "assistant",
        "model": DEFAULT_HOSTED_MODEL,
        "content": content,
        "stop_reason": stop_reason,
        "usage": {"input_tokens": 100, "output_tokens": 20},
    }
    body.update(extra)
    return body


class FakeTransport:
    """Records what reached the wire, and answers from a scripted list."""

    def __init__(self, answers: list[object]) -> None:
        self._answers = list(answers)
        self.urls: list[str] = []
        self.payloads: list[dict[str, Any]] = []
        self.headers: list[dict[str, str]] = []

    def post_json(
        self,
        url: str,
        payload: Mapping[str, Any],
        *,
        headers: Mapping[str, str],
        timeout_s: float,
    ) -> Mapping[str, Any]:
        self.urls.append(url)
        self.payloads.append(json.loads(json.dumps(payload)))
        self.headers.append(dict(headers))
        answer = self._answers[min(len(self.payloads) - 1, len(self._answers) - 1)]
        if isinstance(answer, Exception):
            raise answer
        assert isinstance(answer, dict)
        return answer


def adapter(
    answers: list[object], **kwargs: Any
) -> tuple[AnthropicStructuredOutput, FakeTransport]:
    transport = FakeTransport(answers)
    kwargs.setdefault("environ", ENV)
    return AnthropicStructuredOutput(transport=transport, **kwargs), transport


def prompt_only(_feedback: str | None) -> str:
    return "select the throughput metric over the first ten ticks"


# --------------------------------------------------------------------------
# The request
# --------------------------------------------------------------------------


def test_every_attempt_carries_the_schema_as_structured_output():
    """Rules out a retry that drops the constraint to get an answer."""
    remote, transport = adapter([message(json.dumps(SHAPED_BUT_INVALID))])

    with pytest.raises(ValidationError):
        remote.structured(MetricSelection, prompt_only, max_retries=2)

    expected = {"type": "json_schema", "schema": hosted_schema(MetricSelection)}
    assert len(transport.payloads) == 3
    assert [p["output_config"]["format"] for p in transport.payloads] == [expected] * 3


def test_the_request_is_addressed_and_versioned_as_the_messages_api_expects():
    remote, transport = adapter([message(json.dumps(VALID))])

    remote.structured(MetricSelection, prompt_only, max_retries=0)

    assert transport.urls == ["https://api.anthropic.com/v1/messages"]
    payload = transport.payloads[0]
    assert payload["model"] == DEFAULT_HOSTED_MODEL == "claude-sonnet-5-5"
    assert payload["messages"] == [{"role": "user", "content": prompt_only(None)}]
    assert payload["max_tokens"] > 0
    assert transport.headers[0]["anthropic-version"] == ANTHROPIC_VERSION
    assert transport.headers[0]["x-api-key"] == KEY


def test_the_request_sends_no_parameter_the_pinned_api_version_rejects():
    """Rules out forced tool choice and sampling parameters, which return 400
    on the default model under this API version."""
    remote, transport = adapter([message(json.dumps(VALID))])

    remote.structured(MetricSelection, prompt_only, max_retries=0)

    payload = transport.payloads[0]
    for forbidden in ("tool_choice", "tools", "temperature", "top_p", "top_k", "thinking"):
        assert forbidden not in payload


def test_the_model_is_configurable():
    remote, transport = adapter([message(json.dumps(VALID))], model_name="claude-opus-5-5")
    remote.structured(MetricSelection, prompt_only, max_retries=0)
    assert transport.payloads[0]["model"] == "claude-opus-5-5"


def test_server_side_fallback_is_off_unless_asked_for_and_sends_its_beta_when_on():
    """Rules out a silent model switch, which would change the model the price
    book and the eval were measured against."""
    remote, transport = adapter([message(json.dumps(VALID))])
    remote.structured(MetricSelection, prompt_only, max_retries=0)
    assert "fallbacks" not in transport.payloads[0]
    assert "anthropic-beta" not in transport.headers[0]

    remote, transport = adapter([message(json.dumps(VALID))], server_side_fallback=True)
    remote.structured(MetricSelection, prompt_only, max_retries=0)
    assert transport.payloads[0]["fallbacks"] == "default"
    assert transport.headers[0]["anthropic-beta"].startswith("server-side-fallback-")


# --------------------------------------------------------------------------
# The schema the API accepts
# --------------------------------------------------------------------------


def _walk(node: Any):
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _walk(value)
    elif isinstance(node, list):
        for item in node:
            yield from _walk(item)


def test_the_narrowed_schema_closes_every_object_and_drops_unsupported_bounds():
    schema = hosted_schema(MetricSelection)
    for node in _walk(schema):
        assert "minimum" not in node and "maxLength" not in node
        if node.get("type") == "object":
            assert node["additionalProperties"] is False


def test_a_bound_removed_from_the_request_is_still_enforced_on_the_answer():
    """Rules out trusting the narrowed schema: a negative tick passes the
    decode-time constraint and must still fail validation."""
    remote, _ = adapter([message(json.dumps(SHAPED_BUT_INVALID))])
    with pytest.raises(ValidationError):
        remote.structured(MetricSelection, prompt_only, max_retries=0)


class OpenMapping(BaseModel):
    counts: dict[str, int]


class Node(BaseModel):
    model_config = ConfigDict(extra="forbid")
    children: list[Node] = Field(default_factory=list)


def test_a_model_the_subset_cannot_express_is_refused_before_any_request():
    """Rules out sending a schema the API answers with 400, or quietly closing
    an open mapping so every real answer fails."""
    remote, transport = adapter([message(json.dumps({}))])
    with pytest.raises(SchemaNotExpressible, match="open mapping"):
        remote.structured(OpenMapping, prompt_only, max_retries=0)
    with pytest.raises(SchemaNotExpressible, match="recursive"):
        remote.structured(Node, prompt_only, max_retries=0)
    assert transport.payloads == []


# --------------------------------------------------------------------------
# The answer
# --------------------------------------------------------------------------


def test_a_valid_answer_is_returned_and_thinking_blocks_are_not_read_as_text():
    remote, _ = adapter([message(json.dumps(VALID))])
    result = remote.structured(MetricSelection, prompt_only, max_retries=0)
    assert result.metric == "twin.throughput.units_per_hour"


def test_a_repaired_answer_is_returned_and_the_error_travelled_back():
    remote, transport = adapter(
        [message(json.dumps(SHAPED_BUT_INVALID)), message(json.dumps(VALID))]
    )
    seen: list[str | None] = []

    def emit(feedback: str | None) -> str:
        seen.append(feedback)
        return f"prompt; feedback={feedback}"

    result = remote.structured(MetricSelection, emit, max_retries=2)

    assert isinstance(result, MetricSelection)
    assert seen[0] is None and seen[1] is not None and "MetricSelection" in seen[1]
    assert len(transport.payloads) == 2


def test_prose_is_retried_and_then_refused_never_returned():
    remote, transport = adapter([message("Sure! Here is the metric you asked for.")])
    with pytest.raises(HostedConstraintNotHonored):
        remote.structured(MetricSelection, prompt_only, max_retries=1)
    assert len(transport.payloads) == 2


def test_an_answer_with_no_text_block_is_a_refusal():
    remote, _ = adapter([message(None)])
    with pytest.raises(HostedConstraintNotHonored):
        remote.structured(MetricSelection, prompt_only, max_retries=0)


def test_a_model_refusal_raises_once_and_is_not_retried():
    """Rules out asking a declined question again, which asks the same thing."""
    body = message(None, stop_reason="refusal", stop_details={"category": "cyber"})
    remote, transport = adapter([body])
    with pytest.raises(HostedModelRefused) as caught:
        remote.structured(MetricSelection, prompt_only, max_retries=2)
    assert caught.value.category == "cyber"
    assert len(transport.payloads) == 1


def test_a_truncated_answer_raises_and_is_not_retried():
    """Rules out validating, or retrying, a document cut off at max_tokens."""
    remote, transport = adapter([message('{"metric": "twin.thr', stop_reason="max_tokens")])
    with pytest.raises(HostedOutputTruncated):
        remote.structured(MetricSelection, prompt_only, max_retries=2)
    assert len(transport.payloads) == 1


def test_an_unavailable_api_is_not_retried_and_never_swallowed():
    remote, transport = adapter([HostedModelUnavailable("overloaded")])
    with pytest.raises(HostedModelUnavailable):
        remote.structured(MetricSelection, prompt_only, max_retries=2)
    assert len(transport.payloads) == 1


def test_a_negative_retry_budget_is_refused():
    remote, _ = adapter([message(json.dumps(VALID))])
    with pytest.raises(ValueError):
        remote.structured(MetricSelection, prompt_only, max_retries=-1)


# --------------------------------------------------------------------------
# The key
# --------------------------------------------------------------------------


def test_a_missing_key_raises_naming_the_variable_and_sends_nothing():
    remote, transport = adapter([message(json.dumps(VALID))], environ={})
    with pytest.raises(MissingApiKey, match=DEFAULT_API_KEY_ENV):
        remote.structured(MetricSelection, prompt_only, max_retries=0)
    assert transport.payloads == []


def test_the_key_is_read_from_the_configured_variable():
    remote, transport = adapter(
        [message(json.dumps(VALID))], api_key_env="OTHER_KEY", environ={"OTHER_KEY": "k2"}
    )
    remote.structured(MetricSelection, prompt_only, max_retries=0)
    assert transport.headers[0]["x-api-key"] == "k2"


def test_the_key_appears_in_no_repr_no_payload_and_no_error():
    """Rules out the key reaching a log through a repr, the request body, or an
    exception message."""
    remote, transport = adapter([message("not json")])
    with pytest.raises(HostedConstraintNotHonored) as caught:
        remote.structured(MetricSelection, prompt_only, max_retries=0)
    assert KEY not in repr(remote)
    assert KEY not in json.dumps(transport.payloads)
    assert KEY not in str(caught.value)


def test_an_error_body_that_echoes_the_key_is_redacted(monkeypatch):
    """Rules out the real transport copying a key echoed by a server or proxy
    into the exception a caller logs."""

    class Opener:
        def open(self, request, timeout):  # noqa: ANN001, ANN202
            raise urllib.error.HTTPError(
                request.full_url, 401, "Unauthorized", {}, _Body(f"bad key {KEY}".encode())
            )

    monkeypatch.setattr(hosted, "_OPENER", Opener())
    transport = UrllibHttpsTransport()
    with pytest.raises(HostedModelError) as caught:
        transport.post_json(
            "https://api.anthropic.com/v1/messages",
            {},
            headers={"x-api-key": KEY},
            timeout_s=1.0,
        )
    assert KEY not in str(caught.value)
    assert "[redacted]" in str(caught.value)


class _Body:
    def __init__(self, data: bytes) -> None:
        self._data = data

    def read(self, *_args: object) -> bytes:
        return self._data

    def close(self) -> None:
        return None


@pytest.mark.parametrize(
    ("status", "error"),
    [(429, HostedModelUnavailable), (529, HostedModelUnavailable), (400, HostedModelError)],
)
def test_http_statuses_map_to_errors_a_caller_can_act_on(monkeypatch, status, error):
    class Opener:
        def open(self, request, timeout):  # noqa: ANN001, ANN202
            raise urllib.error.HTTPError(request.full_url, status, "x", {}, _Body(b"{}"))

    monkeypatch.setattr(hosted, "_OPENER", Opener())
    with pytest.raises(error):
        UrllibHttpsTransport().post_json(
            "https://api.anthropic.com/v1/messages", {}, headers={}, timeout_s=1.0
        )


# --------------------------------------------------------------------------
# The address
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "base_url",
    ["http://api.anthropic.com", "file:///etc/passwd", "https://", "https://u:p@api.anthropic.com"],
)
def test_a_base_url_that_could_leak_the_key_is_refused_at_construction(base_url: str):
    with pytest.raises(ValueError):
        AnthropicStructuredOutput(base_url=base_url, transport=FakeTransport([]))


def test_the_real_transport_refuses_a_non_https_url():
    with pytest.raises(HostedModelError, match="not https"):
        UrllibHttpsTransport().post_json("http://example.test", {}, headers={}, timeout_s=1.0)


def test_a_redirect_is_refused():
    """A redirect would carry the key header to an address nobody checked."""
    handler = hosted._RefuseRedirect()
    request = urllib.request.Request("https://api.anthropic.com/v1/messages")
    with pytest.raises(urllib.error.HTTPError, match="refused"):
        handler.redirect_request(request, None, 307, "Temporary", {}, "https://evil.test/v1")


def test_the_transport_opener_does_not_follow_redirects():
    handlers = vars(hosted._OPENER)["handlers"]
    assert any(isinstance(handler, hosted._RefuseRedirect) for handler in handlers)
    assert not any(type(handler) is urllib.request.HTTPRedirectHandler for handler in handlers)


# --------------------------------------------------------------------------
# Cost
# --------------------------------------------------------------------------


def test_usage_maps_onto_the_three_disjoint_input_classes():
    usage = usage_from_response(
        {
            "input_tokens": 10,
            "output_tokens": 5,
            "cache_read_input_tokens": 300,
            "cache_creation_input_tokens": 40,
        }
    )
    assert usage == TokenUsage(10, 5, 300, 40)


def test_every_response_is_metered_including_the_ones_that_failed(repo_root):
    """Rules out pricing only the successful attempt: the failed ones were
    paid for too."""
    book = PriceBook.load(repo_root / DEFAULT_PRICE_BOOK)
    meter = CostMeter(book, "q1")
    remote, _ = adapter(
        [message(json.dumps(SHAPED_BUT_INVALID)), message(json.dumps(VALID))],
        on_usage=meter.record_model_call,
    )
    remote.structured(MetricSelection, prompt_only, max_retries=2)
    cost = meter.close(answered=True)
    assert cost.model_calls == 2
    assert cost.usage == TokenUsage(input_tokens=200, output_tokens=40)
    assert cost.usd_modeled > 0


def test_the_hosted_default_model_has_a_price(repo_root):
    """Rules out a default model the meter refuses to price."""
    book = PriceBook.load(repo_root / DEFAULT_PRICE_BOOK)
    assert book.price(DEFAULT_HOSTED_MODEL).source_url


# --------------------------------------------------------------------------
# The seam, and the license argument
# --------------------------------------------------------------------------


def test_it_fills_the_structured_output_seam():
    remote, _ = adapter([message(json.dumps(VALID))])
    assert isinstance(remote, StructuredOutputAdapter)


def test_the_registry_binds_a_call_through_the_hosted_adapter(repo_root):
    remote, _ = adapter([message(json.dumps(VALID))])
    registry = build_default_registry(metrics_path=repo_root / METRICS)
    call = registry.bind_structured(QUERY_METRIC, prompt_only, adapter=remote, max_retries=1)
    assert isinstance(call, ToolCall)
    assert isinstance(call.args, MetricSelection)


def test_the_hosted_path_costs_no_third_party_dependency():
    """ADR-0002: no vendor SDK and no HTTP client distribution, so certifi
    never ships at run time."""
    tree = ast.parse(Path(hosted.__file__).read_text(encoding="utf-8"))
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            roots.add(node.module.split(".")[0])
    outside = roots - set(sys.stdlib_module_names) - {"twinflow", "pydantic"}
    assert outside == set()
