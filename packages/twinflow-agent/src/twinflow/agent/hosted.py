"""The hosted model path: the Anthropic Messages API behind the same seam (ARCH-5).

WP-P2-13. `OllamaStructuredOutput` in local_model.py fills the
`StructuredOutputAdapter` seam with a model on this machine. This module fills it
with a hosted one, so a planner moves between the two by changing a constructor
argument and no tool changes. The contract is the one the other adapters keep:
the schema is in every request, the answer is validated against the pydantic
model, a validation failure is retried with the error as feedback, and an
exhausted budget raises rather than returning anything unvalidated.

Why the standard library rather than the vendor SDK
---------------------------------------------------
ADR-0002 records it for the agent framework, and the same reason holds here:
the run-time license allowlist in CONTRIBUTING.md refuses MPL-2.0 shipped at run
time, and the usual Python HTTP clients carry `certifi`, which is MPL-2.0. This
module posts JSON with `urllib.request` and verifies the server with
`ssl.create_default_context()`, which reads the operating system's certificate
store. That is the trust decision this path makes, and it is the operating
system's rather than a bundle shipped inside this package.
`test_the_hosted_path_costs_no_third_party_dependency` asserts that no import
here leaves the standard library.

How the schema is enforced
--------------------------
The request carries `output_config.format` with `type: json_schema`, which the
Messages API calls structured outputs: the response text is constrained to the
schema at decode time. The API accepts a subset of JSON Schema, so the schema is
first narrowed by `hosted_schema`: numeric and length bounds are removed, every
object is closed with `additionalProperties: false`, and a model the API cannot
express (an open mapping, or a recursive model) is refused before any request is
made. What the narrowing removes is still enforced, because the answer is then
validated against the full pydantic model. That second check is the same one
local_model.py makes for the same reason: the decode-time constraint is a
promise made by a server this package does not control.

Forced tool choice is not used. The default model rejects `tool_choice` of type
`any` or `tool` with HTTP 400, so a schema delivered as a forced tool call would
fail on the model this adapter defaults to. Structured output on the response
itself carries the same guarantee with one fewer moving part.

What this module refuses to do
------------------------------
It never sends a request without the schema, and never retries a failure that
a retry cannot repair. A refusal (`stop_reason: refusal`), a truncated answer
(`stop_reason: max_tokens`), an HTTP error, and a missing API key each raise at
once. Rate limits and overload raise `HostedModelUnavailable` and are not retried
here either: when to wait and try again is a budget decision for the caller,
and a sleep inside an adapter would read the wall clock this package is not
allowed to read.

The API key
-----------
Read from the environment variable named by `api_key_env`
(`TWINFLOW_LLM_API_KEY` by default, per section 6.1 of the AI layer design) at
the moment a request is built, and held nowhere else. It appears in no
`repr`, in no exception message, and in no record this module returns; an error
body that echoes it back is redacted before it is raised. The environment
mapping is injectable so a test never touches the real one.

Determinism
-----------
The transport is injected, exactly as in local_model.py, so a simulation run
drives a recorded transport and never opens a connection. Nothing here reads a
clock or draws a random number. `temperature` is not sent: the API version this
module pins rejects a non-default value for the current models, so a hosted
answer is reproducible only through a recorded transport, and the cassette is
how a replay gets one. Token usage from every response, including the ones that
failed validation, is reported through `on_usage`, so `CostMeter` in cost.py
prices every token the question paid for.
"""

from __future__ import annotations

import json
import os
import ssl
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel, ValidationError

from twinflow.agent.cost import TokenUsage
from twinflow.agent.tools import ModelT, _repair_prompt

#: The hosted model this adapter asks unless told otherwise. It has an entry in
#: configs/model_prices.yaml, so a question answered with it can be priced.
DEFAULT_HOSTED_MODEL = "claude-sonnet-5-5"

DEFAULT_ANTHROPIC_BASE_URL = "https://api.anthropic.com"

#: The Messages API version this module is written against, sent as the
#: `anthropic-version` header on every request.
ANTHROPIC_VERSION = "2026-10-21"

#: The variable the key is read from. Named in section 6.1 of the AI layer design.
DEFAULT_API_KEY_ENV = "TWINFLOW_LLM_API_KEY"

#: An upper bound on the answer, which is one JSON document. Generous on
#: purpose: a truncated document fails, and fails loudly, rather than validating.
DEFAULT_MAX_TOKENS = 16000

#: A non-streaming request may take minutes on a long answer.
DEFAULT_TIMEOUT_S = 600.0

#: The beta that enables server-side refusal fallback, sent only when asked for.
_FALLBACK_BETA = "server-side-fallback-2026-07-01"

DEFAULT_SYSTEM_PROMPT = (
    "Answer with exactly one JSON document matching the supplied schema. "
    "Write no prose, no explanation, and no markdown code fence."
)

#: Keywords the structured-output schema subset does not accept. They are
#: removed from the request and still enforced by validation.
_UNSUPPORTED_KEYWORDS = frozenset(
    {
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "multipleOf",
        "minLength",
        "maxLength",
        "minItems",
        "maxItems",
        "uniqueItems",
        "minProperties",
        "maxProperties",
        "discriminator",
    }
)

#: String formats the subset accepts. Any other `format` is removed.
_SUPPORTED_FORMATS = frozenset(
    {"date-time", "time", "date", "duration", "email", "hostname", "uri", "ipv4", "ipv6", "uuid"}
)

_REDACTED = "[redacted]"


class HostedModelError(Exception):
    """The hosted model could not answer. Nothing partial is returned with it."""


class MissingApiKey(HostedModelError):
    """The environment variable that holds the key is unset or empty."""


class HostedModelUnavailable(HostedModelError):
    """Unreachable, rate limited, or overloaded. Not retried here."""


class HostedModelRefused(HostedModelError):
    """The model declined (`stop_reason: refusal`). A retry asks the same thing."""

    def __init__(self, message: str, *, category: str | None = None) -> None:
        super().__init__(message)
        self.category = category


class HostedOutputTruncated(HostedModelError):
    """The answer hit `max_tokens`, so the document is incomplete."""


class HostedConstraintNotHonored(HostedModelError):
    """The answer was not a JSON document, so the schema did not take effect.

    Retried with feedback, like a validation failure, because the next attempt
    can produce a document where this one did not.
    """


class SchemaNotExpressible(ValueError):
    """The pydantic model has a shape the structured-output subset cannot hold."""


@runtime_checkable
class HostedHttpTransport(Protocol):
    """One HTTPS POST of a JSON document with headers, returning a JSON document.

    The injected port. The suite drives a fake and asserts what reached the
    wire; a simulation run replays a recording.
    """

    def post_json(
        self,
        url: str,
        payload: Mapping[str, Any],
        *,
        headers: Mapping[str, str],
        timeout_s: float,
    ) -> Mapping[str, Any]:
        """POST `payload`. Raise a `HostedModelError` subclass on any failure."""
        ...


class _RefuseRedirect(urllib.request.HTTPRedirectHandler):
    """Answer a redirect by refusing it.

    The base URL was checked to be https on a named host. A redirect is a second
    URL nothing checked, and following one would carry the API key header to
    wherever it points. The Messages endpoint does not redirect, so a redirect
    is a sign the address is not the API.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001, ANN201
        raise urllib.error.HTTPError(
            req.full_url,
            code,
            f"redirect to {newurl!r} refused: the hosted endpoint is reached directly, "
            f"and following a redirect would send the API key to an address nobody checked",
            headers,
            fp,
        )


def _build_opener() -> urllib.request.OpenerDirector:
    context = ssl.create_default_context()
    return urllib.request.build_opener(
        _RefuseRedirect, urllib.request.HTTPSHandler(context=context)
    )


#: Every request this module makes goes through this opener. Built once, at import.
_OPENER = _build_opener()


class UrllibHttpsTransport:
    """The real transport, on the standard library alone."""

    def post_json(
        self,
        url: str,
        payload: Mapping[str, Any],
        *,
        headers: Mapping[str, str],
        timeout_s: float,
    ) -> Mapping[str, Any]:
        if urllib.parse.urlsplit(url).scheme != "https":
            raise HostedModelError(f"refusing to send an API key over {url!r}, which is not https")
        body = json.dumps(dict(payload), ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(url, data=body, method="POST", headers=dict(headers))
        secrets = [v for k, v in headers.items() if k.lower() in ("x-api-key", "authorization")]
        try:
            with _OPENER.open(request, timeout=timeout_s) as response:
                raw = response.read()
        except urllib.error.HTTPError as error:
            detail = _redact(error.read().decode("utf-8", "replace").strip()[:2000], secrets)
            raise _http_error(url, error.code, detail) from None
        except urllib.error.URLError as error:
            raise HostedModelUnavailable(
                _redact(f"cannot reach {url}: {error.reason}", secrets)
            ) from None
        except TimeoutError:
            raise HostedModelUnavailable(
                f"{url} did not answer within {timeout_s} seconds"
            ) from None
        except OSError as error:
            raise HostedModelUnavailable(_redact(f"cannot reach {url}: {error}", secrets)) from None
        try:
            document = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise HostedModelError(f"{url} answered with a body that is not JSON") from None
        if not isinstance(document, dict):
            raise HostedModelError(f"{url} answered with {type(document).__name__}, not an object")
        return document


def _http_error(url: str, status: int, detail: str) -> HostedModelError:
    """Map an HTTP status to the error a caller can act on."""
    message = f"{url} answered HTTP {status}: {detail or 'no body'}"
    if status in (401, 403):
        return HostedModelError(
            f"{message}. Check the key held in the API key environment variable; "
            f"its value is never printed"
        )
    if status in (408, 429, 500, 502, 503, 504, 529):
        return HostedModelUnavailable(message)
    return HostedModelError(message)


def _redact(text: str, secrets: list[str]) -> str:
    for secret in secrets:
        if secret:
            text = text.replace(secret, _REDACTED)
    return text


def hosted_schema(model: type[BaseModel]) -> dict[str, Any]:
    """The model's JSON schema, narrowed to what structured outputs accept.

    Removes the keywords the subset rejects, closes every object, and refuses a
    shape the subset cannot represent. Everything removed is still checked by
    `model_validate` on the answer.
    """
    schema = model.model_json_schema()
    narrowed = _narrow(schema, path="#")
    _refuse_recursion(narrowed)
    return narrowed


def _narrow(node: Any, *, path: str) -> Any:
    if isinstance(node, list):
        return [_narrow(item, path=f"{path}/{i}") for i, item in enumerate(node)]
    if not isinstance(node, dict):
        return node
    out: dict[str, Any] = {}
    for key, value in node.items():
        if key in _UNSUPPORTED_KEYWORDS:
            continue
        if key == "format" and isinstance(value, str) and value not in _SUPPORTED_FORMATS:
            continue
        if key in ("properties", "$defs"):
            out[key] = {
                name: _narrow(sub, path=f"{path}/{key}/{name}") for name, sub in value.items()
            }
        else:
            out[key] = _narrow(value, path=f"{path}/{key}")
    if out.get("type") == "object" or "properties" in out:
        extra = out.get("additionalProperties", False)
        if extra is not False:
            raise SchemaNotExpressible(
                f"{path} is an open mapping (additionalProperties is {extra!r}). Structured "
                f"outputs accept only closed objects, so give the mapping named fields"
            )
        out["additionalProperties"] = False
    return out


def _refuse_recursion(schema: Mapping[str, Any]) -> None:
    defs = schema.get("$defs", {})
    edges = {name: _refs(body) for name, body in defs.items()}

    def visit(name: str, stack: tuple[str, ...]) -> None:
        if name in stack:
            cycle = " -> ".join((*stack[stack.index(name) :], name))
            raise SchemaNotExpressible(
                f"the model is recursive ({cycle}), which structured outputs cannot express"
            )
        for nxt in sorted(edges.get(name, ())):
            visit(nxt, (*stack, name))

    for name in sorted(edges):
        visit(name, ())


def _refs(node: Any) -> set[str]:
    found: set[str] = set()
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str) and ref.startswith("#/$defs/"):
            found.add(ref.removeprefix("#/$defs/"))
        for value in node.values():
            found |= _refs(value)
    elif isinstance(node, list):
        for item in node:
            found |= _refs(item)
    return found


class AnthropicStructuredOutput:
    """Structured output from the Anthropic Messages API (ARCH-5, WP-P2-13).

    Fills `twinflow.agent.tools.StructuredOutputAdapter`:

        meter = CostMeter(book, question_id)
        adapter = AnthropicStructuredOutput(on_usage=meter.record_model_call)
        call = registry.bind_structured("query_metric", prompt_for, adapter=adapter)

    As with `OllamaStructuredOutput`, the adapter owns the model call, so
    `prompt_for` returns the prompt to send: called with None first and with
    the repair text on each retry.
    """

    def __init__(
        self,
        *,
        model_name: str = DEFAULT_HOSTED_MODEL,
        base_url: str = DEFAULT_ANTHROPIC_BASE_URL,
        transport: HostedHttpTransport | None = None,
        api_key_env: str = DEFAULT_API_KEY_ENV,
        environ: Mapping[str, str] | None = None,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        system_prompt: str = DEFAULT_SYSTEM_PROMPT,
        on_usage: Callable[[str, TokenUsage], object] | None = None,
        server_side_fallback: bool = False,
    ) -> None:
        if not model_name:
            raise ValueError("a hosted adapter needs a model id")
        if max_tokens < 1:
            raise ValueError("max_tokens must be positive")
        self._model_name = model_name
        self._messages_url = _messages_url(base_url)
        self._transport: HostedHttpTransport = transport or UrllibHttpsTransport()
        self._api_key_env = api_key_env
        self._environ = environ
        self._max_tokens = max_tokens
        self._timeout_s = timeout_s
        self._system_prompt = system_prompt
        self._on_usage = on_usage
        self._server_side_fallback = server_side_fallback

    def __repr__(self) -> str:
        # Written out so a future attribute holding the key cannot reach a log
        # through the default dataclass-style repr.
        return (
            f"AnthropicStructuredOutput(model_name={self._model_name!r}, "
            f"messages_url={self._messages_url!r}, api_key_env={self._api_key_env!r})"
        )

    @property
    def model_name(self) -> str:
        return self._model_name

    @property
    def messages_url(self) -> str:
        return self._messages_url

    def structured(
        self,
        model: type[ModelT],
        emit: Callable[[str | None], object],
        *,
        max_retries: int = 2,
    ) -> ModelT:
        """Return a validated instance of `model`, or raise. Never anything else."""
        if max_retries < 0:
            raise ValueError("max_retries cannot be negative")
        schema = hosted_schema(model)
        feedback: str | None = None
        for attempt in range(max_retries + 1):
            prompt = emit(feedback)
            if not isinstance(prompt, str):
                raise TypeError(
                    f"this adapter owns the model call, so its callback returns the prompt "
                    f"to send and got {type(prompt).__name__}. A callback written for "
                    f"PydanticStructuredOutput returns the emission instead"
                )
            try:
                return model.model_validate(self._ask(prompt, schema))
            except (ValidationError, HostedConstraintNotHonored) as error:
                # Every other HostedModelError propagates: a refusal, a
                # truncation, or an unreachable API is not repaired by asking
                # again with feedback, and catching it here is how a silent
                # fallback gets written.
                if attempt == max_retries:
                    raise
                feedback = _feedback_for(model, error)
        raise AssertionError("unreachable: the loop returns or raises on every attempt")

    def request_payload(self, prompt: str, schema: Mapping[str, Any]) -> dict[str, Any]:
        """The request body for one attempt. Public so a recording can be checked."""
        payload: dict[str, Any] = {
            "model": self._model_name,
            "max_tokens": self._max_tokens,
            "system": self._system_prompt,
            "messages": [{"role": "user", "content": prompt}],
            # The decode-time constraint. Nothing may make this key optional.
            "output_config": {"format": {"type": "json_schema", "schema": dict(schema)}},
        }
        if self._server_side_fallback:
            payload["fallbacks"] = "default"
        return payload

    def _headers(self) -> dict[str, str]:
        environ = os.environ if self._environ is None else self._environ
        key = environ.get(self._api_key_env, "")
        if not key.strip():
            raise MissingApiKey(
                f"the hosted model path reads its API key from ${self._api_key_env}, which "
                f"is unset or empty. Set it, or use the local model path, which needs no key"
            )
        headers = {
            "x-api-key": key,
            "anthropic-version": ANTHROPIC_VERSION,
            "content-type": "application/json",
            "accept": "application/json",
        }
        if self._server_side_fallback:
            headers["anthropic-beta"] = _FALLBACK_BETA
        return headers

    def _ask(self, prompt: str, schema: Mapping[str, Any]) -> object:
        headers = self._headers()
        body = self._transport.post_json(
            self._messages_url,
            self.request_payload(prompt, schema),
            headers=headers,
            timeout_s=self._timeout_s,
        )
        self._report_usage(body)
        stop_reason = body.get("stop_reason")
        if stop_reason == "refusal":
            details = body.get("stop_details")
            category = details.get("category") if isinstance(details, Mapping) else None
            raise HostedModelRefused(
                f"{self._model_name} declined to answer (category {category or 'unstated'}). "
                f"Asking again with the same prompt asks the same thing, so this is not retried",
                category=category if isinstance(category, str) else None,
            )
        if stop_reason == "max_tokens":
            raise HostedOutputTruncated(
                f"the answer reached max_tokens ({self._max_tokens}) before the document "
                f"closed. Raise max_tokens or narrow the request"
            )
        if stop_reason not in ("end_turn", "stop_sequence"):
            raise HostedModelError(f"unexpected stop_reason {stop_reason!r} from the Messages API")
        text = _response_text(body)
        if not text.strip():
            raise HostedConstraintNotHonored(
                f"{self._messages_url} returned no text, so the schema produced nothing to validate"
            )
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            raise HostedConstraintNotHonored(
                f"{self._messages_url} returned text that is not a JSON document, so the "
                f"structured-output constraint did not take effect"
            ) from None

    def _report_usage(self, body: Mapping[str, Any]) -> None:
        if self._on_usage is None:
            return
        usage = body.get("usage")
        if not isinstance(usage, Mapping):
            return
        served = body.get("model")
        self._on_usage(
            served if isinstance(served, str) and served else self._model_name,
            usage_from_response(usage),
        )


def usage_from_response(usage: Mapping[str, Any]) -> TokenUsage:
    """Map the Messages API `usage` object onto `TokenUsage`.

    The API reports uncached input, cache reads, and cache writes as three
    disjoint counts, which is the shape `TokenUsage` already has.
    """

    def count(name: str) -> int:
        value = usage.get(name)
        return value if isinstance(value, int) and not isinstance(value, bool) else 0

    return TokenUsage(
        input_tokens=count("input_tokens"),
        output_tokens=count("output_tokens"),
        cached_input_tokens=count("cache_read_input_tokens"),
        cache_write_input_tokens=count("cache_creation_input_tokens"),
    )


def _response_text(body: Mapping[str, Any]) -> str:
    """The concatenated text blocks. Thinking blocks are not the answer."""
    content = body.get("content")
    if not isinstance(content, list):
        return ""
    parts = [
        block["text"]
        for block in content
        if isinstance(block, Mapping)
        and block.get("type") == "text"
        and isinstance(block.get("text"), str)
    ]
    return "".join(parts)


def _messages_url(base_url: str) -> str:
    """The Messages endpoint, with the base URL checked before any request.

    https only: the request carries the API key, and over plain http that key
    crosses the network in the clear. A host is required, and a URL carrying
    credentials of its own is refused so the only credential is the header.
    """
    parts = urllib.parse.urlsplit(base_url)
    if parts.scheme != "https":
        raise ValueError(
            f"the hosted base URL is {base_url!r}, whose scheme is {parts.scheme!r}. Only "
            f"https is accepted, because every request carries the API key"
        )
    if not parts.hostname:
        raise ValueError(f"the hosted base URL {base_url!r} names no host")
    if parts.username or parts.password:
        raise ValueError("the hosted base URL may not carry credentials of its own")
    return base_url.rstrip("/") + "/v1/messages"


def _feedback_for(model: type[BaseModel], error: Exception) -> str:
    """The repair text the next prompt carries. Same words as the local path."""
    if isinstance(error, ValidationError):
        return _repair_prompt(model, error)
    return (
        f"That answer was not a JSON document. Emit one {model.__name__} JSON "
        f"document and nothing else."
    )
