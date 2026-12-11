"""tcpproxy.py: the counting, cutting and delaying proxy of the SDK live harness.

A real TCP proxy cannot see requests under TLS, so this one terminates the client's TLS with a
certificate of its own and opens a second TLS connection to the real controller, verified with the
cluster's CA. The SDK trusts only the CA inside its key; ``forge_key`` makes a copy of the real key
whose CA is the proxy's (the secret part and the cluster id are unchanged: the daemon still
authenticates the original key). Through it every request is seen (method, path, query,
idempotency key, answer status) and can be counted, delayed, or have its answer dropped or cut.

    proxy = Proxy(("172.31.246.11", 7400), pki_dir="/tmp/proxypki", cluster_ca_pem=ca)
    proxy.start()
    cluster = Cluster(proxy.endpoint, api_key=forge_key(API_KEY, proxy.ca_pem))
    proxy.add_rule(method="POST", path=r"^/v2/apps:deploy", action="drop_answer", times=1)
    ...
    proxy.requests, proxy.connections, proxy.upstream_connections
    proxy.stop()

Rules (``add_rule``): ``method``/``path`` (regex on the path without the query) select a request,
``skip`` lets the first N matches through, ``times`` limits how many matches fire. Actions:
  drop_answer       forward the request, wait for the daemon's first answer byte, close both sides
                    without passing it on (the write has been committed by then)
  cut_head          pass the answer's status line and headers, then close
  cut_half          pass the head and half of the body, then close
  cut_end           pass everything but the last byte of the answer, then close
  delay_request     wait ``seconds`` before forwarding the request
  delay_answer      wait ``seconds`` before passing the answer on
  close_request     close both sides before forwarding the request (nothing reaches the daemon)
  reply             answer with ``status`` and the JSON ``body`` given to add_rule, without forwarding
Standard library only. PKI: ``ca.crt``, ``srv.crt``, ``srv.key`` in ``pki_dir`` (up.sh makes them;
the leaf names 127.0.0.1).

Threads: each connection has two threads (requests one way, answers the other) over the same two TLS
sockets, and ``stop``/``close_connections`` close them from the test's thread. OpenSSL does not allow
two threads inside calls on one SSL object at once, nor closing it while another thread is inside a
call, and the ssl module releases the GIL around those calls; doing either crashed the test process
inside libssl. So every TLS socket is wrapped in a ``_Guarded``: non-blocking, one lock taken around
each read, write and close, and the waiting done in ``select`` outside the lock.
"""

from __future__ import annotations

import base64
import json
import re
import select
import socket
import ssl
import threading
import time
from collections import deque
from typing import Any


def forge_key(api_key: str, ca_pem: str) -> str:
    """The key with its CA replaced (so the SDK trusts the proxy's certificate)."""
    head, meta, secret = api_key.split(".")
    data = json.loads(base64.urlsafe_b64decode(meta + "=" * (-len(meta) % 4)))
    data["ca_certificate"] = ca_pem
    meta = base64.urlsafe_b64encode(json.dumps(data, separators=(",", ":")).encode()).rstrip(b"=").decode()
    return ".".join([head, meta, secret])


def _split_head(buffer: bytes) -> tuple[bytes, dict[str, str]] | None:
    end = buffer.find(b"\r\n\r\n")
    if end < 0:
        return None
    lines = buffer[:end].decode("latin-1").split("\r\n")
    headers = {}
    for line in lines[1:]:
        name, _, value = line.partition(":")
        headers[name.strip().lower()] = value.strip()
    return lines[0].encode("latin-1"), headers


_WAIT = 0.1  # how often a waiting thread looks again (a close is seen within this time)
_SEND = 65536


class _Guarded:
    """One TLS socket used by several threads: at most one thread is ever inside a call on it, and it is
    closed only between calls. The socket is non-blocking and the lock is held only for a call that does
    not block, so a reader waiting for data never holds up a writer or ``close``."""

    def __init__(self, sock: ssl.SSLSocket) -> None:
        sock.setblocking(False)
        self._sock = sock
        self._lock = threading.Lock()
        self.closed = False

    def _wait(self, fd: int, write: bool) -> None:
        if write:
            select.select([], [fd], [fd], _WAIT)
        else:
            select.select([fd], [], [fd], _WAIT)

    def recv(self, size: int) -> bytes:
        """Up to ``size`` bytes; empty at the end of the stream. Raises ``OSError`` once closed."""
        while True:
            with self._lock:
                if self.closed:
                    raise OSError("the connection is closed")
                try:
                    return self._sock.recv(size)
                except (ssl.SSLWantReadError, BlockingIOError):
                    write = False
                except ssl.SSLWantWriteError:
                    write = True
                fd = self._sock.fileno()
            self._wait(fd, write)

    def sendall(self, data: bytes) -> None:
        view = memoryview(data)
        offset = 0
        while offset < len(view):
            with self._lock:
                if self.closed:
                    raise OSError("the connection is closed")
                try:
                    # A retry after a would-block passes the same bytes again, as OpenSSL requires.
                    offset += self._sock.send(view[offset:offset + _SEND])
                    continue
                except (ssl.SSLWantWriteError, BlockingIOError):
                    write = True
                except ssl.SSLWantReadError:
                    write = False
                fd = self._sock.fileno()
            self._wait(fd, write)

    def close(self) -> None:
        """Idempotent, from any thread: waits for the call in progress (it never blocks) and closes."""
        with self._lock:
            if self.closed:
                return
            self.closed = True
            try:
                self._sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            self._sock.close()


class Proxy:
    def __init__(self, upstream: tuple[str, int], *, pki_dir: str, cluster_ca_pem: str, listen: str = "127.0.0.1", port: int = 0):
        self.upstream = upstream
        with open(f"{pki_dir}/ca.crt") as handle:
            self.ca_pem = handle.read()
        self._server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self._server_ctx.load_cert_chain(f"{pki_dir}/srv.crt", f"{pki_dir}/srv.key")
        self._client_ctx = ssl.create_default_context(cadata=cluster_ca_pem)
        self._listener = socket.socket()
        self._listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._listener.bind((listen, port))
        self._listener.listen(64)
        self.port = self._listener.getsockname()[1]
        self.endpoint = f"https://{listen}:{self.port}"
        self.requests: list[dict[str, Any]] = []
        self.connections = 0
        self.upstream_connections = 0
        self.rules: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self._open: list[_Guarded] = []
        self._stopping = False
        self._seq = 0

    # ---- control -----------------------------------------------------------------------------------------------------------

    def start(self) -> "Proxy":
        threading.Thread(target=self._accept, daemon=True).start()
        return self

    def stop(self) -> None:
        with self._lock:
            self._stopping = True
        try:
            self._listener.close()
        except OSError:
            pass
        self.close_connections()

    def close_connections(self) -> None:
        with self._lock:
            sockets, self._open = self._open, []
        for sock in sockets:
            sock.close()

    def add_rule(self, *, action: str, method: str | None = None, path: str | None = None, skip: int = 0, times: int = 1, seconds: float = 0.0,
                 status: int = 200, body: Any = None) -> dict[str, Any]:
        rule = {"action": action, "method": method, "path": re.compile(path) if path else None, "skip": skip, "times": times, "seconds": seconds,
                "status": status, "body": body, "fired": 0}
        with self._lock:
            self.rules.append(rule)
        return rule

    def clear(self) -> None:
        with self._lock:
            self.requests.clear()
            self.rules.clear()
            self.connections = self.upstream_connections = 0

    def count(self, method: str | None = None, path: str | None = None) -> int:
        pattern = re.compile(path) if path else None
        with self._lock:
            return sum(1 for r in self.requests if (method is None or r["method"] == method) and (pattern is None or pattern.search(r["path"])))

    def seen(self, method: str | None = None, path: str | None = None) -> list[dict[str, Any]]:
        pattern = re.compile(path) if path else None
        with self._lock:
            return [dict(r) for r in self.requests if (method is None or r["method"] == method) and (pattern is None or pattern.search(r["path"]))]

    # ---- internals ---------------------------------------------------------------------------------------------------------

    def _rule_for(self, request: dict[str, Any]) -> dict[str, Any] | None:
        with self._lock:
            for rule in self.rules:
                if rule["fired"] >= rule["times"]:
                    continue
                if rule["method"] and rule["method"] != request["method"]:
                    continue
                if rule["path"] and not rule["path"].search(request["path"]):
                    continue
                if rule["skip"] > 0:
                    rule["skip"] -= 1
                    continue
                rule["fired"] += 1
                return rule
        return None

    def _accept(self) -> None:
        while not self._stopping:
            try:
                client, _ = self._listener.accept()
            except OSError:
                return
            with self._lock:
                self.connections += 1
            threading.Thread(target=self._serve, args=(client,), daemon=True).start()

    def _serve(self, raw: socket.socket) -> None:
        sockets = [raw]
        try:
            raw.settimeout(30)
            client = self._server_ctx.wrap_socket(raw, server_side=True)
            sockets = [client]
            upstream = self._client_ctx.wrap_socket(socket.create_connection(self.upstream, timeout=30), server_hostname=self.upstream[0])
            sockets.append(upstream)
        except (OSError, ssl.SSLError):
            for sock in sockets:
                sock.close()
            return
        # Until here this thread alone used the sockets; from here on two threads and close_connections do.
        guarded = [_Guarded(client), _Guarded(upstream)]
        with self._lock:
            stopping = self._stopping
            if not stopping:
                self.upstream_connections += 1
                self._open.extend(guarded)
        state: dict[str, Any] = {"pending": deque(), "closed": False}

        def close() -> None:
            state["closed"] = True
            for sock in guarded:
                sock.close()

        if stopping:  # stop() ran during the handshakes: it could not close these
            close()
            return
        threading.Thread(target=self._answers, args=(*guarded, state, close), daemon=True).start()
        self._requests(*guarded, state, close)

    def _requests(self, client: _Guarded, upstream: _Guarded, state: dict[str, Any], close: Any) -> None:
        buffer = b""
        raw_mode = False
        try:
            while not state["closed"]:
                data = client.recv(65536)
                if not data:
                    break
                if raw_mode:
                    upstream.sendall(data)
                    continue
                buffer += data
                while True:
                    parsed = _split_head(buffer)
                    if parsed is None:
                        break
                    line, headers = parsed
                    head_len = buffer.find(b"\r\n\r\n") + 4
                    if "chunked" in headers.get("transfer-encoding", ""):
                        raw_mode = True
                        upstream.sendall(buffer)
                        buffer = b""
                        break
                    total = head_len + int(headers.get("content-length", "0") or 0)
                    if len(buffer) < total:
                        break
                    chunk, buffer = buffer[:total], buffer[total:]
                    method, _, rest = line.decode("latin-1").partition(" ")
                    target = rest.rsplit(" ", 1)[0]
                    path, _, query = target.partition("?")
                    with self._lock:
                        self._seq += 1
                        request = {"n": self._seq, "method": method, "path": path, "query": query, "idempotency_key": headers.get("idempotency-key"),
                                   "status": None, "t": time.time(), "bytes": len(chunk), "action": None}
                        self.requests.append(request)
                    rule = self._rule_for(request)
                    request["action"] = rule["action"] if rule else None
                    if rule and rule["action"] == "close_request":
                        close()
                        return
                    if rule and rule["action"] == "reply":  # answered here, never forwarded
                        data = json.dumps(rule["body"]).encode()
                        request["status"] = rule["status"]
                        client.sendall(f"HTTP/1.1 {rule['status']} X\r\nContent-Type: application/json\r\nContent-Length: {len(data)}\r\nX-Request-Id: req_proxy\r\n\r\n".encode() + data)
                        continue
                    if rule and rule["action"] == "delay_request":
                        time.sleep(rule["seconds"])
                    state["pending"].append((request, rule))
                    upstream.sendall(chunk)
        except (OSError, ssl.SSLError, ValueError):
            pass
        finally:
            if not state["closed"]:
                close()

    def _answers(self, client: _Guarded, upstream: _Guarded, state: dict[str, Any], close: Any) -> None:
        current: tuple[dict[str, Any], dict[str, Any] | None] | None = None
        head_done = True
        held = b""  # the first bytes of an answer, kept back until its head is complete
        try:
            while not state["closed"]:
                data = upstream.recv(65536)
                if not data:
                    break
                if state["pending"]:  # a new request was forwarded: these bytes start its answer
                    current = state["pending"].popleft()
                    head_done = False
                    held = b""
                if current is None or head_done:
                    client.sendall(data)
                    continue
                request, rule = current
                held += data
                parsed = _split_head(held)
                if parsed is None:
                    continue
                request["status"] = int(parsed[0].split()[1])
                request["request_id"] = parsed[1].get("x-request-id")
                action = rule["action"] if rule else None
                if action == "drop_answer":
                    close()
                    return
                if action in ("cut_head", "cut_half", "cut_end"):
                    head_len = held.find(b"\r\n\r\n") + 4
                    body = int(parsed[1].get("content-length", "0") or 0)
                    keep = {"cut_head": head_len, "cut_half": head_len + body // 2, "cut_end": head_len + body - 1}[action]
                    while len(held) < keep and not state["closed"]:
                        more = upstream.recv(65536)
                        if not more:
                            break
                        held += more
                    request["answer"] = held[:keep]  # what the client was given before the cut (a test may read a value from it)
                    client.sendall(held[:keep])
                    close()
                    return
                if action == "delay_answer":
                    time.sleep(rule["seconds"])
                client.sendall(held)
                held = b""
                head_done = True
        except (OSError, ssl.SSLError, ValueError):
            pass
        finally:
            if not state["closed"]:
                close()


if __name__ == "__main__":
    import sys

    if len(sys.argv) < 4:
        sys.exit("usage: tcpproxy.py UPSTREAM_HOST UPSTREAM_PORT PKI_DIR CLUSTER_CA_FILE [LISTEN_PORT]  (runs the proxy and prints one line per request)")
    host, up_port, pki, ca_file = sys.argv[1], int(sys.argv[2]), sys.argv[3], sys.argv[4]
    proxy = Proxy((host, up_port), pki_dir=pki, cluster_ca_pem=open(ca_file).read(), port=int(sys.argv[5]) if len(sys.argv) > 5 else 0).start()
    print(proxy.endpoint, flush=True)
    seen = 0
    while True:
        time.sleep(0.5)
        for request in proxy.requests[seen:]:
            print(json.dumps({k: request[k] for k in ("n", "method", "path", "query", "status")}), flush=True)
        seen = len(proxy.requests)
