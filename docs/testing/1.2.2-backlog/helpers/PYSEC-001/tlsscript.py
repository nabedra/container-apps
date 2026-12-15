#!/usr/bin/env python3
"""The servers of the PYSEC-001 check: standard library only.

TlsServer   a TLS endpoint (admin API v3 subset) whose certificate can be swapped at any moment and
            that records, per connection, how the handshake ended, the first bytes the client sent
            (is it a TLS ClientHello?), the server name it asked for, and EVERY plaintext byte it
            received after the handshake. Answers GET /v3/info, GET /v3/cluster/status and an
            NDJSON GET /v3/events stream scripted by the caller.
PlainServer a server that speaks plain HTTP on its port (it answers whatever it reads with a plain
            HTTP/1.1 200), recording the bytes of each connection.
Proxy       a recording stand-in for an HTTP proxy: keeps the first bytes of every connection and
            answers 502.
"""

from __future__ import annotations

import json
import socket
import socketserver
import ssl
import threading
import time

CLUSTER_ID = "3f0c7a52-0d7e-4c1f-9b59-6a3c1a1e9d10"
STATUS = {"id": CLUSTER_ID, "name": "t", "revision": 1, "leader_id": None, "voter_ids": [],
          "quorum_available": True, "machine_count": 0, "app_count": 0, "pod_count": 0}
INFO = {"cluster_id": CLUSTER_ID, "daemon_version": "1.2.2", "api_version": 3}


def event_line(cursor: int) -> bytes:
    event = {"id": cursor, "cursor": cursor, "type": "app.ready", "timestamp": 1_765_275_243_000 + cursor,
             "cluster_id": CLUSTER_ID, "app_id": "web", "machine_id": None,
             "data": {"app_id": "web", "generation": 2, "ready_pods": 3}}
    return json.dumps(event, separators=(",", ":")).encode()


class Conn:
    """What the server saw of one TCP connection."""

    def __init__(self, number: int, case: str, cert: str):
        self.number, self.case, self.cert = number, case, cert
        self.first = b""            # the first bytes the client sent (peeked before the handshake)
        self.hello = False          # they are a TLS record carrying a ClientHello
        self.sni: str | None = None
        self.handshake = "no handshake"
        self.version: str | None = None
        self.app = bytearray()      # every plaintext byte received after the handshake
        self.requests: list[tuple[str, str]] = []
        self.opened = time.time()


def _read_request(tls: ssl.SSLSocket, conn: Conn):
    buf = b""
    while b"\r\n\r\n" not in buf:
        if len(buf) > 65536:
            return None
        chunk = tls.recv(65536)
        if not chunk:
            return None
        conn.app += chunk
        buf += chunk
    head, _, body = buf.partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    method, target, _ = lines[0].split(" ", 2)
    headers = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    want = int(headers.get("content-length", "0"))
    while len(body) < want:
        chunk = tls.recv(65536)
        if not chunk:
            return None
        conn.app += chunk
        body += chunk
    return method, target, headers


class _TcpServer(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True


class TlsServer:
    """``certs``: {name: (certfile, keyfile)}. ``present(name)`` chooses the certificate used by the
    next handshake. ``case`` labels the connections accepted from now on."""

    def __init__(self, certs: dict[str, tuple[str, str]]):
        self.ctxs: dict[str, ssl.SSLContext] = {}
        self._tl = threading.local()
        for name, (cert, key) in certs.items():
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(cert, key)
            ctx.sni_callback = lambda _sock, server_name, _ctx: setattr(self._tl, "sni", server_name)
            self.ctxs[name] = ctx
        self.current = "good"
        self.case = ""
        self.conns: list[Conn] = []
        self.events = None            # callable(server, conn, method, target) -> (header_cursor, [cursors], after) | None
        self.stream_requests: list[str] = []
        self._lock = threading.Lock()
        self._socks: set[socket.socket] = set()
        self._active = 0
        self._server = _TcpServer(("127.0.0.1", 0), self._handler())
        self.port = self._server.server_address[1]
        threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def _handler(self):
        outer = self

        class Handler(socketserver.BaseRequestHandler):
            def handle(self):
                outer._serve(self.request)

        return Handler

    def close(self):
        self._server.shutdown()
        self._server.server_close()
        self.drop_all()

    def present(self, name: str) -> None:
        self.current = name

    def drop_all(self, keep: socket.socket | None = None) -> None:
        """Hangs up every open connection (except ``keep``)."""
        with self._lock:
            socks = [s for s in self._socks if s is not keep]
        for sock in socks:
            try:
                socket.socket.shutdown(sock, socket.SHUT_RDWR)  # the TCP level, under the TLS layer
            except OSError:
                pass

    def settle(self, limit: float = 5.0) -> None:
        """Waits until no connection thread is running (all handshakes recorded)."""
        end = time.monotonic() + limit
        quiet = 0
        while time.monotonic() < end:
            with self._lock:
                busy = self._active
            quiet = quiet + 1 if busy == 0 else 0
            if quiet >= 3:
                time.sleep(0.1)  # the threads that read after a hang-up finish and keep their last bytes
                return
            time.sleep(0.05)

    def conns_of(self, case: str) -> list[Conn]:
        with self._lock:
            return [c for c in self.conns if c.case == case]

    # -- one connection --------------------------------------------------------------------------
    def _serve(self, sock: socket.socket) -> None:
        with self._lock:
            conn = Conn(len(self.conns) + 1, self.case, self.current)
            self.conns.append(conn)
            self._socks.add(sock)
            self._active += 1
        ctx = self.ctxs[conn.cert]
        self._tl.sni = None
        handshaking = True
        tls = None
        try:
            sock.settimeout(10)
            try:
                conn.first = sock.recv(16, socket.MSG_PEEK)
            except OSError:
                conn.handshake = "no bytes"
                return
            conn.hello = len(conn.first) >= 6 and conn.first[0] == 0x16 and conn.first[5] == 0x01
            try:
                tls = ctx.wrap_socket(sock, server_side=True)
            except (ssl.SSLError, OSError) as exc:
                conn.handshake = f"failed: {getattr(exc, 'reason', None) or exc}"
                conn.sni = self._tl.sni
                return
            conn.handshake = "ok"
            conn.sni = self._tl.sni
            conn.version = tls.version()
            with self._lock:
                self._socks.discard(sock)
                self._socks.add(tls)
                self._active -= 1
                handshaking = False
            self._requests(tls, conn)
        except OSError:
            pass
        finally:
            with self._lock:
                self._socks.discard(sock)
                if tls is not None:
                    self._socks.discard(tls)
                if handshaking:
                    self._active -= 1
            try:
                (tls or sock).close()
            except OSError:
                pass

    def _requests(self, tls: ssl.SSLSocket, conn: Conn) -> None:
        tls.settimeout(None)
        try:
            while True:
                request = _read_request(tls, conn)
                if request is None:
                    return
                method, target, _headers = request
                conn.requests.append((method, target))
                path = target.split("?", 1)[0]
                if method == "GET" and path == "/v3/info":
                    self._json(tls, 200, INFO)
                elif method == "GET" and path == "/v3/cluster/status":
                    self._json(tls, 200, STATUS)
                elif method == "GET" and path == "/v3/events":
                    self.stream_requests.append(target)
                    plan = self.events(self, conn, method, target) if self.events else None
                    if plan is None:
                        self._json(tls, 503, {"error": {"code": "unavailable", "message": "no script", "request_id": "r"}})
                        continue
                    self._stream(tls, plan)
                    return
                else:
                    self._json(tls, 404, {"error": {"code": "not_found", "message": "no route", "request_id": "r"}})
        except (OSError, ValueError):
            return

    def _head(self, status: int, extra: dict[str, str]) -> bytes:
        phrase = {200: "OK", 404: "Not Found", 503: "Service Unavailable"}[status]
        headers = {"Content-Type": "application/json", "X-Request-Id": "req_pysec001", "X-NCA-Cluster-Id": CLUSTER_ID}
        headers.update(extra)
        lines = [f"HTTP/1.1 {status} {phrase}"] + [f"{k}: {v}" for k, v in headers.items()]
        return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")

    def _json(self, tls, status: int, body) -> None:
        raw = json.dumps(body).encode()
        tls.sendall(self._head(status, {"Content-Length": str(len(raw))}) + raw)

    def _stream(self, tls, plan) -> None:
        """plan = (header_cursor, [cursors], after): sends the head and the events, calls after(tls) (which may
        swap the certificate and hang up the other connections), ends the chunked body and hangs up."""
        header_cursor, cursors, after = plan
        tls.sendall(self._head(200, {"Content-Type": "application/x-ndjson", "Transfer-Encoding": "chunked",
                                     "X-NCA-Event-Cursor": str(header_cursor)}))
        for cursor in cursors:
            data = event_line(cursor) + b"\n"
            tls.sendall(f"{len(data):x}\r\n".encode() + data + b"\r\n")
        time.sleep(0.15)  # let the client read the events before the next connection is refused or accepted
        if after is not None:
            after(tls)
        tls.sendall(b"0\r\n\r\n")
        time.sleep(0.05)


class PlainServer:
    """Plain HTTP where the client expects TLS."""

    def __init__(self, port: int = 0):
        self.conns: list[dict] = []
        self.case = ""
        self._lock = threading.Lock()
        outer = self

        class Handler(socketserver.BaseRequestHandler):
            def handle(self):
                outer._serve(self.request)

        self._server = _TcpServer(("127.0.0.1", port), Handler)
        self.port = self._server.server_address[1]
        threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def _serve(self, sock: socket.socket) -> None:
        record = {"case": self.case, "bytes": b"", "tls_hello": False}
        with self._lock:
            self.conns.append(record)
        try:
            sock.settimeout(0.6)
            try:
                while True:
                    chunk = sock.recv(65536)
                    if not chunk:
                        break
                    record["bytes"] += chunk
                    # A plain HTTP server answers a request as soon as it has read something.
                    body = json.dumps(STATUS).encode()
                    sock.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
                                 + str(len(body)).encode() + b"\r\nConnection: close\r\n\r\n" + body)
                    break
            except OSError:
                pass
            raw = record["bytes"]
            record["tls_hello"] = len(raw) >= 6 and raw[0] == 0x16 and raw[5] == 0x01
        finally:
            try:
                sock.close()
            except OSError:
                pass

    def close(self):
        self._server.shutdown()
        self._server.server_close()


class Proxy:
    """Records connections and the first bytes of each; answers 502 and hangs up."""

    def __init__(self, port: int):
        self.conns: list[bytes] = []
        self._lock = threading.Lock()
        outer = self

        class Handler(socketserver.BaseRequestHandler):
            def handle(self):
                data = b""
                self.request.settimeout(1.0)
                try:
                    while b"\r\n\r\n" not in data and len(data) < 65536:
                        chunk = self.request.recv(65536)
                        if not chunk:
                            break
                        data += chunk
                    self.request.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                except OSError:
                    pass
                with outer._lock:
                    outer.conns.append(data)

        self._server = _TcpServer(("127.0.0.1", port), Handler)
        self.port = self._server.server_address[1]
        threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def reset(self) -> None:
        with self._lock:
            self.conns.clear()

    def close(self):
        self._server.shutdown()
        self._server.server_close()
