"""The streamable HTTP transport of the MCP server, on the standard library.

    python -m twinflow.agent.mcp_http --token-file PATH [--port 8765]
                                      [--allow-host NAME] [policy flags]

One endpoint, `POST /mcp`, carries one JSON-RPC message in each request, and
`McpServer` answers it as it answers a line on stdio. A request gets one JSON
object back. `subscriptions/listen` gets an event stream that stays open until
the client closes it.

What keeps another program out, in the order a request meets it:

1. The socket is bound to 127.0.0.1, and no flag changes that. A remote client
   comes through a proxy on this host that ends TLS, because a bearer token on
   a plain network connection is readable by anyone on the path.
2. `Host` has to name this listener, or a name `--allow-host` gave. A page that
   rebinds its own DNS name to 127.0.0.1 still sends that name.
3. `Origin`, which a browser sends, has to be this listener or such a name.
4. `Authorization` has to carry the bearer token, before a tool is listed or
   the body is read.

No session id is issued. Revision 2026-07-28 has none and revision 2025-11-25
leaves it to the server, and the version header names the revision of every
request after `initialize`. The counts in `McpPolicy` cover the process, so
every holder of the token draws on one budget.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import contextlib
import hmac
import json
import os
import re
import socket
import socketserver
import sys
import threading
from collections.abc import Iterable, Sequence
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any, Final, cast

from twinflow.agent.mcp import (
    CANCEL_NOTIFICATION,
    EXIT_USAGE,
    HEADER_MISMATCH,
    INVALID_PARAMS,
    INVALID_REQUEST,
    LEGACY_VERSION,
    MAX_LINE_BYTES,
    META_CLIENT_CAPABILITIES,
    META_PROTOCOL_VERSION,
    META_SUBSCRIPTION_ID,
    METHOD_NOT_FOUND,
    MODERN_VERSION,
    PARSE_ERROR,
    SUPPORTED_VERSIONS,
    UNSUPPORTED_PROTOCOL_VERSION,
    McpServer,
    build_parser,
    policy_from,
)
from twinflow.agent.tools import build_default_registry
from twinflow.schemas import canonical_json

LOOPBACK: Final = "127.0.0.1"
ENDPOINT: Final = "/mcp"
DEFAULT_PORT: Final = 8765

VERSION_HEADER: Final = "MCP-Protocol-Version"
METHOD_HEADER: Final = "Mcp-Method"
NAME_HEADER: Final = "Mcp-Name"
#: The body field `Mcp-Name` repeats, for the methods that carry the header.
NAMED_BY: Final = {"tools/call": "name", "prompts/get": "name", "resources/read": "uri"}

#: The revision a request without the version header is read as. The 2025-11-25
#: transport names it, and this server does not speak it.
ASSUMED_VERSION: Final = "2025-03-26"

#: A token shorter than this is refused at start. 32 characters of hex carry
#: 128 bits when they come from a random source.
MIN_TOKEN_CHARS: Final = 32
_TOKEN: Final = re.compile(r"[A-Za-z0-9._~+/-]+=*")
_HOST: Final = re.compile(r"[a-z0-9]([a-z0-9.-]*[a-z0-9])?(:[0-9]{1,5})?")
_ENCODED: Final = re.compile(r"=\?base64\?(?P<text>[A-Za-z0-9+/]*={0,2})\?=")

#: Connections held at once, and how many of them may be open streams. A
#: connection past the first figure is closed unanswered.
MAX_CONNECTIONS: Final = 32
MAX_STREAMS: Final = 8
#: How long a connection may stall while a request is read.
READ_TIMEOUT_S: Final = 30.0
#: What a refused client may still send before its connection closes, as reads
#: of this many bytes, each allowed this long.
LINGER_READS: Final = 32
LINGER_BYTES: Final = 65_536
LINGER_S: Final = 1.0
#: How often an open stream looks for a stop, and how many of those looks pass
#: between two comment lines, which keep a proxy from closing it as idle.
STREAM_POLL_S: Final = 0.5
KEEP_ALIVE_POLLS: Final = 30


class _Refused(Exception):
    """A request the transport answers itself, before the server sees it."""

    def __init__(
        self,
        status: HTTPStatus,
        message: str,
        *,
        code: int = INVALID_REQUEST,
        data: object | None = None,
        request_id: object = None,
        headers: tuple[tuple[str, str], ...] = (),
    ) -> None:
        super().__init__(message)
        error: dict[str, Any] = {"code": code, "message": message}
        if data is not None:
            error["data"] = data
        self.status = status
        self.headers = headers
        self.payload: dict[str, Any] = {"jsonrpc": "2.0", "error": error}
        if isinstance(request_id, str | int) and not isinstance(request_id, bool):
            self.payload["id"] = request_id


def read_token(path: Path | str) -> str:
    """The bearer token a file holds, with the whitespace around it dropped.

    A file and not a flag, because every process on a host can read the
    command line of another.
    """
    try:
        token = Path(path).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError) as error:
        raise ValueError(f"the token file cannot be read: {type(error).__name__}") from None
    return _checked_token(token)


def _checked_token(token: str) -> str:
    if len(token) < MIN_TOKEN_CHARS or _TOKEN.fullmatch(token) is None:
        raise ValueError(
            f"a token is at least {MIN_TOKEN_CHARS} letters, digits, or . _ ~ + / - "
            f"characters. `openssl rand -hex 32` prints one"
        )
    return token


class McpHttpServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    """One `McpServer` on a loopback port.

        with McpHttpServer(server, token=token, port=0) as listener:
            listener.serve_forever()

    Port 0 takes a free port, and `url` names it. Each connection has a
    thread, and one lock puts the messages in single file, because the
    server's counts and its trace belong to one caller at a time.
    """

    daemon_threads = True
    # On Windows this option lets a second process take a port in use.
    allow_reuse_address = os.name != "nt"

    def __init__(
        self,
        server: McpServer,
        *,
        token: str,
        port: int = DEFAULT_PORT,
        allowed_hosts: Iterable[str] = (),
    ) -> None:
        self._token = _checked_token(token).encode("ascii")
        names = tuple(name.lower() for name in allowed_hosts)
        for name in names:
            if _HOST.fullmatch(name) is None:
                raise ValueError(f"{name!r} is not a host name with an optional port")
        self.mcp = server
        self.turn = threading.Lock()
        self.stopping = threading.Event()
        self.streams = threading.BoundedSemaphore(MAX_STREAMS)
        self._connections = threading.BoundedSemaphore(MAX_CONNECTIONS)
        super().__init__((LOOPBACK, port), _Handler)
        own = {f"{LOOPBACK}:{self.port}", f"localhost:{self.port}"}
        self.hosts = frozenset(own | set(names))
        self.origins = frozenset(
            {f"http://{host}" for host in own} | {f"https://{name}" for name in names}
        )

    @property
    def port(self) -> int:
        return int(self.server_address[1])

    @property
    def url(self) -> str:
        return f"http://{LOOPBACK}:{self.port}{ENDPOINT}"

    def holds(self, presented: str) -> bool:
        """Whether this is the token, in a time that does not tell how much matched."""
        return hmac.compare_digest(presented.encode("utf-8", "replace"), self._token)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._connections.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._connections.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._connections.release()

    def handle_error(self, request: Any, client_address: Any) -> None:
        # The type alone, on stderr: a message can quote what the client sent.
        # A client that hangs up is no error of this server.
        kind = sys.exc_info()[0]
        if kind is not None and not issubclass(kind, ConnectionError):
            sys.stderr.write(f"a request ended in {kind.__name__}\n")

    def server_close(self) -> None:
        """Close the port, and let every open stream send its last message."""
        self.stopping.set()
        super().server_close()
        for _ in range(MAX_STREAMS):
            self.streams.acquire(timeout=4 * STREAM_POLL_S)


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = READ_TIMEOUT_S

    @property
    def _listener(self) -> McpHttpServer:
        return cast(McpHttpServer, self.server)

    def do_POST(self) -> None:
        self._answer(self._post)

    def _other_method(self) -> None:
        self._answer(self._not_allowed)

    do_GET = do_HEAD = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = _other_method

    def log_message(self, format: str, *args: Any) -> None:
        """Nothing is logged: the base class stamps each line with the wall clock."""

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        """What the base class calls on a request line or a header it cannot read."""
        self._refuse(_Refused(HTTPStatus(code), HTTPStatus(code).phrase))

    # The two answers.

    def _answer(self, act: Any) -> None:
        try:
            self._admit()
            act()
        except _Refused as refused:
            self._refuse(refused)

    def _refuse(self, refused: _Refused) -> None:
        # The body may be unread, and the next request would start inside it.
        self.close_connection = True
        self._send(refused.status, refused.payload, refused.headers)
        # A close with bytes unread resets the connection, and the client can
        # lose the refusal it was just sent. So the sending side closes first,
        # and what is still on its way is read and dropped, up to a limit.
        with contextlib.suppress(OSError):
            self.connection.shutdown(socket.SHUT_WR)
            self.connection.settimeout(LINGER_S)
            for _ in range(LINGER_READS):
                if not self.connection.recv(LINGER_BYTES):
                    break

    def _not_allowed(self) -> None:
        raise _Refused(
            HTTPStatus.METHOD_NOT_ALLOWED,
            "this endpoint takes POST",
            headers=(("Allow", "POST"),),
        )

    def _post(self) -> None:
        self._check_media_types()
        message = self._message()
        revision = self._revision(message)
        if "method" not in message and ("result" in message or "error" in message):
            if revision == MODERN_VERSION:
                raise _Refused(HTTPStatus.BAD_REQUEST, "a client sends no response")
            self._send(HTTPStatus.ACCEPTED, None)
            return
        if message.get("method") == "subscriptions/listen" and "id" in message:
            self._listen(message, revision)
            return
        replies = self._handle(message, revision)
        if not replies:
            self._send(HTTPStatus.ACCEPTED, None)
            return
        (reply,) = replies
        self._send(_status(message, reply, revision), reply)

    # Who may ask.

    def _admit(self) -> None:
        host = self._header("Host")
        if host is None or host.lower() not in self._listener.hosts:
            raise _Refused(HTTPStatus.MISDIRECTED_REQUEST, "Host does not name this server")
        origin = self._header("Origin")
        if origin is not None and origin.lower() not in self._listener.origins:
            raise _Refused(HTTPStatus.FORBIDDEN, "this origin may not ask")
        scheme, _, presented = (self._header("Authorization") or "").partition(" ")
        if scheme.lower() != "bearer" or not self._listener.holds(presented.strip()):
            raise _Refused(
                HTTPStatus.UNAUTHORIZED,
                "a bearer token is needed",
                headers=(("WWW-Authenticate", 'Bearer realm="twinflow-mcp"'),),
            )
        if self.path != ENDPOINT:
            raise _Refused(HTTPStatus.NOT_FOUND, f"the endpoint is {ENDPOINT}")

    def _header(self, name: str) -> str | None:
        """The one value of a header. Two values would let two readers differ."""
        values = self.headers.get_all(name) or []
        if len(values) > 1:
            raise _Refused(HTTPStatus.BAD_REQUEST, f"{name} is given more than once")
        return str(values[0]).strip() if values else None

    # What was asked.

    def _check_media_types(self) -> None:
        sent = (self._header("Content-Type") or "").partition(";")[0].strip().lower()
        if sent != "application/json":
            raise _Refused(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "the body is application/json")
        accepted = {
            part.partition(";")[0].strip().lower()
            for value in self.headers.get_all("Accept") or []
            for part in str(value).split(",")
        }
        for kind in ("application/json", "text/event-stream"):
            if accepted.isdisjoint({kind, f"{kind.partition('/')[0]}/*", "*/*"}):
                raise _Refused(
                    HTTPStatus.NOT_ACCEPTABLE,
                    "Accept lists application/json and text/event-stream",
                )

    def _message(self) -> dict[str, Any]:
        if self._header("Transfer-Encoding") is not None:
            raise _Refused(HTTPStatus.LENGTH_REQUIRED, "send Content-Length and no encoding")
        length = self._header("Content-Length")
        if length is None:
            raise _Refused(HTTPStatus.LENGTH_REQUIRED, "send Content-Length")
        if re.fullmatch(r"[0-9]{1,18}", length) is None:
            raise _Refused(HTTPStatus.BAD_REQUEST, "Content-Length is a count of bytes")
        if int(length) > MAX_LINE_BYTES:
            raise _Refused(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE, f"a message is at most {MAX_LINE_BYTES} bytes"
            )
        body = self.rfile.read(int(length))
        try:
            message = json.loads(body.decode("utf-8"))
        except (ValueError, RecursionError):
            raise _Refused(
                HTTPStatus.BAD_REQUEST, "the body is not one UTF-8 JSON value", code=PARSE_ERROR
            ) from None
        if not isinstance(message, dict):
            raise _Refused(HTTPStatus.BAD_REQUEST, "a message is one JSON object")
        return message

    def _revision(self, message: dict[str, Any]) -> str:
        """The revision this one request is under, from its header and its body."""
        header = self._header(VERSION_HEADER)
        params = message.get("params")
        meta = params.get("_meta") if isinstance(params, dict) else None
        if isinstance(meta, dict) and META_PROTOCOL_VERSION in meta:
            self._match(message, VERSION_HEADER, header, meta[META_PROTOCOL_VERSION])
            # The revision defines these headers for a request alone.
            if header == MODERN_VERSION and "id" in message:
                self._match_metadata(message)
            return MODERN_VERSION
        if message.get("method") == "initialize":
            return LEGACY_VERSION
        if header in SUPPORTED_VERSIONS:
            return cast(str, header)
        raise _Refused(
            HTTPStatus.BAD_REQUEST,
            "Unsupported protocol version",
            code=UNSUPPORTED_PROTOCOL_VERSION,
            data={"supported": list(SUPPORTED_VERSIONS), "requested": header or ASSUMED_VERSION},
            request_id=message.get("id"),
        )

    def _match_metadata(self, message: dict[str, Any]) -> None:
        """Hold the headers a proxy may route on to the body this server runs."""
        method = message.get("method")
        self._match(message, METHOD_HEADER, self._header(METHOD_HEADER), method)
        field = NAMED_BY.get(method) if isinstance(method, str) else None
        if field is None:
            return
        header = self._header(NAME_HEADER)
        value = message["params"].get(field)
        if header is None and not isinstance(value, str):
            return  # The body names nothing, and the server says so.
        self._match(message, NAME_HEADER, None if header is None else _decoded(header), value)

    def _match(self, message: dict[str, Any], name: str, header: str | None, body: object) -> None:
        if header is None or header != body:
            raise _Refused(
                HTTPStatus.BAD_REQUEST,
                f"{name} is absent" if header is None else f"{name} does not match the body",
                code=HEADER_MISMATCH,
                request_id=message.get("id"),
            )

    def _handle(self, message: dict[str, Any], revision: str) -> list[dict[str, Any]]:
        with self._listener.turn:
            return self._listener.mcp.handle(message, revision=revision)

    # What goes back.

    def _send(
        self,
        status: HTTPStatus,
        payload: dict[str, Any] | None,
        headers: tuple[tuple[str, str], ...] = (),
    ) -> None:
        # `send_response_only` leaves out Date, which reads the wall clock, and
        # Server, which names the Python version to whoever asks.
        body = b"" if payload is None else canonical_json(payload).encode("ascii")
        self.send_response_only(status)
        if body:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for name, value in headers:
            self.send_header(name, value)
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _listen(self, message: dict[str, Any], revision: str) -> None:
        listener = self._listener
        if not listener.streams.acquire(blocking=False):
            raise _Refused(
                HTTPStatus.SERVICE_UNAVAILABLE,
                f"this server holds {MAX_STREAMS} open streams and has no room",
                request_id=message["id"],
            )
        try:
            (first,) = self._handle(message, revision)
            if "method" not in first:
                self._send(_status(message, first, revision), first)
                return
            self.close_connection = True
            self._stream(message["id"], first)
        finally:
            closed = {"requestId": message["id"]}
            self._handle(
                {"jsonrpc": "2.0", "method": CANCEL_NOTIFICATION, "params": closed}, revision
            )
            listener.streams.release()

    def _stream(self, request_id: str | int, acknowledged: dict[str, Any]) -> None:
        """Hold the stream until the client closes it or the server stops.

        Nothing this server lists changes while it runs, so the stream carries
        the acknowledgment, comment lines, and the result that ends it.
        """
        self.send_response_only(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            self._event(acknowledged)
            self.connection.settimeout(STREAM_POLL_S)
            quiet = 0
            while not self._listener.stopping.is_set():
                try:
                    self.connection.recv(1)
                except TimeoutError:
                    quiet += 1
                    if quiet % KEEP_ALIVE_POLLS == 0:
                        self.wfile.write(b": open\n\n")
                    continue
                # The client closed its side, or sent more, which nothing reads.
                return
            meta = {META_SUBSCRIPTION_ID: request_id}
            ended = {"resultType": "complete", "_meta": meta}
            self._event({"jsonrpc": "2.0", "id": request_id, "result": ended})
        except (ConnectionError, TimeoutError):
            return

    def _event(self, message: dict[str, Any]) -> None:
        self.wfile.write(b"data: " + canonical_json(message).encode("ascii") + b"\n\n")


def _decoded(value: str) -> str:
    """A header value as the body spells it. Text outside ASCII comes in base64."""
    match = _ENCODED.fullmatch(value)
    if match is None:
        if value.isascii() and value.isprintable():
            return value
    else:
        try:
            return base64.b64decode(match["text"], validate=True).decode("utf-8")
        except (binascii.Error, UnicodeDecodeError):
            pass
    raise _Refused(HTTPStatus.BAD_REQUEST, f"{NAME_HEADER} cannot be decoded", code=HEADER_MISMATCH)


def _status(message: dict[str, Any], reply: dict[str, Any], revision: str) -> HTTPStatus:
    """The HTTP status of one reply.

    Revision 2026-07-28 gives three refusals a status of their own. Any other
    JSON-RPC error is an answer that arrived, and its body says what it is.
    """
    code = reply["error"]["code"] if "error" in reply else None
    if code == INVALID_REQUEST:
        return HTTPStatus.BAD_REQUEST
    if revision != MODERN_VERSION or code is None:
        return HTTPStatus.OK
    if code == METHOD_NOT_FOUND:
        return HTTPStatus.NOT_FOUND
    if code == UNSUPPORTED_PROTOCOL_VERSION:
        return HTTPStatus.BAD_REQUEST
    if code == INVALID_PARAMS:
        params = message.get("params")
        meta = params.get("_meta") if isinstance(params, dict) else None
        if not isinstance(meta, dict) or not (
            isinstance(meta.get(META_PROTOCOL_VERSION), str)
            and isinstance(meta.get(META_CLIENT_CAPABILITIES), dict)
        ):
            return HTTPStatus.BAD_REQUEST
    return HTTPStatus.OK


def add_http_arguments(parser: argparse.ArgumentParser) -> None:
    """The flags of the listener, beside the policy flags stdio shares."""
    parser.add_argument(
        "--token-file", required=True, help="a file that holds the bearer token a client sends"
    )
    parser.add_argument(
        "--port", type=int, default=DEFAULT_PORT, help="the loopback port to listen on"
    )
    parser.add_argument(
        "--allow-host",
        action="append",
        default=[],
        metavar="NAME",
        help="a host name a TLS proxy on this machine forwards for",
    )


def serve_http(server: McpServer, *, token: str, port: int, allowed_hosts: Iterable[str]) -> None:
    """Serve until interrupted. The address goes to stderr."""
    with McpHttpServer(server, token=token, port=port, allowed_hosts=allowed_hosts) as listener:
        sys.stderr.write(f"MCP over HTTP at {listener.url}\n")
        sys.stderr.flush()
        try:
            listener.serve_forever()
        except KeyboardInterrupt:
            return


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    parser.prog = "twinflow.agent.mcp_http"
    parser.description = "Serve the agent's tools over the Model Context Protocol on HTTP."
    add_http_arguments(parser)
    args = parser.parse_args(argv)
    try:
        policy = policy_from(args)
        token = read_token(args.token_file)
        if args.facility is not None and not Path(args.facility).is_file():
            raise ValueError(f"--facility names no file: {args.facility}")
        server = McpServer(
            build_default_registry(metrics_path=args.metrics),
            policy=policy,
            facility_path=args.facility,
        )
        serve_http(server, token=token, port=args.port, allowed_hosts=args.allow_host)
    except (ValueError, OverflowError, OSError) as error:
        sys.stderr.write(f"{error}\n")
        return EXIT_USAGE
    return 0


__all__ = [
    "McpHttpServer",
    "add_http_arguments",
    "read_token",
    "serve_http",
]


if __name__ == "__main__":
    raise SystemExit(main())
