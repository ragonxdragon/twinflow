"""The MCP server over HTTP: who may ask, what each revision is owed, and the stream.

Every test but the token and command-line ones talks to a listener on a free
loopback port through a plain socket client.
"""

from __future__ import annotations

import base64
import contextlib
import http.client
import json
import socket
import threading
from collections.abc import Generator
from contextlib import contextmanager
from typing import Any

import pytest

from twinflow.agent import build_default_registry, mcp_http
from twinflow.agent.mcp import (
    LEGACY_VERSION,
    MAX_LINE_BYTES,
    MODERN_VERSION,
    SUPPORTED_VERSIONS,
    McpPolicy,
    McpResource,
    McpServer,
)
from twinflow.agent.mcp_http import McpHttpServer, main, read_token

METRICS = "profiles/starter_dc.metrics.yaml"
TOKEN = "test-token-" + "0123456789abcdef" * 2
META = {
    "io.modelcontextprotocol/protocolVersion": MODERN_VERSION,
    "io.modelcontextprotocol/clientCapabilities": {},
}
SUBSCRIPTION = "io.modelcontextprotocol/subscriptionId"
CALL: dict[str, Any] = {
    "name": "query_metric",
    "arguments": {
        "metric": "twin.throughput.units_per_hour",
        "time_window": {"start_sim_ticks": 0, "end_sim_ticks": 3_600_000_000},
    },
}
ACCEPT = "application/json, text/event-stream"


@contextmanager
def listening(server: McpServer, **options: Any) -> Generator[McpHttpServer]:
    listener = McpHttpServer(server, token=TOKEN, port=0, **options)
    thread = threading.Thread(target=listener.serve_forever, kwargs={"poll_interval": 0.01})
    thread.start()
    try:
        yield listener
    finally:
        listener.shutdown()
        listener.server_close()
        thread.join(10)


@pytest.fixture
def server(repo_root) -> McpServer:
    note = McpResource("twinflow://note/\u00e9", "note", "A note.", lambda: {"text": "x"})
    return McpServer(
        build_default_registry(metrics_path=repo_root / METRICS),
        policy=McpPolicy(max_tool_calls=3),
        resources=[note],
    )


@pytest.fixture
def listener(server) -> Generator[McpHttpServer]:
    with listening(server) as running:
        yield running


def ask(
    listener: McpHttpServer,
    body: object,
    *,
    verb: str = "POST",
    path: str = "/mcp",
    **changed: Any,
) -> tuple[http.client.HTTPResponse, Any]:
    """Send one request. A keyword sets a header, `_` for `-`, and None drops it."""
    headers: dict[str, str | None] = {
        "Host": f"127.0.0.1:{listener.port}",
        "Authorization": f"Bearer {TOKEN}",
        "Content-Type": "application/json",
        "Accept": ACCEPT,
    }
    headers.update({name.replace("_", "-"): value for name, value in changed.items()})
    data = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
    connection = http.client.HTTPConnection("127.0.0.1", listener.port, timeout=10)
    try:
        connection.putrequest(verb, path, skip_host=True, skip_accept_encoding=True)
        for name, value in ({"Content-Length": str(len(data))} | headers).items():
            if value is not None:
                connection.putheader(name, value)
        connection.endheaders(data)
        response = connection.getresponse()
        raw = response.read()
    finally:
        connection.close()
    return response, json.loads(raw) if raw else None


def modern(method: str, **params: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": 1, "method": method, "params": {**params, "_meta": META}}


def modern_headers(method: str, name: str | None = None) -> dict[str, Any]:
    return {"MCP_Protocol_Version": MODERN_VERSION, "Mcp_Method": method, "Mcp_Name": name}


def legacy(method: str, **params: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}


# Who may ask.


def test_the_socket_is_bound_to_loopback_and_nowhere_else(listener):
    assert listener.server_address[0] == "127.0.0.1"
    assert listener.url == f"http://127.0.0.1:{listener.port}/mcp"


@pytest.mark.parametrize("host", [None, "evil.example", "127.0.0.1", "evil.example:{port}"])
def test_a_host_that_is_not_this_listener_is_refused(listener, host):
    given = None if host is None else host.format(port=listener.port)
    response, body = ask(listener, legacy("ping"), Host=given)

    assert response.status == 421
    assert "result" not in body


@pytest.mark.parametrize(
    "origin", ["null", "https://evil.example", "http://localhost:1", "https://localhost:{port}"]
)
def test_an_origin_that_is_not_this_listener_is_forbidden(listener, origin):
    response, body = ask(listener, legacy("ping"), Origin=origin.format(port=listener.port))

    assert response.status == 403
    assert "id" not in body


def test_the_listener_answers_its_own_origin_under_both_loopback_names(listener):
    for name in ("127.0.0.1", "localhost"):
        own = f"{name}:{listener.port}"
        response, _ = ask(listener, legacy("initialize"), Host=own, Origin=f"http://{own}")
        assert response.status == 200


def test_a_name_a_proxy_forwards_for_is_answered_only_when_it_was_given(server):
    with listening(server, allowed_hosts=["MCP.example"]) as listener:
        allowed, _ = ask(
            listener, legacy("initialize"), Host="mcp.example", Origin="https://mcp.example"
        )
        plain, _ = ask(
            listener, legacy("initialize"), Host="mcp.example", Origin="http://mcp.example"
        )
        other, _ = ask(listener, legacy("initialize"), Host="other.example")

    assert (allowed.status, plain.status, other.status) == (200, 403, 421)


@pytest.mark.parametrize(
    "given",
    [None, "", TOKEN, "Basic " + TOKEN, "Bearer ", f"Bearer {TOKEN}x", f"Bearer {TOKEN[:-1]}"],
)
@pytest.mark.parametrize("verb", ["POST", "GET"])
def test_no_token_or_another_one_reaches_nothing(listener, server, given, verb):
    response, body = ask(
        listener,
        modern("tools/call", **CALL),
        verb=verb,
        Authorization=given,
        **modern_headers("tools/call", "query_metric"),
    )

    assert response.status == 401
    assert response.getheader("WWW-Authenticate") == 'Bearer realm="twinflow-mcp"'
    assert TOKEN not in json.dumps(body)
    assert server.tool_calls_remaining() == 3


def test_a_header_given_twice_is_refused(listener):
    lines = [
        "POST /mcp HTTP/1.1",
        f"Host: 127.0.0.1:{listener.port}",
        "Host: evil.example",
        f"Authorization: Bearer {TOKEN}",
        "Content-Length: 0",
    ]
    with socket.create_connection(("127.0.0.1", listener.port), timeout=10) as client:
        client.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("ascii"))
        assert client.makefile("rb").readline().split()[1] == b"400"


def test_a_refusal_arrives_although_the_body_was_never_read(listener):
    for _ in range(20):
        response, _ = ask(listener, b"x" * MAX_LINE_BYTES, Authorization=None)
        assert response.status == 401


# What an HTTP message has to be.


@pytest.mark.parametrize("verb", ["GET", "DELETE", "PUT", "PATCH", "OPTIONS", "HEAD"])
def test_any_verb_but_post_is_not_allowed(listener, verb):
    response, _ = ask(listener, b"", verb=verb)

    assert response.status == 405
    assert response.getheader("Allow") == "POST"


def test_another_path_is_not_found(listener):
    for path in ("/", "/mcp/", "/mcp?x=1"):
        assert ask(listener, legacy("ping"), path=path)[0].status == 404


@pytest.mark.parametrize(
    ("changed", "status"),
    [
        ({"Content_Type": "text/plain"}, 415),
        ({"Content_Type": None}, 415),
        ({"Accept": "application/json"}, 406),
        ({"Accept": None}, 406),
        ({"Content_Length": None}, 411),
        ({"Transfer_Encoding": "chunked"}, 411),
        ({"Content_Length": "-1"}, 400),
        ({"Content_Length": str(MAX_LINE_BYTES + 1)}, 413),
    ],
)
def test_a_request_the_transport_cannot_take_is_refused_by_status(listener, changed, status):
    response, body = ask(listener, legacy("initialize"), **changed)

    assert response.status == status
    assert body["error"]["code"] == -32600


def test_a_wildcard_accept_covers_both_kinds(listener):
    assert ask(listener, legacy("initialize"), Accept="*/*")[0].status == 200


@pytest.mark.parametrize(
    ("body", "code"),
    [
        (b"{", -32700),
        (b"\xff", -32700),
        (b"[" * 200_000, -32700),
        (b"[]", -32600),
        (b"3", -32600),
    ],
    ids=["cut-short", "not-utf-8", "too-deep", "a-batch", "a-number"],
)
def test_a_body_that_is_not_one_json_object_is_a_bad_request(listener, body, code):
    response, reply = ask(listener, body)

    assert response.status == 400
    assert reply["error"]["code"] == code


def test_a_response_names_neither_the_time_nor_the_software(listener):
    """`Date` would read the wall clock, which this package may not."""
    response, _ = ask(listener, legacy("initialize"))

    assert response.getheader("Date") is None
    assert response.getheader("Server") is None
    assert response.getheader("Cache-Control") == "no-store"
    assert response.getheader("Mcp-Session-Id") is None


# Revision 2026-07-28.


def test_a_modern_call_is_answered_with_one_json_object(listener):
    response, reply = ask(
        listener, modern("tools/call", **CALL), **modern_headers("tools/call", "query_metric")
    )

    assert response.status == 200
    assert response.getheader("Content-Type") == "application/json"
    assert reply["result"]["structuredContent"]["metric"]["id"] == CALL["arguments"]["metric"]


@pytest.mark.parametrize(
    "changed",
    [
        {"MCP_Protocol_Version": None},
        {"MCP_Protocol_Version": LEGACY_VERSION},
        {"Mcp_Method": None},
        {"Mcp_Method": "tools/list"},
        {"Mcp_Method": "TOOLS/CALL"},
        {"Mcp_Name": None},
        {"Mcp_Name": "run_whatif"},
        {"Mcp_Name": "=?base64?!!!?="},
        {"Mcp_Name": "=?base64?/w==?="},
    ],
)
def test_a_header_that_disagrees_with_the_body_is_refused_and_runs_nothing(
    listener, server, changed
):
    headers = modern_headers("tools/call", "query_metric") | changed
    response, reply = ask(listener, modern("tools/call", **CALL), **headers)

    assert response.status == 400
    assert reply["error"]["code"] == -32020
    assert server.tool_calls_remaining() == 3


def test_a_name_outside_ascii_comes_in_base64(listener):
    uri = "twinflow://note/\u00e9"
    encoded = f"=?base64?{base64.b64encode(uri.encode('utf-8')).decode('ascii')}?="
    response, reply = ask(
        listener, modern("resources/read", uri=uri), **modern_headers("resources/read", encoded)
    )

    assert response.status == 200
    assert reply["result"]["contents"][0]["uri"] == uri


def test_each_refusal_the_revision_names_has_its_status(listener):
    unknown, reply = ask(listener, modern("no/such"), **modern_headers("no/such"))
    assert (unknown.status, reply["error"]["code"]) == (404, -32601)

    later = "2099-01-01"
    body = modern("tools/list")
    body["params"]["_meta"] = {**META, "io.modelcontextprotocol/protocolVersion": later}
    unsupported, reply = ask(listener, body, MCP_Protocol_Version=later)
    assert (unsupported.status, reply["error"]["code"]) == (400, -32022)
    assert reply["error"]["data"]["supported"] == list(SUPPORTED_VERSIONS)

    body = modern("tools/list")
    body["params"]["_meta"] = {"io.modelcontextprotocol/protocolVersion": MODERN_VERSION}
    incomplete, reply = ask(listener, body, **modern_headers("tools/list"))
    assert (incomplete.status, reply["error"]["code"]) == (400, -32602)

    body = modern("tools/call", name="no_such_tool")
    refused, reply = ask(listener, body, **modern_headers("tools/call", "no_such_tool"))
    assert (refused.status, reply["error"]["code"]) == (200, -32602)

    unnamed, reply = ask(listener, modern("tools/call"), **modern_headers("tools/call"))
    assert (unnamed.status, reply["error"]["code"]) == (200, -32602)


# Revision 2025-11-25.


def test_a_legacy_client_initializes_and_then_names_the_revision_in_a_header(listener):
    opened, reply = ask(listener, legacy("initialize", protocolVersion=LEGACY_VERSION))
    assert opened.status == 200
    assert reply["result"]["protocolVersion"] == LEGACY_VERSION

    noted, nothing = ask(
        listener,
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        MCP_Protocol_Version=LEGACY_VERSION,
    )
    assert (noted.status, nothing) == (202, None)

    listed, reply = ask(listener, legacy("tools/list"), MCP_Protocol_Version=LEGACY_VERSION)
    assert listed.status == 200
    assert [tool["name"] for tool in reply["result"]["tools"]] == ["query_metric"]


def test_one_client_that_initialized_opens_nothing_for_the_next(listener):
    """The server is shared, so a request that names no revision stays refused."""
    ask(listener, legacy("initialize"))

    for header, code in ((None, -32022), ("2025-06-18", -32022), (MODERN_VERSION, -32602)):
        response, reply = ask(listener, legacy("tools/list"), MCP_Protocol_Version=header)
        assert (response.status, reply["error"]["code"]) == (400, code)
        assert "result" not in reply


def test_a_client_response_is_taken_under_the_revision_that_has_them(listener):
    answer = {"jsonrpc": "2.0", "id": 9, "result": {}}

    assert ask(listener, answer, MCP_Protocol_Version=LEGACY_VERSION)[0].status == 202
    assert ask(listener, answer, MCP_Protocol_Version=MODERN_VERSION)[0].status == 400


# Many clients on one server.


def test_calls_from_many_clients_draw_on_one_count(listener, server):
    outcomes: list[bool] = []

    def one_call() -> None:
        _, reply = ask(
            listener, modern("tools/call", **CALL), **modern_headers("tools/call", "query_metric")
        )
        outcomes.append(reply["result"]["isError"])

    clients = [threading.Thread(target=one_call) for _ in range(8)]
    for client in clients:
        client.start()
    for client in clients:
        client.join(30)

    assert sorted(outcomes) == [False] * 3 + [True] * 5
    assert server.tool_calls_remaining() == 0


def test_two_requests_share_a_connection_and_a_refusal_ends_it(listener):
    headers = {"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"}
    headers |= {"Accept": ACCEPT}
    connection = http.client.HTTPConnection("127.0.0.1", listener.port, timeout=10)
    body = json.dumps(legacy("initialize"))
    for _ in range(2):
        connection.request("POST", "/mcp", body, headers)
        response = connection.getresponse()
        response.read()
        assert response.status == 200
        assert response.getheader("Connection") is None
    connection.request("POST", "/mcp", body, headers | {"Content-Type": "text/plain"})
    response = connection.getresponse()
    response.read()
    connection.close()

    assert response.getheader("Connection") == "close"


# The stream.


@contextmanager
def open_stream(listener: McpHttpServer, request_id: int = 7) -> Generator[Any]:
    body = json.dumps({**modern("subscriptions/listen"), "id": request_id}).encode("ascii")
    lines = [
        "POST /mcp HTTP/1.1",
        f"Host: 127.0.0.1:{listener.port}",
        f"Authorization: Bearer {TOKEN}",
        "Content-Type: application/json",
        f"Accept: {ACCEPT}",
        f"MCP-Protocol-Version: {MODERN_VERSION}",
        "Mcp-Method: subscriptions/listen",
        f"Content-Length: {len(body)}",
    ]
    with socket.create_connection(("127.0.0.1", listener.port), timeout=10) as client:
        client.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("ascii") + body)
        with client.makefile("rb") as reader:
            yield reader


def head(reader: Any) -> tuple[int, dict[str, str]]:
    status = int(reader.readline().split()[1])
    headers = {}
    while (line := reader.readline().strip()) != b"":
        name, _, value = line.decode("ascii").partition(": ")
        headers[name] = value
    return status, headers


def event(reader: Any) -> dict[str, Any]:
    line = reader.readline()
    assert line.startswith(b"data: "), line
    assert reader.readline() == b"\n"
    return json.loads(line.removeprefix(b"data: "))


def test_a_subscription_is_acknowledged_and_ends_with_a_result_when_the_server_stops(
    server, monkeypatch
):
    monkeypatch.setattr(mcp_http, "STREAM_POLL_S", 0.02)
    with listening(server) as listener, open_stream(listener) as reader:
        status, headers = head(reader)
        first = event(reader)
        # The lock is free while a stream is open, so another client is answered.
        meanwhile, _ = ask(listener, legacy("initialize"))
        listener.stopping.set()
        last = event(reader)
        rest = reader.read()

    assert status == 200
    assert headers["Content-Type"] == "text/event-stream"
    assert headers["X-Accel-Buffering"] == "no"
    assert first["method"] == "notifications/subscriptions/acknowledged"
    assert first["params"]["_meta"][SUBSCRIPTION] == 7
    assert meanwhile.status == 200
    assert last["id"] == 7
    assert last["result"]["resultType"] == "complete"
    assert last["result"]["_meta"][SUBSCRIPTION] == 7
    assert rest == b""


def test_an_idle_stream_carries_comment_lines(server, monkeypatch):
    monkeypatch.setattr(mcp_http, "STREAM_POLL_S", 0.01)
    monkeypatch.setattr(mcp_http, "KEEP_ALIVE_POLLS", 2)
    with listening(server) as listener, open_stream(listener) as reader:
        head(reader)
        event(reader)
        assert reader.readline() == b": open\n"


def test_streams_are_bounded_and_a_closed_one_gives_its_place_back(server, monkeypatch):
    monkeypatch.setattr(mcp_http, "MAX_STREAMS", 1)
    monkeypatch.setattr(mcp_http, "STREAM_POLL_S", 0.02)
    with listening(server) as listener:
        with open_stream(listener) as reader:
            assert head(reader)[0] == 200
            with open_stream(listener, 8) as second:
                assert head(second)[0] == 503
        assert listener.streams.acquire(timeout=10)
        listener.streams.release()


def test_a_connection_past_the_limit_is_closed_unanswered(server, monkeypatch):
    monkeypatch.setattr(mcp_http, "MAX_CONNECTIONS", 1)
    with (
        listening(server) as listener,
        open_stream(listener) as reader,
        socket.create_connection(("127.0.0.1", listener.port), timeout=10) as second,
    ):
        assert head(reader)[0] == 200
        # A reset says the same thing as an end of input.
        with contextlib.suppress(ConnectionError):
            assert second.recv(1) == b""


# The token and the command line.


def test_a_token_is_read_from_a_file_and_a_weak_one_is_refused(tmp_path):
    path = tmp_path / "token"
    path.write_text(f"{TOKEN}\n", encoding="utf-8")
    assert read_token(path) == TOKEN

    for weak in ("", "short", "x" * 31, "a token with spaces in it that is long enough"):
        path.write_text(weak, encoding="utf-8")
        with pytest.raises(ValueError, match="at least 32") as refused:
            read_token(path)
        assert not weak or weak not in str(refused.value)
    with pytest.raises(ValueError, match="FileNotFoundError"):
        read_token(tmp_path / "absent")


@pytest.mark.parametrize("name", ["", "https://mcp.example", "a b", "*", "mcp.example/"])
def test_an_allowed_host_is_a_name(server, name):
    with pytest.raises(ValueError, match="not a host name"):
        McpHttpServer(server, token=TOKEN, port=0, allowed_hosts=[name])


def test_the_command_serves_the_flags_it_was_given(tmp_path, repo_root, monkeypatch):
    path = tmp_path / "token"
    path.write_text(TOKEN, encoding="utf-8")
    served: list[dict[str, Any]] = []
    monkeypatch.setattr(mcp_http, "serve_http", lambda server, **how: served.append(how))
    argv = ["--metrics", str(repo_root / METRICS), "--token-file", str(path)]

    assert main([*argv, "--port", "9001", "--allow-host", "mcp.example"]) == 0
    assert served == [{"token": TOKEN, "port": 9001, "allowed_hosts": ["mcp.example"]}]


@pytest.mark.parametrize(
    "extra", [["--allow-write"], ["--facility", "absent"], ["--port", "99999"]]
)
def test_a_command_line_that_cannot_be_served_exits_with_the_usage_status(
    extra, tmp_path, repo_root, capsys
):
    path = tmp_path / "token"
    path.write_text(TOKEN, encoding="utf-8")
    argv = ["--metrics", str(repo_root / METRICS), "--token-file", str(path), *extra]

    assert main(argv) == 2
    assert TOKEN not in capsys.readouterr().err


def test_a_command_with_no_token_does_not_start():
    with pytest.raises(SystemExit) as stopped:
        main([])
    assert stopped.value.code == 2
