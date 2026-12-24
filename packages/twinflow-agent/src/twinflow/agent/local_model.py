"""The local model path: constrained decoding through Ollama (D10, ADR-0002).

ARCHITECTURE.md decision D10 asks that the demo run with no API key and no cloud
account, and that the accuracy stack not degrade when the key is absent:
"constrained decoding gives the same schema guarantee locally that hosted
providers give through their structured-output APIs". This module is that path.
It fills the `StructuredOutputAdapter` seam of `twinflow.agent.tools`, so a
planner swaps the shipped pydantic adapter for a real local model by changing a
constructor argument and no tool changes at all.

Why this is written here rather than imported
---------------------------------------------
ADR-0002 records the decision and its evidence. In one paragraph: decision D9
names Pydantic AI, the run-time license allowlist in CONTRIBUTING.md refuses
MPL-2.0 shipped at run time, and Pydantic AI reaches `certifi`, which is
MPL-2.0, through httpx. So the framework cannot be adopted without either
weakening the allowlist or vendoring around it.

The thing that makes writing it cheap rather than heroic: Ollama listens on the
loopback interface, and a request to loopback needs no certificate authority
bundle, because there is no certificate to verify. That removes the reason httpx
carries certifi in the first place. `urllib.request` from the standard library
posts JSON to `http://localhost:11434` and reads the answer, so the local path
costs zero third-party distributions and the allowlist stays as it is.
`test_the_local_path_costs_no_third_party_dependency` asserts that no import
here leaves the standard library, which is what keeps that argument true rather
than merely stated.

Two enforcements, not one
-------------------------
Ollama's `/api/chat` takes a `format` parameter holding a JSON Schema, and the
sampler is constrained to that schema at decode time. That is the first
enforcement, and it is the one D10 asks for. The answer is then validated
against the same pydantic model, which is the second. The second exists because
the first is a promise made by a server this package does not control: an older
build, a proxy, or a grammar compiler that drops `pattern` all produce a
document that is shaped right and still wrong. `SHAPED_BUT_INVALID` in the test
module is exactly that document.

One keyword the decoder is not given
------------------------------------
A `pattern` holding a negated character class, `[^...]`, is withheld from the
schema the request carries. Measured against Ollama 0.40.22 with llama3.1: a
schema with one such pattern is accepted, the answer obeys it up to that
string, and nothing after the string is constrained. The rest of the answer
holds keys `additionalProperties: false` forbids, values outside an `enum`, and
prose after the document. A pattern built from positive classes and groups
holds. The JSON Pointer pattern of a what-if patch path is the one a plan
reaches, so a plan whose first step is a what-if is unconstrained from that
step on.

Withholding it costs nothing the seam promised. The decoder constrains every
other keyword of the same schema, and the second enforcement still applies the
full pattern, because validation runs on the pydantic model and not on the
schema that was sent. `decoder_schema` is the one place this happens, and
`test_a_running_ollama_holds_the_schema_beside_a_negated_class_pattern` is the
measurement, rerun against whatever daemon is listening.

What this module refuses to do
------------------------------
There is no path that answers without the schema in the request, and no path
that answers after a failure by asking again unconstrained. A structured-output
guarantee that quietly degrades on the hard case is worse than none, because
every refusal above it was built on the assumption that it holds. A daemon that
is not running raises `OllamaUnavailable` naming the command to run, and that
error is neither retried nor caught.

The callback, and how it differs from the pydantic adapter
----------------------------------------------------------
`PydanticStructuredOutput.structured` asks its callback for the emission itself,
because the model call happens outside it. This adapter owns the model call,
because the schema has to reach the request for the constraint to exist, so its
callback is asked for the prompt instead. Both are called with None first and
with the repair text on each retry. The mismatch is a real edge of the seam
rather than a hidden one, so a callback returning anything but a string raises a
`TypeError` naming both adapters instead of sending a dict repr to the model.

Determinism
-----------
`scripts/checks/nondeterminism-gate.sh` bans a direct clock read, RNG draw, and
`socket.socket` outside the kernel adapter package, because twinflow replays a
scenario only when every module reaches the outside world through an injected
port. This module holds to that shape: `OllamaStructuredOutput` takes its
transport as a parameter and never constructs one implicitly, so a simulation
run drives a recorded transport and never opens a connection. `sim` behavior is
therefore a fixture rather than a network. The one real adapter here,
`UrllibJsonTransport`, is the piece that belongs in the kernel package under
that rule; it lives here only because this work package does not own that
package, and ADR-0002 records the move as an obligation rather than leaving it
implicit. Nothing here reads a clock, draws a random number, or iterates an
unordered collection. The sampler is pinned with `temperature` 0 and an explicit
seed, which is the part of the answer's reproducibility this package controls.
"""

from __future__ import annotations

import ipaddress
import json
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel, ValidationError

from twinflow.agent.tools import ModelT, _repair_prompt

#: Where Ollama listens by default. Loopback, which is the whole license
#: argument in this module: no remote host means no certificate to verify.
DEFAULT_OLLAMA_BASE_URL = "http://localhost:11434"

#: The model the quickstart pulls. Named rather than discovered, so a run that
#: cannot find it says which model it wanted instead of picking a different one.
DEFAULT_OLLAMA_MODEL = "llama3.1"

#: Generous, because a first call on a cold model loads weights from disk. A
#: caller that wants a tighter bound passes one.
DEFAULT_TIMEOUT_S = 120.0
# Ollama sets no output limit by default, and under a JSON schema a model can
# pad with whitespace and never close the document. Every emission this seam
# asks for fits in a few hundred tokens, so a cut-off one is a fault the retry
# loop handles: the truncated text fails to parse, and the retry is told the
# answer hit the limit, so it does not send the same prompt for the same answer.
DEFAULT_NUM_PREDICT = 1024

#: What Ollama puts in `done_reason` when the output limit ended the answer.
_DONE_AT_LIMIT = "length"

#: What Ollama says, under HTTP 500, when it stops an answer for repeating one
#: token. A small model filling a list wrote one item again until the daemon
#: stopped it. That is an answer that ran on, and the retry loop handles it as
#: it handles one cut off at the output limit.
_REPEAT_ABORT = "token repeat limit reached"

#: Schema keywords whose values are data, not schemas. A walk that rewrites
#: schemas leaves them alone, so an enum member that happens to be a mapping
#: with a `pattern` key is not mistaken for a string schema.
_DATA_KEYWORDS = frozenset({"const", "default", "enum", "examples"})

#: The schema is enforced by the decoder, so this says only what the decoder
#: cannot: no fence, no commentary, one document.
DEFAULT_SYSTEM_PROMPT = (
    "Answer with exactly one JSON document matching the supplied schema. "
    "Write no prose, no explanation, and no markdown code fence."
)

#: What a reader does next when the daemon is missing. Written once, because a
#: failure message that varies by call site teaches the reader nothing.
_START_HINT = (
    f"The local model path needs the Ollama daemon. Install it from "
    f"https://ollama.com, start it with `ollama serve`, then pull a model with "
    f"`ollama pull {DEFAULT_OLLAMA_MODEL}`. There is no unconstrained fallback: "
    f"an answer produced without the schema constraint would not carry the "
    f"guarantee this seam exists to provide."
)


class _RefuseRedirect(urllib.request.HTTPRedirectHandler):
    """Answer a redirect by refusing it.

    `_chat_url` checks the scheme and the host of the URL a caller configured.
    A redirect is a second URL nothing checked, and the stdlib handler will
    follow one to `ftp:` as readily as to `https:`, so following it would spend
    both refusals on the first hop only. Ollama does not redirect its own chat
    endpoint, which makes a redirect here a sign the address is not Ollama.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001, ANN201
        raise urllib.error.HTTPError(
            req.full_url,
            code,
            f"redirect to {newurl!r} refused: the chat endpoint is reached directly, "
            f"and a redirect leaves the loopback address this adapter checked",
            headers,
            fp,
        )


#: Every request this module makes goes through this opener, which refuses
#: redirects. Built once, at import.
_OPENER = urllib.request.build_opener(_RefuseRedirect)


class OllamaError(Exception):
    """The local model could not answer. Nothing partial is returned with it."""


class OllamaUnavailable(OllamaError):
    """The daemon is not reachable. Raised once, never retried, never caught."""


class ConstraintNotHonored(OllamaError):
    """The answer was not a JSON document, so `format` did not take effect.

    Separate from a `ValidationError` on purpose. A validation failure means the
    model produced the wrong document, which a retry can repair. This means the
    server did not apply the constraint at all, which is a deployment fact the
    reader needs to see named.
    """


class OutputLimitReached(ConstraintNotHonored):
    """The answer stopped at the output limit before its document closed, or
    the daemon stopped it for repeating one token.

    A subclass, so every caller that refuses an unparseable answer refuses
    this one too. It is named apart because the repair differs: the constraint
    held, the answer ran on, and the retry asks for a shorter one.
    """


@runtime_checkable
class JsonHttpTransport(Protocol):
    """One POST of a JSON document, returning a JSON document.

    The injected port of this module. It exists so the suite drives a fake and
    asserts what reached the wire, and so a simulation run replays a recording
    rather than opening a connection.
    """

    def post_json(
        self, url: str, payload: Mapping[str, Any], *, timeout_s: float
    ) -> Mapping[str, Any]:
        """POST `payload` as JSON. Raise `OllamaUnavailable` when unreachable."""
        ...


class UrllibJsonTransport:
    """The real transport, on the standard library alone.

    `urllib.request` rather than an HTTP client distribution, because the client
    distributions reach `certifi` for their certificate authority bundle and
    `certifi` is MPL-2.0, which the run-time allowlist refuses. A request to
    loopback verifies no certificate, so the bundle buys nothing here.
    """

    def post_json(
        self, url: str, payload: Mapping[str, Any], *, timeout_s: float
    ) -> Mapping[str, Any]:
        body = json.dumps(dict(payload), ensure_ascii=False).encode("utf-8")
        # `_chat_url` checks the scheme and the host, so this is an http or
        # https URL on loopback. `_OPENER` holds that for the whole exchange by
        # refusing redirects, which are a second URL neither check reads.
        request = urllib.request.Request(
            url,
            data=body,
            method="POST",
            headers={"Content-Type": "application/json", "Accept": "application/json"},
        )
        try:
            with _OPENER.open(request, timeout=timeout_s) as response:
                raw = response.read()
        except urllib.error.HTTPError as error:
            detail = error.read().decode("utf-8", "replace").strip()
            if _REPEAT_ABORT in detail:
                raise OutputLimitReached(
                    f"{url} stopped an answer that repeated one token up to the daemon's "
                    f"repeat limit, before the document closed"
                ) from error
            raise OllamaError(
                f"{url} answered HTTP {error.code}: {detail or error.reason}. {_START_HINT}"
            ) from error
        except urllib.error.URLError as error:
            raise OllamaUnavailable(f"cannot reach {url}: {error.reason}. {_START_HINT}") from error
        except TimeoutError as error:
            raise OllamaUnavailable(
                f"{url} did not answer within {timeout_s} seconds. {_START_HINT}"
            ) from error
        except OSError as error:
            raise OllamaUnavailable(f"cannot reach {url}: {error}. {_START_HINT}") from error

        try:
            document = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise OllamaError(f"{url} answered with a body that is not JSON") from error
        if not isinstance(document, dict):
            raise OllamaError(f"{url} answered with {type(document).__name__}, not a JSON object")
        return document


class OllamaStructuredOutput:
    """Constrained decoding against a local Ollama daemon (D10).

    Fills `twinflow.agent.tools.StructuredOutputAdapter`, so this is a swap at
    one constructor rather than a change to any tool.

        adapter = OllamaStructuredOutput(model_name="llama3.1")
        call = registry.bind_structured("query_metric", prompt_for, adapter=adapter)

    `prompt_for` is called with None first and with the repair text on each
    retry, and returns the prompt to send. See the module docstring for why this
    callback differs from the pydantic adapter's.
    """

    def __init__(
        self,
        *,
        model_name: str = DEFAULT_OLLAMA_MODEL,
        base_url: str = DEFAULT_OLLAMA_BASE_URL,
        transport: JsonHttpTransport | None = None,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        seed: int = 0,
        temperature: float = 0.0,
        system_prompt: str = DEFAULT_SYSTEM_PROMPT,
        num_predict: int = DEFAULT_NUM_PREDICT,
    ) -> None:
        if num_predict <= 0:
            raise ValueError("num_predict must be positive, so every request has an output limit")
        self._model_name = model_name
        self._chat_url = _chat_url(base_url)
        self._transport: JsonHttpTransport = transport or UrllibJsonTransport()
        self._timeout_s = timeout_s
        self._seed = seed
        self._temperature = temperature
        self._system_prompt = system_prompt
        self._num_predict = num_predict

    @property
    def chat_url(self) -> str:
        """The endpoint this adapter posts to. Read by an operator, not by code."""
        return self._chat_url

    def structured(
        self,
        model: type[ModelT],
        emit: Callable[[str | None], object],
        *,
        max_retries: int = 2,
    ) -> ModelT:
        """Return a validated instance of `model`, or raise. Never anything else.

        The schema goes into every request, including every retry. The exhausted
        branch re-raises the last failure rather than returning a partial value,
        which is the same refusal `PydanticStructuredOutput` makes and for the
        same reason.
        """
        if max_retries < 0:
            raise ValueError("max_retries cannot be negative")
        schema = model.model_json_schema()
        feedback: str | None = None
        for attempt in range(max_retries + 1):
            prompt = emit(feedback)
            if not isinstance(prompt, str):
                raise TypeError(
                    f"this adapter owns the model call, so its callback returns the prompt "
                    f"to send and got {type(prompt).__name__}. A callback written for "
                    f"PydanticStructuredOutput returns the emission instead, and that "
                    f"adapter is the one to pass when the emission is produced elsewhere"
                )
            try:
                return model.model_validate(self._ask(prompt, schema))
            except (ValidationError, ConstraintNotHonored) as error:
                # OllamaUnavailable and the other OllamaError cases are not
                # caught here. Retrying a refused connection turns one clear
                # failure into three, and a broad except around this call is
                # exactly how a silent unconstrained fallback gets written.
                if attempt == max_retries:
                    raise
                feedback = _feedback_for(model, error)
        raise AssertionError("unreachable: the loop returns or raises on every attempt")

    def _ask(self, prompt: str, schema: Mapping[str, Any]) -> object:
        """One constrained request, and the document it produced."""
        payload = {
            "model": self._model_name,
            "messages": [
                {"role": "system", "content": self._system_prompt},
                {"role": "user", "content": prompt},
            ],
            # The decode-time constraint. This key is what makes the local path
            # a guarantee rather than a request, so nothing may make it optional.
            "format": decoder_schema(schema),
            "stream": False,
            "options": {
                "temperature": self._temperature,
                "seed": self._seed,
                "num_predict": self._num_predict,
            },
        }
        body = self._transport.post_json(self._chat_url, payload, timeout_s=self._timeout_s)
        message = body.get("message")
        content = message.get("content") if isinstance(message, Mapping) else None
        if not isinstance(content, str) or not content.strip():
            raise ConstraintNotHonored(
                f"{self._chat_url} returned no assistant content, so the `format` "
                f"constraint produced nothing to validate"
            )
        try:
            return json.loads(content)
        except json.JSONDecodeError as error:
            if body.get("done_reason") == _DONE_AT_LIMIT:
                raise OutputLimitReached(
                    f"{self._chat_url} stopped the answer at the output limit of "
                    f"{self._num_predict} tokens before the document closed"
                ) from error
            raise ConstraintNotHonored(
                f"{self._chat_url} returned text that is not a JSON document, so the "
                f"`format` constraint was not applied. Check that the daemon is a build "
                f"that supports schema-constrained decoding"
            ) from error


def decoder_schema(schema: Mapping[str, Any]) -> dict[str, Any]:
    """The schema as the request carries it: `schema` less the patterns the
    decoder cannot hold.

    Only a `pattern` with a negated character class is withheld, for the reason
    the module docstring gives. Every other keyword travels unchanged, and the
    answer is validated against the model that produced `schema`, so the
    withheld pattern is still enforced before anything is returned.
    """
    return _without_unsafe_patterns(schema)


def _without_unsafe_patterns(node: Any) -> Any:
    if isinstance(node, Mapping):
        return {
            key: value if key in _DATA_KEYWORDS else _without_unsafe_patterns(value)
            for key, value in node.items()
            if not (key == "pattern" and isinstance(value, str) and has_negated_class(value))
        }
    if isinstance(node, list | tuple):
        return [_without_unsafe_patterns(item) for item in node]
    return node


def has_negated_class(pattern: str) -> bool:
    """Whether a regular expression holds a negated character class, `[^...]`.

    A scan rather than a search for the two characters, because an escaped
    bracket followed by an anchor and `[a[^]` is a class that lists a
    bracket and a caret.
    """
    index = 0
    while index < len(pattern):
        char = pattern[index]
        if char == "\\":
            index += 2
            continue
        if char == "[":
            if pattern.startswith("^", index + 1):
                return True
            index += 1
            # A closing bracket first in a class is a member of it.
            if pattern.startswith("]", index):
                index += 1
            while index < len(pattern) and pattern[index] != "]":
                index += 2 if pattern[index] == "\\" else 1
        index += 1
    return False


def _is_loopback(host: str) -> bool:
    """Whether this host names the local machine and nothing else.

    Literal addresses and the one reserved name, never a resolution. A lookup
    would put the answer in DNS, where it can differ between the check and the
    request and between two runs of one seed. `localhost` is reserved to
    loopback by RFC 6761 section 6.3, which is a stronger guarantee than asking
    the resolver what it thinks today.
    """
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def _chat_url(base_url: str) -> str:
    """The chat endpoint, with the base URL checked before it reaches urlopen.

    Two checks, and both are load-bearing. `urlopen` also opens `file:` and
    `ftp:`, so the scheme check keeps a configuration value from becoming a file
    read. The host check keeps this adapter on the interface its own argument
    rests on: this module ships no certificate authority bundle, because a
    request to loopback verifies no certificate, and that is the whole reason
    the local path costs no third-party distribution. A base URL naming another
    host posts the prompt and the schema off this machine over a connection
    nothing here can authenticate.

    A hosted model is reached through the same seam by a different adapter, per
    WP-P2-13, rather than by pointing this one at a remote address.
    """
    parts = urllib.parse.urlsplit(base_url)
    if parts.scheme not in ("http", "https"):
        raise ValueError(
            f"the Ollama base URL is {base_url!r}, whose scheme is {parts.scheme!r}. "
            f"Only http and https are accepted, because urlopen also opens file and ftp"
        )
    if not parts.netloc:
        raise ValueError(f"the Ollama base URL {base_url!r} names no host")
    host = parts.hostname
    if host is None or not _is_loopback(host):
        raise ValueError(
            f"the Ollama base URL {base_url!r} names host {host!r}, which is not loopback. "
            f"This adapter ships no certificate authority bundle because loopback needs "
            f"none, so it cannot authenticate another host. Reach a hosted model through "
            f"the structured-output seam instead"
        )
    return base_url.rstrip("/") + "/api/chat"


def _feedback_for(model: type[BaseModel], error: Exception) -> str:
    """The repair text the next prompt carries.

    A schema failure reuses `_repair_prompt`, so the two adapters give a model
    the same words for the same miss and the repair text has one home.
    """
    if isinstance(error, ValidationError):
        return _repair_prompt(model, error)
    if isinstance(error, OutputLimitReached):
        return (
            f"That answer ran to the output limit before the document closed. Emit a "
            f"shorter {model.__name__} JSON document: only what the question needs, each "
            f"item once, on one line."
        )
    return (
        f"That answer was not a JSON document. Emit one {model.__name__} JSON "
        f"document and nothing else."
    )
