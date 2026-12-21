#!/usr/bin/env python3
"""A scripted HTTPS endpoint for checks of the Python SDK (admin API v3). Standard library only,
plus the ``openssl`` command line for the throwaway certificates (as the old test stub did).

    from endpoint import Endpoint, ok, error, raw, cut, stall, trickle, stream, use_sdk
    nca = use_sdk()                           # imports the SDK under test (see below)
    with Endpoint(names=["cluster.example.com"]) as ep:
        cluster = nca.Cluster(ep.url, api_key=ep.api_key)   # TLS verified against ep's test CA
        ep.on("GET", "/v3/cluster/status", error(503, "unavailable"), ok({...}))
        cluster.status()
        ep.log[0]  # Request(method="GET", target="/v3/info", ...): the handshake is logged too

What it is
  * Listens on 127.0.0.1 (random port ``ep.port``), speaks TLS with a leaf certificate issued by a
    fresh test CA. The leaf has a SAN for every entry of ``names`` plus 127.0.0.1, ::1 and
    localhost. ``ep.api_key`` is a valid ``nca_v1`` key (built by sdk/python/tests/support/keys.py,
    loaded unmodified from its path) whose metadata holds that CA and ``ep.cluster_id``.
  * ``GET /v3/info`` answers {cluster_id, daemon_version "1.2.2", api_version 3} and every answer
    carries ``X-NCA-Cluster-Id`` and an ``X-Request-Id`` (override either with ``headers=``; a value
    of None removes the header). Every other route is 404 ``not_found`` until scripted.
  * Plain HTTP/1.1 with keep-alive; request bodies need Content-Length.

The log: ``ep.log`` is a list of ``Request`` (method, target, path, query, headers as the
(name, value) pairs sent, body as exact bytes, ``at`` = time.time(), ``conn`` = connection number,
``sni`` = TLS server name or None, which is None for IP literals). Every request is logged,
scripted or not. ``ep.failed`` lists connections that ended before a complete request (TLS
handshake refused, or closed unused); ``ep.failed_connections`` is its length.

The script: ``ep.on(method, path, *answers)``. ``method`` "*" matches any; a ``path`` ending in "*"
is a prefix; the query is ignored for matching. Several answers are given in turn, one per
request, the last repeating. An answer is one of the following, or a function ``f(request)``
returning one:
  ok(body=None, status=200, headers=None)        JSON body (dict/list), or bytes sent verbatim
  error(status, code, message=None, request_id=None, headers=None)   {"error": {code, message, request_id}}
  raw(data, close=False)                         exactly these bytes, nothing added (close: then hang up)
  cut(answer, at, how="fin")                     the first ``at`` bytes of ``answer`` as sent, then hang up. ``how``: "fin" (default:
                                                 TCP FIN, no TLS close_notify), "reset" (TCP RST, SO_LINGER 0) or "tls" (TLS
                                                 close_notify, then FIN: an early, clean-looking TLS close)
  stall(seconds, then=None, after=0)             send ``after`` bytes of ``then``, wait, send the rest (``then`` None: wait, then hang up)
  trickle(then, gap, step=1, after=0)            send ``after`` bytes of ``then`` at once, then ``step`` bytes every ``gap`` seconds,
                                                 then hang up (a slow body that never finishes within a timeout)
  stream(lines, gap=0.0, end=True, hold=0.0)     200 chunked newline-delimited JSON; ``gap`` seconds between lines;
                                                 end=False leaves the body open for ``hold`` seconds, then hangs up
``ep.clear()`` drops the script (except /v3/info) and the log. ``ep.redirect(host, port)`` is a
context manager that patches ``socket.getaddrinfo`` in this process only: the exact pair
(host, port) resolves to this endpoint, any other lookup fails; every lookup is kept in
``ep.lookups`` as (host, port, flags).

SDK under test: ``use_sdk()`` puts $NCA_SDK_SRC (default: sdk/python/src of this clone) first on
sys.path and returns the ``nabedra_container_apps`` module. Self-check: ``python3 endpoint.py``.
"""

from __future__ import annotations

import contextlib
import dataclasses
import http
import importlib.util
import ipaddress
import json
import os
import shutil
import socket
import socketserver
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[5]
CLUSTER_ID = "3f0c7a52-0d7e-4c1f-9b59-6a3c1a1e9d10"


def use_sdk():
    src = os.environ.get("NCA_SDK_SRC") or str(ROOT / "sdk" / "python" / "src")
    sys.path.insert(0, src)
    import nabedra_container_apps
    return nabedra_container_apps


def _load_keys():
    path = ROOT / "sdk" / "python" / "tests" / "support" / "keys.py"
    spec = importlib.util.spec_from_file_location("nca_test_keys", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses needs the module registered
    spec.loader.exec_module(module)
    return module


def _is_ip(text: str) -> bool:
    try:
        ipaddress.ip_address(text)
        return True
    except ValueError:
        return False


# -- answers -------------------------------------------------------------------------------------
@dataclasses.dataclass
class Reply:
    kind: str
    status: int = 200
    body: object = None
    headers: dict | None = None
    data: bytes = b""
    inner: "Reply | None" = None
    at: int = 0
    seconds: float = 0.0
    lines: tuple = ()
    close: bool = False
    how: str = "fin"


def ok(body=None, status=200, headers=None):
    return Reply("json", status=status, body=body, headers=headers)


def error(status, code, message=None, request_id=None, headers=None):
    envelope = {"code": code, "message": message or code, "request_id": request_id or f"req_script_{code}"}
    return Reply("json", status=status, body={"error": envelope}, headers=headers)


def raw(data: bytes, close=False):
    return Reply("raw", data=data, close=close)


def cut(answer: Reply, at: int, how: str = "fin"):
    if how not in ("fin", "reset", "tls"):
        raise ValueError(f"unknown way to hang up: {how}")
    return Reply("cut", inner=answer, at=at, how=how)


def stall(seconds: float, then: Reply | None = None, after: int = 0):
    return Reply("stall", inner=then, at=after, seconds=seconds)


def trickle(then: Reply, gap: float, step: int = 1, after: int = 0):
    return Reply("trickle", inner=then, at=after, seconds=gap, lines=(step,))


def stream(lines, gap=0.0, end=True, hold=0.0, status=200, how="fin"):
    return Reply("stream", status=status, lines=tuple(lines), seconds=gap, close=end, at=int(hold * 1000), how=how)


@dataclasses.dataclass
class Request:
    method: str
    target: str
    path: str
    query: str
    headers: list
    body: bytes
    at: float
    conn: int
    sni: str | None

    def header(self, name: str):
        return next((v for k, v in self.headers if k.lower() == name.lower()), None)

    def json(self):
        return json.loads(self.body)


# -- the endpoint --------------------------------------------------------------------------------
class _Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True


class _Handler(socketserver.BaseRequestHandler):
    def handle(self):
        self.server.ep._serve(self.request)


class Endpoint:
    def __init__(self, names=(), cluster_id=CLUSTER_ID, daemon_version="1.2.2"):
        self.cluster_id, self.daemon_version = cluster_id, daemon_version
        self.log: list[Request] = []
        self.failed: list[str] = []
        self.lookups: list[tuple] = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._socks: set = set()
        self._conns = 0
        self._ids = 0
        self._tl = threading.local()
        self._routes: list[list] = []
        self._tmp = tempfile.mkdtemp(prefix="nca-endpoint-")
        sans = list(dict.fromkeys([*names, "127.0.0.1", "::1", "localhost"]))
        ca_pem = self._make_pki(sans)
        self.ca_pem = ca_pem
        self.api_key = _load_keys().make_key(ca_pem, cluster_id=cluster_id).text
        self._ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self._ctx.load_cert_chain(os.path.join(self._tmp, "srv.pem"), os.path.join(self._tmp, "srv.key"))
        self._ctx.sni_callback = lambda _s, name, _c: setattr(self._tl, "sni", name)
        self._server = _Server(("127.0.0.1", 0), _Handler)
        self._server.ep = self
        self.port = self._server.server_address[1]
        self.url = f"https://127.0.0.1:{self.port}"
        self.clear()

    def _make_pki(self, sans):
        def run(*args):
            done = subprocess.run(args, cwd=self._tmp, capture_output=True, text=True)
            if done.returncode:
                raise RuntimeError(f"{' '.join(args[:3])} failed: {done.stderr.strip()}")
        ec = ["-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes"]
        run("openssl", "req", "-x509", *ec, "-days", "30", "-keyout", "ca.key", "-out", "ca.pem",
            "-subj", "/CN=nca-test-ca", "-addext", "basicConstraints=critical,CA:TRUE",
            "-addext", "keyUsage=critical,keyCertSign,cRLSign", "-addext", "subjectKeyIdentifier=hash")
        run("openssl", "req", *ec, "-keyout", "srv.key", "-out", "srv.csr", "-subj", "/CN=nca-test-endpoint")
        san = ",".join(("IP:" if _is_ip(n) else "DNS:") + n for n in sans)
        Path(self._tmp, "srv.ext").write_text(
            "basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\n"
            "extendedKeyUsage=serverAuth\nsubjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid,issuer\n"
            f"subjectAltName={san}\n", encoding="ascii")
        run("openssl", "x509", "-req", "-in", "srv.csr", "-CA", "ca.pem", "-CAkey", "ca.key", "-CAcreateserial",
            "-out", "srv.pem", "-extfile", "srv.ext", "-days", "30")
        return Path(self._tmp, "ca.pem").read_text(encoding="ascii")

    # lifecycle
    def start(self):
        self._started = True
        threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        return self

    def stop(self):
        self._stop.set()
        if getattr(self, "_started", False):
            self._server.shutdown()
        self._server.server_close()
        for sock in list(self._socks):
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)
        shutil.rmtree(self._tmp, ignore_errors=True)

    __enter__ = start

    def __exit__(self, *_):
        self.stop()

    @property
    def failed_connections(self) -> int:
        return len(self.failed)

    # script
    def on(self, method, path, *answers):
        with self._lock:
            self._routes = [r for r in self._routes if (r[0], r[1]) != (method, path)]
            self._routes.append([method, path, list(answers), 0])

    def clear(self):
        with self._lock:
            self._routes, self.log[:], self.failed[:] = [], [], []
        self.on("GET", "/v3/info", ok({"cluster_id": self.cluster_id, "daemon_version": self.daemon_version, "api_version": 3}))

    @contextlib.contextmanager
    def redirect(self, host: str, port: int):
        real = socket.getaddrinfo

        def fake(h, p, family=0, type=0, proto=0, flags=0):
            self.lookups.append((h, p, flags))
            if (h, p) == (host, port):
                if flags & socket.AI_NUMERICHOST and not _is_ip(h):
                    raise socket.gaierror(socket.EAI_NONAME, "not numeric")
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", self.port))]
            raise socket.gaierror(socket.EAI_NONAME, "not redirected")

        socket.getaddrinfo = fake
        try:
            yield self
        finally:
            socket.getaddrinfo = real

    # serving
    def _failed(self, why):
        with self._lock:
            self.failed.append(why)

    def _serve(self, sock):
        with self._lock:
            self._conns += 1
            conn = self._conns
            self._socks.add(sock)
        self._tl.sni = None
        self._tl.how = "fin"
        sock.settimeout(10)
        served = 0
        tls = None
        try:
            try:
                tls = self._ctx.wrap_socket(sock, server_side=True)
            except (ssl.SSLError, OSError) as exc:
                self._failed(f"conn {conn}: handshake: {type(exc).__name__}: {exc}")
                return
            tls.settimeout(None)
            sni = self._tl.sni
            while not self._stop.is_set():
                request = self._read(tls, conn, sni)
                if request is None:
                    break
                served += 1
                with self._lock:
                    self.log.append(request)
                hang_up = self._answer(tls, request)
                if hang_up or (request.header("connection") or "").lower() == "close":
                    break
            if served == 0:
                self._failed(f"conn {conn}: closed before a request")
        except OSError:
            pass
        finally:
            with self._lock:
                self._socks.discard(sock)
            how = getattr(self._tl, "how", "fin")
            end = tls or sock
            with contextlib.suppress(OSError, ValueError):
                if how == "reset":
                    time.sleep(0.05)  # let the client read what was sent before the RST reaches it
                    end.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                elif how == "tls" and tls is not None:
                    tls.settimeout(2)
                    tls.unwrap()  # sends close_notify
            end.close()  # "fin": no TLS close_notify, an abrupt hang-up

    def _read(self, tls, conn, sni):
        buf = b""
        while b"\r\n\r\n" not in buf:
            if len(buf) > 65536:
                return None
            chunk = tls.recv(65536)
            if not chunk:
                return None
            buf += chunk
        head, _, body = buf.partition(b"\r\n\r\n")
        lines = head.decode("latin-1").split("\r\n")
        method, target, _ = lines[0].split(" ", 2)
        headers = [tuple(line.split(":", 1)[0:1] + [line.split(":", 1)[1].strip()]) for line in lines[1:] if ":" in line]
        want = next((int(v) for k, v in headers if k.lower() == "content-length"), 0)
        while len(body) < want:
            chunk = tls.recv(65536)
            if not chunk:
                return None
            body += chunk
        parts = urlsplit(target)
        return Request(method, target, parts.path, parts.query, headers, body[:want], time.time(), conn, sni)

    def _pick(self, request):
        with self._lock:
            for route in self._routes:
                method, path, answers, count = route
                if method not in ("*", request.method):
                    continue
                if not (request.path == path or (path.endswith("*") and request.path.startswith(path[:-1]))):
                    continue
                route[3] += 1
                answer = answers[min(count, len(answers) - 1)]
                break
            else:
                answer = None
        if callable(answer):
            answer = answer(request)
        return answer if answer is not None else error(404, "not_found", f"no script for {request.method} {request.path}")

    def _head(self, status, headers, extra):
        with self._lock:
            self._ids += 1
            n = self._ids
        merged = {"content-type": ("Content-Type", "application/json"), "x-request-id": ("X-Request-Id", f"req_srv_{n}"),
                  "x-nca-cluster-id": ("X-NCA-Cluster-Id", self.cluster_id)}
        for name, value in {**extra, **(headers or {})}.items():
            merged[name.lower()] = (name, value)
        lines = [f"HTTP/1.1 {status} {http.HTTPStatus(status).phrase}"]
        lines += [f"{name}: {value}" for name, value in merged.values() if value is not None]
        return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")

    def _wire(self, reply: Reply) -> bytes:
        """The whole bytes of a non-stream answer."""
        if reply.kind == "raw":
            return reply.data
        if reply.kind == "json":
            body = reply.body if isinstance(reply.body, bytes) else json.dumps(reply.body).encode()
            return self._head(reply.status, reply.headers, {"Content-Length": str(len(body))}) + body
        if reply.kind in ("cut", "stall", "trickle") and reply.inner is not None:
            return self._wire(reply.inner)
        return b""

    def _answer(self, tls, request) -> bool:
        """Sends the answer; True when the connection must be dropped afterwards."""
        reply = self._pick(request)
        if reply.kind == "stream":
            tls.sendall(self._head(reply.status, reply.headers, {"Content-Type": "application/x-ndjson",
                                                                  "Transfer-Encoding": "chunked"}))
            for line in reply.lines:
                data = line if isinstance(line, bytes) else (line if isinstance(line, str) else json.dumps(line)).encode()
                data += b"\n"
                tls.sendall(f"{len(data):x}\r\n".encode() + data + b"\r\n")
                self._stop.wait(reply.seconds)
            if reply.close:
                tls.sendall(b"0\r\n\r\n")
            else:
                self._stop.wait(reply.at / 1000)
                self._tl.how = reply.how  # how the connection is hung up after the hold
            return True
        if reply.kind == "cut":
            tls.sendall(self._wire(reply)[:reply.at])
            self._tl.how = reply.how
            return True
        if reply.kind == "stall":
            wire = self._wire(reply)
            tls.sendall(wire[:reply.at])
            self._stop.wait(reply.seconds)
            if not wire:
                return True
            tls.sendall(wire[reply.at:])
            return False
        if reply.kind == "trickle":
            wire = self._wire(reply)
            tls.sendall(wire[:reply.at])
            step = reply.lines[0]
            for i in range(reply.at, len(wire), step):
                if self._stop.wait(reply.seconds):
                    break
                tls.sendall(wire[i:i + step])
            return True
        tls.sendall(self._wire(reply))
        return reply.close


# -- self-check ----------------------------------------------------------------------------------
def _exchange(ep, request: bytes, limit=1 << 16, timeout=5.0) -> bytes:
    """One raw request over TLS (verified against the test CA); returns what came back until EOF."""
    ctx = ssl.create_default_context(cadata=ep.ca_pem)
    out = b""
    with socket.create_connection(("127.0.0.1", ep.port), timeout=timeout) as plain:
        with ctx.wrap_socket(plain, server_hostname="localhost") as tls:
            tls.sendall(request)
            try:
                while len(out) < limit and (chunk := tls.recv(4096)):
                    out += chunk
            except (ssl.SSLError, OSError):
                pass
    return out


def _end_of(ep, request: bytes, want: int, timeout=5.0) -> str:
    """Reads ``want`` bytes of an answer, then reports how the connection ended."""
    ctx = ssl.create_default_context(cadata=ep.ca_pem)
    with socket.create_connection(("127.0.0.1", ep.port), timeout=timeout) as plain:
        with ctx.wrap_socket(plain, server_hostname="localhost", suppress_ragged_eofs=False) as tls:
            tls.sendall(request)
            got = b""
            try:
                while True:
                    chunk = tls.recv(4096)
                    if not chunk:
                        assert len(got) == want, (len(got), want)
                        return "clean EOF"
                    got += chunk
            except ssl.SSLEOFError:
                return "SSLEOFError"
            except ConnectionResetError:
                return "ConnectionResetError"


def _selfcheck():
    nca = use_sdk()
    get = lambda path: f"GET {path} HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n".encode()
    with Endpoint(names=["cluster.example.com"]) as ep:
        cluster = nca.Cluster(ep.url, api_key=ep.api_key)
        status = {"id": ep.cluster_id, "name": "t", "revision": 1, "leader_id": None, "voter_ids": [],
                  "quorum_available": True, "machine_count": 0, "app_count": 0, "pod_count": 0}
        ep.on("GET", "/v3/cluster/status", ok(status))
        assert cluster.status().revision == 1
        assert [(r.method, r.path) for r in ep.log] == [("GET", "/v3/info"), ("GET", "/v3/cluster/status")]
        assert ep.log[0].header("Host") == f"127.0.0.1:{ep.port}" and ep.log[0].header("Authorization").startswith("Bearer nca_v1.")
        # a sequence per route, an error body with a code
        ep.on("GET", "/v3/apps/*", error(409, "conflict", "stale"), ok({"id": "a", "image": "x", "version": 1}))
        try:
            cluster.apps.get("a")
        except nca.errors.ConflictError as exc:
            assert exc.code == "conflict"
        else:
            raise AssertionError("scripted error not raised")
        assert cluster.apps.get("a").id == "a" and ep.log[-1].target == "/v3/apps/a"
        # raw bytes, a cut at byte 20 (of the 3 line answer), a stall, a stream
        ep.on("GET", "/raw", raw(b"HTTP/1.1 204 No Content\r\n\r\n"))
        assert _exchange(ep, get("/raw")) == b"HTTP/1.1 204 No Content\r\n\r\n"
        ep.on("GET", "/cut", cut(ok({"a": 1}), 20))
        full = ok({"a": 1})
        assert _exchange(ep, get("/cut")) == ep._wire(full)[:20]
        for how, ended in (("fin", "SSLEOFError"), ("reset", "ConnectionResetError"), ("tls", "clean EOF")):
            ep.on("GET", "/cut-" + how, cut(ok({"a": 1}), 20, how=how))
            assert _end_of(ep, get("/cut-" + how), 20) == ended, how
        ep.on("GET", "/stall", stall(0.3, ok({"a": 1})))
        t0 = time.monotonic()
        assert b"200 OK" in _exchange(ep, get("/stall")) and time.monotonic() - t0 >= 0.3
        ep.on("GET", "/trickle", trickle(raw(b"HTTP/1.1 200 OK\r\nContent-Length: 6\r\n\r\nabcdef"), 0.3, step=2, after=38))
        t0 = time.monotonic()
        got = _exchange(ep, get("/trickle"))
        assert got.endswith(b"abcdef") and 0.55 <= time.monotonic() - t0 < 2.0, (got, time.monotonic() - t0)
        ep.on("GET", "/s", stream([{"n": 1}, {"n": 2}]))
        assert _exchange(ep, get("/s")).endswith(b'{"n": 1}\n\r\n9\r\n{"n": 2}\n\r\n0\r\n\r\n')
        # the log keeps exact body bytes; connections that fail before a request are counted
        ep.on("POST", "/echo", ok({}))
        _exchange(ep, b"POST /echo?x=1 HTTP/1.1\r\nHost: h\r\nContent-Length: 5\r\nConnection: close\r\n\r\n\x00\xffabc")
        assert ep.log[-1].body == b"\x00\xffabc" and ep.log[-1].query == "x=1"
        before = ep.failed_connections
        with socket.create_connection(("127.0.0.1", ep.port)) as plain:
            plain.sendall(b"not tls at all\r\n\r\n")
            time.sleep(0.3)
        time.sleep(0.2)
        assert ep.failed_connections == before + 1, ep.failed
        # redirect: a name and a port 443 reach this endpoint, any other lookup fails
        other = nca.Cluster("https://cluster.example.com", api_key=ep.api_key)
        ep.log.clear()
        with ep.redirect("cluster.example.com", 443):
            other.status()
        assert ep.log[0].header("Host") == "cluster.example.com:443" and ep.log[0].sni == "cluster.example.com"
        assert ep.lookups[0][:2] == ("cluster.example.com", 443)
    print("endpoint self-check: ok")


if __name__ == "__main__":
    _selfcheck()
