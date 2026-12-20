#!/usr/bin/env python3
"""A TLS-terminating HTTP/1.1 proxy in front of one controller, for PYFT-012.

It reuses the PKI and the TLS server of ``shared/endpoint.py`` (``Endpoint``: a throw-away CA, a leaf for 127.0.0.1 and an
``nca_v1`` key that holds that CA), so a client built with ``Cluster(proxy.url, api_key=proxy.api_key)`` verifies the
proxy, and the proxy talks to the real controller with the cluster's own key and CA. Unlike the proxy of PYCOR-032 it
streams: an answer with ``Transfer-Encoding: chunked`` (a Watch, a log follow) is relayed chunk by chunk, and a client
that hangs up ends the upstream stream.

Every request is logged in ``proxy.requests`` (monotonic time ``t``, method, path, connection). ``proxy.arm(mode, app)``
prepares the next ``POST /v3/deploy`` (the one that arrives; the rest pass untouched):

  pass                  forward at once, relay the answer at once (the deploy is logged either way)
  hold_request_forward  read the whole request, hold it until ``plan.release`` is set, then forward it (the daemon commits
                        after the client has gone) and relay the answer to a client that may not be there any more
  hold_request_drop     hold it until ``plan.release`` is set, then drop it: it never reaches the daemon
  hold_answer_drop      forward at once, read the daemon's whole answer (the commit has happened), hold it until
                        ``plan.release`` is set, then drop it: the client never gets it

``plan.held`` is set when the request (or the answer) is held. ``plan.rec`` collects the times (``request_at``,
``forwarded_at``, ``answer_at``, ``delivered_at``, all ``time.monotonic()`` of this process) and the daemon's answer
(``status``, ``deployment_id``, ``revision``, ``action``). Nothing of the admin key is logged.
"""

from __future__ import annotations

import contextlib
import http.client
import json
import select
import socket
import ssl
import threading
import time

import endpoint as E

KEEP = ("idempotency-key", "content-type", "accept", "x-nca-api-version", "x-request-id", "if-match", "user-agent")
DROP_FROM_ANSWER = ("transfer-encoding", "connection", "keep-alive", "content-length")


class Plan:
    def __init__(self, mode: str, app_id: str | None) -> None:
        self.mode = mode
        self.held = threading.Event()
        self.release = threading.Event()
        self.rec: dict = {"mode": mode, "app": app_id}


class Proxy(E.Endpoint):
    def __init__(self, ca_pem: str, cluster_id: str, host: str, bearer: str) -> None:
        super().__init__(cluster_id=cluster_id)
        self.host = host
        self._bearer = bearer
        self.up_ctx = ssl.create_default_context(cadata=ca_pem)
        self.requests: list[dict] = []
        self.deploys: list[dict] = []
        self._plan: Plan | None = None
        self._plan_lock = threading.Lock()

    def arm(self, mode: str, app_id: str | None) -> Plan:
        plan = Plan(mode, app_id)
        with self._plan_lock:
            self._plan = plan
        return plan

    def disarm(self) -> None:
        with self._plan_lock:
            self._plan = None

    # ------------------------------------------------------------------------------------------------ serving
    def _serve(self, sock) -> None:  # replaces Endpoint._serve
        with self._lock:
            self._conns += 1
            conn = self._conns
            self._socks.add(sock)
        sock.settimeout(10)
        tls = None
        up: http.client.HTTPSConnection | None = None
        try:
            try:
                tls = self._ctx.wrap_socket(sock, server_side=True)
            except (ssl.SSLError, OSError):
                return
            tls.settimeout(None)
            while not self._stop.is_set():
                req = self._read(tls, conn, None)
                if req is None:
                    break
                rec = {"t": time.monotonic(), "wall": time.time(), "conn": conn, "method": req.method, "path": req.path,
                       "query": req.query}
                with self._lock:
                    self.requests.append(rec)
                if up is None:
                    up = self._connect()
                if not self._handle(tls, up, req, rec):
                    break
        except (OSError, ssl.SSLError, ValueError, http.client.HTTPException):
            pass
        finally:
            with self._lock:
                self._socks.discard(sock)
            if up is not None:
                with contextlib.suppress(Exception):
                    up.close()
            with contextlib.suppress(Exception):
                (tls or sock).close()

    def _connect(self) -> http.client.HTTPSConnection:
        up = http.client.HTTPSConnection(self.host, 7400, context=self.up_ctx, timeout=60)
        up.connect()
        up.sock.settimeout(None)
        return up

    def _forward(self, up, req):
        headers = {k: v for k, v in req.headers if k.lower() in KEEP}
        headers["Authorization"] = "Bearer " + self._bearer
        up.request(req.method, req.target, body=req.body if req.body else None, headers=headers)
        return up.getresponse()

    def _handle(self, tls, up, req, rec: dict) -> bool:
        """Serves one request; False when the connection must be dropped afterwards."""
        plan = None
        if req.method == "POST" and req.path == "/v3/deploy":
            with self._plan_lock:
                plan, self._plan = self._plan, None
            if plan is None:
                plan = Plan("pass", None)
            plan.rec["request_at"] = rec["t"]
            self.deploys.append(plan.rec)
            rec["deploy"] = plan.rec
            if plan.mode.startswith("hold_request"):
                plan.rec["held_request_at"] = time.monotonic()
                plan.held.set()
                plan.release.wait(120)
                if plan.mode == "hold_request_drop":
                    plan.rec["dropped"] = True
                    return False
            plan.rec["forwarded_at"] = time.monotonic()
        resp = self._forward(up, req)
        back = {k: v for k, v in resp.getheaders() if k.lower() not in DROP_FROM_ANSWER}
        if resp.chunked or resp.length is None:
            return self._relay_stream(tls, up, resp, back, rec)
        body = resp.read()
        rec["status"] = resp.status
        if plan is not None:
            plan.rec["answer_at"] = time.monotonic()
            plan.rec["status"] = resp.status
            try:
                answer = json.loads(body)
                plan.rec["deployment_id"] = answer.get("id")
                plan.rec["revision"] = answer.get("revision")
                plan.rec["action"] = answer.get("action")
            except ValueError:
                pass
            if plan.mode == "hold_answer_drop":
                plan.held.set()
                plan.release.wait(120)
                plan.rec["dropped"] = True
                return False
        tls.sendall(self._head(resp.status, back, {"Content-Length": str(len(body))}) + body)
        if plan is not None:
            plan.rec["delivered_at"] = time.monotonic()
        return not resp.will_close

    def _relay_stream(self, tls, up, resp, back: dict, rec: dict) -> bool:
        rec["streaming"] = True
        rec["status"] = resp.status
        tls.sendall(self._head(resp.status, back, {"Transfer-Encoding": "chunked"}))
        stop = threading.Event()
        threading.Thread(target=self._watch_client, args=(tls, up, stop), daemon=True).start()
        try:
            while True:
                data = resp.read1(65536)
                if not data:
                    tls.sendall(b"0\r\n\r\n")
                    break
                tls.sendall(f"{len(data):x}\r\n".encode() + data + b"\r\n")
        except (OSError, ssl.SSLError, ValueError, http.client.HTTPException):
            return False
        finally:
            stop.set()
            rec["ended"] = time.monotonic()
        return not resp.will_close

    @staticmethod
    def _watch_client(tls, up, stop: threading.Event) -> None:
        """While a stream is relayed the client sends nothing; readable means it hung up: end the upstream stream."""
        while not stop.is_set():
            try:
                readable, _, _ = select.select([tls], [], [], 0.2)
            except (OSError, ValueError):
                break
            if not readable:
                continue
            try:
                data = tls.recv(4096)
            except (OSError, ssl.SSLError, ValueError):
                data = b""
            if not data:
                with contextlib.suppress(Exception):
                    up.sock.shutdown(socket.SHUT_RDWR)
                break
