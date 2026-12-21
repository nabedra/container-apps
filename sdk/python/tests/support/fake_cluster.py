"""A small fake cluster endpoint: HTTPS from the standard library, scripted per route.

What it does:

- Serves HTTPS on a random loopback port with a throwaway CA and leaf certificate (``pki.py``).
  ``FakeCluster(cert="good")`` picks which leaf it presents (``other_ca``, ``expired``,
  ``wrong_san``, ``self_signed``, ``no_aki``, ``rotated``); ``set_cert`` swaps it for the next
  connections.
- Builds a valid ``nca_v1`` key for itself (``fake.api_key``) and answers ``GET /v2/info`` (the SDK's
  handshake) and ``Authorization`` checks like the daemon: a wrong key is ``401 unauthenticated``.
- Records every request (``fake.requests``): method, path, query, headers, body, connection number,
  time. ``fake.api_requests()`` leaves out the handshake.
- Plays what the test scripts for a route::

      fake.on("PUT", "/v2/apps/web", Drop(), unavailable(), ok({"revision": 7}))

  Each request to the route takes the next action of the script; the last action repeats. A
  script element may also be a function ``f(request) -> Action``. Anything that is not an action
  is wrapped as a ``200`` JSON answer.

Actions (what one request gets): ``Reply`` / ``ok`` / ``error`` (an answer, also chunked), ``Drop``
(read the request, then close or reset the connection), ``Cut`` (send part of an answer, then close),
``Hang`` (read the request, then say nothing), ``Delay`` (wait, then do something else),
``Trickle`` (an answer a byte at a time) and ``Stream`` (an NDJSON stream with gates, pauses and
a clean, cut or held end).

The class never imports the SDK, so it can serve other testers' suites too.
"""

from __future__ import annotations

import json
import select
import socket
import socketserver
import ssl
import threading
import time
import uuid
from dataclasses import dataclass, field
from http import HTTPStatus
from typing import Any, Callable, Iterable, Sequence
from urllib.parse import parse_qs, urlsplit

from .keys import CLUSTER_ID, MadeKey, make_key
from .pki import pki

__all__ = [
    "Action", "BlackholeServer", "Cut", "Delay", "Drop", "FakeCluster", "Gate", "Hang", "PlainHttpServer",
    "Raw", "Reply", "Request", "Stall", "Stream", "Trickle", "error", "ok", "unavailable", "unknown_outcome",
]


# ── what a request looked like ──────────────────────────────────────────────────────────────


@dataclass
class Request:
    method: str
    target: str  # path and query exactly as sent
    headers: dict[str, str]  # lower-case names
    body: bytes
    conn: int  # which TLS connection carried it (1, 2, ...)
    at: float  # time.monotonic() when it was read
    head: bytes = b""  # the raw request line and header lines

    @property
    def path(self) -> str:
        return urlsplit(self.target).path

    @property
    def query(self) -> dict[str, list[str]]:
        return parse_qs(urlsplit(self.target).query, keep_blank_values=True)

    @property
    def key(self) -> str | None:
        """The ``Idempotency-Key`` header."""
        return self.headers.get("idempotency-key")

    def json(self) -> Any:
        return json.loads(self.body.decode("utf-8"))

    def text_without_authorization(self) -> str:
        """Everything the request carried except the value of its Authorization header."""
        lines = []
        for name, value in self.headers.items():
            if name != "authorization":
                lines.append(f"{name}: {value}")
        return "\n".join([self.method + " " + self.target, *lines, self.body.decode("utf-8", "replace")])


# ── actions ─────────────────────────────────────────────────────────────────────────────────


class Gate:
    """A latch a stream waits on; the test opens it to let the next lines out."""

    def __init__(self) -> None:
        self._event = threading.Event()

    def open(self) -> None:
        self._event.set()

    def wait(self, timeout: float | None = None) -> bool:
        return self._event.wait(timeout)


class Exchange:
    """One request being answered: the socket, the fake and the request."""

    def __init__(self, fake: FakeCluster, request: Request, sock: ssl.SSLSocket) -> None:
        self.fake = fake
        self.request = request
        self.sock = sock
        self.keep_alive = True

    def send(self, data: bytes) -> None:
        self.sock.sendall(data)

    def close(self, mode: str = "close") -> None:
        """Ends the connection after this action: ``close`` (FIN) or ``reset`` (RST)."""
        self.keep_alive = False
        if mode == "reset":
            import struct

            try:
                self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            except OSError:
                pass

    def peer_closed(self, wait: float = 0.05) -> bool:
        """True when the client closed its side (it sends nothing after the request)."""
        try:
            readable, _, _ = select.select([self.sock], [], [], wait)
            if not readable:
                return False
            return self.sock.recv(1) == b""
        except (OSError, ValueError):
            return True


class Action:
    def run(self, ex: Exchange) -> None:  # pragma: no cover - interface
        raise NotImplementedError


def _reason(status: int) -> str:
    try:
        return HTTPStatus(status).phrase
    except ValueError:
        return "Status"


@dataclass
class Reply(Action):
    """An answer. ``body`` is JSON-encoded unless ``raw_body`` is given; ``chunks`` sends the body as
    that list of HTTP chunks (``Transfer-Encoding: chunked``)."""

    status: int = 200
    body: Any = None
    headers: dict[str, str] = field(default_factory=dict)
    raw_body: bytes | None = None
    chunks: Sequence[bytes] | None = None
    close: bool = False  # add ``Connection: close`` and end the connection after the answer
    daemon_headers: bool = True  # X-NCA-* and X-Request-Id

    def payload(self) -> bytes:
        if self.raw_body is not None:
            return self.raw_body
        if self.body is None:
            return b""
        return json.dumps(self.body).encode("utf-8")

    def encode(self, ex: Exchange) -> bytes:
        lines = [f"HTTP/1.1 {self.status} {_reason(self.status)}", "Content-Type: application/json"]
        if self.daemon_headers:
            lines.append("X-NCA-API-Version: 2")
            if ex.fake.send_cluster_header:
                lines.append(f"X-NCA-Cluster-Id: {ex.fake.header_cluster_id}")
            lines.append(f"X-Request-Id: req_{uuid.uuid4().hex}")
        for name, value in self.headers.items():
            lines.append(f"{name}: {value}")
        if self.close:
            lines.append("Connection: close")
        if self.chunks is not None:
            lines.append("Transfer-Encoding: chunked")
            body = b"".join(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n" for chunk in self.chunks) + b"0\r\n\r\n"
        else:
            payload = self.payload()
            lines.append(f"Content-Length: {len(payload)}")
            body = payload
        return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + body

    def run(self, ex: Exchange) -> None:
        ex.send(self.encode(ex))
        if self.close:
            ex.close()


def ok(body: Any = None, **headers: str) -> Reply:
    """A ``200`` JSON answer (an empty body when ``body`` is ``None``)."""
    return Reply(200, body, headers={name.replace("_", "-"): value for name, value in headers.items()})


def error(
    status: int,
    code: str,
    message: str = "test error",
    *,
    path: str | None = None,
    request_id: str | None = "req_0123456789abcdef0123456789abcdef",
    headers: dict[str, str] | None = None,
) -> Reply:
    """An error answer in the v2.md section 5 envelope."""
    envelope: dict[str, Any] = {"code": code, "message": message}
    if request_id is not None:
        envelope["request_id"] = request_id
    if path is not None:
        envelope["path"] = path
    return Reply(status, {"error": envelope}, headers=dict(headers or {}))


def unavailable(message: str = "no leader", **kw: Any) -> Reply:
    return error(503, "unavailable", message, **kw)


def unknown_outcome(message: str = "the write may or may not have been applied", **kw: Any) -> Reply:
    return error(504, "unknown_outcome", message, **kw)


@dataclass
class Drop(Action):
    """Read the whole request, then close (``close``) or reset (``reset``) the connection without
    answering: the request arrived and the answer is lost."""

    mode: str = "close"

    def run(self, ex: Exchange) -> None:
        ex.close(self.mode)


@dataclass
class Hang(Action):
    """Read the request and then say nothing (for ``seconds``, or until the fake stops)."""

    seconds: float | None = None

    def run(self, ex: Exchange) -> None:
        end = None if self.seconds is None else time.monotonic() + self.seconds
        while not ex.fake._stop.is_set() and (end is None or time.monotonic() < end):
            if ex.peer_closed(0.05):
                break
        ex.close()


@dataclass
class Delay(Action):
    """Wait ``seconds``, then do ``then``."""

    seconds: float
    then: Action

    def run(self, ex: Exchange) -> None:
        ex.fake._stop.wait(self.seconds)
        self.then.run(ex)


@dataclass
class Cut(Action):
    """Send the first part of ``reply``'s bytes and close the connection.

    ``at``: a byte count, or ``mid_head`` (inside the headers), ``head`` (headers only, no body),
    ``mid_body``, ``before_last`` (all but the final byte) or ``before_terminator`` (a chunked
    body without its ``0`` chunk).
    """

    reply: Reply
    at: int | str = "mid_body"
    mode: str = "close"

    def offset(self, encoded: bytes) -> int:
        head = encoded.index(b"\r\n\r\n") + 4
        if isinstance(self.at, int):
            return min(self.at, len(encoded))
        if self.at == "mid_head":
            return head // 2
        if self.at == "head":
            return head
        if self.at == "mid_body":
            return head + (len(encoded) - head) // 2
        if self.at == "before_last":
            return len(encoded) - 1
        if self.at == "before_terminator":
            return len(encoded) - len(b"0\r\n\r\n")
        raise ValueError(self.at)

    def run(self, ex: Exchange) -> None:
        encoded = self.reply.encode(ex)
        ex.send(encoded[: self.offset(encoded)])
        ex.close(self.mode)


@dataclass
class Raw(Action):
    """Send exactly these bytes as the answer (a hostile or broken server), then close unless
    ``close`` is false."""

    data: bytes
    close: bool = True

    def run(self, ex: Exchange) -> None:
        ex.send(self.data)
        if self.close:
            ex.close()


@dataclass
class Stall(Action):
    """Send the first part of ``reply``'s bytes (``at`` as in ``Cut``) and then say nothing for
    ``seconds`` (or until the client leaves or the fake stops): headers then silence, a half
    body then silence."""

    reply: Reply
    at: int | str = "head"
    seconds: float | None = None

    def run(self, ex: Exchange) -> None:
        encoded = self.reply.encode(ex)
        ex.send(encoded[: Cut(self.reply, self.at).offset(encoded)])
        Hang(self.seconds).run(ex)


@dataclass
class Trickle(Action):
    """A complete answer sent one byte every ``interval`` seconds."""

    reply: Reply
    interval: float = 0.3

    def run(self, ex: Exchange) -> None:
        encoded = self.reply.encode(ex)
        head = encoded.index(b"\r\n\r\n") + 4
        ex.send(encoded[:head])
        for index in range(head, len(encoded)):
            if ex.fake._stop.wait(self.interval):
                break
            ex.send(encoded[index : index + 1])


@dataclass
class Stream(Action):
    """An NDJSON stream (chunked, ``Connection: close`` semantics on the client side).

    ``items``: a dict or list is one JSON line; a ``str`` is one line (``""`` is a keepalive); ``bytes``
    are sent as they are; a number pauses that many seconds; a ``Gate`` waits until it is opened;
    a callable is called (to let a test observe progress). Each item goes out as its own chunk.
    ``end``: ``close`` (terminating chunk: a clean end), ``cut`` (close without it) or ``hold`` (stay
    open until the client leaves or the fake stops).
    """

    items: Iterable[Any] = ()
    end: str = "close"
    status: int = 200
    headers: dict[str, str] = field(default_factory=dict)

    def run(self, ex: Exchange) -> None:
        lines = [f"HTTP/1.1 {self.status} {_reason(self.status)}", "Content-Type: application/x-ndjson",
                 "X-NCA-API-Version: 2"]
        if ex.fake.send_cluster_header:
            lines.append(f"X-NCA-Cluster-Id: {ex.fake.header_cluster_id}")
        lines.append(f"X-Request-Id: req_{uuid.uuid4().hex}")
        lines += [f"{name}: {value}" for name, value in self.headers.items()]
        lines.append("Transfer-Encoding: chunked")
        ex.send(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
        for item in self.items:
            if isinstance(item, Gate):
                while not item.wait(0.05):
                    if ex.fake._stop.is_set() or ex.peer_closed(0):
                        ex.close()
                        return
                continue
            if isinstance(item, (int, float)):
                if ex.fake._stop.wait(item):
                    return
                continue
            if callable(item):
                item()
                continue
            if isinstance(item, bytes):
                data = item
            elif isinstance(item, str):
                data = item.encode("utf-8") + b"\n"
            else:
                data = json.dumps(item).encode("utf-8") + b"\n"
            ex.send(f"{len(data):x}\r\n".encode() + data + b"\r\n")
        if self.end == "close":
            ex.send(b"0\r\n\r\n")
            ex.close()
        elif self.end == "cut":
            ex.close()
        else:
            while not ex.fake._stop.is_set() and not ex.peer_closed(0.05):
                pass
            ex.close()


# ── the server ──────────────────────────────────────────────────────────────────────────────

Script = Sequence[Any]


class _Route:
    def __init__(self, script: Script) -> None:
        self.script = list(script)
        self.count = 0
        self.lock = threading.Lock()

    def next(self, request: Request) -> Action:
        with self.lock:
            step = self.script[min(self.count, len(self.script) - 1)]
            self.count += 1
        if isinstance(step, Action):
            return step
        if callable(step):
            return _as_action(step(request))
        return ok(step)


def _as_action(value: Any) -> Action:
    return value if isinstance(value, Action) else ok(value)


class _Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 256

    def __init__(self, fake: FakeCluster, host: str) -> None:
        self.fake = fake
        super().__init__((host, 0), _Connection)

    def get_request(self) -> tuple[socket.socket, Any]:
        accepted = super().get_request()
        self.fake.accepted += 1
        return accepted


class _Connection(socketserver.BaseRequestHandler):
    server: _Server

    def handle(self) -> None:
        fake = self.server.fake
        raw = self.request
        if fake.refuse_tls or fake._refuse_next():
            raw.close()
            return
        try:
            tls = fake.ctx.wrap_socket(raw, server_side=True)
        except (ssl.SSLError, OSError):
            fake.handshake_failures += 1
            try:
                raw.close()
            except OSError:
                pass
            return
        number = fake._register(tls)
        try:
            self._serve(fake, tls, number)
        except OSError:
            pass
        finally:
            fake._unregister(tls)
            try:
                tls.close()
            except OSError:
                pass

    @staticmethod
    def _read_request(tls: ssl.SSLSocket, number: int) -> Request | None:
        buffer = b""
        while b"\r\n\r\n" not in buffer:
            data = tls.recv(65536)
            if not data:
                return None
            buffer += data
        head, _, rest = buffer.partition(b"\r\n\r\n")
        request_line, *header_lines = head.decode("latin-1").split("\r\n")
        method, target, _ = request_line.split(" ", 2)
        headers: dict[str, str] = {}
        for line in header_lines:
            name, _, value = line.partition(":")
            headers[name.strip().lower()] = value.strip()
        length = int(headers.get("content-length", "0") or 0)
        while len(rest) < length:
            data = tls.recv(65536)
            if not data:
                return None
            rest += data
        return Request(method, target, headers, rest[:length], number, time.monotonic(), head)

    def _serve(self, fake: FakeCluster, tls: ssl.SSLSocket, number: int) -> None:
        while not fake._stop.is_set():
            request = self._read_request(tls, number)
            if request is None:
                return
            fake._record(request)
            ex = Exchange(fake, request, tls)
            fake._dispatch(request).run(ex)
            if fake.close_after_response and ex.keep_alive:
                if fake.close_after_response == "reset":
                    # An RST sent at once would discard the answer still queued at the client; a
                    # real idle reset arrives after the client has read it.
                    time.sleep(0.05)
                ex.close("reset" if fake.close_after_response == "reset" else "close")
            if not ex.keep_alive:
                return


class FakeCluster:
    """The fake endpoint. Use as a context manager or call ``stop()``."""

    def __init__(
        self, *, cert: str = "good", cluster_id: str = CLUSTER_ID, host: str = "127.0.0.1", api_version: int = 2,
    ) -> None:
        authority = pki()
        self.cluster_id = cluster_id
        self.header_cluster_id = cluster_id  # what X-NCA-Cluster-Id says
        self.send_cluster_header = True
        self.api_key: MadeKey = make_key(authority.ca1.pem, cluster_id=cluster_id)
        self.accepted_keys: set[str] = {self.api_key.text}
        self.check_auth = True
        # The handshake route is ``GET /v{api_version}/info``. The default (2) is what the aws-handler tests and
        # the VVOL-004 replay were written against; the SDK tests ask for 3, the version the SDK speaks.
        self.info_path = f"/v{api_version}/info"
        self.info_doc: dict[str, Any] = {
            "api_version": api_version, "cluster_id": cluster_id, "cluster_name": "fake",
            "daemon_version": "1.1.0" if api_version == 2 else "1.2.3",
            "machine_id": "00000000000000a1", "scope": "admin",
        }
        self.close_info_connection = True  # the handshake does not leave a pooled connection behind
        # Close every connection after its first answer: False, True / "close" (FIN) or "reset" (RST).
        self.close_after_response: bool | str = False
        self.refuse_tls = False
        self._connect_plan: list[bool] = []  # per new connection: True = close it before the handshake
        self._connect_index = 0
        self.accepted = 0
        self.handshake_failures = 0
        self.requests: list[Request] = []
        # ``fallback(request) -> Action | body | None``: answers the routes no ``on()`` scripted.
        self.fallback: Callable[[Request], Any] | None = None
        self._routes: dict[tuple[str, str], _Route] = {}
        self._lock = threading.Lock()
        self._open: dict[ssl.SSLSocket, int] = {}
        self._connections = 0
        self._stop = threading.Event()
        self.ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.set_cert(cert)
        self._server = _Server(self, host)
        self.host = host
        self.port: int = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self._thread.start()

    # -- addresses -----------------------------------------------------------------------------
    @property
    def endpoint(self) -> str:
        return f"https://{self.host}:{self.port}"

    # -- certificates --------------------------------------------------------------------------
    def set_cert(self, name: str) -> None:
        """Presents another leaf certificate to the connections that follow."""
        leaf = pki().leaves[name]
        self.ctx.load_cert_chain(leaf.cert_path, leaf.key_path)

    def make_key(self, **kw: Any) -> MadeKey:
        """Another key for this cluster's CA (``make_key`` options) and accept it."""
        key = make_key(pki().ca1.pem, **{"cluster_id": self.cluster_id, **kw})
        self.accepted_keys.add(key.text)
        return key

    # -- scripting -----------------------------------------------------------------------------
    def on(self, method: str, path: str, *script: Any) -> None:
        """Answers ``method path`` with the next element of ``script`` (the last one repeats)."""
        self._routes[(method.upper(), path)] = _Route(script or (ok({}),))

    def attempts(self, method: str, path: str) -> int:
        route = self._routes.get((method.upper(), path))
        return 0 if route is None else route.count

    def plan_connections(self, *refuse: bool) -> None:
        """From now on, the n-th new TCP connection is closed before its TLS handshake when
        ``refuse[n]`` is true (the SDK sees a failed handshake: the request cannot have arrived).
        Connections past the plan are accepted."""
        with self._lock:
            self._connect_plan = list(refuse)
            self._connect_index = 0

    def _refuse_next(self) -> bool:
        with self._lock:
            index = self._connect_index
            self._connect_index += 1
            return index < len(self._connect_plan) and self._connect_plan[index]

    def _dispatch(self, request: Request) -> Action:
        if self.check_auth and request.headers.get("authorization", "") not in {
            f"Bearer {key}" for key in self.accepted_keys
        }:
            return error(401, "unauthenticated", "invalid or expired credential")
        route = self._routes.get((request.method, request.path))
        if route is not None:
            return route.next(request)
        if request.method == "GET" and request.path == self.info_path:
            return Reply(200, dict(self.info_doc), close=self.close_info_connection)
        if self.fallback is not None:
            # A stateful model of the daemon (``support/daemon.py``) or a catalogue of answers
            # (``support/fixtures.py``): consulted for every route the test did not script.
            answered = self.fallback(request)
            if answered is not None:
                return _as_action(answered)
        return error(404, "not_found", f"no route {request.method} {request.path}")

    # -- the record ----------------------------------------------------------------------------
    def _record(self, request: Request) -> None:
        with self._lock:
            self.requests.append(request)

    def api_requests(self, *, method: str | None = None, path: str | None = None) -> list[Request]:
        """The recorded requests other than the handshake, optionally of one method or path."""
        with self._lock:
            found = list(self.requests)
        return [
            r for r in found
            if r.path != self.info_path and (method is None or r.method == method) and (path is None or r.path == path)
        ]

    def requests_to(self, path: str) -> list[Request]:
        with self._lock:
            return [r for r in self.requests if r.path == path]

    # -- connections ---------------------------------------------------------------------------
    def _register(self, tls: ssl.SSLSocket) -> int:
        with self._lock:
            self._connections += 1
            self._open[tls] = self._connections
            return self._connections

    def _unregister(self, tls: ssl.SSLSocket) -> None:
        with self._lock:
            self._open.pop(tls, None)

    @property
    def connections(self) -> int:
        """TLS connections established so far."""
        return self._connections

    @property
    def open_connections(self) -> int:
        with self._lock:
            return len(self._open)

    def wait_open_connections(self, count: int, timeout: float = 3.0) -> bool:
        """Waits until exactly ``count`` TLS connections are open."""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if self.open_connections == count:
                return True
            time.sleep(0.02)
        return self.open_connections == count

    def drop_connections(self) -> None:
        """Closes every open connection (an idle timeout, a restart)."""
        with self._lock:
            sockets = list(self._open)
        for tls in sockets:
            try:
                tls.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                tls.close()
            except OSError:
                pass

    # -- lifecycle -----------------------------------------------------------------------------
    def stop(self) -> None:
        self._stop.set()
        self.drop_connections()
        self._server.shutdown()
        self._server.server_close()

    def __enter__(self) -> FakeCluster:
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop()


# ── two raw listeners ───────────────────────────────────────────────────────────────────────


class BlackholeServer:
    """Accepts TCP connections in the kernel's backlog and never reads or writes: a stalled TLS
    handshake, a silent listener."""

    def __init__(self, host: str = "127.0.0.1") -> None:
        self.sock = socket.socket()
        self.sock.bind((host, 0))
        self.sock.listen(128)
        self.host = host
        self.port: int = self.sock.getsockname()[1]

    @property
    def endpoint(self) -> str:
        return f"https://{self.host}:{self.port}"

    def stop(self) -> None:
        self.sock.close()

    def __enter__(self) -> BlackholeServer:
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop()


class PlainHttpServer:
    """Speaks plain HTTP on the port a client expects TLS on, and keeps every byte it received."""

    def __init__(self, host: str = "127.0.0.1") -> None:
        self.sock = socket.socket()
        self.sock.bind((host, 0))
        self.sock.listen(16)
        self.host = host
        self.port: int = self.sock.getsockname()[1]
        self.received = bytearray()
        self.connections = 0
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    @property
    def endpoint(self) -> str:
        return f"https://{self.host}:{self.port}"

    def _loop(self) -> None:
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            with self._lock:
                self.connections += 1
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn: socket.socket) -> None:
        conn.settimeout(1.0)
        try:
            data = conn.recv(65536)
            with self._lock:
                self.received += data
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}")
            try:
                more = conn.recv(65536)
                with self._lock:
                    self.received += more
            except OSError:
                pass
        except OSError:
            pass
        finally:
            conn.close()

    def stop(self) -> None:
        self.sock.close()

    def __enter__(self) -> PlainHttpServer:
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop()
